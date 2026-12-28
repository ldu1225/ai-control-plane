"""Regression tests for CMZ Dec 27 findings assigned to fix-acp-services-bq.

Covers all 14 assigned findings (L1-01, L1-04, L1-07, L1-08, L1-09, L1-11, L2-05, L2-08,
L2-14, L3-01, L3-03, L4-01, L4-07, L4-08), plus money/blocking safety invariants and
10k-user / 200-project hot-path performance checks.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import time
import types
import unittest
from unittest import mock

import support  # noqa: F401 (puts src/ on sys.path)

from controlplane import caps_client, identity, settings_store, timeutil
from controlplane.cache import TTLCache
from controlplane.caps_client import CapsApiError, CapsReply
from controlplane.gcp import GcpError, QueryResult
from controlplane.httpkit import ApiError
from controlplane.schema import Source, TableSchema
from controlplane.security import Identity, uid_for
from controlplane.services import (
    activity_months,
    analyst,
    caps_chargeback,
    caps_control,
    caps_governance,
    caps_groups,
    caps_identity,
    caps_requests,
    caps_usage,
    caps_wtu,
    chargeback,
    gemini_enterprise as ge,
    governance,
    model_armor,
    models,
    org_model,
    overview,
    pricing_sync,
    route_snapshots as rs,
    system,
    telemetry_routing as routing,
    users,
)

WIF_ENTRA_RAW = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/Alice.Kim@Example.com"
WIF_ENTRA_KEY = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/alice.kim@example.com"
WIF_OKTA_RAW = "principal://iam.googleapis.com/locations/global/workforcePools/okta-pool/subject/00u1AbCdEfGh"


# ---------------------------------------------------------------------------
# L1-01: Lightweight /v1/usage/months + granularity=month fallback + error TTL
# ---------------------------------------------------------------------------

class TestL101ActivityMonthsAndNegativeCache(unittest.TestCase):
    def _ctx_with_client(self, client):
        ctx = support.FakeCtx()
        ctx.app.caps_client = client
        ctx.query = lambda sql, params, module: []
        return ctx

    def test_caps_months_uses_lightweight_months_endpoint_not_365d_facts(self):
        calls = []

        class _Client:
            configured = True

            def get(self, path, params=None, fresh=False):
                calls.append((path, dict(params or {})))
                if path == "/v1/usage/months":
                    return CapsReply({
                        "object": "usage_months",
                        "months": ["2026-12", "2026-11", "2026-08"],
                        "by_surface": {
                            "antigravity": ["2026-12", "2026-11"],
                            "gemini_platform": ["2026-12", "2026-08"],
                            "gemini_enterprise": ["2026-09"],
                        },
                        "telemetry": {"telemetry_ok": True, "degraded_sources": []},
                    }, False, 0)
                raise AssertionError("must not call %s" % path)

            def get_all(self, path, params=None, **kw):
                raise AssertionError("must not call get_all(%s)" % path)

        ctx = self._ctx_with_client(_Client())
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 15)), \
                mock.patch.object(activity_months, "_monitoring_months", return_value=set()):
            out = activity_months.discover(ctx)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/v1/usage/months")
        self.assertEqual(calls[0][1].get("days"), 365)
        self.assertEqual(out["antigravity"], ["2026-12", "2026-11"])
        self.assertEqual(out["models"], ["2026-12", "2026-11", "2026-08"])
        self.assertEqual(out["users"], ["2026-12", "2026-11", "2026-09", "2026-08"])
        self.assertEqual(out["all"], ["2026-12", "2026-11", "2026-09", "2026-08"])

    def test_caps_months_falls_back_to_month_granularity_facts_on_404(self):
        calls = []

        class _Client:
            configured = True

            def get(self, path, params=None, fresh=False):
                calls.append((path, dict(params or {})))
                if path == "/v1/usage/months":
                    raise CapsApiError(404, "not_found", "not found")
                if path == "/v1/usage/facts":
                    self.assert_gran = (params or {}).get("granularity")
                    return CapsReply({
                        "data": [
                            {"bucket_start": "2026-10-01T00:00:00Z", "surface": "antigravity", "requests": 5},
                            {"bucket_start": "2026-07-01T00:00:00Z", "surface": "gemini_platform", "total_tokens": 100},
                        ],
                    }, False, 0)
                raise AssertionError("unexpected path %s" % path)

        client = _Client()
        ctx = self._ctx_with_client(client)
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 15)), \
                mock.patch.object(activity_months, "_monitoring_months", return_value=set()):
            out = activity_months.discover(ctx)
        self.assertEqual([c[0] for c in calls], ["/v1/usage/months", "/v1/usage/facts"])
        self.assertEqual(calls[1][1]["granularity"], "month")
        self.assertEqual(out["antigravity"], ["2026-10"])
        self.assertEqual(out["models"], ["2026-10", "2026-07"])

    def test_discover_caches_transient_errors_with_short_negative_ttl(self):
        attempts = {"n": 0}

        class _FailingClient:
            configured = True

            def get(self, path, params=None, fresh=False):
                attempts["n"] += 1
                raise CapsApiError(503, "unavailable", "caps down")

        ctx = self._ctx_with_client(_FailingClient())
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 15)), \
                mock.patch.object(activity_months, "_monitoring_months", return_value=set()):
            out1 = activity_months.discover(ctx)
            out2 = system.available_months(ctx)
        self.assertEqual(out1["all"], ["2026-12"])
        self.assertEqual(out2["all"], ["2026-12"])
        # Negative TTL cache prevents request storm on repeated loads during outage!
        self.assertEqual(attempts["n"], 1)
        # Explicit refresh=1 bypasses negative cache.
        ctx.params = {"refresh": "1"}
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 15)), \
                mock.patch.object(activity_months, "_monitoring_months", return_value=set()):
            activity_months.discover(ctx)
        self.assertEqual(attempts["n"], 2)


# ---------------------------------------------------------------------------
# L1-04: Batch user actions (POST /v1/caps/users/batch) + coalesced GCS mirror
# ---------------------------------------------------------------------------

class TestL104BatchUserActionsAndCoalescedMirror(unittest.TestCase):
    def _make_ctx(self, client, body=None, role="admin"):
        base = support.make_settings()
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        ctx = support.FakeCtx(settings=mgr.snapshot()[0], body=body or {}, role=role)
        ctx.app.settings = mgr
        ctx.app.caps_client = client
        return ctx

    def test_bulk_user_action_100_users_uses_single_batch_and_single_settings_write(self):
        writes = []

        class _BatchCapsClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                writes.append((method, path, body))
                if method == "POST" and path == "/v1/caps/users/batch":
                    items = (body or {}).get("items") or []
                    return {
                        "object": "user_cap_batch",
                        "total": len(items),
                        "applied": len(items),
                        "skipped": 0,
                        "failed": 0,
                        "results": [
                            {"index": i, "email": it["email"], "action": it["action"],
                             "status": "applied", "message": "Applied."}
                            for i, it in enumerate(items)
                        ],
                    }, "req-batch-1"
                raise AssertionError("unexpected write %s %s" % (method, path))

        emails = ["user%03d@example.com" % i for i in range(100)]
        ctx = self._make_ctx(_BatchCapsClient(), body={"action": "block", "emails": emails, "note": "Audit sweep"})
        fake_payload = {"users": [], "exceptions": []}
        fake_internal = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                         "nextReset": None, "periodEnd": None, "rawPrincipals": {}}
        mutate_calls = []
        orig_mutate = governance.mutate_state

        def counting_mutate(c, fn, required=False):
            mutate_calls.append(1)
            return orig_mutate(c, fn, required=required)

        with mock.patch.object(caps_governance, "_require_status", return_value=(fake_payload, fake_internal)), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}), \
                mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(governance, "mutate_state", side_effect=counting_mutate):
            out = caps_groups.bulk_user_action(ctx)

        self.assertEqual(len(out["results"]), 100)
        self.assertTrue(all(r["status"] == "applied" for r in out["results"]))
        # 1 atomic batch HTTP write instead of 200 serial writes!
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][:2], ("POST", "/v1/caps/users/batch"))
        self.assertEqual(len(writes[0][2]["items"]), 100)
        # 1 coalesced settings.json GCS write instead of 100 serial writes!
        self.assertEqual(len(mutate_calls), 1)
        saved_excs = ctx.app.settings.snapshot()[0]
        self.assertEqual(len(governance.governance_state(ctx).get("exceptions") or []), 100)

    def test_bulk_user_action_legacy_404_paces_on_429_without_aborting(self):
        writes = []
        sleeps = []
        rate_hits = {"n": 0}

        class _Legacy429Client:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                if path == "/v1/caps/users/batch":
                    raise CapsApiError(404, "not_found", "no batch endpoint")
                writes.append((method, path))
                # Trigger HTTP 429 on call #61 (deterministic cliff on 60/min limit!)
                if len(writes) == 61 and rate_hits["n"] == 0:
                    rate_hits["n"] += 1
                    err = CapsApiError(429, "rate_limited", "Too many requests")
                    err.retry_after = 1.0
                    raise err
                return {"ok": True}, "req-%d" % len(writes)

        emails = ["u%03d@example.com" % i for i in range(40)]
        ctx = self._make_ctx(_Legacy429Client(), body={"action": "block", "emails": emails})
        fake_payload = {"users": [], "exceptions": []}
        fake_internal = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                         "nextReset": None, "periodEnd": None, "rawPrincipals": {}}
        mutate_calls = []
        orig_mutate = governance.mutate_state

        def counting_mutate(c, fn, required=False):
            mutate_calls.append(1)
            return orig_mutate(c, fn, required=required)

        with mock.patch.object(caps_governance, "_require_status", return_value=(fake_payload, fake_internal)), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}), \
                mock.patch.object(caps_governance, "_batch_sleep", side_effect=sleeps.append), \
                mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(governance, "mutate_state", side_effect=counting_mutate):
            out = caps_groups.bulk_user_action(ctx)

        self.assertEqual(len(out["results"]), 40)
        self.assertTrue(all(r["status"] == "applied" for r in out["results"]))
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(sleeps[0], 1.0)
        # Coalesced mirror: still 1 single settings.json write!
        self.assertEqual(len(mutate_calls), 1)

    def test_credit_run_150_users_batches_and_respects_aborted_plan(self):
        writes = []

        class _CreditBatchClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                writes.append((method, path, body))
                if path == "/v1/caps/users/batch":
                    items = (body or {}).get("items") or []
                    return {
                        "object": "user_cap_batch",
                        "total": len(items),
                        "applied": len(items),
                        "results": [
                            {"index": i, "email": it["email"], "action": it["action"], "status": "applied"}
                            for i, it in enumerate(items)
                        ],
                    }, "req-cb"
                if path == "/v1/caps/enforce":
                    return {"mode": "apply", "executed": True, "result": "success", "plan": {}, "changes": []}, "req-enf"
                raise AssertionError("unexpected %s %s" % (method, path))

        ctx = self._make_ctx(_CreditBatchClient())
        user_list = [{"uid": uid_for("c%03d@example.com" % i), "email": "c%03d@example.com" % i,
                      "resetAt": "2027-01-01T00:00:00Z"} for i in range(150)]
        fake_payload = {
            "users": user_list,
            "plan": {"aborted": False, "block": [u["uid"] for u in user_list[:120]],
                     "restore": [u["uid"] for u in user_list[120:]]},
            "gates": [],
        }
        fake_internal = {"readable": True, "nextReset": None, "rawPrincipals": {}}
        with mock.patch.object(caps_governance, "_require_status", return_value=(fake_payload, fake_internal)), \
                mock.patch.object(governance, "write_audit", return_value=True):
            out = caps_governance.credit_run(ctx, dry_run=False)

        batch_writes = [w for w in writes if w[1] == "/v1/caps/users/batch"]
        self.assertEqual(len(batch_writes), 2)
        self.assertEqual(len(batch_writes[0][2]["items"]), 100)
        self.assertEqual(len(batch_writes[1][2]["items"]), 50)
        self.assertEqual(len(out["changes"]), 150)

        # Blocking safety (both directions): aborted plan (missing/corrupt telemetry) blocks/unblocks NOBODY!
        writes.clear()
        aborted_payload = {
            "users": user_list,
            "plan": {"aborted": True, "block": [user_list[0]["uid"]], "restore": [user_list[1]["uid"]]},
            "gates": [],
        }
        with mock.patch.object(caps_governance, "_require_status", return_value=(aborted_payload, fake_internal)), \
                mock.patch.object(governance, "write_audit", return_value=True):
            out2 = caps_governance.credit_run(ctx, dry_run=False)
        self.assertEqual([w for w in writes if w[1] == "/v1/caps/users/batch"], [])
        self.assertEqual(out2["changes"], [])
        self.assertEqual(out2["result"], "aborted")

    def test_bulk_partial_and_timeout_mirror_matches_caps_applied_only(self):
        # Part A: Partial response (1 applied, 1 failed, 1 skipped, 1 omitted index) -> ONLY applied user mirrored!
        class _PartialBatchClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                self.assertEqual_path = (method, path)
                return {
                    "object": "user_cap_batch",
                    "results": [
                        {"index": 0, "email": "u0@example.com", "action": "block_with_rule", "status": "applied"},
                        {"index": 1, "email": "u1@example.com", "action": "block_with_rule", "status": "failed",
                         "message": "quota exceeded"},
                        {"index": 2, "email": "u2@example.com", "action": "block_with_rule", "status": "skipped",
                         "message": "protected"},
                        # index 3 deliberately omitted -> must be marked resultUnknown, NEVER assumed applied!
                    ],
                }, "req-p1"

        emails = ["u0@example.com", "u1@example.com", "u2@example.com", "u3@example.com"]
        ctx = self._make_ctx(_PartialBatchClient(), body={"action": "block", "emails": emails})
        fake_internal = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                         "nextReset": None, "periodEnd": None, "rawPrincipals": {}}
        with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_internal)), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}), \
                mock.patch.object(governance, "write_audit", return_value=True):
            out = caps_groups.bulk_user_action(ctx)
        by_email = {r["email"]: r for r in out["results"]}
        self.assertEqual(by_email["u0@example.com"]["status"], "applied")
        self.assertEqual(by_email["u1@example.com"]["status"], "failed")
        self.assertEqual(by_email["u2@example.com"]["status"], "skipped")
        self.assertEqual(by_email["u3@example.com"]["status"], "unknown")
        self.assertTrue(by_email["u3@example.com"].get("resultUnknown"))
        mirrored = [e["email"] for e in governance.governance_state(ctx).get("exceptions") or []]
        self.assertEqual(mirrored, ["u0@example.com"])

        # Part B: Timeout on chunk 1 -> raises 503 with resultUnknown=True and writes ZERO mirror entries!
        class _TimeoutClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                raise CapsApiError(504, "caps_api_timeout", "timed out")

        ctx_to = self._make_ctx(_TimeoutClient(), body={"action": "block", "emails": ["t0@example.com", "t1@example.com"]})
        with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_internal)), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}), \
                mock.patch.object(governance, "write_audit", return_value=True):
            with self.assertRaises(ApiError) as cm:
                caps_groups.bulk_user_action(ctx_to)
        self.assertEqual(cm.exception.code, "unavailable")
        self.assertTrue((cm.exception.details or {}).get("resultUnknown"))
        self.assertEqual(governance.governance_state(ctx_to).get("exceptions") or [], [])

    def test_credit_run_partial_timeout_retry_does_not_reapply_applied_chunk(self):
        # 150 users to block: chunk 1 (100) applies, chunk 2 (50) times out; retry MUST only send the 50 remaining!
        blocked_in_caps = set()
        batch_calls = []

        class _FlakyChunkClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                if path == "/v1/caps/users/batch":
                    items = (body or {}).get("items") or []
                    batch_calls.append([it["email"] for it in items])
                    if len(batch_calls) == 2:
                        raise CapsApiError(504, "caps_api_timeout", "chunk 2 timed out")
                    for it in items:
                        blocked_in_caps.add(it["email"])
                    return {
                        "object": "user_cap_batch",
                        "results": [{"index": i, "email": it["email"], "action": it["action"], "status": "applied"}
                                    for i, it in enumerate(items)],
                    }, "req-c%d" % len(batch_calls)
                return {"executed": True, "result": "success", "mode": "apply", "backend": "iam_deny",
                        "plan": {}, "gates": [], "changes": []}, "req-enf"

        ctx = self._make_ctx(_FlakyChunkClient())
        user_list = [{"uid": uid_for("cr%03d@example.com" % i), "email": "cr%03d@example.com" % i,
                      "resetAt": "2026-12-01T00:00:00Z"} for i in range(150)]

        def live_status(_ctx, fresh=False):
            live_rows = {em: {"email": em, "status": "blocked", "block_source": "manual",
                              "restore_at": "2026-12-01T00:00:00Z"} for em in blocked_in_caps}
            remaining_uids = [u["uid"] for u in user_list if u["email"] not in blocked_in_caps]
            # Deliberately ALSO include already-blocked UIDs in plan["block"] to prove credit_run's own live-state
            # filter skips already-blocked users even if a caller passes a stale plan!
            return (
                {"users": user_list, "plan": {"aborted": False, "block": [u["uid"] for u in user_list], "restore": []},
                 "gates": []},
                {"nextReset": dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), "rawPrincipals": {},
                 "capsRows": live_rows, "remaining": remaining_uids},
            )

        with mock.patch.object(caps_governance, "_require_status", side_effect=live_status), \
                mock.patch.object(governance, "write_audit", return_value=True):
            # Run 1: chunk 1 (100) succeeds, chunk 2 (50) times out -> fails closed with resultUnknown!
            with self.assertRaises(ApiError) as cm:
                caps_governance.credit_run(ctx, dry_run=False)
            self.assertEqual(cm.exception.code, "unavailable")
            self.assertTrue((cm.exception.details or {}).get("resultUnknown"))
            self.assertEqual(len(blocked_in_caps), 100)

            # Run 2 (retry): MUST send ONLY the 50 remaining users and ZERO users from chunk 1!
            out_retry = caps_governance.credit_run(ctx, dry_run=False)
        self.assertEqual(len(batch_calls), 3)
        self.assertEqual(len(batch_calls[0]), 100)
        self.assertEqual(len(batch_calls[1]), 50)
        self.assertEqual(len(batch_calls[2]), 50)
        self.assertEqual(set(batch_calls[0]) & set(batch_calls[2]), set())
        self.assertEqual(len(blocked_in_caps), 150)
        self.assertEqual(out_retry["result"], "success")


# ---------------------------------------------------------------------------
# L1-07: partition_field pruning, pre-QUALIFY pushdown, no SELECT *, single dedup, max_bytes
# ---------------------------------------------------------------------------

class TestL107GeminiEnterpriseBigQueryPruning(unittest.TestCase):
    def _schema_with_partition(self, partition_field="receiveTimestamp", ptype="TIMESTAMP"):
        fields = [
            {"name": "timestamp", "type": "TIMESTAMP"},
            {"name": partition_field, "type": ptype},
            {"name": "insertId", "type": "STRING"},
            {"name": "logName", "type": "STRING"},
            {"name": "trace", "type": "STRING"},
            {"name": "unusedHugeBlob", "type": "STRING"},
            {"name": "jsonPayload", "type": "RECORD", "fields": [
                {"name": "user", "type": "STRING"},
                {"name": "useriamprincipal", "type": "STRING"},
                {"name": "content", "type": "RECORD", "fields": [
                    {"name": "role", "type": "STRING"},
                    {"name": "parts", "type": "RECORD", "mode": "REPEATED", "fields": [{"name": "text", "type": "STRING"}]},
                ]},
                {"name": "logmetadata", "type": "RECORD", "fields": [{"name": "methodname", "type": "STRING"}]},
                {"name": "request", "type": "RECORD", "fields": [
                    {"name": "query", "type": "RECORD", "fields": [{"name": "text", "type": "STRING"}]},
                ]},
            ]},
        ]
        return TableSchema.from_dicts(fields, partition_field=partition_field)

    def test_column_partition_field_pruning_single_dedup_and_no_select_star(self):
        schema_ts = self._schema_with_partition("receiveTimestamp", "TIMESTAMP")
        msrc = Source("demo-project", "ge_analytics", "msg", "table", "msg_tbl", schema_ts,
                      project_filter=("demo-project",))
        m_ctes, _ = ge.msg_ctes(msrc, start_param="start_ts")
        m_sql = "\n".join(m_ctes)
        # Partition field pruned BEFORE QUALIFY ROW_NUMBER()!
        self.assertIn("`receiveTimestamp` >= TIMESTAMP_SUB(@start_ts, INTERVAL 1 DAY)", m_sql)
        self.assertLess(m_sql.index("`receiveTimestamp` >="), m_sql.index("QUALIFY "))
        self.assertLess(m_sql.index("REGEXP_EXTRACT(`logName`"), m_sql.index("QUALIFY "))
        # Zero SELECT * and zero unused huge columns!
        self.assertNotIn("SELECT *", m_sql)
        self.assertNotIn("unusedHugeBlob", m_sql)
        # Single dedup (eliminates double-dedup)!
        self.assertEqual(m_sql.count("QUALIFY "), 1)

        # DATE partition_field also emits DATE_SUB / DATE_ADD pruning.
        schema_date = self._schema_with_partition("event_date", "DATE")
        asrc = Source("demo-project", "ge_analytics", "act", "table", "act_tbl", schema_date)
        a_ctes, _ = ge.act_ctes(asrc, start_param="start_ts")
        a_sql = "\n".join(a_ctes)
        self.assertIn("`event_date` >= DATE_SUB(DATE(@start_ts), INTERVAL 1 DAY)", a_sql)
        self.assertEqual(a_sql.count("QUALIFY "), 1)
        self.assertNotIn("SELECT *", a_sql)

    def test_ge_queries_enforce_maximum_bytes_billed(self):
        schema = self._schema_with_partition("receiveTimestamp", "TIMESTAMP")
        msrc = Source("demo-project", "ge_analytics", "msg", "table", "msg_tbl", schema)
        ctx = support.FakeCtx()
        seen_kwargs = []

        def fake_query(sql, params, module, **kwargs):
            seen_kwargs.append(kwargs)
            return []

        ctx.query = fake_query
        rng = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
        ge.ge_kpis(ctx, msrc, None, rng)
        self.assertEqual(len(seen_kwargs), 1)
        self.assertIn("max_bytes", seen_kwargs[0])
        self.assertGreater(seen_kwargs[0]["max_bytes"], 0)

    def test_ge_bytes_billed_honors_higher_customer_limit_and_names_setting_on_exceeded(self):
        schema = self._schema_with_partition("receiveTimestamp", "TIMESTAMP")
        msrc = Source("demo-project", "ge_analytics", "msg", "table", "msg_tbl", schema)
        # Upgrading customer with 500 GB bigquery.max_bytes_billed keeps their exact limit (never capped lower!).
        settings = support.make_settings(bigquery={"max_bytes_billed": 500_000_000_000})
        ctx = support.FakeCtx(settings=settings)
        seen_limits = []

        def ok_query(sql, params, module, **kwargs):
            seen_limits.append(kwargs.get("max_bytes"))
            return []

        ctx.query = ok_query
        rng = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
        ge.ge_kpis(ctx, msrc, None, rng)
        self.assertEqual(seen_limits, [500_000_000_000])

        # On bytesBilledLimitExceeded, surfaces clear warning naming bigquery.max_bytes_billed / BIGQUERY_MAX_BYTES_BILLED.
        ctx_lim = support.FakeCtx(settings=settings)

        def fail_limit(sql, params, module, **kwargs):
            raise GcpError("cost_limit", status=400, message="Query exceeded limit for bytes billed",
                           reason="bytesBilledLimitExceeded")

        ctx_lim.query = fail_limit
        with self.assertRaises(GcpError) as cm:
            ge._run_bq_query(ctx_lim, "SELECT 1", {}, "gemini_enterprise")
        self.assertEqual(cm.exception.kind, "cost_limit")
        self.assertIn("bigquery.max_bytes_billed", cm.exception.message)
        self.assertIn("BIGQUERY_MAX_BYTES_BILLED", cm.exception.message)
        self.assertTrue(any(w["code"] == "bytes_billed_limit_exceeded" and "bigquery.max_bytes_billed" in w["message"]
                            for w in ctx_lim.warnings), ctx_lim.warnings)


# ---------------------------------------------------------------------------
# L1-08: Model Armor time-bucketed equi-join & unmatched pre-filter
# ---------------------------------------------------------------------------

class TestL108ModelArmorBucketedEquiJoin(unittest.TestCase):
    def test_attributed_ops_cte_filters_unmatched_first_and_uses_time_bucket_equi_join(self):
        sql = model_armor.attributed_ops_cte()
        self.assertIn("WHERE tok_email IS NULL", sql)
        self.assertIn("DIV(UNIX_SECONDS(ts), 900)", sql)
        self.assertIn("UNNEST([base_bucket - 1, base_bucket, base_bucket + 1]) AS ts_bucket", sql)
        self.assertIn("ON x.ts_bucket = o2.ts_bucket", sql)
        # Ensure we no longer join the full unfiltered `FROM ops o2 JOIN act_auto x ON x.ts BETWEEN`.
        self.assertNotIn("FROM ops o2 JOIN act_auto x ON x.ts BETWEEN", sql)

        # Also verify armor_ctes prunes partition_field without SELECT *.
        schema = TableSchema.from_dicts([
            {"name": "timestamp", "type": "TIMESTAMP"},
            {"name": "receiveTimestamp", "type": "TIMESTAMP"},
            {"name": "insertId", "type": "STRING"},
            {"name": "logName", "type": "STRING"},
            {"name": "jsonPayload", "type": "JSON"},
            {"name": "labels", "type": "JSON"},
        ], partition_field="receiveTimestamp")
        src = Source("demo-project", "ge_analytics", "ma", "table", "ma_tbl", schema)
        ctes, _ = model_armor.armor_ctes(src, start_param="start_ts")
        self.assertIn("`receiveTimestamp` >= TIMESTAMP_SUB(@start_ts, INTERVAL 1 DAY)", ctes[0])
        self.assertNotIn("SELECT *", ctes[0])


# ---------------------------------------------------------------------------
# L1-09: Pagination / truncation metadata + O(U+P) indexed lookup
# ---------------------------------------------------------------------------

class TestL109PaginationTruncationAndIndexedLookup(unittest.TestCase):
    def test_caps_usage_raises_page_cap_and_exposes_truncation_metadata(self):
        self.assertGreaterEqual(caps_usage.USERS_MAX_PAGES, 20)

        class _TruncClient:
            configured = True

            def get_all(self, path, params=None, **kw):
                return CapsReply({
                    "data": [
                        {"email": "a@example.com", "by_surface": {"antigravity": {"requests": 2, "total_tokens": 500}}},
                    ],
                    "truncated": True,
                    "total": 4500,
                    "currency": "USD",
                    "summary": {"by_surface": {"antigravity": {"total_tokens": 990000, "users": 4500}}},
                }, False, 0)

        ctx = support.FakeCtx()
        ctx.app.caps_client = _TruncClient()
        rng = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
        res = caps_usage.user_rows(ctx, rng)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["total_count"], 4500)
        obj = caps_usage.usage_object(ctx, rng)
        self.assertTrue(obj.truncated)
        self.assertEqual(obj.total_count, 4500)

    def test_overview_uses_aggregated_totals_when_usage_object_is_truncated(self):
        class _TruncClient:
            configured = True

            def get_all(self, path, params=None, **kw):
                if path == "/v1/usage/users":
                    return CapsReply({
                        "data": [
                            {"email": "a@example.com", "by_surface": {"antigravity": {"requests": 2, "total_tokens": 500}}},
                        ],
                        "truncated": True,
                        "total": 4500,
                        "summary": {"by_surface": {"antigravity": {"total_tokens": 990000, "users": 4500}}},
                    }, False, 0)
                return CapsReply({"data": []}, False, 0)

        settings = support.make_settings()
        for m in settings["modules"]:
            settings["modules"][m] = False
        settings["modules"]["overview"] = True
        settings["modules"]["antigravity"] = True
        ctx = support.FakeCtx(settings=settings)
        ctx.app.caps_client = _TruncClient()
        ctx.range = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
        with mock.patch.object(governance, "audit_entries", return_value=[]):
            out = overview.summary(ctx)
        # Must NOT silently report 500 when summary reports 990,000!
        self.assertEqual(out["kpis"]["antigravityTokens"]["value"], 990000)
        self.assertTrue(out["kpis"]["antigravityTokens"]["truncated"])
        self.assertEqual(out["kpis"]["antigravityTokens"]["total_count"], 4500)

    def test_users_list_exposes_total_count_truncated_and_supports_pagination(self):
        self.assertGreaterEqual(users.MAX_USERS, 10000)
        fake_table = {
            "users": {
                "u%03d@example.com" % i: {k: (100 - i if k == "gePrompts" else 0) for k in users.METRICS + users.ACTIVITY_METRICS}
                for i in range(25)
            },
            "available": ["gePrompts"],
            "sourced": True,
            "truncated": False,
            "total_count": 25,
        }
        ctx = support.FakeCtx(params={"limit": "10", "offset": "5"})
        ctx.range = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
        with mock.patch.object(users, "user_table", return_value=fake_table), \
                mock.patch.object(users, "iam_context", return_value=(None, None)), \
                mock.patch.object(users, "_agent_platform_models", return_value=[]):
            out = users.list_users(ctx)
        self.assertEqual(len(out["users"]), 10)
        self.assertEqual(out["total_count"], 25)
        self.assertEqual(out["totalCount"], 25)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["offset"], 5)
        self.assertEqual(out["limit"], 10)
        # KPI activeUsers is computed over the full 25-user population, not just the 10-user page!
        self.assertEqual(out["kpis"]["activeUsers"], 25)

    def test_caps_governance_ou_plus_p_indexed_lookup_10k_users_200_projects(self):
        # Synthetic 10,000 users across 200 projects (2 projects/user = 20,000 edges).
        projects = ["proj-%03d" % p for p in range(200)]
        rows = {
            "u%05d@example.com" % i: {
                "email": "u%05d@example.com" % i,
                "projects": [
                    {"project": projects[i % 200], "status": "active"},
                    {"project": projects[(i + 7) % 200], "status": "active"},
                ],
            }
            for i in range(10000)
        }
        enforced = projects[:20]
        t0 = time.monotonic()
        idx = caps_governance.index_user_caps_by_project(rows, enforced_projects=enforced)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(len(idx["byProject"]), 200)
        self.assertGreater(len(idx["enforcedByUser"]), 0)
        self.assertLess(elapsed_ms, 500.0, "O(U+P) indexing took %.1fms" % elapsed_ms)

        # Verify O(1) _find_user lookup via internal index.
        payload = {"users": [{"uid": uid_for("u%05d@example.com" % i), "email": "u%05d@example.com" % i, "state": "EA"}
                             for i in range(10000)]}
        internal = {
            "_usersByEmail": {u["email"]: u for u in payload["users"]},
            "_usersByUid": {u["uid"]: u for u in payload["users"]},
        }
        target_uid = uid_for("u09999@example.com")
        t1 = time.monotonic()
        for _ in range(500):
            found = caps_governance._find_user(payload, internal, uid=target_uid)
        lookup_ms = (time.monotonic() - t1) * 1000.0
        self.assertEqual(found["email"], "u09999@example.com")
        self.assertLess(lookup_ms, 50.0, "500 indexed lookups took %.1fms" % lookup_ms)


# ---------------------------------------------------------------------------
# L1-11: No detached post-response daemon thread drops under Cloud Run CPU throttling
# ---------------------------------------------------------------------------

class TestL111CloudRunCpuThrottlingEnforcementAndSnapshots(unittest.TestCase):
    def test_cloud_run_cpu_throttling_forces_synchronous_enforcement_trigger(self):
        ran = []
        ctx = support.FakeCtx()
        ctx.app.environ = {"K_SERVICE": "ai-control-plane"}  # CPU throttled by default!

        def fake_run_now(run_ctx, dry_run=False, trigger="admin"):
            ran.append((dry_run, trigger))
            return {"result": "job_started", "triggered": True, "execution": "exec-1", "changes": []}

        # Even if ASYNC_AUTO_ENFORCEMENT is True, Cloud Run CPU throttling MUST run synchronously!
        with mock.patch.object(caps_governance, "ASYNC_AUTO_ENFORCEMENT", True), \
                mock.patch.object(caps_governance, "run_now", side_effect=fake_run_now):
            out = caps_governance.request_enforcement(ctx)
        self.assertEqual(ran, [(False, "admin")])
        self.assertEqual(out["started"], True)
        self.assertEqual(out["via"], "job")
        self.assertEqual(out["execution"], "exec-1")

    def test_route_snapshots_save_completes_under_cloud_run_and_refresh_skips_detached_thread(self):
        rs._STATE["saved"].clear()
        rs._STATE["seen"].clear()
        app = types.SimpleNamespace(
            aux_docs=settings_store.AuxDocStore(settings_store.MemoryStore()),
            cache=TTLCache(),
            environ={"K_SERVICE": "ai-control-plane"},
        )
        key = ("route", "/api/v1/overview/summary", None, (), 1)
        result = {"data": {"ok": True}, "warnings": [], "sources": [], "generatedAt": "2026-12-27T00:00:00Z"}
        # save_async must complete before returning under Cloud Run CPU throttling!
        rs.save_async(app, key, result, gen=rs.generation())
        loaded = rs.load(app, key)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["data"], {"ok": True})

        # refresh_async is optional warmup: must NOT spawn doomed detached threads under CPU throttling!
        called = []
        rs.refresh_async(app, ("route", "/api/v1/other", None, (), 1), 60, lambda: called.append(1) or result, lambda r: True)
        time.sleep(0.05)
        self.assertEqual(called, [])


# ---------------------------------------------------------------------------
# L2-05: Gemini Helium & versionless element-tier SKU parsing
# ---------------------------------------------------------------------------

class TestL205ModelsSkuParserLatestGeneration(unittest.TestCase):
    def test_helium_and_versionless_element_tier_skus_parse_cleanly(self):
        self.assertIn("helium", models.TIERS)
        cases = {
            "Gemini Helium Text Input": "gemini-helium",
            "Gemini Helium Pro Text Output": "gemini-helium-pro",
            "Gemini Neon Text Input": "gemini-neon",
            "Gemini Hydrogen Text Input": "gemini-hydrogen",
            "Gemini Hydrogen Fast Text Output": "gemini-hydrogen-fast",
            "Gemini Carbon Text Input": "gemini-carbon",
            "Gemini 4 Neon Global Text Input - Online Predictions": "gemini-4-neon",
            "GPT 6.1 Sol Text Output": "gpt-6.1-sol",
        }
        for sku, expected_key in cases.items():
            info = models.parse_sku(sku)
            self.assertIsNotNone(info, "parse_sku returned None for %r" % sku)
            self.assertEqual(info["key"], expected_key, sku)


# ---------------------------------------------------------------------------
# L2-08: Route snapshots TTL & max-object pruning in aux/rs_*.json
# ---------------------------------------------------------------------------

class TestL208RouteSnapshotsPruning(unittest.TestCase):
    def setUp(self):
        rs._STATE["saved"].clear()
        rs._STATE["seen"].clear()

    def test_route_snapshots_prune_expired_superseded_and_excess_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            fstore = settings_store.FileStore(os.path.join(tmp, "settings.json"), durable=True)
            aux = settings_store.AuxDocStore(fstore)
            app = types.SimpleNamespace(aux_docs=aux, cache=TTLCache(), environ={})
            res = {"data": {"v": 1}, "warnings": [], "sources": [], "generatedAt": "2026-12-27T00:00:00Z"}
            aux_dir = os.path.join(tmp, "aux")

            # 1. Max-object pruning (cap to 3 objects, save 5).
            with mock.patch.object(rs, "MAX_SNAPSHOT_OBJECTS", 3):
                for i in range(5):
                    k = ("route", "/api/v1/test/%d" % i, None, (), 1)
                    self.assertTrue(rs._save(app, k, res, rs.generation()))
            rs_files = [f for f in os.listdir(aux_dir) if f.startswith("rs_") and f.endswith(".json")]
            self.assertLessEqual(len(rs_files), 3)

            # 2. TTL expiration pruning.
            future = time.time() + rs.MAX_AGE_SECONDS + 10
            pruned = rs.prune(app, now=future)
            self.assertGreaterEqual(pruned["deleted"], 1)
            rs_files_after_ttl = [f for f in os.listdir(aux_dir) if f.startswith("rs_") and f.endswith(".json")]
            self.assertEqual(rs_files_after_ttl, [])

            # 3. Superseded-generation pruning on purge().
            k2 = ("route", "/api/v1/after-ttl", None, (), 1)
            self.assertTrue(rs._save(app, k2, res, rs.generation()))
            self.assertEqual(len([f for f in os.listdir(aux_dir) if f.startswith("rs_") and f.endswith(".json")]), 1)
            rs.purge(app)
            self.assertEqual([f for f in os.listdir(aux_dir) if f.startswith("rs_")], [])


# ---------------------------------------------------------------------------
# L2-14: FX 50% sanity band age expiry & official Cloud Billing Catalog exemption
# ---------------------------------------------------------------------------

class TestL214FxSanityBandExpiryAndCatalogExemption(unittest.TestCase):
    def test_cloud_billing_catalog_fx_exempt_from_50pct_band(self):
        settings = support.make_settings(pricing={"currency": "KRW"})
        prev = {"rates": {"KRW": {"rate": 1000.0, "source": "open.er-api.com", "asOf": "2026-12-26T00:00:00Z"}}}
        catalog = {"KRW": (2200.0, "2026-12-27T00:00:00Z")}
        rates, _ = pricing_sync.fetch_fx(["KRW"], settings, catalog, prev, lambda u: "{}", "2026-12-27T00:00:00Z")
        self.assertEqual(rates["KRW"]["rate"], 2200.0)
        self.assertEqual(rates["KRW"]["source"], "cloud_billing_catalog")

    def test_third_party_fx_band_expires_after_max_age_days(self):
        settings = support.make_settings(pricing={"currency": "KRW"})
        feed = lambda _u: json.dumps({"rates": {"KRW": 2200.0}, "date": "2026-12-27"})
        # Recent (1 day old): >50% jump from 3rd-party feed is rejected.
        recent_prev = {"rates": {"KRW": {"rate": 1000.0, "source": "open.er-api.com", "asOf": "2026-12-26T00:00:00Z"}}}
        r_recent, _ = pricing_sync.fetch_fx(["KRW"], settings, {}, recent_prev, feed, "2026-12-27T00:00:00Z")
        self.assertEqual((r_recent["KRW"]["rate"], r_recent["KRW"]["source"]), (1000.0, "last_known"))
        # Stale (20 days old > FX_BAND_MAX_AGE_DAYS): band expires so rate updates cleanly instead of pinning forever!
        stale_prev = {"rates": {"KRW": {"rate": 1000.0, "source": "open.er-api.com", "asOf": "2026-12-01T00:00:00Z"}}}
        r_stale, _ = pricing_sync.fetch_fx(["KRW"], settings, {}, stale_prev, feed, "2026-12-27T00:00:00Z")
        self.assertEqual(r_stale["KRW"]["rate"], 2200.0)
        self.assertNotEqual(r_stale["KRW"]["source"], "last_known")


# ---------------------------------------------------------------------------
# L3-01 & L3-03: AI Analyst log sanitization, compute DoS, narrative boundary, excluded projects
# ---------------------------------------------------------------------------

class TestL301AndL303AnalystSecurityHardening(unittest.TestCase):
    ALLOW = [("demo-project", "ge_analytics")]

    def test_l301_backtick_control_chars_rejected_and_guard_error_sanitized(self):
        # Backticked identifier with CRLF / quote / ANSI injection must be rejected without raw newline/quote/ANSI in error!
        evil_sql = 'SELECT * FROM `evil.ds.tbl\nlevel=INFO msg="forged"\x1b[31m`'
        with self.assertRaises(analyst.GuardError) as cm:
            analyst.guard_sql(evil_sql, self.ALLOW, "demo-project")
        msg = str(cm.exception)
        self.assertNotIn("\n", msg)
        self.assertNotIn("\r", msg)
        self.assertNotIn("\x1b", msg)
        self.assertNotIn('"', msg)

        # Direct check_ref sanitization even if called standalone with raw malicious string.
        with self.assertRaises(analyst.GuardError) as cm2:
            analyst.check_ref('evil.ds.t\r\n"forged"\x1b[31m\u2028', {("demo-project", "ge_analytics")}, "demo-project")
        msg2 = str(cm2.exception)
        self.assertNotIn("\n", msg2)
        self.assertNotIn("\r", msg2)
        self.assertNotIn("\x1b", msg2)
        self.assertNotIn('"', msg2)
        self.assertNotIn("\u2028", msg2)

    def test_l303_blocks_with_recursive_and_nested_cross_join_and_enforces_exec_limits(self):
        # G2B4-01: CROSS JOIN inside expressions/subqueries at any depth + WITH RECURSIVE MUST be rejected!
        blocked = [
            "SELECT IF(TRUE,(SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b),0)",
            "SELECT COALESCE((SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b), 0)",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` GROUP BY 1 "
            "HAVING (SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b) > 0",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` "
            "ORDER BY (SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b)",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` "
            "WHERE (1 > (SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b))",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` x JOIN `demo-project.ge_analytics.t2` y "
            "ON (x.id = y.id AND EXISTS(SELECT 1 FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b))",
            "SELECT * FROM `demo-project.ge_analytics.t1`, UNNEST([1, 2]) a CROSS JOIN UNNEST([3, 4]) b",
            "SELECT * FROM `demo-project.ge_analytics.t1` CROSS JOIN UNNEST([1, 2]) a CROSS JOIN UNNEST([3, 4]) b",
            "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 1000000) SELECT * FROM r",
            "SELECT * FROM (WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 10) SELECT * FROM r)",
        ]
        for sql in blocked:
            with self.assertRaises(analyst.GuardError, msg="should reject: %s" % sql):
                analyst.guard_sql(sql, self.ALLOW, "demo-project")

        # G2B4-04: Ordinary queries accepted by v2.12.1 MUST remain accepted!
        valid_queries = [
            "SELECT * FROM `demo-project.ge_analytics.t1`, UNNEST(arr) AS x",
            "SELECT c FROM `demo-project.ge_analytics.t1` b, UNNEST(b.credits) AS c",
            "SELECT x, pos FROM `demo-project.ge_analytics.t1` t, UNNEST(t.arr) AS x WITH OFFSET pos WHERE pos = 0",
            "SELECT x FROM `demo-project.ge_analytics.t1` t JOIN `demo-project.ge_analytics.t2` u ON t.id = u.id, "
            "UNNEST(t.arr) AS x",
            "SELECT ARRAY(SELECT y FROM UNNEST(t.tags) y), c FROM `demo-project.ge_analytics.t1` t, UNNEST(t.credits) AS c",
            "WITH a AS (SELECT 1 AS x FROM ge_analytics.t1), b AS (SELECT 2 AS y FROM ge_analytics.t2) "
            "SELECT a.x, b.y FROM a JOIN b ON a.x = b.y",
            "SELECT * FROM `demo-project.ge_analytics.t1` a JOIN `demo-project.ge_analytics.t2` b "
            "ON a.ts BETWEEN b.start_ts AND b.end_ts",
            "SELECT * FROM `demo-project.ge_analytics.t1` a "
            "JOIN (SELECT MAX(x) AS mx FROM `demo-project.ge_analytics.t2`) m ON TRUE",
            "SELECT * FROM `demo-project.ge_analytics.t1` "
            "FOR SYSTEM_TIME AS OF TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR)",
            "SELECT * FROM `demo-project.ge_analytics.t1` "
            "PIVOT(SUM(cost) AS s, COUNT(reqs) AS c FOR model IN ('m1', 'm2'))",
            "SELECT a.recursive FROM `demo-project.ge_analytics.t1` a",
        ]
        for ok_sql in valid_queries:
            self.assertTrue(analyst.guard_sql(ok_sql, self.ALLOW, "demo-project"), "must accept: %s" % ok_sql)

    def test_g2b4_analyst_execution_timeout_no_retry_and_one_query_per_user(self):
        import threading

        # 1. Configurable job_timeout_ms forwarded to ctx.gcp.query, timeout does NOT retry, clear EN/KO message.
        seen_q = []

        class _TimeoutAi:
            def resolve_model(self, settings, requested):
                return "gemini-4-hydrogen"

            def generate(self, *a, **kw):
                return {"sql": "SELECT 1 FROM `demo-project.ge_analytics.t1`", "answer": "",
                        "chartType": "none", "suggestions": []}

        class _TimeoutGcp:
            def dry_run_query(self, sql, **_kw):
                return {"statementType": "SELECT", "tables": [("demo-project", "ge_analytics", "t1")],
                        "routines": [], "bytes": 100}

            def query(self, sql, params, **kw):
                seen_q.append(dict(kw))
                raise GcpError("timeout", message="query timed out")

        for loc, expected_substr in (("en", "15-second"), ("ko", "15초")):
            settings = support.make_settings(analyst={"job_timeout_ms": 15000})
            ctx = support.FakeCtx(settings=settings, body={"question": "Heavy query", "locale": loc})
            ctx.app.ai = _TimeoutAi()
            ctx.gcp = _TimeoutGcp()
            with mock.patch.object(analyst, "schema_context", return_value=[]):
                out = analyst.chat(ctx)
            self.assertEqual(out["attempts"], 1)
            self.assertEqual(out["sql"], "")
            self.assertIn(expected_substr, out["answer"])
        self.assertEqual(seen_q[0]["job_timeout_ms"], 15000)
        self.assertEqual(seen_q[0]["timeout"], 15.0)
        self.assertEqual(seen_q[0]["max_rows"], int(support.make_settings()["analyst"]["max_rows"]) + 1)

        # 2. One running Analyst query per user: second concurrent call for same user gets 429 rate_limited,
        # while a different user succeeds concurrently, and after completion user 1 can run again.
        entered = threading.Event()
        release = threading.Event()

        class _SlowGcp:
            def dry_run_query(self, sql, **_kw):
                return {"statementType": "SELECT", "tables": [("demo-project", "ge_analytics", "t1")],
                        "routines": [], "bytes": 100}

            def query(self, sql, params, **kw):
                entered.set()
                release.wait(timeout=5)
                return QueryResult(rows=[], schema=[("x", "INT64")], bytes_processed=10, total_rows=0)

        class _FastGcp:
            def dry_run_query(self, sql, **_kw):
                return {"statementType": "SELECT", "tables": [("demo-project", "ge_analytics", "t1")],
                        "routines": [], "bytes": 100}

            def query(self, sql, params, **kw):
                return QueryResult(rows=[], schema=[("x", "INT64")], bytes_processed=10, total_rows=0)

        shared_app = support.FakeCtx().app
        shared_app.ai = _TimeoutAi()

        ctx_u1_a = support.FakeCtx(body={"question": "Q1", "locale": "en"})
        ctx_u1_a.app = shared_app
        ctx_u1_a.identity = Identity("alice@example.com", "admin", "session", "alice")
        ctx_u1_a.gcp = _SlowGcp()

        res_box = {}

        def _worker():
            with mock.patch.object(analyst, "schema_context", return_value=[]):
                res_box["u1"] = analyst.chat(ctx_u1_a)

        t = threading.Thread(target=_worker)
        t.start()
        self.assertTrue(entered.wait(timeout=5))
        try:
            # Same user concurrently -> 429 rate_limited
            ctx_u1_b = support.FakeCtx(body={"question": "Q2", "locale": "en"})
            ctx_u1_b.app = shared_app
            ctx_u1_b.identity = Identity("ALICE@Example.com", "admin", "session", "alice")
            ctx_u1_b.gcp = _FastGcp()
            with mock.patch.object(analyst, "schema_context", return_value=[]):
                with self.assertRaises(ApiError) as cm:
                    analyst.chat(ctx_u1_b)
            self.assertEqual(cm.exception.code, "rate_limited")
            self.assertEqual(cm.exception.status, 429)

            # Different user concurrently -> allowed!
            ctx_u2 = support.FakeCtx(body={"question": "Q3", "locale": "en"})
            ctx_u2.app = shared_app
            ctx_u2.identity = Identity("bob@example.com", "admin", "session", "bob")
            ctx_u2.gcp = _FastGcp()
            with mock.patch.object(analyst, "schema_context", return_value=[]):
                out_u2 = analyst.chat(ctx_u2)
            self.assertEqual(out_u2["attempts"], 1)
        finally:
            release.set()
            t.join(timeout=5)
        self.assertEqual(res_box["u1"]["attempts"], 1)

        # After first query completes, user 1 can run again.
        ctx_u1_c = support.FakeCtx(body={"question": "Q4", "locale": "en"})
        ctx_u1_c.app = shared_app
        ctx_u1_c.identity = Identity("alice@example.com", "admin", "session", "alice")
        ctx_u1_c.gcp = _FastGcp()
        with mock.patch.object(analyst, "schema_context", return_value=[]):
            out_c = analyst.chat(ctx_u1_c)
        self.assertEqual(out_c["attempts"], 1)

    def test_g2b4_analyst_220_query_corpus_covers_all_sql_shapes(self):
        # Exercises 220 distinct SQL queries across ordinary analytics, date-range joins, PIVOT, FOR SYSTEM_TIME AS OF,
        # CTEs, set ops, UNNEST, INFORMATION_SCHEMA, pipe operators, nested subqueries, CROSS JOIN in expressions,
        # WITH RECURSIVE, GENERATE_*ARRAY, DDL/DML, escape sequences, and forbidden datasets.
        allow = [("demo-project", "ge_analytics"), ("billing-proj", "billing_ds")]
        ok_queries = []
        # 1. Ordinary SELECT / aggregations / window / JSON / date-range joins / PIVOT / SYSTEM_TIME / CTEs / UNNEST (140)
        tables = [
            "`demo-project.ge_analytics.t1`",
            "`demo-project.ge_analytics.t2`",
            "`billing-proj.billing_ds.gcp_billing_export_v1_000000`",
            "ge_analytics.t1",
        ]
        for idx in range(25):
            t = tables[idx % len(tables)]
            ok_queries.append("SELECT COUNT(*) AS n, SUM(cost) AS s FROM %s WHERE ts >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL %d DAY) LIMIT %d" % (t, idx + 1, 10 + idx))
        for idx in range(20):
            ok_queries.append(
                "SELECT a.id, b.val FROM `demo-project.ge_analytics.t1` a "
                "JOIN `demo-project.ge_analytics.t2` b ON a.ts BETWEEN TIMESTAMP_SUB(b.ts, INTERVAL %d MINUTE) AND TIMESTAMP_ADD(b.ts, INTERVAL %d MINUTE)"
                % (idx + 1, idx + 1)
            )
        for idx in range(15):
            ok_queries.append(
                "SELECT * FROM `demo-project.ge_analytics.t1` "
                "FOR SYSTEM_TIME AS OF TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL %d HOUR) LIMIT 50" % (idx + 1)
            )
        for idx in range(15):
            ok_queries.append(
                "SELECT * FROM `demo-project.ge_analytics.t1` "
                "PIVOT(SUM(cost) AS s_%d, COUNT(reqs) AS c_%d FOR model IN ('m1', 'm2', 'm3'))" % (idx, idx)
            )
        for idx in range(15):
            ok_queries.append(
                "WITH c1 AS (SELECT id, MAX(ts) AS mx FROM `demo-project.ge_analytics.t1` GROUP BY id), "
                "c2 AS (SELECT COUNT(*) AS tot FROM `demo-project.ge_analytics.t2`) "
                "SELECT c1.id, c2.tot FROM c1 JOIN c2 ON TRUE WHERE c1.id = 'u%d'" % idx
            )
        for idx in range(15):
            ok_queries.append(
                "SELECT t.id, l.key, c.amount FROM `demo-project.ge_analytics.t1` t, "
                "UNNEST(t.labels) AS l, UNNEST(t.credits) AS c WHERE l.key = 'k%d'" % idx
            )
        for idx in range(15):
            ok_queries.append(
                "SELECT t.id, x FROM `demo-project.ge_analytics.t1` t CROSS JOIN UNNEST(t.tags) AS x "
                "WHERE x = 'tag_%d'" % idx
            )
        for view in ("TABLES", "COLUMNS", "PARTITIONS", "COLUMN_FIELD_PATHS"):
            ok_queries.append("SELECT * FROM `demo-project.ge_analytics.INFORMATION_SCHEMA.%s` LIMIT 20" % view)
            ok_queries.append("SELECT * FROM `billing-proj.billing_ds.INFORMATION_SCHEMA.%s` LIMIT 20" % view)
        for idx in range(12):
            ok_queries.append(
                "SELECT a.email, (SELECT MAX(b.cost) FROM `demo-project.ge_analytics.t2` b WHERE b.email = a.email) AS mx "
                "FROM `demo-project.ge_analytics.t1` a WHERE a.day = %d UNION ALL "
                "SELECT email, cost FROM `demo-project.ge_analytics.t2` WHERE day = %d" % (idx, idx)
            )

        # 2. Rejected queries (80): CROSS JOIN in expressions, nested subqueries, multi CROSS JOIN UNNEST,
        #    WITH RECURSIVE, GENERATE_*ARRAY, DDL/DML, forbidden datasets, INFORMATION_SCHEMA disallowed views, escapes.
        bad_queries = []
        wrappers = [
            "SELECT IF(TRUE, (%s), 0)",
            "SELECT COALESCE((%s), 0)",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` GROUP BY 1 HAVING (%s) > 0",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` ORDER BY (%s)",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` WHERE (1 > (%s))",
            "SELECT 1 FROM `demo-project.ge_analytics.t1` x JOIN `demo-project.ge_analytics.t2` y ON (x.id = y.id AND (%s) > 0)",
            "SELECT CASE WHEN (%s) > 0 THEN 1 ELSE 0 END",
            "SELECT CAST((%s) AS STRING)",
            "SELECT ARRAY(%s)",
            "SELECT * FROM (%s)",
        ]
        cj_inner = "SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t2` b"
        for w in wrappers:
            bad_queries.append(w % cj_inner)
        for i in range(10):
            bad_queries.append(
                "WITH RECURSIVE r%d AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r%d WHERE n < %d) SELECT * FROM r%d"
                % (i, i, 100 + i, i)
            )
        for w in wrappers[:5]:
            bad_queries.append(w % "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT MAX(n) FROM r")
        for fn in ("GENERATE_ARRAY(1, 1000)", "GENERATE_DATE_ARRAY('2026-01-01', '2026-12-31')",
                   "GENERATE_TIMESTAMP_ARRAY(CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), INTERVAL 1 SECOND)"):
            for i in range(4):
                bad_queries.append("SELECT x + %d FROM UNNEST(%s) AS x" % (i, fn))
        for kw in ("INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "DROP", "ALTER", "TRUNCATE", "GRANT", "REVOKE",
                   "EXPORT", "LOAD", "CALL", "DECLARE", "SET", "EXECUTE", "BEGIN", "COMMIT", "ROLLBACK", "ASSERT", "RAISE"):
            bad_queries.append("%s TABLE `demo-project.ge_analytics.t1`" % kw)
        for i in range(10):
            bad_queries.append("SELECT * FROM `other-project-%d.secret_ds.tbl`" % i)
        for view in ("JOBS", "JOBS_BY_PROJECT", "ROUTINES", "OBJECT_PRIVILEGES", "VIEWS"):
            bad_queries.append("SELECT * FROM `demo-project.ge_analytics.INFORMATION_SCHEMA.%s`" % view)
        bad_queries.extend([
            "SELECT * FROM `demo-project.ge_analytics.t1` CROSS JOIN UNNEST(a) x CROSS JOIN UNNEST(b) y",
            "SELECT * FROM `demo-project.ge_analytics.t1`, UNNEST(a) x CROSS JOIN UNNEST(b) y",
            "SELECT * FROM `demo-project\\x2ege_analytics\\x2et1`",
            "SELECT * FROM `region-us`.INFORMATION_SCHEMA.JOBS",
            "SELECT 1; DROP TABLE `demo-project.ge_analytics.t1`",
            "SELECT my_ds.evil_udf(x) FROM `demo-project.ge_analytics.t1`",
            "SELECT * FROM `demo-project.ge_analytics.t1` CROSS JOIN `demo-project.ge_analytics.t1`",
        ])

        self.assertGreaterEqual(len(ok_queries) + len(bad_queries), 220)
        for q in ok_queries:
            self.assertTrue(analyst.guard_sql(q, allow, "demo-project"), "must accept: %s" % q)
        for q in bad_queries:
            with self.assertRaises(analyst.GuardError, msg="must reject: %s" % q):
                analyst.guard_sql(q, allow, "demo-project")

    def test_l303_narrative_uses_explicit_system_boundary_and_filters_excluded_projects(self):
        gen_calls = []

        class _Ai:
            def resolve_model(self, settings, requested):
                return "gemini-4-hydrogen"

            def generate(self, settings, model, contents, *, system=None, **kw):
                gen_calls.append({"contents": contents, "system": system})
                if len(gen_calls) == 1:
                    return {
                        "sql": "SELECT logName, cnt FROM `hub-project.ge_analytics.activity` LIMIT 10",
                        "answer": "",
                        "chartType": "none",
                        "suggestions": ["Next?"],
                    }
                return {"answer": "Total allowed rows: 1."}

        class _Gcp:
            def dry_run_query(self, sql, **_kw):
                return {"statementType": "SELECT", "tables": [("hub-project", "ge_analytics", "activity")],
                        "routines": [], "bytes": 1000}

            def query(self, sql, params, **_kw):
                return QueryResult(
                    rows=[
                        {"logName": "projects/allowed-proj/logs/activity", "cnt": 10},
                        {"logName": "projects/secret-excluded-proj/logs/activity", "cnt": 999},
                    ],
                    schema=[("logName", "STRING"), ("cnt", "INT64")],
                    bytes_processed=1000,
                    total_rows=2,
                )

        settings = support.make_settings(workspace={"project_id": "hub-project", "audit_project": "hub-project",
                                                    "excluded_projects": ["secret-excluded-proj"]})
        ctx = support.FakeCtx(settings=settings, body={"question": "Show activity", "locale": "en"})
        ctx.app.ai = _Ai()
        ctx.app.gcp = _Gcp()
        ctx.gcp = ctx.app.gcp
        ctx.excluded_projects = frozenset({"secret-excluded-proj"})
        ctx.central_audit_project = "hub-project"

        # Allowlist must also exclude datasets belonging to excluded projects.
        ctx.settings["telemetry"]["connectors"] = [{
            "enabled": True, "source": "bigquery", "name": "Secret",
            "bigquery": {"project": "secret-excluded-proj", "dataset": "ds_secret", "table": "tbl"},
        }]
        al = analyst.allowlist(ctx)
        self.assertNotIn(("secret-excluded-proj", "ds_secret"), al)

        with mock.patch.object(analyst, "schema_context", return_value=[]):
            out = analyst.chat(ctx)

        # Excluded project row dropped BEFORE returning rows or sending to narrative LLM!
        self.assertEqual(len(out["rows"]), 1)
        self.assertEqual(out["rows"][0][0], "projects/allowed-proj/logs/activity")
        # Narrative call MUST use an explicit system= instruction boundary separate from untrusted row JSON!
        self.assertEqual(len(gen_calls), 2)
        narr_call = gen_calls[1]
        self.assertIsInstance(narr_call["system"], str)
        self.assertIn("untrusted", narr_call["system"].lower())
        self.assertNotIn("secret-excluded-proj", narr_call["contents"])
        self.assertNotIn("Write a short factual answer", narr_call["contents"])


# ---------------------------------------------------------------------------
# L4-01: telemetry_routing CMEK + zero hardcoded "US" fallback
# ---------------------------------------------------------------------------

class TestL401TelemetryRoutingCmekAndLocation(unittest.TestCase):
    def test_ensure_dataset_attaches_cmek_on_create_and_patch(self):
        kms = "projects/p/locations/asia-northeast3/keyRings/r/cryptoKeys/k"
        calls = []

        class _Ctx(support.FakeCtx):
            def __init__(self):
                super().__init__()
                self.app.environ = {"BIGQUERY_KMS_KEY": kms, "DATASET_LOCATION": "asia-northeast3"}
                self.ds_meta = None

            def rest(self, method, url, json_body=None, **kw):
                calls.append((method, url, json_body))
                if method == "GET":
                    if self.ds_meta is None:
                        raise GcpError("not_found", status=404)
                    return dict(self.ds_meta)
                if method == "POST":
                    self.ds_meta = dict(json_body)
                    return dict(self.ds_meta)
                if method == "PATCH":
                    self.ds_meta.update(json_body)
                    return dict(self.ds_meta)
                raise AssertionError(method)

        ctx = _Ctx()
        pol = routing.policy(ctx.settings)
        created = routing.ensure_dataset(ctx, pol)
        self.assertEqual(created["location"], "asia-northeast3")
        self.assertEqual(created["defaultEncryptionConfiguration"], {"kmsKeyName": kms})

        # Existing managed dataset without CMEK gets patched with CMEK.
        ctx.ds_meta = {"labels": {"managed-by": "ai-control-plane"},
                       "defaultPartitionExpirationMs": str(pol["retentionDays"] * 86400000)}
        patched = routing.ensure_dataset(ctx, pol)
        self.assertEqual(patched["defaultEncryptionConfiguration"], {"kmsKeyName": kms})

    def test_dataset_location_never_falls_back_to_hardcoded_us(self):
        class _EmptyReg:
            def dataset_location(self, *a):
                return None

        settings = support.make_settings()
        settings["ai_engine"]["location"] = "global"
        settings["workspace"]["agent_engine_regions"] = []
        ctx = support.FakeCtx(settings=settings)
        ctx.app.environ = {}
        ctx.registry = _EmptyReg()
        ctx.rest = lambda *a, **kw: (_ for _ in ()).throw(GcpError("not_found", status=404))

        with mock.patch.dict(os.environ, {}, clear=True):
            # Must fail closed rather than silently falling back to hardcoded "US"!
            with self.assertRaises(ApiError) as cm:
                routing._dataset_location(ctx, {"datasetLocation": ""})
            self.assertEqual(cm.exception.code, "bad_request")
            # Respects configured REGION env var.
            ctx.app.environ = {"REGION": "europe-west4"}
            self.assertEqual(routing._dataset_location(ctx, {"datasetLocation": ""}), "europe-west4")

    def test_existing_dataset_keeps_working_on_upgrade_without_location_setting(self):
        # Upgrading customer has an existing routing dataset in BigQuery and NO explicit location setting or env vars.
        class _EmptyReg:
            def dataset_location(self, *a):
                return None

        settings = support.make_settings()
        settings["ai_engine"]["location"] = "global"
        settings["workspace"]["agent_engine_regions"] = []
        pol = routing.policy(settings)
        pol["datasetLocation"] = ""

        def rest_existing(method, url, json_body=None, **kw):
            if method == "GET" and url.endswith("/datasets/%s" % pol["dataset"]):
                return {"datasetReference": {"projectId": "demo-project", "datasetId": pol["dataset"]},
                        "location": "asia-northeast3", "labels": {"managed-by": "ai-control-plane"},
                        "defaultPartitionExpirationMs": str(pol["retentionDays"] * 86400000)}
            raise GcpError("not_found", status=404)

        ctx = support.FakeCtx(settings=settings)
        ctx.app.environ = {}
        ctx.registry = _EmptyReg()
        ctx.rest = rest_existing

        with mock.patch.dict(os.environ, {}, clear=True):
            # Neither ensure_dataset nor _dataset_location fails with bad_request on upgrade!
            meta = routing.ensure_dataset(ctx, pol)
            self.assertEqual(meta["location"], "asia-northeast3")
            self.assertEqual(routing._dataset_location(ctx, pol), "asia-northeast3")


# ---------------------------------------------------------------------------
# L4-07: Pricing sync offline mode, parallel fetches, cold airgap exponential backoff
# ---------------------------------------------------------------------------

class TestL407PricingSyncOfflineParallelAndColdBackoff(unittest.TestCase):
    def _app(self, **sections):
        base = support.make_settings(**sections)
        app = support.FakeApp()
        app.settings = settings_store.SettingsManager(base, settings_store.MemoryStore())
        app.gcp = None
        app.environ = {}
        return app

    def test_pricing_sync_offline_env_skips_public_doc_and_fx_fetches(self):
        app = self._app(pricing={"currency": "KRW"})
        app.environ = {"PRICING_SYNC_OFFLINE": "true"}
        called = []

        def forbidden_fetcher(url):
            called.append(url)
            raise AssertionError("network must not be called in offline mode: %s" % url)

        res = pricing_sync.sync_pricing(app, trigger="scheduled", fetcher=forbidden_fetcher)
        self.assertEqual(called, [])
        self.assertTrue(all(s["status"] == "skipped" for s in res["sources"]))

    def test_fx_sources_skipped_when_usd_only_or_satisfied_by_catalog(self):
        settings = support.make_settings(pricing={"currency": "USD"})
        called = []
        pricing_sync.fetch_fx([], settings, {}, {}, lambda u: called.append(u) or "{}", "2026-12-27T00:00:00Z")
        self.assertEqual(called, [])
        # Also skipped when Cloud Billing Catalog already provided the currency rate!
        settings_krw = support.make_settings(pricing={"currency": "KRW"})
        pricing_sync.fetch_fx(["KRW"], settings_krw, {"KRW": (1400.0, "2026-12-27T00:00:00Z")}, {},
                              lambda u: called.append(u) or "{}", "2026-12-27T00:00:00Z")
        self.assertEqual(called, [])

    def test_parallel_fetch_and_cold_airgap_exponential_backoff(self):
        app = self._app(pricing={"currency": "KRW"})
        urls_hit = []

        def slow_fail(url):
            urls_hit.append(url)
            time.sleep(0.08)
            raise OSError("airgapped")

        t0 = time.monotonic()
        res1 = pricing_sync.sync_pricing(app, trigger="scheduled", fetcher=slow_fail)
        elapsed = time.monotonic() - t0
        # 5 public URLs + 2 FX URLs in parallel should finish well under sequential 7 * 0.08 = 0.56s!
        self.assertLess(elapsed, 0.45)
        state = app.settings.pricing_state()
        bstate = pricing_sync.backoff_state(app)
        self.assertIsNone(state.get("syncedAt"))
        self.assertEqual(bstate.get("consecutiveFailures"), 1)
        self.assertTrue(bstate.get("nextRetryAt"))
        self.assertFalse(pricing_sync.is_due(app.settings.snapshot()[0], None, app=app))
        self.assertFalse(pricing_sync.is_due(app.settings.snapshot()[0], None, state=bstate))

        # Second scheduled tick on cold air-gapped install must immediately back off (ZERO fetches)!
        urls_hit.clear()
        pricing_sync.sync_pricing(app, trigger="scheduled", fetcher=slow_fail)
        self.assertEqual(urls_hit, [])
        self.assertEqual(res1["lastError"][:24], "All pricing sources fail")


# ---------------------------------------------------------------------------
# L4-08: Preserve original casing of Workforce Identity Federation subjects
# ---------------------------------------------------------------------------

class TestL408WorkforceIdentityCasePreservation(unittest.TestCase):
    def test_wif_mixed_case_preserved_across_all_acp_read_and_write_paths(self):
        # 1. caps_groups._clean_people canonicalizes URI prefix case while preserving distinct WIF subject cases.
        lower_prefix_same_subj = WIF_ENTRA_RAW.replace("/workforcePools/", "/workforcepools/")
        cleaned = caps_groups._clean_people(
            [lower_prefix_same_subj, WIF_ENTRA_RAW, WIF_OKTA_RAW, "Alice@Example.com", "alice@example.com"], "emails"
        )
        self.assertEqual(cleaned.count(WIF_ENTRA_RAW), 1)
        self.assertIn(WIF_OKTA_RAW, cleaned)
        self.assertEqual(cleaned.count("alice@example.com"), 1)
        self.assertEqual(len(cleaned), 3)

        # 2. _public_group preserves WIF member casing.
        pub = caps_groups._public_group({"id": "eng", "members": [WIF_ENTRA_RAW], "excluded": []})
        self.assertEqual(pub["members"], [WIF_ENTRA_RAW])
        self.assertEqual(pub["effectiveMembers"], [WIF_ENTRA_RAW])

        # 3. single_user_cap_row, caps_usage.user_detail_row, user_projects, user_groups preserve WIF case on wire!
        seen_gets = []

        class _WireClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def get(self, path, params=None, fresh=False):
                seen_gets.append(path)
                if path.startswith("/v1/caps/users/"):
                    return CapsReply({"email": WIF_ENTRA_KEY, "raw_principal": WIF_ENTRA_RAW, "status": "active"}, False, 0)
                if path == "/v1/caps/policy":
                    return CapsReply({"enforcement_mode": "manual", "enforcement_backend": "iam_deny"}, False, 0)
                return CapsReply({"user": {}, "groups": [], "data": []}, False, 0)

            def get_all(self, path, params=None, **kw):
                return CapsReply({"data": [{"email": WIF_ENTRA_KEY, "raw_principal": WIF_ENTRA_RAW, "status": "active"}]}, False, 0)

            def run_parallel(self, tasks):
                return {k: (True, fn()) for k, fn in tasks.items()}

            def write_ex(self, method, path, body=None, **kw):
                seen_writes.append((method, path, body))
                if path == "/v1/caps/users/batch":
                    items = (body or {}).get("items") or []
                    return {"object": "user_cap_batch", "total": len(items), "applied": len(items),
                            "results": [{"index": i, "email": it["email"], "action": it["action"], "status": "applied"}
                                        for i, it in enumerate(items)]}, "req-w"
                return {"ok": True}, "req-w"

        seen_writes = []
        client = _WireClient()
        base = support.make_settings()
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        ctx = support.FakeCtx(settings=mgr.snapshot()[0])
        ctx.app.settings = mgr
        ctx.app.caps_client = client
        rng = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)

        caps_governance.single_user_cap_row(ctx, WIF_ENTRA_RAW, client=client)
        caps_usage.user_detail_row(ctx, rng, WIF_ENTRA_RAW)
        caps_usage.user_projects(ctx, rng, WIF_ENTRA_RAW)
        caps_usage.user_groups(ctx, WIF_ENTRA_RAW)
        self.assertTrue(seen_gets)
        for p in seen_gets:
            if "/v1/" in p and "policy" not in p:
                self.assertIn("Alice.Kim", p, "GET path lowercased WIF subject: %s" % p)

        # 4. Write paths: exception_save, user_action, access_action, bulk_user_action preserve exact WIF casing!
        with mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "principal_known", return_value=True), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}):
            ctx.body = {"email": WIF_ENTRA_RAW, "type": "block", "note": "WIF test"}
            res_exc = caps_governance.exception_save(ctx)
            self.assertEqual(res_exc["exception"]["email"], WIF_ENTRA_RAW)

            ctx.body = {"uid": uid_for(WIF_ENTRA_KEY), "email": WIF_ENTRA_RAW, "action": "disallow"}
            res_ua = caps_governance.user_action(ctx)
            self.assertEqual(res_ua["email"], WIF_ENTRA_RAW)

            res_acc = caps_governance.access_action(ctx, "block_all", email=WIF_ENTRA_RAW, note="All AI")
            self.assertEqual(res_acc["email"], WIF_ENTRA_RAW)

            fake_internal = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                             "nextReset": None, "periodEnd": None, "rawPrincipals": {WIF_ENTRA_KEY: WIF_ENTRA_RAW}}
            with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_internal)):
                ctx.body = {"action": "block", "emails": [WIF_ENTRA_RAW]}
                res_bulk = caps_groups.bulk_user_action(ctx)
            self.assertEqual(res_bulk["results"][0]["email"], WIF_ENTRA_RAW)

        # Every single write path to Caps API preserved "Alice.Kim@Example.com" verbatim!
        self.assertGreaterEqual(len(seen_writes), 4)
        for method, path, body in seen_writes:
            if path == "/v1/caps/users/batch":
                self.assertEqual(body["items"][0]["email"], WIF_ENTRA_RAW)
            else:
                self.assertIn("Alice.Kim", path, "Write path lowercased WIF subject: %s %s" % (method, path))

    def test_wif_case_colliding_subjects_never_merge_spend_or_drop_from_block(self):
        # Two WIF subjects differing ONLY by case are DIFFERENT principals to GCP IAM Deny v2!
        wif_upper = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/Alice.Case@Example.com"
        wif_lower = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/alice.case@example.com"

        # 1. _clean_people MUST keep BOTH (never drop either one!).
        cleaned = caps_groups._clean_people([wif_upper, wif_lower], "emails")
        self.assertEqual(set(cleaned), {wif_upper, wif_lower})
        self.assertEqual(len(cleaned), 2)

        # 2. bulk_user_action(block) MUST send BOTH distinct principals verbatim with distinct UIDs!
        sent_batch = []

        class _CollidingClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def get_all(self, path, params=None, **kw):
                if path == caps_usage.USERS_PATH:
                    return CapsReply({
                        "data": [
                            {"email": wif_upper, "raw_principal": wif_upper, "total_tokens": 1000,
                             "requests": 10, "estimated_cost": 12.5},
                            {"email": wif_lower, "raw_principal": wif_lower, "total_tokens": 9000,
                             "requests": 90, "estimated_cost": 88.0},
                        ],
                        "total": 2,
                        "currency": "USD",
                    }, False, 0)
                if path == caps_governance.USERS_PATH:
                    return CapsReply({
                        "data": [
                            {"email": wif_upper, "raw_principal": wif_upper, "status": "active"},
                            {"email": wif_lower, "raw_principal": wif_lower, "status": "blocked"},
                        ],
                    }, False, 0)
                return CapsReply({"data": []}, False, 0)

            def write_ex(self, method, path, body=None, **kw):
                sent_batch.append((method, path, body))
                items = (body or {}).get("items") or []
                return {"results": [{"index": i, "email": it["email"], "action": it["action"], "status": "applied"}
                                    for i, it in enumerate(items)]}, "req-col"

        base = support.make_settings()
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        ctx = support.FakeCtx(settings=mgr.snapshot()[0], body={"action": "block", "emails": [wif_upper, wif_lower]})
        ctx.app.settings = mgr
        ctx.app.caps_client = _CollidingClient()
        fake_internal = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                         "nextReset": None, "periodEnd": None, "rawPrincipals": {}}
        with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_internal)), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}), \
                mock.patch.object(governance, "write_audit", return_value=True):
            out_bulk = caps_groups.bulk_user_action(ctx)
        self.assertEqual(len(out_bulk["results"]), 2)
        self.assertEqual({r["email"] for r in out_bulk["results"]}, {wif_upper, wif_lower})
        self.assertEqual(len({r["uid"] for r in out_bulk["results"]}), 2)
        self.assertEqual([it["email"] for it in sent_batch[0][2]["items"]], sorted([wif_upper, wif_lower], key=lambda v: (v.lower(), v)))

        # 3. caps_usage.user_rows, caps_governance.caps_rows, and _usage_rows NEVER merge spend or cap state!
        rng = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
        u_rows = caps_usage.user_rows(ctx, rng)
        self.assertEqual(set(u_rows["rows"].keys()), {wif_upper, wif_lower})
        self.assertEqual(u_rows["rows"][wif_upper]["estimated_cost"], 12.5)
        self.assertEqual(u_rows["rows"][wif_lower]["estimated_cost"], 88.0)

        c_rows = caps_governance.caps_rows(ctx)
        self.assertEqual(set(c_rows.keys()), {wif_upper, wif_lower})
        self.assertEqual(c_rows[wif_upper]["status"], "active")
        self.assertEqual(c_rows[wif_lower]["status"], "blocked")

        _, gov_u = caps_governance._usage_rows(ctx.app.caps_client, dt.date(2026, 11, 1), dt.date(2026, 11, 7))
        self.assertEqual(set(gov_u.keys()), {wif_upper, wif_lower})
        self.assertEqual(gov_u[wif_upper]["total_tokens"], 1000)
        self.assertEqual(gov_u[wif_lower]["total_tokens"], 9000)


# ---------------------------------------------------------------------------
# Gate-2 Round-1 Exact Reproductions (G2-03, G2-04, G2-05, G2-08, G2-09, G2-13, G2-14)
# ---------------------------------------------------------------------------

class TestGate2Round1Fixes(unittest.TestCase):
    def _status_client(self, cap_rows_list, usage_rows_list=None, total=None, policy_extra=None):
        writes = []
        usage_rows_list = list(usage_rows_list or [])
        pol = {"enforcement_mode": "automatic", "enforcement_backend": "iam_deny",
               "token_cap": 100000, "request_cap": 1000, "cost_cap": 0, "currency": "USD",
               "period": "weekly", "reset_timezone": "UTC",
               "current_window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-08T00:00:00Z",
                                  "next_reset": "2026-11-08T00:00:00Z"}}
        pol.update(policy_extra or {})

        class _Client:
            configured = True
            caps_timezone = "UTC"

            def invalidate(self, _p=None):
                pass

            def get(self, path, params=None, fresh=False):
                if path == caps_governance.POLICY_PATH:
                    return CapsReply(dict(pol), False, 0)
                if path == caps_usage.PRICING_PATH:
                    return CapsReply({"currency": "USD", "models": []}, False, 0)
                if path == caps_governance.AUDIT_PATH:
                    return CapsReply({"data": []}, False, 0)
                if path == "/v1/groups":
                    return CapsReply({"data": []}, False, 0)
                if path == "/v1/health":
                    return CapsReply({"status": "ok", "version": "1.12.0"}, False, 0)
                return CapsReply({"data": []}, False, 0)

            def get_all(self, path, params=None, **kw):
                if path == caps_governance.USERS_PATH:
                    tot = len(cap_rows_list) if total is None else total
                    return CapsReply({"data": list(cap_rows_list), "total": tot,
                                      "has_more": False, "truncated": False}, False, 0)
                if path == caps_governance.USAGE_USERS_PATH:
                    return CapsReply({"data": list(usage_rows_list), "currency": "USD",
                                      "range": {"timezone": "UTC"}}, False, 0)
                return CapsReply({"data": []}, False, 0)

            def write_ex(self, method, path, body=None, **kw):
                writes.append((method, path, body))
                if path == caps_governance.USERS_BATCH_PATH:
                    items = (body or {}).get("items") or []
                    return {"results": [{"index": i, "email": it["email"], "action": it["action"], "status": "applied"}
                                        for i, it in enumerate(items)]}, "req-b"
                return {"executed": True, "result": "success", "mode": "apply", "backend": "iam_deny",
                        "plan": {}, "gates": [], "changes": []}, "req-e"

        return _Client(), writes

    def test_g203_compute_status_and_credit_run_keep_case_distinct_wif_separate(self):
        wif_upper = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/Alice.G203@Example.com"
        wif_lower = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/alice.g203@example.com"

        credit_settings = support.make_settings(governance={
            "cap_model": "credit_budget",
            "credit_source": "fixed",
            "credit_per_user_month": 4.0,
            "paid_budget_month": 0.0,
            "enforcement_mode": "automatic",
            "reset_timezone": "UTC",
        })
        now = dt.datetime(2026, 11, 5, 12, 0, tzinfo=dt.timezone.utc)

        alice_cap = {"email": wif_upper, "raw_principal": wif_upper, "status": "active"}
        lower_cap = {"email": wif_lower, "raw_principal": wif_lower, "status": "blocked",
                     "block_source": "manual"}
        alice_usage = {"email": wif_upper, "raw_principal": wif_upper, "requests": 20, "total_tokens": 50000,
                       "estimated_cost": 25.0, "by_model": [{"surface": "antigravity", "model": "gemini-4-hydrogen",
                                                              "requests": 20, "total_tokens": 50000, "estimated_cost": 25.0}]}
        lower_usage = {"email": wif_lower, "raw_principal": wif_lower, "requests": 1, "total_tokens": 100,
                       "estimated_cost": 0.01, "by_model": [{"surface": "antigravity", "model": "gemini-4-hydrogen",
                                                             "requests": 1, "total_tokens": 100, "estimated_cost": 0.01}]}

        # Order 1: [Alice active (over credit budget), alice blocked] -> MUST produce exactly 2 rows with 2 distinct UIDs
        # and credit_run MUST send block for Alice (never skipped by falling back to alice's blocked row!).
        client1, writes1 = self._status_client([alice_cap, lower_cap], [alice_usage, lower_usage])
        mgr1 = settings_store.SettingsManager(credit_settings, settings_store.MemoryStore())
        ctx1 = support.FakeCtx(settings=mgr1.snapshot()[0])
        ctx1.app.settings = mgr1
        ctx1.app.caps_client = client1
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=now), \
                mock.patch.object(caps_governance, "eligible_users",
                                  return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}), \
                mock.patch.object(caps_governance.governance, "license_credits", return_value={}), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True):
            payload1, internal1 = caps_governance.compute_status(ctx1, fresh=True)
            self.assertEqual(len(payload1["users"]), 2)
            self.assertEqual(len({u["uid"] for u in payload1["users"]}), 2)
            by_e1 = {u["email"]: u for u in payload1["users"]}
            self.assertEqual(by_e1[wif_upper]["state"], governance.EA)
            self.assertTrue(by_e1[wif_upper]["overCap"])
            self.assertEqual(by_e1[wif_lower]["state"], governance.BLOCKED)
            self.assertIn(by_e1[wif_upper]["uid"], payload1["plan"]["block"])
            self.assertNotIn(by_e1[wif_lower]["uid"], payload1["plan"]["block"])

            caps_governance.credit_run(ctx1, dry_run=False)
        batch_writes = [w for w in writes1 if w[1] == caps_governance.USERS_BATCH_PATH]
        self.assertEqual(len(batch_writes), 1)
        self.assertEqual([it["email"] for it in batch_writes[0][2]["items"]], [wif_upper])
        self.assertEqual(batch_writes[0][2]["items"][0]["action"], "block")

        # Order 2 (reversed): [alice blocked, Alice active] -> blocked 'alice' MUST stay BLOCKED (never shown allowed!).
        client2, _ = self._status_client([lower_cap, alice_cap], [lower_usage, alice_usage])
        ctx2 = support.FakeCtx(settings=mgr1.snapshot()[0])
        ctx2.app.settings = mgr1
        ctx2.app.caps_client = client2
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=now), \
                mock.patch.object(caps_governance, "eligible_users",
                                  return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}), \
                mock.patch.object(caps_governance.governance, "license_credits", return_value={}):
            payload2, _ = caps_governance.compute_status(ctx2, fresh=True)
        self.assertEqual(len(payload2["users"]), 2)
        self.assertEqual(len({u["uid"] for u in payload2["users"]}), 2)
        by_e2 = {u["email"]: u for u in payload2["users"]}
        self.assertEqual(by_e2[wif_lower]["state"], governance.BLOCKED)
        self.assertEqual(by_e2[wif_upper]["state"], governance.EA)

    def test_g204_group_reads_preserve_both_case_distinct_wif_members(self):
        wif_upper = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/Alice.G204@Example.com"
        wif_lower = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/alice.g204@example.com"
        self.assertEqual(set(caps_groups._dedup_principals([wif_upper, wif_lower])), {wif_upper, wif_lower})
        pub = caps_groups._public_group({"id": "g1", "members": [wif_upper, wif_lower], "excluded": []})
        self.assertEqual(set(pub["members"]), {wif_upper, wif_lower})
        self.assertEqual(set(pub["effectiveMembers"]), {wif_upper, wif_lower})
        self.assertEqual(set(caps_groups._local_effective_members({"members": [wif_upper, wif_lower], "excluded": []})),
                         {wif_upper, wif_lower})
        # Excluding alice MUST NOT drop Alice!
        pub_excl = caps_groups._public_group({"id": "g1", "members": [wif_upper, wif_lower], "excluded": [wif_lower]})
        self.assertEqual(pub_excl["effectiveMembers"], [wif_upper])
        self.assertEqual(caps_groups._local_effective_members({"members": [wif_upper, wif_lower], "excluded": [wif_lower]}),
                         [wif_upper])

    def test_g205_bulk_clear_rule_removes_acp_only_credit_mirror_when_caps_skips(self):
        class _SkipDeleteClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def write_ex(self, method, path, body=None, **kw):
                items = (body or {}).get("items") or []
                return {
                    "object": "user_cap_batch",
                    "results": [{"index": i, "email": it["email"], "action": it["action"],
                                 "status": "skipped", "message": "No individual cap rule found."}
                                for i, it in enumerate(items)],
                }, "req-skip"

        base = support.make_settings()
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        ctx = support.FakeCtx(settings=mgr.snapshot()[0], body={"action": "clear_rule", "emails": ["alice@example.com"]})
        ctx.app.settings = mgr
        ctx.app.caps_client = _SkipDeleteClient()
        # Seed ACP-only credit rule (paidBudget=100) in settings.json mirror.
        governance.mutate_state(ctx, lambda st: st.setdefault("exceptions", []).append(
            {"email": "alice@example.com", "type": "limit", "paidBudget": 100.0, "creditMonth": 20.0}
        ))
        self.assertEqual(len(governance.governance_state(ctx)["exceptions"]), 1)
        fake_internal = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                         "nextReset": None, "periodEnd": None, "rawPrincipals": {}}
        with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_internal)), \
                mock.patch.object(caps_identity, "features", return_value={"known": True, "capabilities": []}), \
                mock.patch.object(governance, "write_audit", return_value=True):
            out = caps_groups.bulk_user_action(ctx)
        self.assertEqual(out["results"][0]["status"], "applied")
        self.assertEqual(governance.governance_state(ctx).get("exceptions") or [], [])

    def test_g208_analyst_v2121_guard_parity_and_nested_cross_join_blocked(self):
        allow = [("demo-project", "ge_analytics")]
        accepted = [
            "SELECT * FROM `demo-project.ge_analytics.t1` a, `demo-project.ge_analytics.t2` b WHERE a.id = b.id",
            "WITH totals_cte AS (SELECT COUNT(*) AS n FROM `demo-project.ge_analytics.t1`) "
            "SELECT * FROM `demo-project.ge_analytics.t1` t, totals_cte",
            "WITH a AS (SELECT l FROM `demo-project.ge_analytics.t1` t, UNNEST(t.labels) l), "
            "b AS (SELECT l FROM `demo-project.ge_analytics.t2` t, UNNEST(t.labels) l) "
            "SELECT * FROM a JOIN b ON a.l = b.l",
            "SELECT l FROM `demo-project.ge_analytics.t1` t, UNNEST(t.labels) l "
            "UNION ALL SELECT l FROM `demo-project.ge_analytics.t2` t, UNNEST(t.labels) l",
            "SELECT l, c FROM `demo-project.ge_analytics.t1` t, UNNEST(t.labels) l, UNNEST(t.credits) c",
            "SELECT * FROM `demo-project.ge_analytics.t1` a JOIN `demo-project.ge_analytics.t2` b "
            "ON a.ts >= b.start_ts AND a.ts < b.end_ts",
            "SELECT * FROM `demo-project.ge_analytics.t1` a "
            "JOIN (SELECT MAX(ts) AS mx FROM `demo-project.ge_analytics.t1`) b ON TRUE",
            "SELECT * FROM `demo-project.ge_analytics.t1` "
            "FOR SYSTEM_TIME AS OF TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR)",
            "SELECT * FROM `demo-project.ge_analytics.t1` PIVOT(SUM(x), COUNT(y) FOR z IN ('a', 'b'))",
        ]
        for sql in accepted:
            self.assertEqual(analyst.guard_sql(sql, allow, "demo-project"), sql, "must accept: %s" % sql)

        rejected = [
            "SELECT * FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b",
            "SELECT IF(TRUE,(SELECT COUNT(*) FROM `demo-project.ge_analytics.t1` a CROSS JOIN `demo-project.ge_analytics.t1` b),0)",
            "SELECT * FROM `demo-project.ge_analytics.t1` a CROSS JOIN UNNEST(a.x) x CROSS JOIN UNNEST(a.y) y",
            "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 10) SELECT * FROM r",
        ]
        for sql in rejected:
            with self.assertRaises(analyst.GuardError, msg="must reject: %s" % sql):
                analyst.guard_sql(sql, allow, "demo-project")

    def test_g209_analyst_keeps_dataset_when_hub_in_excluded_projects(self):
        settings = support.make_settings(workspace={"project_id": "demo-project", "audit_dataset": "ge_analytics",
                                                    "excluded_projects": ["demo-project"]})
        ctx = support.FakeCtx(settings=settings)
        # Simulate real Ctx.excluded_projects (which never excludes hub).
        ctx.excluded_projects = frozenset()
        self.assertEqual(analyst._excluded_projects(ctx), set())
        al = analyst.allowlist(ctx)
        self.assertIn(("demo-project", "ge_analytics"), al)

        # Even if central_audit_project is listed in excluded_projects, the central audit dataset remains allowed
        # (excluded projects are filtered per row instead of disabling the Analyst completely).
        ctx2 = support.FakeCtx(settings=support.make_settings(
            workspace={"project_id": "demo-project", "audit_dataset": "ge_analytics",
                       "audit_project": "central-audit",
                       "excluded_projects": ["central-audit", "spoke-secret"]}
        ))
        ctx2.central_audit_project = "central-audit"
        ctx2.excluded_projects = frozenset({"central-audit", "spoke-secret"})
        al2 = analyst.allowlist(ctx2)
        self.assertIn(("central-audit", "ge_analytics"), al2)
        self.assertIn(("demo-project", "ge_analytics"), al2)

    def test_g213_legacy_caps_api_v1111_keeps_full_12_months_at_day_grain(self):
        calls = []
        months_12 = ["2026-%02d" % m for m in range(1, 13)]

        class _LegacyV1111Client:
            configured = True

            def get(self, path, params=None, fresh=False):
                calls.append(("get", path, dict(params or {})))
                if path == "/v1/usage/months":
                    raise CapsApiError(404, "not_found", "not found")
                if path == caps_usage.FACTS_PATH and (params or {}).get("granularity") == "month":
                    raise CapsApiError(400, "invalid_argument", "granularity must be hour or day")
                raise AssertionError("unexpected get %s %s" % (path, params))

            def get_all(self, path, params=None, **kw):
                calls.append(("get_all", path, dict(params or {})))
                return CapsReply({
                    "data": [{"bucket_start": "%s-05T00:00:00Z" % ym, "surface": "antigravity", "requests": 5}
                             for ym in months_12],
                    "telemetry": {"telemetry_ok": True, "degraded_sources": []},
                }, False, 0)

        ctx = support.FakeCtx()
        ctx.app.caps_client = _LegacyV1111Client()
        ctx.query = lambda sql, params, mod: []
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 15)), \
                mock.patch.object(activity_months, "_monitoring_months", return_value=set()):
            out = activity_months.discover(ctx)
        self.assertEqual(len(out["antigravity"]), 12)
        self.assertEqual(out["antigravity"], list(reversed(months_12)))
        day_calls = [c for c in calls if c[0] == "get_all" and c[1] == caps_usage.FACTS_PATH]
        self.assertEqual(len(day_calls), 1)
        self.assertEqual(day_calls[0][2].get("granularity"), "day")
        self.assertEqual(day_calls[0][2].get("group_by"), "surface")
        self.assertEqual(day_calls[0][2].get("include"), "none")

    def test_g214_enforcement_status_not_truncated_when_service_accounts_exist(self):
        cap_rows = [
            {"email": "alice@example.com", "status": "active"},
            {"email": "sa-1@demo-project.iam.gserviceaccount.com", "status": "active"},
            {"email": "sa-2@demo-project.iam.gserviceaccount.com", "status": "active"},
            {"email": "sa-3@demo-project.iam.gserviceaccount.com", "status": "active"},
        ]
        client, _ = self._status_client(cap_rows, total=4)
        base = support.make_settings()
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        ctx = support.FakeCtx(settings=mgr.snapshot()[0])
        ctx.app.settings = mgr
        ctx.app.caps_client = client
        with mock.patch.object(caps_governance, "eligible_users",
                               return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}):
            payload, _ = caps_governance.compute_status(ctx, fresh=True)
        self.assertFalse(payload["truncated"])
        self.assertFalse(payload["population"]["truncated"])
        self.assertEqual(payload["total_count"], 1)
        self.assertEqual(payload["totalCount"], 1)
        self.assertEqual(len(payload["users"]), 1)
        self.assertEqual(len(payload["serviceAccounts"]), 3)

    def test_r204_telemetry_routing_omits_mismatched_location_kms_key_on_create_and_patch(self):
        # Exact reproduction of G2I-R2-04: regional Cloud Run KMS_KEY (us-central1) with multi-region US dataset
        # and BIGQUERY_KMS_KEY absent (as deploy.sh and Terraform write it).
        kms_regional = "projects/p/locations/us-central1/keyRings/r/cryptoKeys/k"
        kms_us = "projects/p/locations/us/keyRings/r/cryptoKeys/bq"
        calls = []

        class _Ctx(support.FakeCtx):
            def __init__(self, env, settings=None):
                super().__init__(settings=settings)
                self.app.environ = dict(env)
                self.ds_meta = None

            def rest(self, method, url, json_body=None, **kw):
                calls.append((method, url, dict(json_body) if isinstance(json_body, dict) else json_body))
                if method == "GET":
                    if self.ds_meta is None:
                        raise GcpError("not_found", status=404)
                    return dict(self.ds_meta)
                if method == "POST":
                    self.ds_meta = dict(json_body)
                    return dict(self.ds_meta)
                if method == "PATCH":
                    self.ds_meta.update(json_body)
                    return dict(self.ds_meta)
                raise AssertionError(method)

        # 1. Mismatched KMS_KEY (us-central1) + US dataset -> POST omits CMEK, PATCH updates retention only.
        ctx1 = _Ctx({"KMS_KEY": kms_regional, "DATASET_LOCATION": "US"})
        pol = routing.policy(ctx1.settings)
        created1 = routing.ensure_dataset(ctx1, pol)
        self.assertEqual(created1["location"], "US")
        self.assertNotIn("defaultEncryptionConfiguration", created1)

        # Existing managed US dataset with stale retention gets PATCH with retention ONLY (no mismatched KMS key).
        ctx1.ds_meta = {
            "location": "US",
            "labels": {"managed-by": "ai-control-plane"},
            "defaultPartitionExpirationMs": str(30 * 86400000),
        }
        pol_60 = dict(pol, retentionDays=60)
        calls.clear()
        patched1 = routing.ensure_dataset(ctx1, pol_60)
        patch_calls = [body for m, _u, body in calls if m == "PATCH"]
        self.assertEqual(len(patch_calls), 1)
        self.assertEqual(patch_calls[0], {"defaultPartitionExpirationMs": str(60 * 86400000)})
        self.assertNotIn("defaultEncryptionConfiguration", patched1)

        # 2. Matching KMS_KEY (us-central1) + us-central1 dataset -> POST attaches CMEK.
        ctx2 = _Ctx({"KMS_KEY": kms_regional, "DATASET_LOCATION": "us-central1"})
        created2 = routing.ensure_dataset(ctx2, pol)
        self.assertEqual(created2["location"], "us-central1")
        self.assertEqual(created2["defaultEncryptionConfiguration"], {"kmsKeyName": kms_regional})

        # 3. Explicit BIGQUERY_KMS_KEY (us) takes precedence over workspace.kms_key / KMS_KEY (us-central1) for US.
        s3 = support.make_settings()
        s3.setdefault("workspace", {})["kms_key"] = kms_regional
        ctx3 = _Ctx({"KMS_KEY": kms_regional, "BIGQUERY_KMS_KEY": kms_us, "DATASET_LOCATION": "US"}, settings=s3)
        created3 = routing.ensure_dataset(ctx3, pol)
        self.assertEqual(created3["location"], "US")
        self.assertEqual(created3["defaultEncryptionConfiguration"], {"kmsKeyName": kms_us})

        # 4. #407 shared EU<->europe, US<->us, regional, global & case-insensitive matching via gcp.kms_location_matches:
        kms_europe = "projects/p/locations/europe/keyRings/r/cryptoKeys/eu-k"
        kms_europe_upper = "projects/p/locations/EUROPE/keyRings/r/cryptoKeys/eu-k"
        kms_eu_west1 = "projects/p/locations/europe-west1/keyRings/r/cryptoKeys/reg-k"
        kms_global = "projects/p/locations/global/keyRings/r/cryptoKeys/glob-k"
        kms_seoul = "projects/p/locations/asia-northeast3/keyRings/r/cryptoKeys/kr-k"
        for env, ds_loc, expect_key in (
            ({"BIGQUERY_KMS_KEY": kms_europe, "DATASET_LOCATION": "EU"}, "EU", kms_europe),
            ({"BIGQUERY_KMS_KEY": kms_europe_upper, "DATASET_LOCATION": "eu"}, "eu", kms_europe_upper),
            ({"BIGQUERY_KMS_KEY": kms_us, "DATASET_LOCATION": "us"}, "us", kms_us),
            ({"KMS_KEY": kms_seoul, "DATASET_LOCATION": "ASIA-NORTHEAST3"}, "ASIA-NORTHEAST3", kms_seoul),
            ({"BIGQUERY_KMS_KEY": kms_global, "DATASET_LOCATION": "EU"}, "EU", kms_global),
            ({"KMS_KEY": kms_eu_west1, "DATASET_LOCATION": "EU"}, "EU", None),
            ({"BIGQUERY_KMS_KEY": kms_us, "DATASET_LOCATION": "EU"}, "EU", None),
            ({"BIGQUERY_KMS_KEY": "projects/p/locations/eu/keyRings/r/cryptoKeys/bad", "DATASET_LOCATION": "EU"}, "EU", None),
        ):
            c = _Ctx(env)
            created = routing.ensure_dataset(c, pol)
            self.assertEqual(created["location"], ds_loc)
            if expect_key is not None:
                self.assertEqual(created.get("defaultEncryptionConfiguration"), {"kmsKeyName": expect_key}, env)
            else:
                self.assertNotIn("defaultEncryptionConfiguration", created, env)


class TestWifCaseSensitiveEndToEnd339(unittest.TestCase):
    """End-to-end tests for #339 and #341 across org_model, caps_chargeback, chargeback, caps_requests,
    caps_wtu, and caps_control with two case-distinct WIF subjects plus legacy v2.12.1 and rollback safety."""

    WIF_UPPER = "principal://iam.googleapis.com/locations/global/workforcePools/Corp-Pool/subject/Alice.Cb@Example.com"
    WIF_LOWER = "principal://iam.googleapis.com/locations/global/workforcePools/Corp-Pool/subject/alice.cb@example.com"
    WIF_UPPER_KEY = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/Alice.Cb@Example.com"
    WIF_LOWER_KEY = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/alice.cb@example.com"

    def _admin_ctx(self, app=None, body=None, params=None):
        ctx = support.FakeCtx(body=body or {}, params=params or {})
        ctx.identity = Identity("admin@example.com", "admin", "session", "admin")
        if app is not None:
            ctx.app = app
        return ctx

    def test_339_org_csv_import_editor_and_chargeback_totals_keep_case_distinct_wif_separate(self):
        app = support.FakeCtx().app
        csv_text = (
            "principal,unit_path,cost_center\n"
            + self.WIF_UPPER + ",Company/UnitA,CC-A\n"
            + self.WIF_LOWER + ",Company/UnitB,CC-B\n"
            + "Bob@Example.com,Company/UnitA,CC-A\n"
            + "bob@example.com,Company/UnitA,CC-A\n"
        )
        # Dry run: Google email still deduplicates case-insensitively (1 warning), two WIF cases stay distinct (0 errors).
        dry = org_model.import_csv(self._admin_ctx(app=app, body={"csv": csv_text, "dryRun": True}))
        self.assertTrue(dry["valid"], dry["errors"])
        self.assertEqual(dry["members"], 3)
        self.assertEqual(dry["warningCount"], 1)

        with mock.patch.object(governance, "write_audit", return_value=True):
            applied = org_model.import_csv(self._admin_ctx(app=app, body={"csv": csv_text, "dryRun": False}))
        self.assertTrue(applied["applied"])
        model = org_model.load(self._admin_ctx(app=app))
        u_a = org_model.unit_id("Company/UnitA")
        u_b = org_model.unit_id("Company/UnitB")
        self.assertEqual(set(model.members), {self.WIF_UPPER_KEY, self.WIF_LOWER_KEY, "bob@example.com"})
        self.assertEqual(model.unit_for(self.WIF_UPPER, "proj-x"), (u_a, "member"))
        self.assertEqual(model.unit_for(self.WIF_LOWER, "proj-x"), (u_b, "member"))
        self.assertEqual(model.unit_for("BOB@EXAMPLE.COM", "proj-x"), (u_a, "member"))
        # Third case variant not in exactMembers must NOT match either person.
        other_case = "principal://iam.googleapis.com/locations/global/workforcePools/Corp-Pool/subject/ALICE.CB@Example.com"
        self.assertEqual(model.unit_for(other_case, "proj-x"), (org_model.UNASSIGNED, "unassigned"))

        # Re-importing the exact same CSV produces zero phantom diff (compat mirror is invisible to diff).
        redry = org_model.import_csv(self._admin_ctx(app=app, body={"csv": csv_text, "dryRun": True}))
        self.assertEqual((redry["diff"]["membersAdded"], redry["diff"]["membersRemoved"], redry["diff"]["membersMoved"]),
                         (0, 0, 0))

        # End-to-end caps_chargeback -> chargeback.build -> chargeback.report -> chargeback.close!
        billing_payload = {
            "month": "2026-10",
            "complete": True,
            "currency": "USD",
            "allocation_mode": "credit_share",
            "data": [
                {
                    "email": self.WIF_UPPER_KEY, "raw_principal": self.WIF_UPPER,
                    "requests": 20, "total_tokens": 200, "cost": 20.0, "credit_applied": 0.0, "chargeable": 20.0,
                    "by_model": [{"model": "gemini-4-neon", "surface": "antigravity", "requests": 20,
                                  "total_tokens": 200, "estimated_cost": 20.0}],
                    "projects": [{"project": "proj-x", "requests": 20, "total_tokens": 200,
                                  "cost": 20.0, "credit": 0.0, "chargeable": 20.0}],
                },
                {
                    "email": self.WIF_LOWER_KEY, "raw_principal": self.WIF_LOWER,
                    "requests": 80, "total_tokens": 800, "cost": 80.0, "credit_applied": 0.0, "chargeable": 80.0,
                    "by_model": [{"model": "gemini-4-neon", "surface": "antigravity", "requests": 80,
                                  "total_tokens": 800, "estimated_cost": 80.0}],
                    "projects": [{"project": "proj-x", "requests": 80, "total_tokens": 800,
                                  "cost": 80.0, "credit": 0.0, "chargeable": 80.0}],
                },
                {
                    "email": "Bob@Example.com",
                    "requests": 10, "total_tokens": 100, "cost": 10.0, "credit_applied": 0.0, "chargeable": 10.0,
                    "by_model": [{"model": "gemini-4-neon", "surface": "antigravity", "requests": 10,
                                  "total_tokens": 100, "estimated_cost": 10.0}],
                    "projects": [{"project": "proj-x", "requests": 10, "total_tokens": 100,
                                  "cost": 10.0, "credit": 0.0, "chargeable": 10.0}],
                },
            ],
        }

        class _BillingClient:
            configured = True

            def get_all(self, path, params=None, **kw):
                return CapsReply(billing_payload, False, 0)

            def get(self, path, params=None, **kw):
                if path == caps_governance.POLICY_PATH:
                    return CapsReply({"exclude_included_quota": False}, False, 0)
                raise CapsApiError(404, "not_found", "not found")

        app.caps_client = _BillingClient()
        cb_ctx = self._admin_ctx(app=app, params={"month": "2026-10", "level": "user"})
        with mock.patch.object(governance, "utcnow", return_value=dt.datetime(2026, 11, 15, tzinfo=dt.timezone.utc)), \
                mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            user_rep = chargeback.report(cb_ctx)
            unit_rep = chargeback.report(self._admin_ctx(app=app, params={"month": "2026-10", "level": "unit"}))
            closed = chargeback.close(self._admin_ctx(app=app, body={"month": "2026-10"}))
            closed_rep = chargeback.report(self._admin_ctx(app=app, params={"month": "2026-10", "level": "user"}))

        self.assertEqual(len(user_rep["rows"]), 3)
        self.assertEqual(len({r["uid"] for r in user_rep["rows"]}), 3)
        by_person = {r["person"]: r for r in user_rep["rows"]}
        self.assertEqual(by_person[self.WIF_UPPER_KEY]["total"], 20.0)
        self.assertEqual(by_person[self.WIF_UPPER_KEY]["unitPath"], "Company/UnitA")
        self.assertEqual(by_person[self.WIF_LOWER_KEY]["total"], 80.0)
        self.assertEqual(by_person[self.WIF_LOWER_KEY]["unitPath"], "Company/UnitB")
        self.assertEqual(by_person["bob@example.com"]["total"], 10.0)
        self.assertEqual(by_person["bob@example.com"]["unitPath"], "Company/UnitA")

        by_unit = {r["path"]: r for r in unit_rep["rows"]}
        self.assertEqual(by_unit["Company/UnitA"]["own"]["total"], 30.0)
        self.assertEqual(by_unit["Company/UnitB"]["own"]["total"], 80.0)
        self.assertEqual(by_unit["Company"]["rollup"]["total"], 110.0)
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed_rep["status"], "closed")
        self.assertEqual(len(closed_rep["rows"]), 3)
        self.assertEqual(len({r["uid"] for r in closed_rep["rows"]}), 3)

        # Click-based editor save_model also keeps both case-distinct WIF members and group snapshots intact.
        with mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(org_model, "group_directory",
                                  return_value={"g-wif": {"name": "WIF Group",
                                                          "members": [self.WIF_UPPER_KEY, "bob@example.com"]}}):
            saved = org_model.save_model(self._admin_ctx(app=app, body={
                "units": [{"key": "t1", "name": "UnitA", "parent": None, "costCenter": "CC-A"},
                          {"key": "t2", "name": "UnitB", "parent": None, "costCenter": "CC-B"}],
                "members": {self.WIF_UPPER: "t1", self.WIF_LOWER: "t2", "Bob@Example.com": "t1"},
                "groups": {"g-wif": "t1"},
                "projects": {},
            }))
        self.assertTrue(saved["saved"])
        reloaded = org_model.load(self._admin_ctx(app=app))
        self.assertEqual(set(reloaded.members), {self.WIF_UPPER_KEY, self.WIF_LOWER_KEY, "bob@example.com"})
        self.assertEqual(reloaded.group_members["g-wif"], ("bob@example.com", self.WIF_UPPER_KEY))

    def test_341_legacy_v2121_org_doc_unambiguous_maps_and_ambiguous_skips_with_warning(self):
        # Org document stored by v2.12.1: NO exactMembers / exactGroupMembers, only lower-cased WIF subjects.
        u_sales = org_model.unit_id("Company/Sales")
        u_rnd = org_model.unit_id("Company/RnD")
        u_co = org_model.unit_id("Company")
        wif_grp_upper = "principal://iam.googleapis.com/locations/global/workforcePools/Corp-Pool/subject/Carol.Grp@Example.com"
        wif_grp_lower = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/carol.grp@example.com"
        wif_grp_upper_key = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/Carol.Grp@Example.com"

        legacy_v2121_doc = {
            "version": 1,
            "updatedAt": "2026-10-01T00:00:00Z",
            "updatedBy": "admin@example.com",
            "source": {"kind": "manual"},
            "units": {
                u_co: {"name": "Company", "parent": None, "path": "Company", "costCenter": ""},
                u_sales: {"name": "Sales", "parent": u_co, "path": "Company/Sales", "costCenter": "S-1"},
                u_rnd: {"name": "RnD", "parent": u_co, "path": "Company/RnD", "costCenter": "R-1"},
            },
            "members": {
                self.WIF_LOWER_KEY: u_sales,
                "bob@example.com": u_sales,
            },
            "projects": {},
            "groups": {"g-legacy": u_rnd},
            "groupMembers": {"g-legacy": [wif_grp_lower]},
        }
        app = support.FakeCtx().app
        settings_store.aux_docs(app).mutate(org_model.DOC, lambda d: d.update(legacy_v2121_doc))

        def _row(email, cost):
            return {"email": email, "requests": 10, "tokens": 100, "cost": cost, "credit": 0.0,
                    "chargeable": cost, "byProject": [{"project": "proj-x", "requests": 10, "tokens": 100,
                                                       "cost": cost, "credit": 0.0, "chargeable": cost}]}

        # Case A: UNAMBIGUOUS — only real mixed-case Alice.Cb and Carol.Grp exist -> STILL mapped cleanly, 0 warnings!
        report_unambig = {
            "month": "2026-10", "currency": "USD", "complete": True, "usageSource": "caps_api",
            "users": [_row(self.WIF_UPPER_KEY, 40.0), _row(wif_grp_upper_key, 15.0), _row("bob@example.com", 5.0)],
        }
        ctx_a = self._admin_ctx(app=app)
        with mock.patch.object(chargeback, "_billing_report", return_value=report_unambig), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            built_a = chargeback.build(ctx_a, "2026-10")
        by_a = {r["person"]: r for r in built_a["users"]}
        self.assertEqual((by_a[self.WIF_UPPER_KEY]["unitId"], by_a[self.WIF_UPPER_KEY]["via"]), (u_sales, "member"))
        self.assertEqual((by_a[wif_grp_upper_key]["unitId"], by_a[wif_grp_upper_key]["via"]), (u_rnd, "group"))
        self.assertEqual((by_a["bob@example.com"]["unitId"], by_a["bob@example.com"]["via"]), (u_sales, "member"))
        self.assertEqual([w for w in ctx_a.warnings if w.get("code") == "ambiguous_legacy_workforce_members"], [])

        # Case B: AMBIGUOUS — BOTH Alice.Cb and alice.cb (and BOTH Carol.Grp and carol.grp) exist!
        # NEITHER person may be mapped via the ambiguous legacy v2.12.1 entry, and a warning MUST be shown!
        report_ambig = {
            "month": "2026-10", "currency": "USD", "complete": True, "usageSource": "caps_api",
            "users": [
                _row(self.WIF_UPPER_KEY, 40.0),
                _row(self.WIF_LOWER_KEY, 60.0),
                _row(wif_grp_upper_key, 15.0),
                _row(wif_grp_lower, 25.0),
                _row("bob@example.com", 5.0),
            ],
        }
        ctx_b = self._admin_ctx(app=app)
        with mock.patch.object(chargeback, "_billing_report", return_value=report_ambig), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            built_b = chargeback.build(ctx_b, "2026-10")
        by_b = {r["person"]: r for r in built_b["users"]}
        self.assertEqual((by_b[self.WIF_UPPER_KEY]["unitId"], by_b[self.WIF_UPPER_KEY]["via"]),
                         (org_model.UNASSIGNED, "unassigned"))
        self.assertEqual((by_b[self.WIF_LOWER_KEY]["unitId"], by_b[self.WIF_LOWER_KEY]["via"]),
                         (org_model.UNASSIGNED, "unassigned"))
        self.assertEqual((by_b[wif_grp_upper_key]["unitId"], by_b[wif_grp_upper_key]["via"]),
                         (org_model.UNASSIGNED, "unassigned"))
        self.assertEqual((by_b[wif_grp_lower]["unitId"], by_b[wif_grp_lower]["via"]),
                         (org_model.UNASSIGNED, "unassigned"))
        self.assertEqual((by_b["bob@example.com"]["unitId"], by_b["bob@example.com"]["via"]), (u_sales, "member"))
        warns_b = [w for w in ctx_b.warnings if w.get("code") == "ambiguous_legacy_workforce_members"]
        self.assertEqual(len(warns_b), 1)
        self.assertIn("2", warns_b[0]["message"])

        # Editor endpoint ALSO warns the admin when live people collide with a legacy v2.12.1 org_model entry.
        ctx_ed = self._admin_ctx(app=app)
        with mock.patch.object(org_model, "_known_people", return_value=[self.WIF_UPPER, self.WIF_LOWER]), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            org_model.editor(ctx_ed)
        warns_ed = [w for w in ctx_ed.warnings if w.get("code") == "ambiguous_legacy_workforce_members"]
        self.assertEqual(len(warns_ed), 1)

    def test_341_rollback_v2121_reads_newly_written_org_documents(self):
        # Emulate exact v2.12.1 _read_members / _read_group_members filter (identity.is_person_key strict check).
        def _v2121_read_members(doc):
            units = doc.get("units") or {}
            return {k: u for k, u in (doc.get("members") or {}).items()
                    if isinstance(u, str) and u in units and isinstance(k, str)
                    and len(k) <= org_model.MAX_PRINCIPAL and identity.is_person_key(k)}

        def _v2121_read_group_members(doc):
            groups = doc.get("groups") or {}
            out = {}
            for gid, people in (doc.get("groupMembers") or {}).items():
                if gid in groups and isinstance(people, list):
                    out[gid] = tuple(sorted({p for p in people
                                             if isinstance(p, str) and len(p) <= org_model.MAX_PRINCIPAL
                                             and identity.is_person_key(p)}))
            return out

        # 1. CSV import with single mixed-case WIF user + Google email -> v2.12.1 reads BOTH with zero data loss!
        app1 = support.FakeCtx().app
        csv_single = (
            "principal,unit_path,cost_center\n"
            + self.WIF_UPPER + ",Company/Sales,S-1\n"
            + "Bob@Example.com,Company/Sales,S-1\n"
        )
        with mock.patch.object(governance, "write_audit", return_value=True):
            org_model.import_csv(self._admin_ctx(app=app1, body={"csv": csv_single, "dryRun": False}))
        doc1, _ = settings_store.aux_docs(app1).load(org_model.DOC)
        u_sales = org_model.unit_id("Company/Sales")
        self.assertTrue(all(identity.is_person_key(k) for k in doc1["members"]))
        self.assertEqual(_v2121_read_members(doc1), {self.WIF_LOWER_KEY: u_sales, "bob@example.com": u_sales})
        self.assertEqual(doc1["exactMembers"], {self.WIF_UPPER_KEY: u_sales})

        # 2. Editor save_model with mixed-case WIF member + mixed-case WIF group snapshot -> v2.12.1 reads both!
        app2 = support.FakeCtx().app
        with mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(org_model, "group_directory",
                                  return_value={"eng": {"name": "Eng", "members": [self.WIF_UPPER_KEY, "bob@example.com"]}}):
            org_model.save_model(self._admin_ctx(app=app2, body={
                "units": [{"key": "t1", "name": "Sales", "parent": None, "costCenter": "S-1"}],
                "members": {self.WIF_UPPER: "t1", "Bob@Example.com": "t1"},
                "groups": {"eng": "t1"},
                "projects": {},
            }))
        doc2, _ = settings_store.aux_docs(app2).load(org_model.DOC)
        u_s2 = org_model.unit_id("Sales")
        self.assertEqual(_v2121_read_members(doc2), {self.WIF_LOWER_KEY: u_s2, "bob@example.com": u_s2})
        self.assertEqual(_v2121_read_group_members(doc2), {"eng": ("bob@example.com", self.WIF_LOWER_KEY)})
        self.assertEqual(doc2["exactGroupMembers"], {"eng": [self.WIF_UPPER_KEY]})

        # 3. Conflicting case-distinct WIF users mapped to different units -> v2.12.1 reads cleanly without mis-billing!
        app3 = support.FakeCtx().app
        csv_conflict = (
            "principal,unit_path,cost_center\n"
            + self.WIF_UPPER + ",Company/UnitA,CC-A\n"
            + self.WIF_LOWER + ",Company/UnitB,CC-B\n"
            + "Bob@Example.com,Company/UnitA,CC-A\n"
        )
        with mock.patch.object(governance, "write_audit", return_value=True):
            org_model.import_csv(self._admin_ctx(app=app3, body={"csv": csv_conflict, "dryRun": False}))
        doc3, _ = settings_store.aux_docs(app3).load(org_model.DOC)
        u_a3 = org_model.unit_id("Company/UnitA")
        u_b3 = org_model.unit_id("Company/UnitB")
        self.assertEqual(_v2121_read_members(doc3), {"bob@example.com": u_a3})
        self.assertEqual(doc3["exactMembers"], {self.WIF_UPPER_KEY: u_a3, self.WIF_LOWER_KEY: u_b3})

    def test_339_cap_requests_list_and_approve_reach_right_wif_person(self):
        long_wif = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/" + ("A" * 340)
        seen_gets = []
        seen_writes = []

        class _ReqClient:
            configured = True

            def invalidate(self, _p=None):
                pass

            def get(self, path, params=None, fresh=False):
                seen_gets.append((path, dict(params or {})))
                return CapsReply({
                    "open_count": 2,
                    "has_more": False,
                    "data": [
                        {"id": "req_upper", "email": TestWifCaseSensitiveEndToEnd339.WIF_UPPER,
                         "status": "open", "requested": {"cost_cap": 200}},
                        {"id": "req_lower", "email": TestWifCaseSensitiveEndToEnd339.WIF_LOWER,
                         "status": "open", "requested": {"cost_cap": 150}},
                    ],
                }, False, 0)

            def write_ex(self, method, path, body=None, headers=None):
                seen_writes.append((method, path, dict(body or {})))
                return {
                    "id": "req_upper",
                    "email": TestWifCaseSensitiveEndToEnd339.WIF_UPPER,
                    "status": "approved",
                    "requested": {"cost_cap": 200},
                    "approved": {"cost_cap": 200},
                    "duration": "period_end",
                }, "req-id-1"

        ctx_list = self._admin_ctx(params={"status": "open", "email": self.WIF_UPPER})
        ctx_list.app.caps_client = _ReqClient()
        with mock.patch.object(caps_identity, "features",
                               return_value={"known": True, "capabilities": [caps_identity.CAP_REQUESTS]}):
            listed = caps_requests.list_requests(ctx_list)
            # Also verify long >320 char WIF filter is accepted and preserved, while Google email lowercases.
            caps_requests.list_requests(self._admin_ctx(app=ctx_list.app, params={"status": "open", "email": long_wif}))
            caps_requests.list_requests(
                self._admin_ctx(app=ctx_list.app, params={"status": "open", "email": "Bob@Example.com"})
            )

        self.assertEqual(seen_gets[0][1]["email"], caps_governance.preserve_principal(self.WIF_UPPER))
        self.assertEqual(seen_gets[1][1]["email"], long_wif)
        self.assertEqual(seen_gets[2][1]["email"], "bob@example.com")
        self.assertEqual(len(listed["items"]), 2)
        self.assertEqual(len({it["uid"] for it in listed["items"]}), 2)
        self.assertEqual(listed["items"][0]["email"], caps_governance.preserve_principal(self.WIF_UPPER))
        self.assertEqual(listed["items"][1]["email"], caps_governance.preserve_principal(self.WIF_LOWER))

        audits = []
        ctx_app = self._admin_ctx(app=ctx_list.app, body={"id": "req_upper", "approved": {"costCap": 200},
                                                          "duration": "period_end"})
        with mock.patch.object(caps_identity, "features",
                               return_value={"known": True, "capabilities": [caps_identity.CAP_REQUESTS]}), \
                mock.patch.object(governance, "write_audit",
                                  side_effect=lambda _c, ev, pl: audits.append((ev, pl)) or True):
            approved = caps_requests.approve(ctx_app)
        self.assertEqual(approved["request"]["email"], caps_governance.preserve_principal(self.WIF_UPPER))
        self.assertEqual(audits[-1][1]["target"], caps_governance.preserve_principal(self.WIF_UPPER))

    def test_339_wtu_quota_status_and_caps_control_keep_case_distinct_wif_separate(self):
        # 1. WTU quota_status preserves case-distinct WIF subjects on wire while lower-casing Google emails.
        seen_paths = []

        class _WtuClient:
            configured = True

            @staticmethod
            def quote(v):
                return caps_client.CapsClient.quote(v)

            def get(self, path, params=None, fresh=False):
                seen_paths.append(path)
                return CapsReply({"email": path, "remaining_pct": 80}, False, 0)

        app = support.FakeCtx().app
        app.caps_client = _WtuClient()
        caps_wtu.quota_status(self._admin_ctx(app=app, params={"email": self.WIF_UPPER}))
        caps_wtu.quota_status(self._admin_ctx(app=app, params={"email": self.WIF_LOWER}))
        caps_wtu.quota_status(self._admin_ctx(app=app, params={"email": "Bob@Example.com"}))
        self.assertNotEqual(seen_paths[0], seen_paths[1])
        self.assertIn("Alice.Cb%40Example.com", seen_paths[0])
        self.assertIn("alice.cb%40example.com", seen_paths[1])
        self.assertIn("bob%40example.com", seen_paths[2])

        # 2. caps_control trends keep case-distinct WIF users as 2 separate series with exact totals.
        facts = [
            {"bucket_start": "2026-10-05T10:00:00Z", "project": "proj-x", "model": "gemini-4-neon",
             "email": self.WIF_UPPER_KEY, "raw_principal": self.WIF_UPPER,
             "requests": 10, "total_tokens": 100, "estimated_cost": 25.0},
            {"bucket_start": "2026-10-05T10:00:00Z", "project": "proj-x", "model": "gemini-4-neon",
             "email": self.WIF_LOWER_KEY, "raw_principal": self.WIF_LOWER,
             "requests": 30, "total_tokens": 300, "estimated_cost": 75.0},
        ]
        trends = caps_control._build_governance_trends(
            facts, dt.date(2026, 10, 1), dt.date(2026, 10, 10), dt.timezone.utc, granularity="day"
        )
        self.assertEqual(trends["counts"]["users"], 2)
        by_u = {s["key"]: s["totalCost"] for s in trends["byUser"]}
        self.assertEqual(by_u[self.WIF_UPPER_KEY], 25.0)
        self.assertEqual(by_u[self.WIF_LOWER_KEY], 75.0)

        # 3. caps_control project drilldown & exemptIdentities keep Alice.Cb and alice.cb separate with distinct UIDs,
        # and match groups even across workforcePools vs workforcepools prefix spelling!
        drill_entry = {
            "tokens": 400, "requests": 40, "cost": 100.0, "models": {}, "meters": [],
            "users": {
                caps_governance.preserve_principal(self.WIF_UPPER): {
                    "tokens": 100, "requests": 10, "cost": 25.0, "models": {}, "meters": [],
                },
                caps_governance.preserve_principal(self.WIF_LOWER): {
                    "tokens": 300, "requests": 30, "cost": 75.0, "models": {}, "meters": [],
                },
            },
        }
        g_upper = {"id": "g-upper", "name": "Upper Team", "effectiveMembers": [self.WIF_UPPER_KEY], "iamProjects": []}
        g_lower = {"id": "g-lower", "name": "Lower Team", "effectiveMembers": [self.WIF_LOWER_KEY], "iamProjects": []}
        user_groups_map = {self.WIF_UPPER_KEY: [g_upper], self.WIF_LOWER_KEY: [g_lower]}
        drill = caps_control._build_project_drilldown("proj-x", drill_entry, [g_upper, g_lower], user_groups_map)
        self.assertEqual(len(drill["users"]), 2)
        self.assertEqual(len({u["uid"] for u in drill["users"]}), 2)
        by_du = {caps_governance.case_safe_person_key(u["email"]): u for u in drill["users"]}
        self.assertEqual(by_du[self.WIF_UPPER_KEY]["groupIds"], ["g-upper"])
        self.assertEqual(by_du[self.WIF_LOWER_KEY]["groupIds"], ["g-lower"])
        by_dg = {g["groupId"]: g for g in drill["groups"]}
        self.assertEqual(by_dg["g-upper"]["spent"], 25.0)
        self.assertEqual(by_dg["g-lower"]["spent"], 75.0)

        proj_row = caps_control._project_cap_row(
            "proj-x",
            {"exempt_identities": [
                {"email": self.WIF_UPPER, "reason": "admin", "current_spend": 25.0},
                {"email": self.WIF_LOWER, "reason": "admin", "current_spend": 75.0},
            ]},
            "proj-x",
            drilldown=drill,
        )
        self.assertEqual(len(proj_row["exemptIdentities"]), 2)
        self.assertEqual(len({e["uid"] for e in proj_row["exemptIdentities"]}), 2)

    def test_g2b4_02_03_full_roundtrip_v2121_editor_rename_save_both_caps_and_rollback(self):
        # Full #376 round trip:
        #   v2.12.1 org document -> editor open -> rename unit -> save -> chargeback (Caps v1.12.0 & Caps v1.11.1) -> rollback
        u_co = org_model.unit_id("Company")
        u_sales = org_model.unit_id("Company/Sales")
        u_rnd = org_model.unit_id("Company/RnD")
        wif_grp_upper = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/Carol.Grp@Example.com"
        wif_grp_lower = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/carol.grp@example.com"

        legacy_doc = {
            "version": 1,
            "updatedAt": "2026-10-01T00:00:00Z",
            "updatedBy": "admin@example.com",
            "source": {"kind": "manual"},
            "units": {
                u_co: {"name": "Company", "parent": None, "path": "Company", "costCenter": ""},
                u_sales: {"name": "Sales", "parent": u_co, "path": "Company/Sales", "costCenter": "S-1"},
                u_rnd: {"name": "RnD", "parent": u_co, "path": "Company/RnD", "costCenter": "R-1"},
            },
            "members": {self.WIF_LOWER_KEY: u_sales, "bob@example.com": u_sales},
            "projects": {},
            "groups": {"g-leg": u_rnd},
            "groupMembers": {"g-leg": [wif_grp_lower]},
        }
        app = support.FakeCtx().app
        settings_store.aux_docs(app).mutate(org_model.DOC, lambda d: d.update(legacy_doc))

        # 1. Open editor, rename Sales -> Enterprise Sales, post back exact editor members/groups, save!
        with mock.patch.object(org_model, "_known_people", return_value=[]), \
                mock.patch.object(org_model, "group_directory", return_value=None), \
                mock.patch.object(governance, "write_audit", return_value=True):
            ed = org_model.editor(self._admin_ctx(app=app))
            renamed_units = [
                dict(u, key=u["id"], name="Enterprise Sales" if u["id"] == u_sales else u["name"])
                for u in ed["units"]
            ]
            saved = org_model.save_model(self._admin_ctx(app=app, body={
                "units": renamed_units,
                "members": ed["members"],
                "groups": ed["groups"],
                "projects": ed["projects"],
                "expectVersion": ed["version"],
            }))
        self.assertTrue(saved["saved"])
        reloaded = org_model.load(self._admin_ctx(app=app))
        self.assertIn(self.WIF_LOWER_KEY, reloaded.legacy_wif_members)
        self.assertIn(wif_grp_lower, reloaded.legacy_wif_group_members.get("g-leg", frozenset()))

        def _row(email, cost):
            return {"email": email, "requests": 10, "tokens": 100, "cost": cost, "credit": 0.0,
                    "chargeable": cost, "byProject": [{"project": "proj-x", "requests": 10, "tokens": 100,
                                                       "cost": cost, "credit": 0.0, "chargeable": cost}]}

        # 2. Chargeback with Caps v1.12.0 (mixed-case Alice.Cb & Carol.Grp) -> MUST still map to renamed unit!
        rep_v112 = {"month": "2026-10", "currency": "USD", "complete": True, "usageSource": "caps_api",
                    "users": [_row(self.WIF_UPPER_KEY, 40.0), _row(wif_grp_upper, 20.0), _row("bob@example.com", 10.0)]}
        ctx_112 = self._admin_ctx(app=app)
        with mock.patch.object(chargeback, "_billing_report", return_value=rep_v112), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            b112 = chargeback.build(ctx_112, "2026-10")
        by_112 = {r["person"]: r for r in b112["users"]}
        self.assertEqual((by_112[self.WIF_UPPER_KEY]["unitId"], by_112[self.WIF_UPPER_KEY]["unitPath"],
                          by_112[self.WIF_UPPER_KEY]["via"]), (u_sales, "Company/Enterprise Sales", "member"))
        self.assertEqual((by_112[wif_grp_upper]["unitId"], by_112[wif_grp_upper]["via"]), (u_rnd, "group"))
        self.assertEqual(by_112["bob@example.com"]["unitId"], u_sales)

        # 3. Chargeback with Caps v1.11.1 (lower-cased usage alice.cb & carol.grp) -> MUST also map cleanly!
        rep_v111 = {"month": "2026-10", "currency": "USD", "complete": True, "usageSource": "caps_api",
                    "users": [_row(self.WIF_LOWER_KEY, 40.0), _row(wif_grp_lower, 20.0), _row("bob@example.com", 10.0)]}
        ctx_111 = self._admin_ctx(app=app)
        with mock.patch.object(chargeback, "_billing_report", return_value=rep_v111), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            b111 = chargeback.build(ctx_111, "2026-10")
        by_111 = {r["person"]: r for r in b111["users"]}
        self.assertEqual((by_111[self.WIF_LOWER_KEY]["unitId"], by_111[self.WIF_LOWER_KEY]["via"]), (u_sales, "member"))
        self.assertEqual((by_111[wif_grp_lower]["unitId"], by_111[wif_grp_lower]["via"]), (u_rnd, "group"))

        # 4. Rollback safety: saved doc has 100% v2.12.1-valid identity.is_person_key entries in members & groupMembers!
        saved_doc, _ = settings_store.aux_docs(app).load(org_model.DOC)
        self.assertTrue(all(identity.is_person_key(k) for k in saved_doc["members"]))
        self.assertEqual(saved_doc["members"][self.WIF_LOWER_KEY], u_sales)
        self.assertEqual(saved_doc["groupMembers"]["g-leg"], [wif_grp_lower])

        # 5. G2B4-03: NEW org doc with exact mixed-case Alice.Cb + live mixed-case group Carol.Grp under Caps v1.11.1!
        app2 = support.FakeCtx().app
        with mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(org_model, "group_directory",
                                  return_value={"g-live": {"name": "Live", "members": [wif_grp_upper]}}):
            org_model.save_model(self._admin_ctx(app=app2, body={
                "units": [{"key": "a", "name": "UnitA", "parent": None, "costCenter": "A"},
                          {"key": "b", "name": "UnitB", "parent": None, "costCenter": "B"}],
                "members": {self.WIF_UPPER: "a"},
                "groups": {"g-live": "b"},
                "projects": {},
            }))
        ua = org_model.unit_id("UnitA")
        ub = org_model.unit_id("UnitB")
        # Caps v1.11.1 sends lower-cased alice.cb & carol.grp -> matches unambiguous exact Alice.Cb & Carol.Grp!
        ctx_new_111 = self._admin_ctx(app=app2)
        with mock.patch.object(chargeback, "_billing_report", return_value=rep_v111), \
                mock.patch.object(org_model, "group_directory",
                                  return_value={"g-live": {"name": "Live", "members": [wif_grp_upper]}}):
            bn = chargeback.build(ctx_new_111, "2026-10")
        by_bn = {r["person"]: r for r in bn["users"]}
        self.assertEqual((by_bn[self.WIF_LOWER_KEY]["unitId"], by_bn[self.WIF_LOWER_KEY]["via"]), (ua, "member"))
        self.assertEqual((by_bn[wif_grp_lower]["unitId"], by_bn[wif_grp_lower]["via"]), (ub, "group"))

        # Colliding Caps v1.12.0 usage (BOTH Alice.Cb AND alice.cb) -> alice.cb MUST NOT steal Alice.Cb's unit!
        rep_col = {"month": "2026-10", "currency": "USD", "complete": True, "usageSource": "caps_api",
                   "users": [_row(self.WIF_UPPER_KEY, 40.0), _row(self.WIF_LOWER_KEY, 60.0)]}
        ctx_col = self._admin_ctx(app=app2)
        with mock.patch.object(chargeback, "_billing_report", return_value=rep_col), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            bc = chargeback.build(ctx_col, "2026-10")
        by_bc = {r["person"]: r for r in bc["users"]}
        self.assertEqual((by_bc[self.WIF_UPPER_KEY]["unitId"], by_bc[self.WIF_UPPER_KEY]["via"]), (ua, "member"))
        self.assertEqual((by_bc[self.WIF_LOWER_KEY]["unitId"], by_bc[self.WIF_LOWER_KEY]["via"]),
                         (org_model.UNASSIGNED, "unassigned"))

    def test_g2b5_01_02_single_store_removes_mixed_case_wif_rules_and_warns_on_collision(self):
        # G2B5-01 & G2B5-02: Single store (settings.json, zero caps_wif_exceptions aux doc).
        # 1. Mixed-case WIF user Alice.Cb: allow, unblock_all, and bulk clear_rule ALL remove rules cleanly!
        now = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)
        base = support.make_settings()
        base["governance"]["antigravity"]["cap_model"] = governance.CREDIT_MODEL
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        app = support.FakeCtx(settings=mgr.snapshot()[0]).app
        app.settings = mgr

        cap_upper = {
            "email": self.WIF_UPPER_KEY, "raw_principal": self.WIF_UPPER, "status": "blocked",
            "block_source": "manual", "restore_at": None,
            "usage": {"requests": 5, "total_tokens": 500, "estimated_cost": 15.0},
            "limit": {}, "rule": {"type": "block", "note": "Blocked"},
        }
        cap_lower = {
            "email": self.WIF_LOWER_KEY, "raw_principal": self.WIF_LOWER, "status": "active",
            "usage": {"requests": 5, "total_tokens": 500, "estimated_cost": 15.0},
            "limit": {}, "rule": None,
        }

        class _SingleStoreClient:
            configured = True
            base_url = "https://caps.example.invalid"

            def __init__(self, caps_list):
                self.caps_list = caps_list

            def invalidate(self, _p=None):
                pass

            def run_parallel(self, tasks):
                out = {}
                for k, fn in tasks.items():
                    try:
                        out[k] = (True, fn())
                    except Exception as e:
                        out[k] = (False, e)
                return out

            def get(self, path, params=None, fresh=False):
                if path == caps_governance.POLICY_PATH:
                    return CapsReply({"period": "monthly", "enforcement_mode": "manual",
                                      "enforcement_backend": "iam_deny", "currency": "USD",
                                      "metered_surfaces": ["antigravity"]}, False, 0)
                if path == caps_governance.HEALTH_PATH:
                    return CapsReply({"status": "ok", "version": "1.12.0", "capabilities": []}, False, 0)
                if path == caps_usage.PRICING_PATH:
                    return CapsReply({"currency": "USD", "models": []}, False, 0)
                if path.startswith("/v1/caps/users/"):
                    subj = (params or {}).get("subject") or ""
                    if subj:
                        for row in self.caps_list:
                            if identity.case_safe_key(row.get("raw_principal") or row.get("email") or "") == identity.case_safe_key(subj):
                                return CapsReply(dict(row), False, 0)
                        raise CapsApiError(404, "not_found", "not found")
                    return CapsReply(dict(self.caps_list[0]), False, 0)
                raise CapsApiError(404, "not_found", "not found")

            def get_all(self, path, params=None, **kw):
                if path == caps_governance.USERS_PATH:
                    return CapsReply({"data": list(self.caps_list), "total": len(self.caps_list), "has_more": False,
                                      "window": {"start": "2026-10-01T00:00:00Z", "end": "2026-11-01T00:00:00Z",
                                                 "next_reset": "2026-11-01T00:00:00Z"}}, False, 0)
                return CapsReply({"data": [], "has_more": False}, False, 0)

            def write_ex(self, method, path, body=None, **kw):
                if path == caps_governance.USERS_BATCH_PATH:
                    items = (body or {}).get("items") or []
                    return {"object": "user_cap_batch", "results": [
                        {"index": i, "email": it["email"], "action": it["action"], "status": "skipped",
                         "message": "No individual cap rule found."} for i, it in enumerate(items)
                    ]}, "req-batch"
                return {"ok": True}, "req-ok"

        app.caps_client = _SingleStoreClient([cap_upper])
        self.assertFalse(hasattr(caps_governance, "WIF_MIRROR_DOC"))

        def _gov_excs():
            return list(governance.governance_state(self._admin_ctx(app=app)).get("exceptions") or [])

        # Case 1: Block Alice.Cb -> user_action("allow") removes block rule from settings.json!
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=now), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "eligible_users",
                                  return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}), \
                mock.patch.object(caps_governance.governance, "license_credits", return_value={}):
            caps_governance.exception_save(self._admin_ctx(app=app, body={
                "email": self.WIF_UPPER, "type": "block", "scope": "permanent", "note": "Blocked",
            }))
            self.assertEqual(len(_gov_excs()), 1)
            st_payload, _ = caps_governance.compute_status(self._admin_ctx(app=app), fresh=True)
            alice_uid = st_payload["users"][0]["uid"]
            caps_governance.user_action(self._admin_ctx(app=app, body={"uid": alice_uid, "action": "allow"}))
            self.assertEqual(_gov_excs(), [])

            # Case 2: Block Alice.Cb -> access_action("unblock_all") removes block rule from settings.json!
            caps_governance.exception_save(self._admin_ctx(app=app, body={
                "email": self.WIF_UPPER, "type": "block", "scope": "permanent", "note": "Blocked again",
            }))
            self.assertEqual(len(_gov_excs()), 1)
            caps_governance.access_action(self._admin_ctx(app=app), "unblock_all", email=self.WIF_UPPER)
            self.assertEqual(_gov_excs(), [])

            # Case 3: Credit-only limit on Alice.Cb -> bulk clear_rule removes rule from settings.json!
            caps_governance.exception_save(self._admin_ctx(app=app, body={
                "email": self.WIF_UPPER, "type": "limit", "scope": "permanent",
                "paidBudget": 100.0, "creditMonth": 20.0, "note": "Credit cap",
            }))
            self.assertEqual(len(_gov_excs()), 1)
            # Single-store consistency: mutating paidBudget in settings.json (100 -> 500) is seen immediately!
            governance.mutate_state(self._admin_ctx(app=app),
                                    lambda st: st["exceptions"][0].update({"paidBudget": 500.0}))
            self.assertEqual(caps_governance.exception_of(self.WIF_UPPER, None, caps_governance._mirror(self._admin_ctx(app=app), now))["paidBudget"], 500.0)
            bulk_ctx = self._admin_ctx(app=app, body={"action": "clear_rule", "emails": [self.WIF_UPPER]})
            fake_int = {"readable": True, "capsRows": {}, "capsServiceRows": {}, "mode": "manual",
                        "nextReset": None, "periodEnd": None, "rawPrincipals": {self.WIF_LOWER_KEY: self.WIF_UPPER}}
            with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_int)):
                out_bulk = caps_groups.bulk_user_action(bulk_ctx)
            self.assertEqual(out_bulk["results"][0]["status"], "applied")
            self.assertEqual(_gov_excs(), [])

        # Case 4: Saving credit terms when BOTH Alice.Cb and alice.cb exist stores TWO isolated tagged entries
        # in the single settings.json store (no wif_case_collision_credit_terms warning, zero cross-twin bleed).
        app.caps_client = _SingleStoreClient([dict(cap_upper, status="active", rule=None), cap_lower])
        ctx_warn = self._admin_ctx(app=app, body={
            "email": self.WIF_UPPER, "type": "limit", "scope": "permanent",
            "paidBudget": 100.0, "creditMonth": 20.0, "note": "Colliding credit",
        })
        ctx_low = self._admin_ctx(app=app, body={
            "email": self.WIF_LOWER, "type": "limit", "scope": "permanent",
            "paidBudget": 40.0, "creditMonth": 8.0, "note": "Lower credit",
        })
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=now), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True):
            caps_governance.exception_save(ctx_warn)
            caps_governance.exception_save(ctx_low)
        self.assertEqual([w for w in ctx_warn.warnings if w.get("code") == "wif_case_collision_credit_terms"], [])
        self.assertEqual(len(_gov_excs()), 2)
        by_raw = {e.get("rawPrincipal"): e["paidBudget"] for e in _gov_excs()}
        self.assertEqual(by_raw, {
            identity.deny_principal(self.WIF_UPPER): 100.0,
            identity.deny_principal(self.WIF_LOWER): 40.0,
        })
        # Also confirm ANALYST_JOB_TIMEOUT_MS is completely removed from analyst.py (G2B5-03).
        with open(analyst.__file__, encoding="utf-8") as fh:
            self.assertNotIn("ANALYST_JOB_TIMEOUT_MS", fh.read())


if __name__ == "__main__":
    unittest.main()
