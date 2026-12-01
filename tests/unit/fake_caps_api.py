"""Fake Caps API (gcp-ai-usage-caps-api v1.4.9) for offline tests, standard library only.

A ThreadingHTTPServer on 127.0.0.1 that serves the endpoints the control plane reads, from in-memory data:

- GET /v1/health, /v1/usage/users (filters email / surface, cursor pages), /v1/usage/facts (hour / day buckets in
  UTC, start_time / end_time window, filters email / surface / model, any group_by, cursor pages), /v1/usage/models,
  /v1/pricing;
- PUT /v1/caps/policy and POST /v1/users/{email}/block|unblock (writes, echoed).

Every request is recorded in state.calls as (method, path, query dict); the Authorization header is checked and never
recorded. Fault injection: state.fail(status, times=1, retry_after=None, path_prefix="", body=None) queues error
answers; state.delay delays every answer (timeouts); state.redirect_to answers 302 to that URL.
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import threading
import time
import urllib.parse

API_KEY = "gcpai_test_key_not_a_secret"
COUNTERS = ("requests", "input_tokens", "output_tokens", "cached_tokens", "total_tokens")
DIMENSION_FIELDS = {"user": "email", "surface": "surface", "project": "project", "model": "model",
                    "client": "client", "location": "location"}


def hour(ts):
    """'2026-11-03T05:00:00Z' for a datetime or ISO string."""
    if isinstance(ts, str):
        ts = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")


def fact(email, surface, model, ts, requests=1, input_tokens=0, output_tokens=0, cached_tokens=0, client=None,
         project="demo-project", list_cost=None):
    """One atomic hourly usage slice (the fake aggregates these into facts and user rows)."""
    return {"email": email, "surface": surface, "model": model, "bucket_start": hour(ts), "client": client,
            "project": project, "location": "global", "requests": requests, "input_tokens": input_tokens,
            "output_tokens": output_tokens, "cached_tokens": cached_tokens,
            "total_tokens": input_tokens + output_tokens, "list_cost": list_cost}


class FakeCapsState:
    def __init__(self, api_key=API_KEY):
        self.api_key = api_key
        self.lock = threading.Lock()
        self.calls = []
        self.atoms = []           # hourly slices (see fact())
        self.timezone = "UTC"     # Caps workspace.timezone reported in /v1/usage/users range
        self.currency = "USD"
        self.unit_price = {"input": 1.0, "output": 4.0, "cached": 0.25}  # per 1M tokens, every model
        self.token_sources = {"antigravity": "logs", "gemini_platform": "logs", "gemini_enterprise": "requests_only"}
        self.pricing = {"object": "pricing_table", "currency": "USD", "unit": "per_1m_tokens", "fx": None,
                        "pricing_source": {"method": "log_token_counts_x_official_sku_prices",
                                           "billing_export": "not_used"},
                        "data": [{"model": "gemini-3.8-flash", "model_key": "gemini-3.8-flash",
                                  "model_ids": ["gemini-3.8-flash"], "source": "cloud_billing_catalog",
                                  "input": 0.3, "output": 2.5, "cached": 0.03, "cache_write": None,
                                  "tiers": {}, "skus": {}},
                                 {"model": "claude-sonnet-5-5", "model_key": "claude-sonnet-5-5",
                                  "model_ids": ["claude-sonnet-5-5"], "source": "override",
                                  "input": 3.0, "output": 15.0, "cached": None, "cache_write": None,
                                  "tiers": {}, "skus": {}}]}
        self.faults = []
        self.delay = 0.0
        self.redirect_to = None
        self.page_size = None     # force small pages
        self.writes = []

    def fail(self, status, times=1, retry_after=None, path_prefix="", body=None):
        with self.lock:
            for _ in range(times):
                self.faults.append({"status": status, "retry_after": retry_after, "prefix": path_prefix,
                                    "body": body})

    def take_fault(self, path):
        with self.lock:
            for i, f in enumerate(self.faults):
                if path.startswith(f["prefix"]):
                    return self.faults.pop(i)
        return None

    def count(self, method, path):
        with self.lock:
            return sum(1 for m, p, _ in self.calls if m == method and p == path)

    # -- data views ----------------------------------------------------------------------------------------------
    def cost(self, rec):
        p = self.unit_price
        uncached = max(0, rec["input_tokens"] - rec["cached_tokens"])
        return round((uncached * p["input"] + rec["cached_tokens"] * p["cached"] + rec["output_tokens"] * p["output"])
                     / 1e6, 6)

    def window_atoms(self, start=None, end=None, email=None, surface=None, model=None):
        out = []
        for a in self.atoms:
            ts = a["bucket_start"]
            if start and ts < start:
                continue
            if end and ts >= end:
                continue
            if email and a["email"] != email:
                continue
            if surface and surface != "all" and a["surface"] != surface:
                continue
            if model and a["model"] != model:
                continue
            out.append(a)
        return out

    def user_rows(self, atoms):
        users = {}
        for a in atoms:
            if not a["email"]:
                continue
            u = users.setdefault(a["email"], {"email": a["email"], "uid": "caps-uid-not-acp", "principal_type": "user",
                                              "by_model": {}, "by_surface": {}, "last_active": None,
                                              **{k: 0 for k in COUNTERS}})
            for k in COUNTERS:
                u[k] += a[k]
            m = u["by_model"].setdefault((a["model"], a["surface"]), {"model": a["model"], "surface": a["surface"],
                                                                       "publisher": None,
                                                                       **{k: 0 for k in COUNTERS}})
            s = u["by_surface"].setdefault(a["surface"], {k: 0 for k in COUNTERS})
            for k in COUNTERS:
                m[k] += a[k]
                s[k] += a[k]
            if u["last_active"] is None or a["bucket_start"] > u["last_active"]:
                u["last_active"] = a["bucket_start"]
        rows = []
        for u in users.values():
            models = []
            for m in u["by_model"].values():
                m = dict(m, estimated_cost=self.cost(m), cost_partial=False, cost_basis="official_sku", by_traffic={})
                models.append(m)
            models.sort(key=lambda r: (-r["estimated_cost"], r["model"]))
            cost = round(sum(m["estimated_cost"] for m in models), 6)
            rows.append(dict(u, by_model=models, surfaces=sorted(u["by_surface"]), estimated_cost=cost,
                             cost_partial=False, currency=self.currency, projects=["demo-project"],
                             multi_project=False, by_project=[]))
        rows.sort(key=lambda r: (-r["estimated_cost"], r["email"]))
        return rows

    def facts(self, atoms, group_by, granularity):
        groups = {}
        for a in atoms:
            bucket = a["bucket_start"] if granularity == "hour" else a["bucket_start"][:10] + "T00:00:00Z"
            dims = tuple((d, a.get(DIMENSION_FIELDS[d])) for d in group_by if d in DIMENSION_FIELDS)
            key = (bucket,) + dims
            g = groups.get(key)
            if g is None:
                g = {"object": "usage_fact", "fact_id": "f%08d" % len(groups), "revision": "r1",
                     "bucket_start": bucket, "granularity": granularity, **{k: 0 for k in COUNTERS},
                     "list_cost": 0.0, "cost_partial": False, "currency": self.currency}
                for d, v in dims:
                    g[DIMENSION_FIELDS[d]] = v
                groups[key] = g
            for k in COUNTERS:
                g[k] += a[k]
            g["list_cost"] = round(g["list_cost"] + self.cost(a), 6)
        return [groups[k] for k in sorted(groups, key=lambda k: tuple(str(x) for x in k))]


def _page(items, query, default_limit, page_size=None):
    limit = int((query.get("limit") or [default_limit])[0])
    if page_size:
        limit = min(limit, page_size)
    offset = int((query.get("cursor") or ["0"])[0])
    chunk = items[offset:offset + limit]
    more = offset + limit < len(items)
    return chunk, more, (str(offset + limit) if more else None)


def start_fake_caps(state=None):
    """Starts the fake on 127.0.0.1:<free port>. Returns (server, state, base_url); call server.shutdown()."""
    state = state or FakeCapsState()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002  pylint: disable=redefined-builtin
            return

        def _send(self, status, data, headers=None):
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _error(self, status, code, message, headers=None):
            self._send(status, {"error": {"type": "api_error", "code": code, "message": message}}, headers)

        def _begin(self, method):
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            path = urllib.parse.unquote(parsed.path)
            with state.lock:
                state.calls.append((method, parsed.path, {k: v[0] for k, v in query.items()}))
            if state.delay:
                time.sleep(state.delay)
            if self.headers.get("Authorization") != "Bearer %s" % state.api_key:
                self._error(401, "unauthorized", "Invalid API key.")
                return None
            if state.redirect_to:
                self.send_response(302)
                self.send_header("Location", state.redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            fault = state.take_fault(parsed.path)
            if fault is not None:
                headers = {"Retry-After": str(fault["retry_after"])} if fault["retry_after"] is not None else None
                if fault["body"] is not None:
                    raw = fault["body"].encode("utf-8")
                    self.send_response(fault["status"])
                    self.send_header("Content-Length", str(len(raw)))
                    for k, v in (headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._error(fault["status"], "injected_%d" % fault["status"], "Injected failure.", headers)
                return None
            return path, query

        def do_GET(self):  # noqa: N802
            begun = self._begin("GET")
            if begun is None:
                return
            path, query = begun
            q = {k: v[0] for k, v in query.items()}
            if path == "/v1/health":
                self._send(200, {"status": "ok", "service": "gcp-ai-usage-caps-api", "version": "1.4.9"})
            elif path == "/v1/usage/users":
                start = q.get("start")
                end = q.get("end")
                lo = "%sT00:00:00Z" % start if start else None
                hi = None
                if end:
                    hi = (dt.date.fromisoformat(end) + dt.timedelta(days=1)).isoformat() + "T00:00:00Z"
                atoms = state.window_atoms(lo, hi, email=q.get("email"), surface=q.get("surface"))
                rows = state.user_rows(atoms)
                chunk, more, cursor = _page(rows, query, 100, state.page_size)
                self._send(200, {"object": "list", "data": chunk, "has_more": more, "next_cursor": cursor,
                                 "total": len(chunk), "currency": state.currency,
                                 "range": {"start": start, "end": end, "granularity": "day",
                                           "timezone": state.timezone},
                                 "summary": {"active_users": len(rows),
                                             "total_requests": sum(r["requests"] for r in rows),
                                             "total_tokens": sum(r["total_tokens"] for r in rows),
                                             "total_estimated_cost": round(sum(r["estimated_cost"] for r in rows), 6)},
                                 "telemetry": {"token_sources": dict(state.token_sources), "degraded_sources": []}})
            elif path == "/v1/usage/facts":
                gran = q.get("granularity") or "day"
                group_by = [g for g in (q.get("group_by") or "user,surface,project,model").split(",") if g]
                atoms = state.window_atoms(q.get("start_time"), q.get("end_time"), email=q.get("email"),
                                           surface=q.get("surface"), model=q.get("model"))
                rows = state.facts(atoms, group_by, gran)
                chunk, more, cursor = _page(rows, query, 500, state.page_size)
                self._send(200, {"object": "list", "data": chunk, "has_more": more, "next_cursor": cursor,
                                 "total": len(chunk), "group_by": group_by, "currency": state.currency,
                                 "range": {"start_time": q.get("start_time"), "end_time": q.get("end_time"),
                                           "granularity": gran, "timezone": "UTC"},
                                 "telemetry": {"token_sources": dict(state.token_sources), "truncated": False}})
            elif path == "/v1/usage/models":
                rows = []
                for key in sorted({a["model"] for a in state.atoms}):
                    sub = [a for a in state.atoms if a["model"] == key]
                    rec = {k: sum(a[k] for a in sub) for k in COUNTERS}
                    rows.append(dict(rec, object="model_usage", model=key, estimated_cost=state.cost(rec),
                                     currency=state.currency, cost_partial=False))
                self._send(200, {"object": "list", "data": rows, "has_more": False, "next_cursor": None})
            elif path == "/v1/pricing":
                self._send(200, state.pricing)
            else:
                self._error(404, "not_found", "Unknown path.")

        def _write(self, method):
            begun = self._begin(method)
            if begun is None:
                return
            path, _ = begun
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
            with state.lock:
                state.writes.append((method, path, body))
            if method == "PUT" and path == "/v1/caps/policy":
                self._send(200, dict(body or {}, object="cap_policy"))
            elif method == "POST" and path.startswith("/v1/users/") and path.endswith(("/block", "/unblock")):
                self._send(200, {"object": "user_block", "email": path.split("/")[3], "status": "ok"})
            else:
                self._error(404, "not_found", "Unknown path.")

        def do_PUT(self):  # noqa: N802
            self._write("PUT")

        def do_POST(self):  # noqa: N802
            self._write("POST")

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            # Timeout tests disconnect before the answer is written: a broken pipe is expected there.
            return

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state, "http://127.0.0.1:%d" % server.server_address[1]
