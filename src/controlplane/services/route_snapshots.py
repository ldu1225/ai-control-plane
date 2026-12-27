"""Durable last-good snapshots of cached GET routes.

A cold Cloud Run instance has an empty in-memory cache, so the first visitor used to wait for every Caps API,
Cloud Logging and BigQuery read behind a page (5-13 s for Users, the overview governance card, FinOps, the model
catalog). Each instance now saves the last good answer of every cached GET route next to the settings document
(aux/rs_<hash>.json, one small document per route and parameter set); a cold instance answers from that snapshot at
once and refreshes it in the background (stale-while-revalidate across instances).

Writes that change caps state (App.invalidate_governance) and settings changes bump a shared generation
(aux/route_snapshot_gen.json); snapshots of an older generation are ignored, so a stale answer is never served after
an administrator change. Snapshots older than MAX_AGE_SECONDS are ignored too.
"""

import hashlib
import json
import logging
import os
import threading
import time
import urllib.parse

from ..settings_store import FileStore, GcsStore, aux_docs

LOG = logging.getLogger("controlplane.route_snapshots")

GEN_DOC = "route_snapshot_gen"
INDEX_DOC = "route_snapshot_index"
DOC_PREFIX = "rs_"
MAX_AGE_SECONDS = 24 * 3600
MIN_SAVE_INTERVAL_SECONDS = 60
MAX_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_OBJECTS = 200
PRUNE_INTERVAL_SECONDS = 300
MAX_PRUNE_PER_PASS = 50
MAX_BG_WORKERS = 4
SAVE_JOIN_SECONDS = 2.0

_LOCK = threading.Lock()
_BG_SEMAPHORE = threading.BoundedSemaphore(MAX_BG_WORKERS)
_STATE = {"gen": 0, "saved": {}, "seen": set(), "refreshing": set(), "last_prune": 0.0}


def _cloud_run_cpu_throttled(app=None):
    """True on Cloud Run when request-based CPU throttling is active (background threads freeze after HTTP response)."""
    env = getattr(app, "environ", None) if app is not None else None
    source = env if (isinstance(env, dict) or hasattr(env, "get")) else os.environ
    if not str(source.get("K_SERVICE") or "").strip():
        return False
    always_on = str(source.get("ACP_CPU_ALWAYS_ALLOCATED") or "").strip().lower()
    return always_on not in ("1", "true", "yes", "on")


def _delete_aux_doc(app, name):
    """Best-effort delete of one aux/<name>.json object across GCS, FileStore, and MemoryStore."""
    aux = aux_docs(app)
    try:
        store = aux._store(name)  # pylint: disable=protected-access
    except ValueError:
        return False
    try:
        with aux._lock:  # pylint: disable=protected-access
            aux._cache.pop(name, None)  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-except
        pass
    if store is None:
        with aux._lock:  # pylint: disable=protected-access
            return aux._memory.pop(name, None) is not None  # pylint: disable=protected-access
    if isinstance(store, FileStore):
        try:
            os.unlink(store.path)
            removed = True
        except FileNotFoundError:
            removed = False
        except OSError as err:
            LOG.debug("route snapshot file delete failed name=%s err=%s", name, type(err).__name__)
            return False
        try:
            os.unlink(store.path + ".lock")
        except OSError:
            pass
        return removed
    if isinstance(store, GcsStore):
        url = "https://storage.googleapis.com/storage/v1/b/%s/o/%s" % (
            urllib.parse.quote(store.bucket, safe=""), urllib.parse.quote(store.obj, safe=""))
        try:
            store.gcp.request("DELETE", url, quota_project=store.quota_project_fn(),
                              expect_json=False, quiet_statuses=(404,))
            return True
        except Exception as err:  # pylint: disable=broad-except
            LOG.debug("route snapshot gcs delete failed name=%s err=%s", name, type(err).__name__)
            return False
    return False


