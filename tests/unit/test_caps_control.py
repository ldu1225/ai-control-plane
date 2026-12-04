"""Unit tests for Project Spend Caps and Model Control BFF routes (services/caps_control.py)."""

from __future__ import annotations

import datetime as dt
import json
import unittest
from unittest import mock

import support

from controlplane import app as app_mod
from controlplane.caps_client import CapsApiError, CapsReply
from controlplane.httpkit import ApiError
from controlplane.services import caps_control, caps_governance, governance


class _StubCapsClient:
    """In-memory CapsClient stand-in for deterministic unit tests."""

    def __init__(self, responses=None, write_responses=None):
        self.configured = True
        self.responses = dict(responses or {})
        self.write_responses = dict(write_responses or {})
        self.get_calls = []
        self.write_calls = []
        self.invalidations = 0
        self._written_recently = False

    def written_within(self, _seconds):
        return self._written_recently

    def invalidate(self, _prefix=None):
        self.invalidations += 1

    def get(self, path, params=None, fresh=False):
        self.get_calls.append((path, params, fresh))
        val = self.responses.get(path)
        if callable(val):
            val = val(path, params, fresh)
        if isinstance(val, Exception):
            raise val
        if isinstance(val, CapsReply):
            return val
        return CapsReply(val if val is not None else {}, False, 0)

    def get_all(self, path, params=None, data_key="data", max_pages=20, fresh=False):  # pylint: disable=unused-argument
        return self.get(path, params=params, fresh=fresh)

    def write_ex(self, method, path, body=None, headers=None):  # pylint: disable=unused-argument
        self.write_calls.append((method, path, body))
        self._written_recently = True
        self.invalidate()
        val = self.write_responses.get((method, path))
        if val is None:
            val = self.write_responses.get(path)
        if callable(val):
            val = val(method, path, body)
        if isinstance(val, Exception):
            raise val
        return (val if isinstance(val, dict) else {}), "req-test-123"

    def run_parallel(self, tasks, max_workers=6):  # pylint: disable=unused-argument
        out = {}
        for name, fn in tasks.items():
            try:
                out[name] = (True, fn())
            except Exception as err:  # pylint: disable=broad-except
                out[name] = (False, err)
        return out


def _make_ctx(client, body=None, params=None):
    ctx = support.FakeCtx(body=body or {}, params=params or {})
    ctx.app.caps_client = client
    ctx.audit_entries = []

    def _rest(method, url, json_body=None, **_kwargs):
        if method == "POST" and url.endswith("/entries:write"):
            ctx.audit_entries.append(json_body)
            return {}
        raise AssertionError("unexpected REST call %s %s" % (method, url))

    ctx.rest = _rest
    return ctx


class RouteRegistrationTest(unittest.TestCase):
    def test_all_eight_routes_registered_with_expected_options(self):
        expected = [
            ("GET", "/api/v1/governance/antigravity/project-caps", {
                "module": "antigravity",
                "cache": True,
                "ttl": 30,
                "mask": {"nulls": ("budget", "etag")},
                "viewer_view": caps_control.project_caps_viewer_view,
            }),
            ("POST", "/api/v1/governance/antigravity/project-caps", {"module": "antigravity", "admin": True, "rate": "governance"}),
            ("POST", "/api/v1/governance/antigravity/project-caps/delete", {"module": "antigravity", "admin": True, "rate": "governance"}),
            ("POST", "/api/v1/governance/antigravity/project-caps/lift", {"module": "antigravity", "admin": True, "rate": "governance"}),
        ]
        for method, path, opts in expected:
            self.assertIn((method, path), app_mod.ROUTER.routes, "Missing route %s %s" % (method, path))
            fn, route_opts = app_mod.ROUTER.routes[(method, path)]
            self.assertTrue(hasattr(fn, "caps"), "Route %s %s must be wrapped with _CAPS" % (method, path))
            for key, val in opts.items():
                self.assertEqual(route_opts.get(key), val, "Route %s %s option %s mismatch" % (method, path, key))

        retired_model_routes = [
            ("GET", "/api/v1/governance/antigravity/model-control"),
            ("POST", "/api/v1/governance/antigravity/model-rules/group"),
            ("POST", "/api/v1/governance/antigravity/model-rules/default"),
            ("POST", "/api/v1/governance/antigravity/model-rules/evaluate"),
        ]
        for method, path in retired_model_routes:
            self.assertIn((method, path), app_mod.ROUTER.routes, "Missing retired route %s %s" % (method, path))
            fn, _ = app_mod.ROUTER.routes[(method, path)]
            with self.assertRaises(ApiError) as cm:
                fn(support.FakeCtx())
            self.assertEqual(cm.exception.status, 410, "Route %s %s must return 410 Gone" % (method, path))

    def test_require_wrapper_returns_503_when_caps_unconfigured(self):
        ctx = support.FakeCtx()
        ctx.app.caps_client = None
        fn, _ = app_mod.ROUTER.routes[("GET", "/api/v1/governance/antigravity/project-caps")]
        with self.assertRaises(ApiError) as cm:
            fn(ctx)
        self.assertEqual(cm.exception.code, "caps_api_not_configured")


