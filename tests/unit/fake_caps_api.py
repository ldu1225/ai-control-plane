"""Fake Caps API (gcp-ai-usage-caps-api v1.4.9) for offline tests, standard library only.

A ThreadingHTTPServer on 127.0.0.1 that serves the endpoints the control plane reads, from in-memory data:

- GET /v1/health, /v1/usage/users (filters email / surface, cursor pages), /v1/usage/facts (hour / day buckets in
  UTC, start_time / end_time window, filters email / surface / model, any group_by, cursor pages), /v1/usage/models,
  /v1/pricing;
- caps state (S4): GET/PUT /v1/caps/policy, GET /v1/caps/users (cursor pages of the cap status computed from the
  atoms of the current window, rules, blocks and suspensions), PUT/DELETE /v1/caps/users/{email}, POST
  /v1/users/{email}/block|unblock, POST /v1/caps/enforce (dryRun defaults to true, like the real API), GET
  /v1/audit-logs, GET /v1/caps/projects, PUT/DELETE /v1/caps/projects/{id}, POST /v1/caps/projects/{id}/lift;
- GET /v1/billing/users (S7): per user and project chargeback of a month, credit on Antigravity Gemini models only
  (v1.4.9), cursor pages of at most 500.

Every request is recorded in state.calls as (method, path, query dict) and every write body in state.writes; the
Authorization header is checked and never recorded. Every answer carries X-Request-Id req_NNNN (state.request_ids).
Fault injection: state.fail(status, times=1, retry_after=None, path_prefix="", body=None) queues error answers;
state.delay delays every answer (timeouts); state.redirect_to answers 302 to that URL.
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
        self.request_seq = 0
        self.request_ids = []     # X-Request-Id of every answer, in order
        # Caps state (S4)
        self.policy = {"cost_cap": 0.0, "token_cap": 0, "request_cap": 0, "currency": "USD", "period": "monthly",
                       "window": "calendar", "reset_timezone": "UTC", "reset_day": 1, "reset_weekday": 0,
                       "reset_time": "00:00", "cycle_days": 30, "cycle_start": "", "enforcement_mode": "manual",
                       "enforcement_backend": "iam_deny", "default_block_services": ["antigravity"],
                       "metered_surfaces": ["antigravity"], "change_budget_min": 10, "change_budget_ratio": 0.2,
                       "surge_guard_min": 10, "surge_guard_ratio": 0.5}
        self.window = ("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")   # current_window start / end (next reset)
        self.rules = {}
        self.blocks = {}
        self.suspensions = {}
        self.project_caps = {}
        self.audit = []
        self.enforce_bodies = []
        self.credit_per_user_month = 10.0
        self.billing_month = None   # month of /v1/billing/users rows (None: any atom)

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

    # -- caps state ----------------------------------------------------------------------------------------------
    def policy_view(self):
        return dict(self.policy, object="cap_policy",
                    current_window={"start": self.window[0], "end": self.window[1], "next_reset": self.window[1]})

    def cap_rows(self):
        metered = set(self.policy.get("metered_surfaces") or ["antigravity"])
        atoms = [a for a in self.window_atoms(self.window[0], self.window[1]) if a["surface"] in metered]
        usage = {u["email"]: u for u in self.user_rows(atoms)}
        people = sorted(set(usage) | set(self.rules) | set(self.blocks) | set(self.suspensions))
        rows = []
        for email in people:
            u = usage.get(email) or {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0,
                                     "total_tokens": 0, "estimated_cost": 0.0, "last_active": None}
            rule = self.rules.get(email)
            limit_rule = rule if (rule and rule.get("type") == "limit") else {}
            c = limit_rule.get("cost_cap") if limit_rule.get("cost_cap") is not None else self.policy["cost_cap"]
            t = limit_rule.get("token_cap") if limit_rule.get("token_cap") is not None else self.policy["token_cap"]
            r = limit_rule.get("request_cap") if limit_rule.get("request_cap") is not None else self.policy[
                "request_cap"]
            reasons, ratios = [], [0.0]
            if t:
                ratios.append(u["total_tokens"] / float(t))
                if u["total_tokens"] >= t:
                    reasons.append("tokens")
            if r:
                ratios.append(u["requests"] / float(r))
                if u["requests"] >= r:
                    reasons.append("requests")
            if c:
                ratios.append(u["estimated_cost"] / float(c))
                if u["estimated_cost"] >= c:
                    reasons.append("cost")
            over = bool(reasons)
            blk = self.blocks.get(email)
            susp = self.suspensions.get(email)
            restore_at, source = None, None
            if blk is not None or (rule and rule.get("type") == "block"):
                status = "blocked"
                source = "manual" if blk is not None else "rule"
                restore_at = (blk or {}).get("until")
            elif susp is not None:
                status, source, restore_at = "suspended", "auto_cap", susp.get("until") or self.window[1]
            elif over and not (rule and rule.get("type") == "allow"):
                status = "over_cap"
            else:
                status = "active"
            rows.append({"email": email, "uid": "caps-uid-not-acp", "status": status, "block_source": source,
                         "over_cap": over, "over_cap_reasons": reasons,
                         "utilization_pct": round(max(ratios) * 100.0, 2),
                         "limit": {"cost_cap": c or None, "token_cap": t or None, "request_cap": r or None,
                                   "currency": self.currency},
                         "usage": {"requests": u["requests"], "input_tokens": u["input_tokens"],
                                   "output_tokens": u["output_tokens"], "cached_tokens": u["cached_tokens"],
                                   "total_tokens": u["total_tokens"], "estimated_cost": u["estimated_cost"],
                                   "cost_partial": False, "currency": self.currency,
                                   "last_active": u.get("last_active")},
                         "restore_at": restore_at, "rule": rule, "projects": [], "blocked_services":
                         list(self.policy["default_block_services"]) if status in ("blocked", "suspended") else [],
                         "enforcement_status": "enforced" if status in ("blocked", "suspended") else "none"})
        return rows

    def billing_rows(self, month=None):
        atoms = [a for a in self.atoms if a["email"] and (not month or a["bucket_start"][:7] == month)]
        out = []
        for u in self.user_rows(atoms):
            mine = [a for a in atoms if a["email"] == u["email"]]
            gemini_agy = sum(self.cost(a) for a in mine if a["surface"] == "antigravity"
                             and a["model"].startswith("gemini"))
            cost = round(u["estimated_cost"], 2)
            credit = round(min(gemini_agy, self.credit_per_user_month), 2)
            projects = {}
            for a in mine:
                p = projects.setdefault(a["project"], {"project": a["project"], "requests": 0, "total_tokens": 0,
                                                       "cost": 0.0})
                p["requests"] += a["requests"]
                p["total_tokens"] += a["total_tokens"]
                p["cost"] = round(p["cost"] + self.cost(a), 6)
            for p in projects.values():
                p["credit"] = round(credit * (p["cost"] / u["estimated_cost"]), 2) if u["estimated_cost"] else 0.0
                p["chargeable"] = round(max(0.0, p["cost"] - p["credit"]), 2)
                p["cost"] = round(p["cost"], 2)
            out.append({"email": u["email"], "uid": "caps-uid-not-acp", "requests": u["requests"],
                        "input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"],
                        "cached_tokens": u["cached_tokens"], "total_tokens": u["total_tokens"], "cost": cost,
                        "cost_partial": False, "credit_applied": credit, "chargeable": round(max(0.0, cost - credit), 2),
                        "projects": sorted(projects.values(), key=lambda x: x["project"]), "by_model": u["by_model"]})
        return out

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
            with state.lock:
                state.request_seq += 1
                rid = "req_%04d" % state.request_seq
                state.request_ids.append(rid)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Request-Id", rid)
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
                if q.get("project") and q.get("project") != "all":
                    atoms = [a for a in atoms if a.get("project") == q["project"]]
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
            elif path == "/v1/caps/policy":
                self._send(200, state.policy_view())
            elif path == "/v1/caps/users":
                rows = state.cap_rows()
                if q.get("email"):
                    rows = [r for r in rows if r["email"] == q["email"]]
                chunk, more, cursor = _page(rows, query, 100, state.page_size)
                self._send(200, {"object": "list", "data": chunk, "has_more": more, "next_cursor": cursor,
                                 "total": len(chunk), "period": {"start": state.window[0], "end": state.window[1]},
                                 "summary": {"total": len(rows)}})
            elif path == "/v1/audit-logs":
                items = list(reversed(state.audit))
                if q.get("action"):
                    items = [e for e in items if e.get("action") == q["action"]]
                if q.get("target"):
                    items = [e for e in items if e.get("target") == q["target"]]
                if q.get("actor"):
                    items = [e for e in items if e.get("actor") == q["actor"]]
                chunk, more, cursor = _page(items, query, 50, state.page_size)
                self._send(200, {"object": "list", "data": chunk, "has_more": more, "next_cursor": cursor})
            elif path == "/v1/billing/users":
                rows = state.billing_rows(q.get("month"))
                limit = int(q.get("limit") or 100)
                if limit > 500:
                    self._error(400, "bad_request", "limit must be at most 500")
                    return
                chunk, more, cursor = _page(rows, query, 100, state.page_size)
                self._send(200, {"object": "list", "month": q.get("month"), "currency": state.currency,
                                 "allocation_mode": "credit_share", "complete": True, "data": chunk,
                                 "has_more": more, "next_cursor": cursor, "total": len(rows), "by_project": [],
                                 "totals": {}, "unattributed": []})
            elif path == "/v1/caps/projects":
                rows = [{"project_id": p, "in_workspace": True, "configured": rec,
                         "iam_deny_cap": {"amount": rec.get("monthly_usd"), "currency": "USD", "state": "CONFIGURED",
                                          "enforcement_status": "none"}, "cloud_billing_spend_cap": None}
                        for p, rec in sorted(state.project_caps.items())]
                self._send(200, {"object": "list", "data": rows, "enforcement_mode": "log_iam_deny",
                                 "billing_account_configured": False, "billing_currency": None,
                                 "spend_caps_enabled": False, "sync_error": None, "total": len(rows)})
            else:
                self._error(404, "not_found", "Unknown path.")

        def _audit(self, action, target, details=None):
            state.audit.append({"id": "aud_%04d" % (len(state.audit) + 1), "timestamp": "2026-11-20T00:00:%02dZ"
                                % (len(state.audit) % 60), "action": action, "actor": "key:acp-bff",
                                "auth_type": "api_key", "target": target, "details": details or {}})

        def _write(self, method):
            begun = self._begin(method)
            if begun is None:
                return
            path, _ = begun
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
            with state.lock:
                state.writes.append((method, path, body))
            body = body if isinstance(body, dict) else {}
            parts = path.split("/")
            if method == "PUT" and path == "/v1/caps/policy":
                state.policy.update(body)
                if "currency" in body:
                    state.currency = body["currency"]
                self._audit("caps.policy.updated", "global", {"fields": sorted(body)})
                self._send(200, state.policy_view())
            elif path.startswith("/v1/caps/users/") and method in ("PUT", "DELETE"):
                email = parts[4]
                if method == "PUT":
                    rule = dict(body, email=email, type=body.get("type") or "limit", until=body.get("until"),
                                note=body.get("note") or "", updated_at="2026-11-20T00:00:00Z",
                                updated_by="key:acp-bff")
                    state.rules[email] = rule
                    self._audit("caps.user.updated", email, {"type": rule["type"]})
                    self._send(200, {"object": "user_cap_rule", "email": email, "rule": rule})
                elif email not in state.rules:
                    self._error(404, "not_found", "No individual spend cap rule found.")
                else:
                    state.rules.pop(email, None)
                    self._audit("caps.user.deleted", email)
                    self._send(200, {"email": email, "deleted": True})
            elif method == "POST" and path.startswith("/v1/users/") and path.endswith("/block"):
                email = parts[3]
                services = body.get("services") or list(state.policy["default_block_services"])
                state.blocks[email] = {"services": services, "until": body.get("until"),
                                       "reason": body.get("reason") or "", "source": "manual"}
                self._audit("user.blocked", email, {"until": body.get("until")})
                self._send(200, {"object": "user_block", "email": email, "status": "blocked",
                                 "blocked_services": services, "projects": None, "scope": "all",
                                 "reason": body.get("reason") or None, "until": body.get("until"),
                                 "enforcement": {"status": "applied"}})
            elif method == "POST" and path.startswith("/v1/users/") and path.endswith("/unblock"):
                email = parts[3]
                state.blocks.pop(email, None)
                state.suspensions.pop(email, None)
                if (state.rules.get(email) or {}).get("type") == "block":
                    state.rules.pop(email, None)
                self._audit("user.unblocked", email)
                self._send(200, {"object": "user_unblock", "email": email, "status": "active",
                                 "blocked_services": [], "remaining_group_blocks": [], "enforcement": {}})
            elif method == "POST" and path == "/v1/caps/enforce":
                state.enforce_bodies.append(body)
                dry = body.get("dryRun", True)    # the real API defaults to a dry run
                rows = state.cap_rows()
                auto = state.policy.get("enforcement_mode") == "auto"
                suspend = [r["email"] for r in rows if r["status"] == "over_cap" and auto]
                review = [r["email"] for r in rows if r["status"] == "over_cap" and not auto]
                restore = [r["email"] for r in rows if r["status"] == "suspended" and not r["over_cap"]]
                changes = []
                if not dry:
                    for email in suspend:
                        state.suspensions[email] = {"until": state.window[1]}
                        changes.append({"email": email, "action": "suspend", "status": "applied"})
                    for email in restore:
                        state.suspensions.pop(email, None)
                        changes.append({"email": email, "action": "restore", "status": "applied"})
                    self._audit("caps.enforce", "global", {"suspended": len(suspend)})
                self._send(200, {"object": "enforcement_run", "trigger": "api",
                                 "mode": "dry_run" if dry else "apply", "backend": state.policy[
                                     "enforcement_backend"], "enforcement_mode": state.policy["enforcement_mode"],
                                 "executed": not dry, "result": "dry_run" if dry else "success",
                                 "gates": [{"id": "G1_POLICY_READABLE", "status": "pass", "detail": "ok"}],
                                 "plan": {"suspend": suspend, "block": [], "restore": restore, "review": review,
                                          "deferred": [], "capacity_held": [], "withheld_restores": False,
                                          "aborted": False, "abort_reason": None, "change_budget": 10},
                                 "changes": changes})
            elif path.startswith("/v1/caps/projects/") and path.endswith("/lift") and method == "POST":
                project = parts[4]
                if project not in state.project_caps:
                    self._error(404, "not_found", "No project cap configured.")
                else:
                    self._send(200, {"object": "project_cap_lift", "project_id": project, "status": "lifted",
                                     "message": "Lifted until next month."})
            elif path.startswith("/v1/caps/projects/") and method in ("PUT", "DELETE"):
                project = parts[4]
                if method == "PUT":
                    state.project_caps[project] = {"project_id": project, "monthly_usd": body.get("monthly_usd"),
                                                   "amount": body.get("monthly_usd"), "currency": "USD",
                                                   "action": body.get("action") or "hard_cap"}
                    self._send(200, {"object": "project_cap", "project_id": project, "dry_run": bool(
                        body.get("dryRun")), "configured": state.project_caps[project],
                        "apply_result": {"status": "dry_run" if body.get("dryRun") else "configured"}
                        if body.get("apply", True) else None})
                elif project not in state.project_caps:
                    self._error(404, "not_found", "No project cap configured.")
                else:
                    state.project_caps.pop(project, None)
                    self._send(200, {"object": "project_cap_deleted", "project_id": project, "deleted": True})
            else:
                self._error(404, "not_found", "Unknown path.")

        def do_PUT(self):  # noqa: N802
            self._write("PUT")

        def do_POST(self):  # noqa: N802
            self._write("POST")

        def do_DELETE(self):  # noqa: N802
            self._write("DELETE")

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            # Timeout tests disconnect before the answer is written: a broken pipe is expected there.
            return

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state, "http://127.0.0.1:%d" % server.server_address[1]