def _record_and_select_prunable(app, name, ts, gen, *, max_objects=None, max_age=None):
    """Records `name` in INDEX_DOC and returns a bounded list of expired/stale/excess doc names to delete."""
    max_objects = MAX_SNAPSHOT_OBJECTS if max_objects is None else int(max_objects)
    max_age = MAX_AGE_SECONDS if max_age is None else float(max_age)
    to_delete = []

    def update(doc):
        entries = doc.get("entries")
        if not isinstance(entries, dict):
            entries = {}
            doc["entries"] = entries
        if name is not None:
            entries[name] = {"ts": float(ts), "gen": int(gen)}
        cutoff = float(ts) - float(max_age)
        dead = [
            k for k, meta in list(entries.items())
            if not (isinstance(k, str) and k.startswith(DOC_PREFIX))
            or not isinstance(meta, dict)
            or int(meta.get("gen") or -1) < int(gen)
            or float(meta.get("ts") or 0.0) < cutoff
        ]
        live = [(float(meta.get("ts") or 0.0), k) for k, meta in entries.items() if k not in set(dead)]
        if len(live) > int(max_objects):
            live.sort(key=lambda item: (item[0], item[1]))
            excess = len(live) - int(max_objects)
            dead.extend(k for _, k in live[:excess])
        # Never prune the entry just written in this call unless max_objects <= 0.
        if name is not None and int(max_objects) > 0:
            dead = [k for k in dead if k != name]
        chosen = dead[:MAX_PRUNE_PER_PASS]
        for k in chosen:
            entries.pop(k, None)
        to_delete.extend(chosen)
        return True

    try:
        aux_docs(app).mutate(INDEX_DOC, update, cache=False)
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot index update failed: %s", type(err).__name__)
    return to_delete


def prune(app, *, now=None, max_objects=None, max_age=None):
    """Deletes expired, superseded-generation, and over-limit aux/rs_*.json snapshots. Never raises."""
    now_ts = time.time() if now is None else float(now)
    shared = _shared_gen(app, fresh=True)
    if shared is None:
        return {"deleted": 0, "remaining": 0}
    dead = _record_and_select_prunable(app, None, now_ts, shared, max_objects=max_objects, max_age=max_age)
    deleted = 0
    for doc_name in dead:
        if _delete_aux_doc(app, doc_name):
            deleted += 1
    remaining = 0
    try:
        idx_doc, _ = aux_docs(app).load(INDEX_DOC, fresh=False, cache=False)
        if isinstance(idx_doc, dict) and isinstance(idx_doc.get("entries"), dict):
            remaining = len(idx_doc["entries"])
    except Exception:  # pylint: disable=broad-except
        pass
    with _LOCK:
        _STATE["last_prune"] = now_ts
    return {"deleted": deleted, "remaining": remaining}