class ProjectCapsTest(unittest.TestCase):
    def test_project_caps_happy_path_states_and_summary(self):
        client = _StubCapsClient(responses={
            "/v1/health": {
                "status": "ok",
                "hub_project": "hub-proj",
                "managed_projects": ["hub-proj", "spoke-warn", "spoke-paused", "spoke-prov", "spoke-uncapped"],
            },
            "/v1/caps/policy": {"currency": "USD"},
            "/v1/caps/projects": {
                "period": "2026-12",
                "data": [
                    {
                        "project_id": "hub-proj",
                        "configured": {"amount": 200.0, "currency": "USD", "services": ["antigravity"], "updated_at": "2026-12-01T00:00:00Z"},
                        "iam_deny_cap": {"state": "CONFIGURED", "enforcement_status": "none", "current_spend": 25.0, "utilization_pct": 12.5},
                    },
                    {
                        "project_id": "spoke-warn",
                        "configured": {"amount": 100.0, "currency": "USD", "services": ["antigravity", "gemini_platform"]},
                        "iam_deny_cap": {"state": "CONFIGURED", "enforcement_status": "none", "current_spend": 85.0, "utilization_pct": 85.0},
                    },
                    {
                        "project_id": "spoke-paused",
                        "configured": {"amount": 50.0, "currency": "USD", "services": ["antigravity"]},
                        "iam_deny_cap": {"state": "ENFORCED", "enforcement_status": "enforced", "policy_exists": True, "current_spend": 52.5, "utilization_pct": 105.0},
                    },
                    {
                        "project_id": "spoke-prov",
                        "configured": {"amount": 100.0, "currency": "USD", "services": ["antigravity"]},
                        "iam_deny_cap": {"state": "ENFORCED", "enforcement_status": "propagating", "current_spend": 100.0, "utilization_pct": 100.0},
                    },
                ],
            },
        })
        ctx = _make_ctx(client)
        out = caps_control.project_caps(ctx)

        self.assertEqual(out["currency"], "USD")
        self.assertEqual(out["hubProject"], "hub-proj")
        self.assertEqual(out["projects"][0]["projectId"], "hub-proj")
        self.assertEqual(out["projects"][0]["role"], "hub")

        by_id = {p["projectId"]: p for p in out["projects"]}
        self.assertEqual(by_id["hub-proj"]["state"], "active")
        self.assertEqual(by_id["hub-proj"]["currency"], "USD")
        self.assertFalse(by_id["hub-proj"]["paused"])
        self.assertEqual(by_id["spoke-warn"]["state"], "warning")
        self.assertEqual(by_id["spoke-paused"]["state"], "paused")
        self.assertTrue(by_id["spoke-paused"]["paused"])
        self.assertEqual(by_id["spoke-prov"]["state"], "provisioning")
        self.assertEqual(by_id["spoke-uncapped"]["state"], "uncapped")
        self.assertFalse(by_id["spoke-uncapped"]["hasCap"])
        self.assertIsNone(by_id["spoke-uncapped"]["amount"])
        self.assertIsNone(by_id["spoke-uncapped"]["currency"])

        self.assertEqual(out["summary"]["total"], 5)
        self.assertEqual(out["summary"]["capped"], 4)
        self.assertEqual(out["summary"]["paused"], 2)  # spoke-paused + spoke-prov (state ENFORCED)
        self.assertEqual(out["summary"]["warning"], 1)
        self.assertEqual(out["summary"]["totalBudget"], 450.0)
        self.assertEqual(out["summary"]["totalSpent"], 262.5)

    def test_project_caps_graceful_degradation_on_403_and_404(self):
        client = _StubCapsClient(responses={
            "/v1/caps/projects": CapsApiError(403, "forbidden", "Denied"),
            "/v1/caps/policy": CapsApiError(404, "not_found", "Missing"),
            "/v1/health": {"status": "ok", "hub_project": "demo-project", "managed_projects": ["demo-project"]},
        })
        ctx = _make_ctx(client)
        out = caps_control.project_caps(ctx)
        self.assertEqual(out["hubProject"], "demo-project")
        self.assertEqual(len(out["projects"]), 1)
        self.assertEqual(out["projects"][0]["state"], "uncapped")
        self.assertEqual(len(ctx.warnings), 2)

    def test_save_project_cap_usd_and_non_usd_and_cache_invalidation(self):
        client = _StubCapsClient(write_responses={
            ("PUT", "/v1/caps/projects/demo-project"): {
                "object": "project_cap",
                "project_id": "demo-project",
                "enforcement_mode": "log_iam_deny",
                "configured": {"amount": 150.0, "currency": "USD", "action": "hard_cap", "services": ["antigravity"]},
                "apply_result": {"status": "configured"},
            },
            ("PUT", "/v1/caps/projects/spoke-krw"): {
                "object": "project_cap",
                "project_id": "spoke-krw",
                "enforcement_mode": "log_iam_deny",
                "configured": {"amount": 500000.0, "currency": "KRW", "action": "notify", "services": ["antigravity"]},
                "apply_result": {"status": "notify_only"},
            },
        })
        ctx = _make_ctx(client, body={
            "projectId": "demo-project",
            "amount": 150,
            "currency": "USD",
            "services": ["antigravity", "gemini_platform", "gemini_enterprise"],
        })
        out = caps_control.save_project_cap(ctx)
        self.assertEqual(out["projectId"], "demo-project")
        self.assertEqual(out["amount"], 150.0)
        method, path, payload = client.write_calls[0]
        self.assertEqual((method, path), ("PUT", "/v1/caps/projects/demo-project"))
        self.assertEqual(payload["monthly_usd"], 150.0)
        self.assertEqual(payload["amount"], 150.0)
        self.assertEqual(payload["currency"], "USD")
        self.assertEqual(payload["services"], ["antigravity", "gemini_platform", "gemini_enterprise"])
        self.assertTrue(payload["apply"])
        self.assertFalse(payload["dryRun"])
        self.assertGreaterEqual(client.invalidations, 1)
        self.assertEqual(ctx.app.invalidations, 1)

        # Non-USD should omit monthly_usd
        ctx2 = _make_ctx(client, body={
            "projectId": "spoke-krw",
            "amount": 500000,
            "currency": "krw",
            "action": "notify",
        })
        caps_control.save_project_cap(ctx2)
        _, path2, payload2 = client.write_calls[1]
        self.assertEqual(path2, "/v1/caps/projects/spoke-krw")
        self.assertNotIn("monthly_usd", payload2)
        self.assertEqual(payload2["currency"], "KRW")
        self.assertEqual(payload2["action"], "notify")

    def test_save_project_cap_validation_400s(self):
        client = _StubCapsClient()
        bad_bodies = [
            {"amount": 100},                                     # missing projectId
            {"projectId": "INVALID PROJECT!", "amount": 100},    # bad projectId
            {"projectId": "demo-project", "amount": 0},          # non-positive amount
            {"projectId": "demo-project", "amount": -5},         # negative amount
            {"projectId": "demo-project", "amount": True},       # bool amount
            {"projectId": "demo-project", "amount": 10, "currency": "US"},
            {"projectId": "demo-project", "amount": 10, "services": []},
            {"projectId": "demo-project", "amount": 10, "services": ["unknown_svc"]},
            {"projectId": "demo-project", "amount": 10, "services": ["aiplatform.googleapis.com"]},
            {"projectId": "demo-project", "amount": 10, "action": "destroy"},
        ]
        for body in bad_bodies:
            with self.assertRaises(ApiError, msg="Expected 400 for %r" % (body,)) as cm:
                caps_control.save_project_cap(_make_ctx(client, body=body))
            self.assertEqual(cm.exception.code, "bad_request")
        self.assertEqual(client.write_calls, [])

    def test_delete_and_lift_project_cap(self):
        client = _StubCapsClient(write_responses={
            ("DELETE", "/v1/caps/projects/demo-project"): {"deleted": True, "enforcement": {"result": "applied"}},
            ("POST", "/v1/caps/projects/demo-project/lift"): {
                "status": "lifted",
                "state": "AWAITING_NEXT_PERIOD",
                "message": "Lifted until next period.",
            },
        })
        ctx_del = _make_ctx(client, body={"projectId": "demo-project"})
        res_del = caps_control.delete_project_cap(ctx_del)
        self.assertTrue(res_del["deleted"])
        self.assertEqual(client.write_calls[0], ("DELETE", "/v1/caps/projects/demo-project", None))
        self.assertEqual(ctx_del.app.invalidations, 1)

        ctx_lift = _make_ctx(client, body={"projectId": "demo-project", "reason": "Month-end release"})
        res_lift = caps_control.lift_project_cap(ctx_lift)
        self.assertEqual(res_lift["status"], "lifted")
        self.assertEqual(res_lift["state"], "AWAITING_NEXT_PERIOD")
        self.assertEqual(client.write_calls[1], ("POST", "/v1/caps/projects/demo-project/lift", {"reason": "Month-end release"}))
        self.assertEqual(ctx_lift.app.invalidations, 1)

        with self.assertRaises(ApiError) as cm:
            caps_control.delete_project_cap(_make_ctx(client, body={"projectId": ""}))
        self.assertEqual(cm.exception.code, "bad_request")

        with self.assertRaises(ApiError) as cm:
            caps_control.lift_project_cap(_make_ctx(client, body={"projectId": "demo-project", "reason": 123}))
        self.assertEqual(cm.exception.code, "bad_request")

    def test_project_caps_drilldown_models_groups_users_and_no_raw_leak(self):
        client = _StubCapsClient(responses={
            "/v1/health": {"status": "ok", "hub_project": "hub-proj", "managed_projects": ["hub-proj", "spoke-a"]},
            "/v1/caps/policy": {"currency": "USD"},
            "/v1/caps/projects": {
                "data": [
                    {
                        "project_id": "hub-proj",
                        "configured": {
                            "amount": 200.0,
                            "currency": "USD",
                            "services": ["antigravity"],
                            "updated_by": "secret-admin@example.com",
                            "exceptions": [{"email": "vip@example.com"}],
                        },
                        "iam_deny_cap": {
                            "state": "CONFIGURED",
                            "enforcement_status": "none",
                            "current_spend": 36.0,
                            "utilization_pct": 18.0,
                            "etag": "sensitive-etag-123",
                        },
                        "cloud_billing_spend_cap": {
                            "budget": "billingAccounts/012345-6789AB-CDEF01/budgets/abc",
                            "amount": 200.0,
                        },
                    },
                ],
            },
            "/v1/groups": {
                "data": [
                    {
                        "id": "eng-core",
                        "name": "Engineering Core",
                        "priority": 10,
                        "members": ["alice@example.com", "bob@example.com", "idle@example.com"],
                        "effective_members": ["alice@example.com", "bob@example.com", "idle@example.com"],
                    },
                ],
            },
            "/v1/groups/discover": {
                "data": [
                    {
                        "email": "org-team@example.com",
                        "display_name": "ORG_TEAM",
                        "member_count": 2,
                        "members": ["alice@example.com", "other@example.com"],
                    },
                ],
            },
            "/v1/usage/facts": {
                "data": [
                    {
                        "bucket_start": "2026-11-18T00:00:00Z",
                        "project": "hub-proj",
                        "email": "alice@example.com",
                        "model": "gemini-2.5-pro",
                        "requests": 2,
                        "total_tokens": 1000,
                        "list_cost": 10.0,
                    },
                    {
                        "bucket_start": "2026-11-18T00:00:00Z",
                        "project": "hub-proj",
                        "email": "alice@example.com",
                        "model": "claude-sonnet-4",
                        "requests": 1,
                        "total_tokens": 500,
                        "list_cost": 5.0,
                    },
                    {
                        "bucket_start": "2026-11-18T00:00:00Z",
                        "project": "hub-proj",
                        "email": "bob@example.com",
                        "model": "gemini-2.5-pro",
                        "requests": 4,
                        "total_tokens": 2000,
                        "list_cost": 20.0,
                    },
                    {
                        "bucket_start": "2026-11-18T00:00:00Z",
                        "project": "hub-proj",
                        "email": "carol@example.com",
                        "model": "gemini-2.5-flash",
                        "requests": 1,
                        "total_tokens": 300,
                        "list_cost": 1.0,
                    },
                    {
                        "bucket_start": "2026-11-18T00:00:00Z",
                        "project": "spoke-a",
                        "email": "bob@example.com",
                        "model": "gemini-2.5-flash",
                        "requests": 3,
                        "total_tokens": 900,
                        "list_cost": 4.5,
                    },
                ],
            },
        })
        with mock.patch.object(governance, "utcnow", return_value=dt.datetime(2026, 11, 20, 3, 0, tzinfo=dt.timezone.utc)):
            out = caps_control.project_caps(_make_ctx(client))

        by_id = {p["projectId"]: p for p in out["projects"]}
        hub = by_id["hub-proj"]
        spoke = by_id["spoke-a"]

        # HIGH-2: raw upstream payload (billing account ID, etag, exceptions, updated_by) must never be emitted
        self.assertNotIn("raw", hub)
        dumped = json.dumps(out)
        self.assertNotIn("012345-6789AB-CDEF01", dumped)
        self.assertNotIn("sensitive-etag-123", dumped)
        self.assertNotIn("secret-admin@example.com", dumped)

        # topModels sorted by cost desc
        self.assertEqual(hub["tokens"], 3800)
        self.assertEqual(hub["requests"], 8)
        self.assertEqual(hub["topModels"], [
            {"model": "gemini-2.5-pro", "tokens": 3000, "requests": 6, "cost": 30.0},
            {"model": "claude-sonnet-4", "tokens": 500, "requests": 1, "cost": 5.0},
            {"model": "gemini-2.5-flash", "tokens": 300, "requests": 1, "cost": 1.0},
        ])

        # users sorted by cost desc with groups & per-model breakdown
        self.assertEqual([u["email"] for u in hub["users"]], ["bob@example.com", "alice@example.com", "carol@example.com"])
        alice = hub["users"][1]
        self.assertEqual(alice["cost"], 15.0)
        self.assertEqual(alice["groups"], ["Engineering Core", "ORG_TEAM"])
        self.assertEqual(alice["models"], [
            {"model": "gemini-2.5-pro", "tokens": 1000, "requests": 2, "cost": 10.0},
            {"model": "claude-sonnet-4", "tokens": 500, "requests": 1, "cost": 5.0},
        ])
        self.assertEqual(hub["users"][2]["groups"], [])  # carol ungrouped

        # groups include both manual Caps group and inherited Cloud Identity group
        self.assertEqual([g["groupId"] for g in hub["groups"]], ["eng-core", "org-team"])
        eng = hub["groups"][0]
        self.assertEqual(eng["groupName"], "Engineering Core")
        self.assertFalse(eng["inherited"])
        self.assertEqual(eng["memberCount"], 2)
        self.assertEqual(eng["totalMembers"], 3)
        self.assertEqual(eng["spent"], 35.0)
        self.assertEqual(eng["tokens"], 3500)
        self.assertEqual([u["email"] for u in eng["users"]], ["bob@example.com", "alice@example.com"])
        org = hub["groups"][1]
        self.assertEqual(org["groupName"], "ORG_TEAM")
        self.assertTrue(org["inherited"])
        self.assertEqual(org["spent"], 15.0)
        self.assertEqual(org["memberCount"], 1)

        # Uncapped spoke project picks up spend from facts cleanly
        self.assertEqual(spoke["spent"], 4.5)
        self.assertEqual(spoke["topModels"], [{"model": "gemini-2.5-flash", "tokens": 900, "requests": 3, "cost": 4.5}])

        # Custom date range (?start=&end=) overrides spent with drill-down cost and tags range.custom=True
        with mock.patch.object(governance, "utcnow", return_value=dt.datetime(2026, 11, 20, 3, 0, tzinfo=dt.timezone.utc)):
            custom_out = caps_control.project_caps(_make_ctx(client, params={"start": "2026-11-10", "end": "2026-11-18"}))
        self.assertEqual(custom_out["range"], {
            "start": "2026-11-10", "end": "2026-11-18", "custom": True, "timezone": "UTC",
        })
        facts_call = [c for c in client.get_calls if c[0] == "/v1/usage/facts"][-1]
        self.assertEqual(facts_call[1]["start_time"], "2026-11-10T00:00:00Z")
        self.assertEqual(facts_call[1]["end_time"], "2026-11-19T00:00:00Z")

        # Invalid custom date range returns 400 bad_request
        with mock.patch.object(governance, "utcnow", return_value=dt.datetime(2026, 11, 20, 3, 0, tzinfo=dt.timezone.utc)):
            with self.assertRaises(ApiError) as cm_bad:
                caps_control.project_caps(_make_ctx(client, params={"start": "2026-11-19", "end": "2026-11-10"}))
            self.assertEqual(cm_bad.exception.code, "bad_request")

        # Route cache key MUST distinguish different start/end params when rng is None!
        k1 = app_mod._cache_key("/api/v1/governance/antigravity/project-caps",
                                {"start": "2026-11-01", "end": "2026-11-10"}, None, 1)
        k2 = app_mod._cache_key("/api/v1/governance/antigravity/project-caps",
                                {"start": "2026-11-11", "end": "2026-11-20"}, None, 1)
        self.assertNotEqual(k1, k2)

    def test_project_caps_falls_back_to_usage_users_when_facts_unavailable(self):
        client = _StubCapsClient(responses={
            "/v1/health": {"status": "ok", "hub_project": "hub-proj", "managed_projects": ["hub-proj"]},
            "/v1/caps/policy": {"currency": "USD"},
            "/v1/caps/projects": {"data": []},
            "/v1/groups": {"data": []},
            "/v1/usage/facts": CapsApiError(404, "not_found", "No facts endpoint"),
            "/v1/usage/users": {
                "data": [
                    {
                        "email": "alice@example.com",
                        "by_project": [{"project": "hub-proj", "requests": 4, "total_tokens": 1200, "estimated_cost": 6.25}],
                        "by_model": [
                            {"model": "gemini-2.5-pro", "surface": "antigravity", "requests": 4, "total_tokens": 1200, "estimated_cost": 6.25},
                        ],
                    },
                ],
            },
        })
        ctx = _make_ctx(client)
        out = caps_control.project_caps(ctx)
        self.assertEqual(ctx.warnings, [])
        hub = out["projects"][0]
        self.assertEqual(hub["spent"], 6.25)
        self.assertEqual(hub["topModels"], [{"model": "gemini-2.5-pro", "tokens": 1200, "requests": 4, "cost": 6.25}])
        self.assertEqual(hub["users"][0]["email"], "alice@example.com")

    def test_viewer_views_redact_project_ids_scopes_and_raw_warnings(self):
        pc_payload = {
            "currency": "USD",
            "hubProject": "hub-proj",
            "range": {"start": "2026-11-01", "end": "2026-11-20", "custom": False, "timezone": "UTC"},
            "projects": [{"projectId": "hub-proj", "spent": 42.0, "users": [{"email": "alice@example.com"}]}],
            "summary": {"total": 1, "capped": 1, "paused": 0, "warning": 0, "totalBudget": 100.0, "totalSpent": 42.0},
        }
        pc_viewer = caps_control.project_caps_viewer_view(pc_payload)
        self.assertTrue(pc_viewer["adminOnly"])
        self.assertIsNone(pc_viewer["hubProject"])
        self.assertEqual(pc_viewer["projects"], [])
        self.assertEqual(pc_viewer["summary"]["totalSpent"], 42.0)
        self.assertNotIn("hub-proj", json.dumps(pc_viewer))
        self.assertNotIn("alice@example.com", json.dumps(pc_viewer))

        mc_payload = {
            "models": [{"id": "gemini-2.5-pro"}],
            "orgPolicies": [{"scopeType": "projects", "scopeId": "secret-proj-123", "mode": "allow_list"}],
            "defaultRule": {"mode": "denylist", "deniedModels": ["claude-sonnet-4"]},
            "groupRules": [{"groupId": "eng-core", "groupName": "Engineering Core"}],
            "violations": [{"user": "dev@example.com", "model": "claude-sonnet-4", "project": "secret-proj-123"}],
            "warnings": ["/v1/model-access: Internal upstream path (HTTP 403)"],
        }
        mc_viewer = caps_control.model_control_viewer_view(mc_payload)
        self.assertTrue(mc_viewer["adminOnly"])
        self.assertIsNone(mc_viewer["orgPolicies"][0]["scopeId"])
        self.assertEqual(mc_viewer["violations"][0]["project"], "")
        self.assertEqual(mc_viewer["warnings"], [])
        self.assertNotIn("secret-proj-123", json.dumps(mc_viewer))
        self.assertNotIn("/v1/model-access", json.dumps(mc_viewer))


