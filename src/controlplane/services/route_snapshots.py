"""Durable last-good snapshots of slow cached routes (routes registered with snapshot=True).

A cold Cloud Run instance has an empty in-memory cache, so the first visitor used to wait for every Caps API and
BigQuery read behind the route (5-10 s for the overview "AI budget & cap governance" card). Each instance now saves
the last good answer next to the settings document (aux/route_snapshots.json); a cold instance answers from that
snapshot at once and refreshes it in the background. Writes that change caps state (App.invalidate_governance) and
settings changes purge the snapshots, so a stale answer is never served after an administrator change.
"""

import hashlib
import json
import logging
import threading
import time

from ..settings_store import aux_docs

LOG = logging.getLogger("controlplane.route_snapshots")

DOC = "route_snapshots"
MAX_AGE_SECONDS = 24 * 3600
MIN_SAVE_INTERVAL_SECONDS = 60
MAX_ENTRIES = 16
MAX_BYTES = 4 * 1024 * 1024

_LOCK = threading.Lock()
_STATE = {"gen": 0, "saved": {}}


def _sig(key):
    raw = json.dumps(key, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def generation():
    with _LOCK:
        return _STATE["gen"]


def load(app, key):
    """The saved result envelope ({data, warnings, sources, generatedAt}) for key, or None."""
    try:
        doc, _ = aux_docs(app).load(DOC)
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot load failed: %s", type(err).__name__)
        return None
    entry = (doc or {}).get(_sig(key)) if isinstance(doc, dict) else None
    if not isinstance(entry, dict):
        return None
    ts = entry.get("ts")
    result = entry.get("result")
    if not isinstance(ts, (int, float)) or time.time() - ts > MAX_AGE_SECONDS:
        return None
    if not isinstance(result, dict) or "data" not in result:
        return None
    result.setdefault("warnings", [])
    result.setdefault("sources", [])
    return result


def _save(app, key, result, gen):
    sig = _sig(key)
    now = time.time()
    with _LOCK:
        if gen != _STATE["gen"]:
            return False
        last = _STATE["saved"].get(sig, 0)
        if now - last < MIN_SAVE_INTERVAL_SECONDS:
            return False
        _STATE["saved"][sig] = now
    try:
        if len(json.dumps(result, default=str)) > MAX_BYTES:
            return False
    except (TypeError, ValueError):
        return False

    def apply(doc):
        with _LOCK:
            if gen != _STATE["gen"]:
                return False
        doc[sig] = {"ts": now, "result": result}
        for old in sorted(doc, key=lambda k: (doc[k] or {}).get("ts", 0) if isinstance(doc[k], dict) else 0)[
                :max(0, len(doc) - MAX_ENTRIES)]:
            doc.pop(old, None)
        return True

    try:
        return bool(aux_docs(app).mutate(DOC, apply))
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot save failed: %s", type(err).__name__)
        return False


def save_async(app, key, result, gen=None):
    gen = generation() if gen is None else gen
    threading.Thread(target=_save, args=(app, key, result, gen), name="cp-route-snapshot", daemon=True).start()


def refresh_async(app, key, ttl, compute, cacheable):
    """Recomputes key into the in-memory cache behind a snapshot answer, then saves the new snapshot."""
    gen = generation()

    def run():
        try:
            result, cached = app.cache.get_or_compute(key, ttl, compute, cacheable=cacheable)
            if not cached and cacheable(result):
                _save(app, key, result, gen)
        except Exception as err:  # pylint: disable=broad-except
            LOG.debug("route snapshot refresh failed: %s", type(err).__name__)

    threading.Thread(target=run, name="cp-route-snapshot-refresh", daemon=True).start()


def purge(app):
    """Drops every snapshot (after caps writes and settings changes). Never raises."""
    with _LOCK:
        _STATE["gen"] += 1
        _STATE["saved"].clear()

    def clear(doc):
        doc.clear()
        return True

    try:
        doc, _ = aux_docs(app).load(DOC, fresh=True)
        if doc:
            aux_docs(app).mutate(DOC, clear)
    except Exception as err:  # pylint: disable=broad-except
        LOG.debug("route snapshot purge failed: %s", type(err).__name__)