def _sig(key):
    raw = json.dumps(key, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _doc_name(key):
    return DOC_PREFIX + _sig(key)


def generation():
    """In-process generation, bumped by purge(); captured before a compute so a write in between drops its save."""
    with _LOCK:
        return _STATE["gen"]


def _shared_gen(app, fresh=False):
    try:
        doc, _ = aux_docs(app).load(GEN_DOC, fresh=fresh)
        value = (doc or {}).get("gen")
        return int(value) if isinstance(value, (int, float)) else 0
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot generation unavailable: %s", type(err).__name__)
        return None


def shared_generation(app):
    """Cross-instance snapshot generation, read fresh before compute() so a concurrent purge rejects stale writes."""
    return _shared_gen(app, fresh=True)


def mark_seen(key):
    """Records that this process computed key; later cache misses (after invalidation) recompute instead of using
    a snapshot, so snapshots only ever answer the first request of a cold process."""
    with _LOCK:
        seen = _STATE["seen"]
        if len(seen) > 8192:
            seen.clear()
        seen.add(_sig(key))


def load(app, key):
    """The saved result envelope ({data, warnings, sources, generatedAt}) for key, or None. Only a key this process
    has never computed is answered from a snapshot (a cold instance)."""
    sig = _sig(key)
    with _LOCK:
        if sig in _STATE["seen"]:
            return None
    shared = _shared_gen(app, fresh=True)
    if shared is None:
        return None
    try:
        doc, _ = aux_docs(app).load(DOC_PREFIX + sig, cache=False)
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot load failed: %s", type(err).__name__)
        return None
    if not isinstance(doc, dict) or doc.get("gen") != shared:
        return None
    ts = doc.get("ts")
    result = doc.get("result")
    if not isinstance(ts, (int, float)) or time.time() - ts > MAX_AGE_SECONDS:
        return None
    if not isinstance(result, dict) or "data" not in result:
        return None
    with _LOCK:
        if sig in _STATE["seen"]:
            return None
        seen = _STATE["seen"]
        if len(seen) > 8192:
            seen.clear()
        seen.add(sig)
    result.setdefault("warnings", [])
    result.setdefault("sources", [])
    return result


def _save(app, key, result, gen, shared_gen=None):
    name = _doc_name(key)
    now = time.time()
    with _LOCK:
        if gen != _STATE["gen"]:
            return False
        if now - _STATE["saved"].get(name, 0) < MIN_SAVE_INTERVAL_SECONDS:
            return False
        _STATE["saved"][name] = now
        if len(_STATE["saved"]) > 4096:
            _STATE["saved"].clear()
    try:
        encoded = json.dumps(result, default=str)
        if len(encoded.encode("utf-8")) > MAX_BYTES:
            return False
        safe_result = json.loads(encoded)
    except (TypeError, ValueError):
        return False
    expected_shared = _shared_gen(app, fresh=True) if shared_gen is None else shared_gen
    if expected_shared is None:
        return False
    if shared_gen is not None:
        current_shared = _shared_gen(app, fresh=True)
        if current_shared != shared_gen:
            with _LOCK:
                if _STATE["saved"].get(name) == now:
                    _STATE["saved"].pop(name, None)
            return False

    aborted = {"flag": False}

    def apply(doc):
        with _LOCK:
            if gen != _STATE["gen"]:
                aborted["flag"] = True
                return False
        doc.clear()
        doc.update({"gen": expected_shared, "ts": now, "result": safe_result})
        return True

    try:
        if shared_gen is not None and _shared_gen(app, fresh=True) != shared_gen:
            with _LOCK:
                if _STATE["saved"].get(name) == now:
                    _STATE["saved"].pop(name, None)
            return False
        saved = bool(aux_docs(app).mutate(name, apply, cache=False))
        ok = saved and not aborted["flag"]
        if ok:
            dead = _record_and_select_prunable(app, name, now, expected_shared)
            for doc_name in dead:
                _delete_aux_doc(app, doc_name)
        return ok
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot save failed: %s", type(err).__name__)
        return False


def save_async(app, key, result, gen=None, shared_gen=None):
    """Persists a route snapshot with bounded concurrency. Under Cloud Run request-based CPU throttling, waits
    up to SAVE_JOIN_SECONDS before returning so the write completes before CPU freezes."""
    gen = generation() if gen is None else gen
    throttled = _cloud_run_cpu_throttled(app)
    if not _BG_SEMAPHORE.acquire(blocking=False):
        if throttled:
            _save(app, key, result, gen, shared_gen)
        return

    def _run():
        try:
            _save(app, key, result, gen, shared_gen)
        finally:
            _BG_SEMAPHORE.release()

    t = threading.Thread(target=_run, name="cp-route-snapshot", daemon=True)
    t.start()
    if throttled:
        t.join(timeout=SAVE_JOIN_SECONDS)


def refresh_async(app, key, ttl, compute, cacheable):
    """Recomputes key into the in-memory cache behind a snapshot answer, then saves the new snapshot.

    Under Cloud Run request-based CPU throttling, optional post-response warmups freeze mid-flight; skip detached
    threads unless CPU is always allocated (ACP_CPU_ALWAYS_ALLOCATED=true)."""
    if _cloud_run_cpu_throttled(app):
        LOG.debug("route snapshot background refresh skipped under Cloud Run CPU throttling")
        return
    sig = _sig(key)
    with _LOCK:
        if sig in _STATE["refreshing"]:
            return
        if not _BG_SEMAPHORE.acquire(blocking=False):
            return
        _STATE["refreshing"].add(sig)
        gen = _STATE["gen"]

    def run():
        try:
            shared_gen = _shared_gen(app, fresh=True)
            result, cached = app.cache.get_or_compute(key, ttl, compute, cacheable=cacheable)
            mark_seen(key)
            if not cached and cacheable(result):
                _save(app, key, result, gen, shared_gen=shared_gen)
        except Exception as err:  # pylint: disable=broad-except
            LOG.debug("route snapshot refresh failed: %s", type(err).__name__)
        finally:
            with _LOCK:
                _STATE["refreshing"].discard(sig)
            _BG_SEMAPHORE.release()

    threading.Thread(target=run, name="cp-route-snapshot-refresh", daemon=True).start()


def purge(app):
    """Invalidates every snapshot of every instance (after caps writes and settings changes) and prunes superseded
    snapshot objects. Never raises."""
    with _LOCK:
        _STATE["gen"] += 1
        _STATE["saved"].clear()

    def bump(doc):
        value = doc.get("gen")
        doc["gen"] = (int(value) if isinstance(value, (int, float)) else 0) + 1
        return True

    try:
        aux_docs(app).mutate(GEN_DOC, bump)
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot purge failed: %s", type(err).__name__)
        return
    try:
        prune(app)
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot post-purge prune failed: %s", type(err).__name__)