class ModelControlTest(unittest.TestCase):
    def test_model_control_happy_path_and_group_rule_fallback(self):
        client = _StubCapsClient(responses={
            "/v1/models": {
                "data": [
                    {
                        "id": "gemini-2.5-pro",
                        "display_name": "Gemini 2.5 Pro",
                        "publisher": "google",
                        "lifecycle": {"stage": "ga"},
                    },
                    {
                        "id": "claude-sonnet-4",
                        "display_name": "Claude Sonnet 4",
                        "publisher": "anthropic",
                        "source": "observed",
                    },
                ],
            },
            "/v1/model-access": {
                "data": [
                    {
                        "scope_type": "projects",
                        "scope_id": "demo-project",
                        "mode": "allow_list",
                        "allowed_values": ["publishers/google/models/gemini-2.5-pro:predict"],
                        "denied_values": [],
                        "update_time": "2026-12-01T10:00:00Z",
                    },
                ],
            },
            "/v1/model-rules/default": {
                "rule": {
                    "mode": "deny_list",
                    "models": ["claude-sonnet-4"],
                    "on_violation": "block_service",
                    "updated_at": "2026-12-01T11:00:00Z",
                },
            },
            "/v1/groups": {
                "data": [
                    {
                        "id": "eng-core",
                        "name": "Engineering Core",
                        "member_count": 5,
                        "google_group": "eng-core@example.com",
                        "model_rule": {
                            "mode": "allow_list",
                            "models": ["gemini-2.5-pro"],
                            "on_violation": "notify",
                        },
                    },
                    {
                        "id": "interns",
                        "name": "Interns",
                        "members": ["a@example.com", "b@example.com"],
                        # No embedded model_rule -> triggers parallel GET /v1/groups/interns/model-rules
                    },
                ],
            },
            "/v1/groups/interns/model-rules": {
                "rule": {
                    "mode": "deny_list",
                    "models": ["claude-*"],
                    "on_violation": "block_service",
                },
            },
            "/v1/model-violations": {
                "data": [
                    {
                        "detected_at": "2026-12-02T09:00:00Z",
                        "email": "dev@example.com",
                        "model": "claude-sonnet-4",
                        "projects": ["demo-project"],
                        "action": "block_service",
                        "rule_source": "default",
                    },
                ],
            },
        })
        ctx = _make_ctx(client)
        out = caps_control.model_control(ctx)

        self.assertEqual(len(out["models"]), 2)
        self.assertEqual(out["models"][0], {
            "id": "gemini-2.5-pro",
            "displayName": "Gemini 2.5 Pro",
            "publisher": "google",
            "status": "ga",
        })
        self.assertEqual(out["orgPolicies"][0]["allowedModels"], ["gemini-2.5-pro"])
        self.assertEqual(out["defaultRule"]["mode"], "denylist")
        self.assertEqual(out["defaultRule"]["deniedModels"], ["claude-sonnet-4"])
        self.assertEqual(out["defaultRule"]["action"], "block")

        by_gid = {g["groupId"]: g for g in out["groupRules"]}
        self.assertEqual(by_gid["eng-core"]["source"], "google_group")
        self.assertEqual(by_gid["eng-core"]["rule"]["mode"], "allowlist")
        self.assertEqual(by_gid["eng-core"]["rule"]["action"], "notify")
        self.assertEqual(by_gid["interns"]["source"], "manual")
        self.assertEqual(by_gid["interns"]["memberCount"], 2)
        self.assertEqual(by_gid["interns"]["rule"]["mode"], "denylist")
        self.assertEqual(by_gid["interns"]["rule"]["deniedModels"], ["claude-*"])

        self.assertEqual(out["violations"][0], {
            "time": "2026-12-02T09:00:00Z",
            "user": "dev@example.com",
            "model": "claude-sonnet-4",
            "project": "demo-project",
            "action": "block",
            "ruleSource": "default",
        })
        self.assertEqual(out["warnings"], [])

    def test_model_control_graceful_403_404_degradation(self):
        client = _StubCapsClient(responses={
            "/v1/models": {"data": [{"id": "gemini-2.5-flash", "publisher": "google"}]},
            "/v1/model-access": CapsApiError(403, "forbidden", "Org policy reader missing"),
            "/v1/model-rules/default": CapsApiError(404, "not_found", "Not supported"),
            "/v1/groups": {"data": []},
            "/v1/model-violations": CapsApiError(404, "not_found", "No violations endpoint"),
        })
        ctx = _make_ctx(client)
        out = caps_control.model_control(ctx)
        self.assertEqual(len(out["models"]), 1)
        self.assertEqual(out["orgPolicies"], [])
        self.assertIsNone(out["defaultRule"])
        self.assertEqual(out["violations"], [])
        self.assertEqual(len(out["warnings"]), 3)
        self.assertEqual(len(ctx.warnings), 3)

    def test_save_and_delete_group_model_rule(self):
        client = _StubCapsClient(write_responses={
            ("PUT", "/v1/groups/eng-core/model-rules"): {
                "rule": {"mode": "allow_list", "models": ["gemini-2.5-pro"], "on_violation": "block_service"},
            },
            ("DELETE", "/v1/groups/eng-core/model-rules"): {"deleted": True},
            ("DELETE", "/v1/groups/no-rule/model-rules"): CapsApiError(404, "not_found", "No rule"),
        })
        ctx = _make_ctx(client, body={
            "groupId": "eng-core",
            "allowedModels": ["gemini-2.5-pro"],
            "action": "block",
        })
        res = caps_control.save_group_model_rule(ctx)
        self.assertEqual(res["groupId"], "eng-core")
        self.assertEqual(res["rule"]["mode"], "allowlist")
        self.assertEqual(client.write_calls[0], (
            "PUT",
            "/v1/groups/eng-core/model-rules",
            {"mode": "allow_list", "models": ["gemini-2.5-pro"], "on_violation": "block_service"},
        ))
        self.assertEqual(ctx.app.invalidations, 1)

        ctx_del = _make_ctx(client, body={"groupId": "eng-core", "delete": True})
        res_del = caps_control.save_group_model_rule(ctx_del)
        self.assertTrue(res_del["deleted"])
        self.assertTrue(res_del["existed"])

        # Idempotent 404 delete
        ctx_del_missing = _make_ctx(client, body={"groupId": "no-rule", "delete": True})
        res_del_missing = caps_control.save_group_model_rule(ctx_del_missing)
        self.assertTrue(res_del_missing["deleted"])
        self.assertFalse(res_del_missing["existed"])

    def test_save_and_delete_default_model_rule(self):
        client = _StubCapsClient(write_responses={
            ("PUT", "/v1/model-rules/default"): {
                "rule": {"mode": "deny_list", "models": ["anthropic/*"], "on_violation": "notify"},
            },
            ("DELETE", "/v1/model-rules/default"): {"deleted": True},
        })
        ctx = _make_ctx(client, body={
            "deniedModels": ["anthropic/*"],
            "action": "notify",
        })
        res = caps_control.save_default_model_rule(ctx)
        self.assertEqual(res["rule"]["mode"], "denylist")
        self.assertEqual(res["rule"]["action"], "notify")
        self.assertEqual(client.write_calls[0], (
            "PUT",
            "/v1/model-rules/default",
            {"mode": "deny_list", "models": ["anthropic/*"], "on_violation": "notify"},
        ))
        self.assertEqual(ctx.app.invalidations, 1)

        ctx_del = _make_ctx(client, body={"delete": True})
        res_del = caps_control.save_default_model_rule(ctx_del)
        self.assertTrue(res_del["deleted"])
        self.assertIsNone(res_del["rule"])

    def test_model_rule_validation_400s(self):
        client = _StubCapsClient()
        with self.assertRaises(ApiError) as cm:
            caps_control.save_group_model_rule(_make_ctx(client, body={"groupId": "BAD ID"}))
        self.assertEqual(cm.exception.code, "bad_request")

        with self.assertRaises(ApiError) as cm:
            caps_control.save_group_model_rule(_make_ctx(client, body={
                "groupId": "eng-core",
                "allowedModels": ["gemini-2.5-pro"],
                "deniedModels": ["claude-sonnet-4"],
            }))
        self.assertEqual(cm.exception.code, "bad_request")

        with self.assertRaises(ApiError) as cm:
            caps_control.save_default_model_rule(_make_ctx(client, body={
                "allowedModels": ["gemini-2.5-pro"],
                "action": "terminate",
            }))
        self.assertEqual(cm.exception.code, "bad_request")

        with self.assertRaises(ApiError) as cm:
            caps_control.save_default_model_rule(_make_ctx(client, body={"delete": "yes"}))
        self.assertEqual(cm.exception.code, "bad_request")

    def test_evaluate_model_rules(self):
        client = _StubCapsClient(write_responses={
            ("POST", "/v1/model-rules/evaluate"): {
                "evaluated": 12,
                "violations": [{"email": "dev@example.com", "model": "claude-sonnet-4"}],
                "blocked": ["dev@example.com"],
                "deferred": [],
                "dry_run": False,
            },
        })
        ctx = _make_ctx(client, body={})
        res = caps_control.evaluate_model_rules(ctx)
        self.assertEqual(res["evaluated"], 12)
        self.assertEqual(res["blocked"], ["dev@example.com"])
        self.assertFalse(res["dryRun"])
        self.assertEqual(client.write_calls[0], ("POST", "/v1/model-rules/evaluate", {"dryRun": False}))
        self.assertEqual(ctx.app.invalidations, 1)

        with self.assertRaises(ApiError) as cm:
            caps_control.evaluate_model_rules(_make_ctx(client, body={"dryRun": "false"}))
        self.assertEqual(cm.exception.code, "bad_request")

    def test_upstream_write_failure_maps_error_and_invalidates_cache(self):
        client = _StubCapsClient(write_responses={
            ("PUT", "/v1/caps/projects/demo-project"): CapsApiError(503, "unavailable", "Down"),
            ("PUT", "/v1/groups/eng-core/model-rules"): CapsApiError(404, "not_found", "Unknown group"),
        })
        ctx1 = _make_ctx(client, body={"projectId": "demo-project", "amount": 50})
        with self.assertRaises(ApiError) as cm1:
            caps_control.save_project_cap(ctx1)
        self.assertEqual(cm1.exception.code, "unavailable")
        self.assertEqual(ctx1.app.invalidations, 1)

        ctx2 = _make_ctx(client, body={"groupId": "eng-core", "allowedModels": ["gemini-2.5-pro"]})
        with self.assertRaises(ApiError) as cm2:
            caps_control.save_group_model_rule(ctx2)
        self.assertEqual(cm2.exception.code, "not_found")
        self.assertEqual(ctx2.app.invalidations, 1)

    def test_project_caps_builds_multi_axis_daily_trends_and_viewer_view_redacts_them(self):
        client = _StubCapsClient(responses={
            "/v1/health": {"status": "ok", "hub_project": "hub-proj", "managed_projects": ["hub-proj", "spoke-a"]},
            "/v1/caps/policy": {"currency": "USD"},
            "/v1/caps/projects": {
                "data": [
                    {
                        "project_id": "hub-proj",
                        "configured": {"amount": 100.0, "currency": "USD", "services": ["antigravity"]},
                        "iam_deny_cap": {"state": "CONFIGURED", "enforcement_status": "none", "current_spend": 15.0},
                    },
                ],
            },
            "/v1/usage/facts": {
                "data": [
                    {
                        "bucket_start": "2026-12-01T00:00:00Z",
                        "project": "hub-proj",
                        "email": "alice@example.com",
                        "model": "gemini-2.5-pro",
                        "requests": 4,
                        "total_tokens": 12000,
                        "estimated_cost": 1.25,
                    },
                    {
                        "bucket_start": "2026-12-02T00:00:00Z",
                        "project": "spoke-a",
                        "email": "bob@example.com",
                        "model": "gemini-2.5-flash",
                        "requests": 10,
                        "total_tokens": 30000,
                        "estimated_cost": 0.75,
                    },
                ],
            },
        })
        ctx = _make_ctx(client, params={"start": "2026-12-01", "end": "2026-12-03"})
        out = caps_control.project_caps(ctx)
        trends = out["trends"]
        self.assertEqual(trends["buckets"], ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertAlmostEqual(trends["totals"]["cost"], 2.0)
        self.assertEqual(trends["totals"]["tokens"], 42000)
        self.assertEqual(trends["totals"]["requests"], 14)
        self.assertEqual(trends["counts"], {"projects": 2, "users": 2, "models": 2})

        proj_by_k = {p["key"]: p for p in trends["byProject"]}
        self.assertEqual(proj_by_k["hub-proj"]["cost"], [1.25, 0.0, 0.0])
        self.assertEqual(proj_by_k["hub-proj"]["capAmount"], 100.0)
        self.assertEqual(proj_by_k["spoke-a"]["cost"], [0.0, 0.75, 0.0])
        self.assertIsNone(proj_by_k["spoke-a"]["capAmount"])

        user_by_k = {u["key"]: u for u in trends["byUser"]}
        self.assertEqual(user_by_k["alice@example.com"]["tokens"], [12000, 0, 0])
        model_by_k = {m["key"]: m for m in trends["byModel"]}
        self.assertEqual(model_by_k["gemini-2.5-flash"]["requests"], [0, 10, 0])

        # Viewer view MUST redact trends (contains project IDs and user emails)
        viewer = caps_control.project_caps_viewer_view(out)
        self.assertIsNone(viewer["trends"])
        self.assertEqual(viewer["projects"], [])
        self.assertTrue(viewer["adminOnly"])


if __name__ == "__main__":
    unittest.main()
