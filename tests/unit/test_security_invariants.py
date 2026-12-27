"""Permanent auto-discovery security, RBAC, CSRF, cache, output-guard, and state invariants.

Runs automatically on every CI commit via unittest discover. Introspects EVERY route registered in
controlplane.app.ROUTER so new routes cannot silently bypass RBAC, CSRF, JSON constant validation,
cache isolation, or non-admin output redaction.
"""

from __future__ import annotations

import copy
import datetime as dt
import http.client
import json
import logging
import os
import pathlib
import re
import tempfile
import threading
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ and tests/unit/ on sys.path)
import fake_caps_api

from controlplane import app as app_module
from controlplane import caps_client, config, httpkit, security, settings_store
from controlplane.gcp import Gcp, GcpError, QueryResult
from controlplane.security import Identity
from controlplane.services import (
    caps_governance,
    chargeback,
    governance,
    maintenance,
    org_model,
    telemetry_routing,
    users,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"

ADMIN = Identity("admin@example.com", "admin", "google", "google:admin@example.com")
VIEWER = Identity("viewer@example.com", "viewer", "google", "google:viewer@example.com")
GUEST = Identity("", "viewer", "guest", "guest:198.51.100.42")

ALLOWED_NON_ADMIN_WRITE_ROUTES = frozenset({
    "/api/v1/auth/login",
    "/api/v1/auth/logout",
    "/api/v1/auth/change-password",
    "/api/v1/layouts",
    "/api/v1/analyst/chat",
    "/api/v1/finops/spikes/analyze",
})

# Comprehensive emoji detector (excludes plain monochrome U+2713 check mark used in audit messages).
_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\U00002600-\U000026FF\U00002702-\U00002712\U00002714-\U000027BF\U0000FE0F]"
)

_RAW_SA = "worker-sa@secret-proj-1.iam.gserviceaccount.com"
_RAW_AGENT = (
    "principal://agents.global.org-123456789012.system.id.goog/resources/aiplatform/"
    "projects/secret-proj-1/locations/us-central1/reasoningEngines/999"
)
_RAW_ORG = "organizations/123456789012"
_RAW_FOLDER = "folders/987654321098"
_RAW_BILLING = "012345-6789AB-CDEF01"


class _SyntheticStubGcp(Gcp):
    """Offline Gcp subclass that feeds realistic synthetic GCP responses containing sensitive identifiers
    so every GET route exercises real serialization and viewer_view redaction paths."""

    def __init__(self):
        super().__init__(max_workers=8)
        self.project = "demo-project"
        self.engine_name = "projects/123456789012/locations/us-central1/reasoningEngines/999"

    def query(self, sql, params=None, *, quota_project, module, max_bytes, max_rows=None, timeout=60):
        return QueryResult([], [], 0, 0)

    def bq_client(self, quota_project):
        class _NotFound(Exception):
            code = 404
            message = "Not found: Table"

        class _StubBq:
            def get_table(self, fq, timeout=30):
                raise _NotFound("Not found: " + str(fq))

        return _StubBq()

    def request(self, method, url, *, quota_project="", params=None, json_body=None, data=None,
                headers=None, timeout=30, expect_json=True, quiet_statuses=()):
        u = str(url or "")
        if "/onlineEvaluators" in u:
            return {"onlineEvaluators": [{
                "name": "projects/123456789012/locations/us-central1/onlineEvaluators/eval-1",
                "displayName": "Quality Monitor",
                "agentResource": self.engine_name,
                "state": "FAILED",
                "stateDetails": [{"message": f"Denied for {_RAW_SA} under {_RAW_ORG}"}],
            }]}, {}
        if "/evaluationRuns" in u:
            return {"evaluationRuns": []}, {}
        if "/reasoningEngines" in u:
            eng = {
                "name": self.engine_name,
                "displayName": "Support Agent",
                "createTime": "2026-11-01T00:00:00Z",
                "updateTime": "2026-11-15T00:00:00Z",
                "spec": {"effectiveIdentity": _RAW_SA, "agentFramework": "google-adk"},
            }
            if u.endswith("/reasoningEngines/999"):
                return eng, {}
            return {"reasoningEngines": [eng]}, {}
        if "cloudresourcemanager.googleapis.com" in u:
            if "/projects/" in u and ":getIamPolicy" in u:
                return {"bindings": [{"role": "roles/aiplatform.user",
                                      "members": ["user:alice@example.com", "serviceAccount:" + _RAW_SA]}]}, {}
            if "/projects/" in u:
                return {"projectId": self.project, "displayName": "Demo Project",
                        "parent": _RAW_FOLDER, "state": "ACTIVE"}, {}
            if "/projects" in u:
                return {"projects": [{"projectId": self.project, "displayName": "Demo Project",
                                      "parent": _RAW_FOLDER, "state": "ACTIVE"}]}, {}
            if "/folders" in u:
                return {"folders": []}, {}
            return {}, {}
        if "discoveryengine.googleapis.com" in u:
            return {"engines": [], "licenseConfigs": []}, {}
        if "networkservices.googleapis.com" in u:
            return {"gateways": []}, {}
        if "monitoring.googleapis.com" in u:
            return {"timeSeries": []}, {}
        if "logging.googleapis.com" in u:
            return {"entries": []}, {}
        if "cloudtrace.googleapis.com" in u:
            return {"traces": []}, {}
        if "cloudbilling.googleapis.com" in u:
            return {"services": []}, {}
        if "aiplatform.googleapis.com" in u:
            return {"publisherModels": []}, {}
        return {}, {}


def _build_rich_fake_caps():
    state = fake_caps_api.FakeCapsState(v191=True)
    state.hub_project = "secret-proj-1"
    state.managed_projects = {"demo-project", "secret-proj-1"}
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    state.window = (
        (now - dt.timedelta(days=5)).strftime("%Y-%m-%dT00:00:00Z"),
        (now + dt.timedelta(days=25)).strftime("%Y-%m-%dT00:00:00Z"),
    )
    state.policy.update({
        "cost_cap": 100.0,
        "token_cap": 5000000,
        "request_cap": 5000,
        "enforcement_mode": "auto",
        "metered_surfaces": ["antigravity", "gemini_platform"],
        "default_block_services": ["antigravity", "gemini_platform"],
    })
    state.atoms.extend([
        fake_caps_api.fact("alice@example.com", "antigravity", "gemini-4-hydrogen", now - dt.timedelta(hours=2),
                           requests=25, input_tokens=40000, output_tokens=15000, project="demo-project", list_cost=12.5),
        fake_caps_api.fact("bob@example.com", "antigravity", "gemini-4-hydrogen", now - dt.timedelta(hours=3),
                           requests=80, input_tokens=200000, output_tokens=90000, project="secret-proj-1", list_cost=145.0),
        fake_caps_api.fact(_RAW_SA, "gemini_platform", "gemini-4-hydrogen", now - dt.timedelta(hours=1),
                           requests=15, input_tokens=10000, output_tokens=5000, project="secret-proj-1", list_cost=4.2),
        fake_caps_api.fact(_RAW_AGENT, "gemini_platform", "gemini-4-hydrogen", now - dt.timedelta(hours=1),
                           requests=10, input_tokens=8000, output_tokens=3000, project="secret-proj-1", list_cost=2.1),
    ])
    state.rules["alice@example.com"] = {
        "type": "allow", "note": "VIP note for secret-proj-1", "created_by": "admin@example.com",
    }
    state.blocks["bob@example.com"] = {
        "active": True, "services": ["antigravity"], "until": "2026-12-31T00:00:00Z",
        "reason": "Manual incident on secret-proj-1", "by": "admin@example.com",
    }
    state.user_blocking_layers["bob@example.com"] = [
        {
            "layer": "manual_block",
            "services": ["antigravity"],
            "until": "2026-12-31T00:00:00Z",
            "source": "admin@example.com",
            "projects": ["secret-proj-1"],
            "reason": "Manual incident on secret-proj-1",
        },
        {
            "layer": "group_block",
            "services": ["antigravity", "gemini_platform"],
            "until": "2026-12-30T00:00:00Z",
            "source": "group:ml-team",
            "projects": ["secret-proj-1"],
            "reason": "Group quota exceeded",
        },
        {
            "layer": "project_hard_cap",
            "services": ["antigravity", "gemini_platform"],
            "until": None,
            "source": "project:secret-proj-1",
            "projects": ["secret-proj-1"],
            "reason": "Monthly hard cap $100 reached",
        },
    ]
    state.groups["ml-team"] = {
        "id": "ml-team",
        "name": "ML Team",
        "priority": 10,
        "members": ["bob@example.com", _RAW_SA, _RAW_AGENT],
        "google_group": "ml-team@example.com",
    }
    state.group_blocks["ml-team"] = {
        "active": True, "services": ["antigravity", "gemini_platform"],
        "until": "2026-12-30T00:00:00Z", "reason": "Group hold on secret-proj-1", "by": "admin@example.com",
    }
    state.project_caps["secret-proj-1"] = {
        "project": "secret-proj-1",
        "monthly_cost_cap": 100.0,
        "currency": "USD",
        "services": ["antigravity", "gemini_platform"],
        "status": "blocked",
        "enforcement_status": "enforced",
        "include_service_accounts": False,
    }
    state.protected[_RAW_SA] = {"note": "Runtime protected SA"}
    state.wtu_pools = {
        "object": "wtu_pools",
        "data": [{
            "project": "secret-proj-1",
            "edition": "enterprise_plus",
            "used_wtu": 420,
            "limit_wtu": 1000,
            "utilization_pct": 42.0,
            "next_refill_at": "2026-12-30T00:00:00Z",
        }],
        "summary": {
            "total_pools": 1,
            "total_used_wtu": 420,
            "total_limit_wtu": 1000,
            "unreadable_projects": ["secret-proj-2"],
            "anchor_project": "secret-proj-1",
        },
        "truncated": False,
    }
    return state


# ---------------------------------------------------------------------------
# 1. Global Non-Admin Output Guard Unit Tests
# ---------------------------------------------------------------------------

class OutputGuardMiddlewareUnitTest(unittest.TestCase):
    def test_sanitizes_all_six_sensitive_classes_and_preserves_chargeback_parent(self):
        # Construct secret tokens dynamically so prepublish_scan never treats them as real leaks.
        tok_caps = "gcpai_" + "synthetic_secret_987654"
        tok_wh = "whsec_" + "0123456789abcdef" * 2
        tok_init = "acp-init-" + "AbCdEf9876543210"
        tok_jwt = "Bearer " + "eyJhbGciOiJSUzI1NiJ9." + "eyJzdWIiOiJ0ZXN0In0." + "sig9876543210"
        tok_ant = "sk-" + "ant-" + "api03-SyntheticSecretToken1234567890"
        tok_proj = "sk-" + "proj-" + "SyntheticSecretToken1234567890"

        payload = {
            "data": {
                "sa": _RAW_SA,
                "saAlreadyMasked": "wo***@***.iam.gserviceaccount.com",
                "saGuestMasked": "wo***@" + security.BULLET * 3 + ".iam.gserviceaccount.com",
                "agent": _RAW_AGENT,
                "agentAlreadyMasked": "principal://agents.***",
                "orgText": "Scoped to " + _RAW_ORG + " and " + _RAW_FOLDER,
                "billing": "Table gcp_billing_export_resource_v1_012345_6789AB_CDEF01 and " + _RAW_BILLING,
                "secrets": [tok_caps, tok_wh, tok_init, tok_jwt, tok_ant, tok_proj],
                "protectedReason": "runtime_sa",
                "heldProjects": ["secret-proj-1"],
                "iamGroups": ["eng@example.com"],
                "googleGroup": "ml@example.com",
                "unreadableProjects": ["secret-proj-2"],
                "anchorProject": "secret-proj-1",
                "resourceName": "projects/123456789012/locations/us-central1/reasoningEngines/999",
                "hubProject": "secret-proj-1",
                "hubRegion": "asia-northeast3",
                "serviceName": "gcp-ai-usage-caps-api",
                "scopeIds": ["123456789012"],
                "gcpParent": {"parent": _RAW_ORG},
                "folderParent": {"parent": _RAW_FOLDER},
                # Chargeback org-unit parent MUST NEVER be stripped!
                "orgUnits": [
                    {"id": "u_root", "name": "Company", "parent": None},
                    {"id": "u_eng", "name": "Engineering", "parent": "u_root"},
                    {"id": "u_ai", "name": "AI Platform", "parent": "unit-root"},
                ],
                # Already-empty forbidden keys MUST NOT trigger hits
                "emptyForbidden": {
                    "protectedReason": None,
                    "heldProjects": [],
                    "iamGroups": [],
                    "googleGroup": None,
                    "unreadableProjects": [],
                    "anchorProject": None,
                    "resourceName": None,
                    "hubProject": None,
                    "hubRegion": "",
                    "serviceName": None,
                    "scopeIds": [],
                },
            },
            "meta": {
                "sources": ["bigquery:proj.gcp_billing_export_v1_012345_6789AB_CDEF01"],
                "warnings": [{"message": "Denied on " + _RAW_SA + " under " + _RAW_FOLDER}],
            },
        }
        original = copy.deepcopy(payload)

        # Strict mode MUST raise AssertionError detailing hits.
        with self.assertRaises(AssertionError) as cm:
            security.sanitize_non_admin_payload(payload, strict=True, route="/api/v1/test")
        err_text = str(cm.exception)
        self.assertIn("viewer_output_guard_violation", err_text)
        self.assertIn("route=/api/v1/test", err_text)
        for kind in ("sa_email", "agent_identity", "gcp_hierarchy", "billing_id", "secret",
                     "forbidden_key:protectedReason", "forbidden_key:parent", "forbidden_key:scopeIds"):
            self.assertIn(kind, err_text)
        self.assertEqual(payload, original)  # zero mutation

        # Production fail-closed mode MUST redact everything AND emit structured LOG.warning.
        with self.assertLogs("controlplane.security", level=logging.WARNING) as logs:
            cleaned = security.sanitize_non_admin_payload(payload, strict=False, route="/api/v1/test")
        self.assertEqual(payload, original)
        self.assertTrue(any("viewer_output_guard_redacted route=/api/v1/test" in m for m in logs.output))

        d = cleaned["data"]
        self.assertEqual(d["sa"], "wo***@***.iam.gserviceaccount.com")
        self.assertEqual(d["saAlreadyMasked"], "wo***@***.iam.gserviceaccount.com")
        self.assertEqual(d["agent"], "principal://agents.***")
        self.assertEqual(d["agentAlreadyMasked"], "principal://agents.***")
        self.assertEqual(d["orgText"], "Scoped to organizations/*** and folders/***")
        self.assertNotIn(_RAW_BILLING, d["billing"])
        self.assertNotIn("012345_6789AB_CDEF01", d["billing"])
        self.assertEqual(d["secrets"], ["[redacted]"] * 6)
        self.assertIsNone(d["protectedReason"])
        self.assertEqual(d["heldProjects"], [])
        self.assertEqual(d["iamGroups"], [])
        self.assertIsNone(d["googleGroup"])
        self.assertEqual(d["unreadableProjects"], [])
        self.assertIsNone(d["anchorProject"])
        self.assertIsNone(d["resourceName"])
        self.assertIsNone(d["hubProject"])
        self.assertIsNone(d["hubRegion"])
        self.assertIsNone(d["serviceName"])
        self.assertEqual(d["scopeIds"], [])
        self.assertIsNone(d["gcpParent"]["parent"])
        self.assertIsNone(d["folderParent"]["parent"])
        # Chargeback org-unit parent IDs MUST remain completely intact!
        self.assertEqual(d["orgUnits"][1]["parent"], "u_root")
        self.assertEqual(d["orgUnits"][2]["parent"], "unit-root")
        # Re-running strict=True on the cleaned payload MUST pass with ZERO hits!
        security.sanitize_non_admin_payload(cleaned, strict=True, route="/api/v1/test")

    def test_clean_chargeback_org_tree_has_zero_strict_hits(self):
        clean_tree = {
            "data": {
                "units": [
                    {"id": "u_root", "name": "HQ", "parent": None},
                    {"id": "u_rd", "name": "R&D", "parent": "u_root"},
                    {"id": "u_ml", "name": "ML", "parent": "unit-root"},
                ]
            },
            "meta": {"sources": [], "warnings": []},
        }
        out = security.sanitize_non_admin_payload(clean_tree, strict=True, route="/api/v1/org/tree")
        self.assertEqual(out["data"]["units"][1]["parent"], "u_root")
        self.assertEqual(out["data"]["units"][2]["parent"], "unit-root")

    def test_http_boundary_dual_mode_prod_fail_closed_vs_ci_strict(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = os.path.join(tmp.name, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: local\nstorage:\n  backend: memory\n")
        app = app_module.App(environ={"CONFIG_PATH": cfg})
        server = app_module.make_server(app, "127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        key = ("GET", "/api/v1/ai/models")
        _, opts = app_module.ROUTER.routes[key]

        def leaky(_ctx):
            return {"leakedSa": _RAW_SA, "leakedOrg": _RAW_ORG, "hubProject": "secret-proj-1"}

        def call_viewer():
            with mock.patch.dict(app_module.ROUTER.routes, {key: (leaky, opts)}), \
                    mock.patch.object(app_module, "authenticate", return_value=VIEWER):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("GET", "/api/v1/ai/models")
                    r = conn.getresponse()
                    return r.status, json.loads(r.read())
                finally:
                    conn.close()

        # Prod fail-closed mode: scrubs leaks and logs warning, never leaks raw SA/org/hubProject.
        app.strict_viewer_output_guard = False
        with self.assertLogs("controlplane.security", level=logging.WARNING) as logs:
            st, body = call_viewer()
        self.assertEqual(st, 200)
        self.assertEqual(body["data"]["leakedSa"], "wo***@***.iam.gserviceaccount.com")
        self.assertEqual(body["data"]["leakedOrg"], "organizations/***")
        self.assertIsNone(body["data"]["hubProject"])
        self.assertTrue(any("viewer_output_guard_redacted route=/api/v1/ai/models" in m for m in logs.output))

        # CI strict mode: refuses leaky response (AssertionError -> HTTP 500).
        app.strict_viewer_output_guard = True
        st_strict, _ = call_viewer()
        self.assertEqual(st_strict, 500)

    def test_error_envelope_output_guard_post_auth_pre_auth_and_admin(self):
        """[P1-1] Non-admin and pre-auth JSON error envelopes (ApiError) must pass through the output guard."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = os.path.join(tmp.name, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: local\nstorage:\n  backend: memory\n")
        app = app_module.App(environ={"CONFIG_PATH": cfg})
        server = app_module.make_server(app, "127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        key = ("GET", "/api/v1/ai/models")
        _, opts = app_module.ROUTER.routes[key]

        def raise_leaky_409(_ctx):
            raise httpkit.ApiError(
                "conflict",
                f"Cannot modify {_RAW_SA} under {_RAW_ORG} billing {_RAW_BILLING}",
                details={"hubProject": "secret-proj-1", "protectedReason": "runtime_sa"},
            )

        def call_with_ident(ident, auth_side_effect=None):
            auth_patch = (
                mock.patch.object(app_module, "authenticate", side_effect=auth_side_effect)
                if auth_side_effect is not None
                else mock.patch.object(app_module, "authenticate", return_value=ident)
            )
            with mock.patch.dict(app_module.ROUTER.routes, {key: (raise_leaky_409, opts)}), auth_patch:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("GET", "/api/v1/ai/models")
                    r = conn.getresponse()
                    return r.status, json.loads(r.read())
                finally:
                    conn.close()

        # 1) Post-auth Viewer under prod fail-closed mode -> HTTP 409 scrubbed with zero leaks
        app.strict_viewer_output_guard = False
        with self.assertLogs("controlplane.security", level=logging.WARNING):
            st, body = call_with_ident(VIEWER)
        self.assertEqual(st, 409)
        dumped = json.dumps(body)
        self.assertNotIn(_RAW_SA, dumped)
        self.assertNotIn(_RAW_ORG, dumped)
        self.assertNotIn(_RAW_BILLING, dumped)
        self.assertNotIn("secret-proj-1", dumped)
        self.assertNotIn("runtime_sa", dumped)
        self.assertIn("wo***@***.iam.gserviceaccount.com", body["error"]["message"])
        self.assertIn("organizations/***", body["error"]["message"])
        self.assertIsNone(body["error"]["details"]["hubProject"])
        self.assertIsNone(body["error"]["details"]["protectedReason"])

        # 2) Post-auth Viewer under CI strict mode -> refuses leaky 409, returns clean HTTP 500
        app.strict_viewer_output_guard = True
        with self.assertLogs("controlplane.app", level=logging.ERROR):
            st_s, body_s = call_with_ident(VIEWER)
        self.assertEqual(st_s, 500)
        self.assertEqual(body_s["error"]["code"], "internal")
        self.assertNotIn(_RAW_SA, json.dumps(body_s))

        # 3) Pre-auth unauthenticated error -> sanitized in prod mode, refused in strict mode
        def fail_preauth(*_a, **_kw):
            raise httpkit.ApiError(
                "unauthenticated",
                f"Upstream auth rejected {_RAW_SA} in {_RAW_ORG}",
                details={"hubProject": "secret-proj-1"},
            )

        app.strict_viewer_output_guard = False
        with self.assertLogs("controlplane.security", level=logging.WARNING):
            st_pre, body_pre = call_with_ident(None, auth_side_effect=fail_preauth)
        self.assertEqual(st_pre, 401)
        self.assertNotIn(_RAW_SA, json.dumps(body_pre))
        self.assertNotIn(_RAW_ORG, json.dumps(body_pre))
        self.assertIsNone(body_pre["error"]["details"]["hubProject"])

        app.strict_viewer_output_guard = True
        with self.assertLogs("controlplane.app", level=logging.ERROR):
            st_pre_s, body_pre_s = call_with_ident(None, auth_side_effect=fail_preauth)
        self.assertEqual(st_pre_s, 500)
        self.assertNotIn(_RAW_SA, json.dumps(body_pre_s))

        # 4) Admin error envelope keeps full troubleshooting details intact
        app.strict_viewer_output_guard = True
        st_adm, body_adm = call_with_ident(ADMIN)
        self.assertEqual(st_adm, 409)
        self.assertEqual(body_adm["error"]["details"]["protectedReason"], "runtime_sa")
        self.assertIn(_RAW_SA, body_adm["error"]["message"])

        # 5) [P1-2] End-to-end Guest HTTP response with organizations/123456789012 -> guest_scrub turns digits
        #    into Unicode bullets, and strict_viewer_output_guard MUST still catch organizations/••••••••••••!
        def guest_org_route(_ctx):
            return {"note": "Scoped to " + _RAW_ORG}

        with mock.patch.dict(app_module.ROUTER.routes, {key: (guest_org_route, opts)}), \
                mock.patch.object(app_module, "authenticate", return_value=GUEST):
            app.strict_viewer_output_guard = True
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/api/v1/ai/models")
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 500)
            finally:
                conn.close()

            app.strict_viewer_output_guard = False
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/api/v1/ai/models")
                r = conn.getresponse()
                g_body = json.loads(r.read())
                self.assertEqual(r.status, 200)
                self.assertEqual(g_body["data"]["note"], "Scoped to organizations/***")
            finally:
                conn.close()

    def test_guest_bulleted_hierarchy_agent_punctuation_sa_strip_and_ci_bearer(self):
        """[P1-2, P1-3, P2-4] Regression tests for Guest Unicode bullets, agent URI punctuation,
        mask_sa_email whitespace stripping, and case-insensitive Bearer JWT matching."""
        # [P1-2] Guest mode rewrites 12 digits to Unicode bullets before sanitize_non_admin_payload
        scrubbed = security.guest_scrub({"note": "Scoped to organizations/123456789012 and folders/987654321098"})
        self.assertIn("organizations/" + security.BULLET * 12, scrubbed["note"])
        with self.assertRaises(AssertionError) as cm:
            security.sanitize_non_admin_payload(scrubbed, strict=True, route="/api/v1/guest-test")
        self.assertIn("gcp_hierarchy", str(cm.exception))
        cleaned_guest = security.sanitize_non_admin_payload(scrubbed, strict=False, route="/api/v1/guest-test")
        self.assertEqual(cleaned_guest["note"], "Scoped to organizations/*** and folders/***")
        security.sanitize_non_admin_payload(cleaned_guest, strict=True, route="/api/v1/guest-test")

        # [P1-3] Already-masked principal://agents.*** followed by container/sentence punctuation
        masked_punct = {
            "msg1": "Agent (principal://agents.***).",
            "msg2": "See principal://agents.***.",
            "msg3": "List [principal://agents.***], {principal://agents.***}; ok: principal://agents.***:",
        }
        out_strict = security.sanitize_non_admin_payload(masked_punct, strict=True, route="/api/v1/test")
        self.assertEqual(out_strict, masked_punct)
        out_prod = security.sanitize_non_admin_payload(masked_punct, strict=False, route="/api/v1/test")
        self.assertEqual(out_prod, masked_punct)

        # Raw agent URI followed by container/sentence punctuation preserves punctuation after redaction
        raw_punct = {"msg": f"Agent ({_RAW_AGENT}). See {_RAW_AGENT}:"}
        with self.assertRaises(AssertionError) as cm2:
            security.sanitize_non_admin_payload(raw_punct, strict=True, route="/api/v1/test")
        self.assertIn("agent_identity", str(cm2.exception))
        cleaned_punct = security.sanitize_non_admin_payload(raw_punct, strict=False, route="/api/v1/test")
        self.assertEqual(cleaned_punct["msg"], "Agent (principal://agents.***). See principal://agents.***:")
        security.sanitize_non_admin_payload(cleaned_punct, strict=True, route="/api/v1/test")
        self.assertEqual(
            security.redact_sa_and_agent_in_text(f"Agent ({_RAW_AGENT})."),
            "Agent (principal://agents.***).",
        )

        # [P2-4] mask_sa_email strips surrounding whitespace
        self.assertEqual(
            security.mask_sa_email("  worker@proj.iam.gserviceaccount.com  "),
            "wo***@***.iam.gserviceaccount.com",
        )
        self.assertEqual(
            security.mask_sa_email("  serviceAccount:worker@proj.iam.gserviceaccount.com  "),
            "wo***@***.iam.gserviceaccount.com",
        )
        # [P2-4] Case-insensitive Bearer JWT detection
        low_jwt = "bearer " + "eyJhbGciOiJSUzI1NiJ9." + "eyJzdWIiOiJ0ZXN0In0." + "sig9876543210"
        up_jwt = "BEARER " + "eyJhbGciOiJSUzI1NiJ9." + "eyJzdWIiOiJ0ZXN0In0." + "sig9876543210"
        for tok in (low_jwt, up_jwt):
            with self.assertRaises(AssertionError) as cm3:
                security.sanitize_non_admin_payload({"hdr": tok}, strict=True, route="/api/v1/test")
            self.assertIn("secret", str(cm3.exception))
            self.assertEqual(
                security.sanitize_non_admin_payload({"hdr": tok}, strict=False, route="/api/v1/test")["hdr"],
                "[redacted]",
            )


# ---------------------------------------------------------------------------
# 2. Multi-Layer Blocking Backend & Viewer Sanitization Tests
# ---------------------------------------------------------------------------

class MultiLayerBlockingTest(unittest.TestCase):
    def test_native_and_fallback_blocking_layers_and_viewer_sanitization(self):
        # A. Native Caps API v1.11.0 blocking_layers (verifies all exact Caps API layer enum aliases)
        native_row = {
            "blocking_layers": [
                {"layer": "user_manual_block", "services": ["antigravity"], "until": "2026-12-31T00:00:00Z",
                 "source": "manual", "projects": ["secret-proj-1"], "reason": "Manual hold"},
                {"layer": "group_block_rule", "services": ["antigravity"], "until": "2026-12-30T00:00:00Z",
                 "source": "group:ml-team", "projects": ["secret-proj-1"], "reason": "Group hold"},
                {"layer": "group_shared_pool", "services": ["antigravity"], "until": "2026-12-30T00:00:00Z",
                 "source": "group:pool-a", "projects": ["secret-proj-1"], "reason": "Pool exhausted"},
                {"layer": "auto_suspension", "services": ["antigravity"], "until": "2026-12-31T00:00:00Z",
                 "source": "policy", "projects": ["secret-proj-1"], "reason": "Cap exceeded"},
                {"layer": "project_hard_cap", "services": ["antigravity", "gemini_platform"],
                 "source": "project:secret-proj-1", "projects": ["secret-proj-1"], "reason": "Cap reached"},
                {"layer": "model_policy_violation", "services": ["gemini_platform"],
                 "source": "model_policy", "projects": ["secret-proj-1"], "reason": "Forbidden model"},
            ],
            "blocking_layer_count": 6,
            "multi_layer_blocked": True,
        }
        res = caps_governance.extract_blocking_layers(native_row)
        self.assertEqual(res["blockingLayerCount"], 6)
        self.assertTrue(res["multiLayerBlocked"])
        self.assertEqual(
            [x["layer"] for x in res["blockingLayers"]],
            ["manual_block", "group_block", "group_block", "usage_cap", "project_hard_cap", "model_policy"],
        )

        # B. Graceful backwards-compatible fallback (older Caps API without blocking_layers)
        legacy_row = {
            "status": "suspended",
            "block_source": "group:eng",
            "restore_at": "2026-12-31T00:00:00Z",
            "over_cap_reasons": ["cost"],
            "block": {"active": True, "services": ["antigravity"], "by": "admin@example.com",
                      "reason": "Manual ticket #123"},
            "projects": [{"project": "secret-proj-1", "hard_cap_blocked": True, "blocked_services": ["gemini_platform"]}],
        }
        fb = caps_governance.extract_blocking_layers(
            legacy_row,
            state="CAPPED_BY_TOOL",
            groups=[{"id": "eng", "blocked": True}],
            susp={"until": "2026-12-31T00:00:00Z"},
        )
        fb_kinds = {x["layer"] for x in fb["blockingLayers"]}
        self.assertTrue({"manual_block", "group_block", "usage_cap", "project_hard_cap"}.issubset(fb_kinds))
        self.assertTrue(fb["multiLayerBlocked"])
        self.assertGreaterEqual(fb["blockingLayerCount"], 4)

        # B2. [P1-5] Plain per-project user status/blocked_services must NOT trigger bogus project_hard_cap
        plain_per_project = caps_governance.extract_blocking_layers(
            {
                "status": "suspended",
                "projects": [
                    {"project": "proj-a", "status": "suspended", "over_cap": True,
                     "enforcement_status": "enforced", "blocked_services": ["antigravity"]},
                ],
            },
            state="CAPPED_BY_TOOL",
        )
        self.assertEqual([x["layer"] for x in plain_per_project["blockingLayers"]], ["usage_cap"])
        self.assertEqual(plain_per_project["blockingLayerCount"], 1)
        self.assertFalse(plain_per_project["multiLayerBlocked"])

        # Explicit project_caps entry DOES infer project_hard_cap
        explicit_pc = caps_governance.extract_blocking_layers(
            {
                "status": "active",
                "project_caps": [{"project": "proj-a", "status": "blocked", "services": ["gemini_platform"]}],
            },
            state="ENFORCEABLE_ALLOWED",
        )
        self.assertEqual([x["layer"] for x in explicit_pc["blockingLayers"]], ["project_hard_cap"])
        self.assertEqual(explicit_pc["blockingLayerCount"], 1)

        # B3. [P2-5] Legacy detail drawer merges groups_info BEFORE extract_blocking_layers
        ctx = support.FakeCtx()
        legacy_single = {
            "iamState": {
                "state": "CAPPED_BY_TOOL",
                "reason": None,
                "capsStatus": "suspended",
                "blockedServices": ["antigravity"],
                "groups": [],
                "projects": [],
                "suspension": {"until": "2026-12-31T00:00:00Z"},
                "overCapReasons": ["cost"],
                "blockingLayers": [{"layer": "usage_cap", "services": ["antigravity"], "until": "2026-12-31T00:00:00Z"}],
                "blockingLayerCount": 1,
                "multiLayerBlocked": False,
            },
            "capRow": {"status": "suspended", "restore_at": "2026-12-31T00:00:00Z", "over_cap_reasons": ["cost"]},
            "policy": {},
            "capsPolicy": {},
            "readable": True,
            "traced": True,
        }
        groups_info = {
            "groups": [{
                "id": "ml-team",
                "name": "ML Team",
                "blocked": True,
                "blockedServices": ["antigravity", "gemini_platform"],
                "blockUntil": "2026-12-30T00:00:00Z",
            }],
        }
        iam_out, _, _, _ = users._detail_iam_from_single(  # pylint: disable=protected-access
            ctx, "bob@example.com", legacy_single, groups_info=groups_info,
        )
        detail_kinds = [x["layer"] for x in (iam_out.get("blockingLayers") or [])]
        self.assertIn("group_block", detail_kinds)
        self.assertIn("usage_cap", detail_kinds)
        self.assertTrue(iam_out["multiLayerBlocked"])
        self.assertEqual(iam_out["blockingLayerCount"], 2)

        # C. Viewer redaction strips source, projects, reason while keeping layer, services, until, count, multiLayerBlocked
        san = caps_governance.sanitize_blocking_layers_viewer(res["blockingLayers"])
        self.assertEqual(len(san), 6)
        for item in san:
            self.assertEqual(set(item.keys()), {"layer", "services", "until"})
        dumped = json.dumps(san)
        for secret in ("secret-proj-1", "ml-team", "pool-a", "Group hold", "Cap reached", "Forbidden model"):
            self.assertNotIn(secret, dumped)


# ---------------------------------------------------------------------------
# 3. Auto-Discovery Route Invariants (RBAC, CSRF, NaN, Cache, Output Guard, State, Emojis)
# ---------------------------------------------------------------------------

class RouteSecurityInvariantsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.caps_srv, cls.caps_state, cls.caps_url = fake_caps_api.start_fake_caps(_build_rich_fake_caps())

        cfg_path = os.path.join(cls.tmp.name, "config.yaml")
        cfg_body = """workspace:
  project_id: demo-project
  projects: [demo-project, secret-proj-1]
  audit_dataset: ge_analytics
  timezone: UTC
  billing:
    account_id: "%s"
    dataset: billing_export
    table: gcp_billing_export_resource_v1_012345_6789AB_CDEF01
modules:
  overview: true
  gemini_enterprise: true
  notebooklm: true
  agent_gateway: true
  agent_registry: true
  agent_deployments: true
  model_armor: true
  model_usage: true
  finops: true
  chargeback: true
  users: true
  antigravity: true
  telemetry: true
  analyst: true
security:
  auth_mode: google
  admins: [admin@example.com, "%s"]
  allowed_users: [viewer@example.com]
  guest_access: true
  guest_redact_terms: [secret-proj-1]
  mask_pii_for_viewers: true
governance:
  antigravity:
    scheduler_invokers: ["%s"]
    access_role: "organizations/123456789012/roles/customAccess"
    privileged_roles: ["organizations/123456789012/roles/customPriv"]
    extra_access_roles: ["organizations/123456789012/roles/customExtra"]
telemetry:
  routing:
    exclusion_filters: ['protoPayload.authenticationInfo.principalEmail="%s" AND resource.labels.org="organizations/123456789012"']
storage:
  backend: memory
""" % (_RAW_BILLING, _RAW_SA, _RAW_SA, _RAW_SA)
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write(cfg_body)

        environ = {
            "CONFIG_PATH": cfg_path,
            "SESSION_SECRET": "s" * 48,
            "CAPS_API_BASE_URL": cls.caps_url,
            "CAPS_API_KEY": fake_caps_api.API_KEY,
            "ACP_STRICT_VIEWER_GUARD": "1",
        }
        with mock.patch.dict(os.environ, {"CONFIG_PATH": cfg_path}):
            cls.app = app_module.App(environ=environ)
        cls.app.gcp = _SyntheticStubGcp()
        cls.app.registry = app_module.SchemaRegistry(cls.app.gcp)
        cls.app.ai.catalog = lambda _settings: ([{"id": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"}], "ok")
        # Prevent rate-limiter interference across exhaustive multi-hundred-request meta-tests.
        for bucket in list(cls.app.limiter.limits):
            cls.app.limiter.limits[bucket] = 100000
        # Seed a chargeback org tree whose units use non-GCP parent IDs to prove parent IDs survive,
        # along with live-like service-account actor metadata across pricing, org_model, chargeback closes,
        # and telemetry connectors so strict viewer guard permanently enforces explicit viewer_view redaction!
        settings_store.aux_docs(cls.app).mutate(
            org_model.DOC,
            lambda d: d.update({
                "version": 1,
                "updatedAt": "2026-12-27T00:00:00Z",
                "updatedBy": _RAW_SA,
                "source": {"kind": "csv", "importedAt": "2026-12-27T00:00:00Z", "importedBy": _RAW_SA},
                "units": {
                    "u_0000000001": {"name": "HQ", "parent": None, "costCenter": "CC-001"},
                    "u_0000000002": {"name": "Engineering", "parent": "u_0000000001", "costCenter": "CC-100"},
                },
                "members": {"alice@example.com": "u_0000000002", "bob@example.com": "u_0000000002"},
                "projects": {},
            }),
        )
        cls.app.settings.mutate_pricing(
            lambda st: st.update({
                "syncedAt": "2026-12-27T07:00:00Z",
                "syncedBy": _RAW_SA,
                "trigger": "scheduled",
                "lastError": f"Catalog probe warning for {_RAW_SA} under {_RAW_ORG}",
                "sources": [{"id": "cloud_billing_catalog", "status": "ok", "detail": f"checked by {_RAW_SA}"}],
                "alerts": [{
                    "id": "chg_liveguard01",
                    "at": "2026-12-27T07:00:00Z",
                    "kind": "model_price",
                    "target": "gemini-4-hydrogen",
                    "label": "Gemini 4 Hydrogen",
                    "field": "input",
                    "before": 1.0,
                    "after": 1.1,
                    "pctChange": 10.0,
                    "currency": "USD",
                    "source": f"catalog:{_RAW_BILLING}",
                    "acknowledgedAt": None,
                    "acknowledgedBy": _RAW_SA,
                }],
            }),
            _RAW_SA,
            bump_cache=False,
        )
        settings_store.aux_docs(cls.app).mutate(
            chargeback.CLOSES_DOC,
            lambda d: d.update({
                "closes": [{
                    "month": "2026-11",
                    "closeId": "c_202611_1",
                    "doc": "chargeback_close_2026_11_1",
                    "closedAt": "2026-12-01T00:00:00Z",
                    "closedBy": _RAW_SA,
                    "orgVersion": 1,
                    "inputsSha256": "a" * 64,
                    "rows": 1,
                }],
            }),
        )
        cls.app.settings.save_connectors(
            lambda conns: conns.append({
                "id": "conn_liveguard1",
                "name": f"Billing & Audit Connector ({_RAW_BILLING})",
                "source": "logging",
                "enabled": True,
                "bigquery": {
                    "project": "demo-project",
                    "dataset": "billing_export",
                    "table": "gcp_billing_export_resource_v1_012345_6789AB_CDEF01",
                },
                "logging": {
                    "filter": f'protoPayload.authenticationInfo.principalEmail="{_RAW_SA}" AND resource.labels.org="{_RAW_ORG}"',
                },
                "meta": {"title": f"Audit for {_RAW_SA}", "what": f"Folder {_RAW_FOLDER}"},
                "mapping": {"time": "timestamp", "user": "protoPayload.authenticationInfo.principalEmail",
                            "operation": "protoPayload.methodName", "status": "severity"},
                "createdAt": "2026-12-27T00:00:00Z",
                "createdBy": _RAW_SA,
                "updatedAt": "2026-12-27T01:00:00Z",
                "updatedBy": _RAW_SA,
            }),
            _RAW_SA,
        )
        from controlplane.services import budgets as budgets_mod
        settings_store.aux_docs(cls.app).mutate(
            budgets_mod.DOC,
            lambda d: d.update({
                "version": 1,
                "updatedAt": "2026-12-27T00:00:00Z",
                "updatedBy": _RAW_SA,
                "nodes": [],
            }),
        )
        cls.server = app_module.make_server(cls.app, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.caps_srv.shutdown()
        cls.caps_srv.server_close()
        cls.tmp.cleanup()

    def _raw_request(self, method, path, headers=None, body=None, ident=None):
        def _do():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                raw = resp.read()
                cookies = resp.headers.get_all("Set-Cookie") or []
                parsed = json.loads(raw) if raw[:1] == b"{" else raw
                return resp.status, parsed, cookies
            finally:
                conn.close()

        if ident is not None:
            with mock.patch.object(app_module, "authenticate", return_value=ident):
                return _do()
        return _do()

    def _csrf_headers(self):
        status, body, cookies = self._raw_request("GET", "/api/v1/auth/state")
        self.assertEqual(status, 200)
        token = body["data"]["csrfToken"]
        pair = next((c.split(";", 1)[0] for c in cookies if "cp_csrf=" in c), "cp_csrf=" + token)
        return {
            "Cookie": pair,
            "X-CSRF-Token": token,
            "Content-Type": "application/json",
        }

    def test_01_every_write_route_enforces_admin_except_explicit_allowlist(self):
        non_admin_writes = set()
        write_methods = {"POST", "PUT", "PATCH", "DELETE"}
        for (method, path), (_fn, opts) in app_module.ROUTER.routes.items():
            if method not in write_methods:
                continue
            if not opts.get("admin"):
                non_admin_writes.add(path)
        self.assertEqual(
            non_admin_writes,
            ALLOWED_NON_ADMIN_WRITE_ROUTES,
            "Unexpected non-admin write routes discovered: extra=%s missing=%s"
            % (sorted(non_admin_writes - ALLOWED_NON_ADMIN_WRITE_ROUTES),
               sorted(ALLOWED_NON_ADMIN_WRITE_ROUTES - non_admin_writes)),
        )

    def test_02_every_write_route_enforces_csrf_origin_and_content_type(self):
        base_hdrs = self._csrf_headers()
        write_routes = sorted(
            (m, p) for (m, p) in app_module.ROUTER.routes if m in ("POST", "PUT", "PATCH", "DELETE")
        )
        self.assertGreater(len(write_routes), 30)
        body = b"{}"
        for method, path in write_routes:
            # 1. Missing CSRF header & cookie -> 403
            st, payload, _ = self._raw_request(
                method, path,
                headers={"Content-Type": "application/json"},
                body=body, ident=ADMIN,
            )
            self.assertEqual(st, 403, f"{method} {path} accepted missing CSRF: {payload}")

            # 2. Wrong CSRF token -> 403
            bad_tok = dict(base_hdrs)
            bad_tok["X-CSRF-Token"] = "X" * 43
            st, payload, _ = self._raw_request(method, path, headers=bad_tok, body=body, ident=ADMIN)
            self.assertEqual(st, 403, f"{method} {path} accepted wrong CSRF: {payload}")

            # 3. Sec-Fetch-Site: cross-site -> 403
            cross = dict(base_hdrs, **{"Sec-Fetch-Site": "cross-site"})
            st, payload, _ = self._raw_request(method, path, headers=cross, body=body, ident=ADMIN)
            self.assertEqual(st, 403, f"{method} {path} accepted cross-site request: {payload}")

            # 4. Content-Type: text/plain -> 403
            plain = dict(base_hdrs, **{"Content-Type": "text/plain"})
            st, payload, _ = self._raw_request(method, path, headers=plain, body=body, ident=ADMIN)
            self.assertEqual(st, 403, f"{method} {path} accepted text/plain: {payload}")

            # 5. Cross-origin Origin header -> 403 even with valid CSRF cookie + header + JSON
            evil_origin = dict(base_hdrs, **{"Origin": "https://evil.example"})
            st, payload, _ = self._raw_request(method, path, headers=evil_origin, body=body, ident=ADMIN)
            self.assertEqual(st, 403, f"{method} {path} accepted evil Origin: {payload}")

            # 6. Origin: null -> 403 even with valid CSRF cookie + header + JSON
            null_origin = dict(base_hdrs, **{"Origin": "null"})
            st, payload, _ = self._raw_request(method, path, headers=null_origin, body=body, ident=ADMIN)
            self.assertEqual(st, 403, f"{method} {path} accepted null Origin: {payload}")

    def test_02b_same_origin_write_succeeds_while_evil_and_null_origin_fail_csrf(self):
        """HO-FS-P2-02: Same-origin Origin succeeds on live HTTP POST; evil/null/wrong-port Origins fail with 403 csrf_failed."""
        base_hdrs = self._csrf_headers()
        body = json.dumps({"page": "overview", "widgets": []}).encode("utf-8")

        # Same-origin Origin: http://127.0.0.1:<port> succeeds
        good_hdrs = dict(base_hdrs, Origin=f"http://127.0.0.1:{self.port}")
        st, payload, _ = self._raw_request("POST", "/api/v1/layouts", headers=good_hdrs, body=body, ident=ADMIN)
        self.assertEqual(st, 200, f"Same-origin POST failed: {payload}")

        # Evil, null, malformed, and port-mismatched Origins are rejected with 403 csrf_failed
        for bad_origin in (
            "https://evil.example",
            "null",
            "http://127.0.0.1:9",
            "https://127.0.0.1/path",
            "not-a-valid-origin",
        ):
            bad_hdrs = dict(base_hdrs, Origin=bad_origin)
            st, payload, _ = self._raw_request("POST", "/api/v1/layouts", headers=bad_hdrs, body=body, ident=ADMIN)
            self.assertEqual(st, 403, f"Origin={bad_origin!r} was not rejected: {payload}")
            self.assertEqual(payload["error"]["code"], "csrf_failed", f"Origin={bad_origin!r}: {payload}")

    def test_03_every_json_write_route_rejects_nan_and_infinity(self):
        hdrs = self._csrf_headers()
        write_routes = sorted(
            (m, p) for (m, p) in app_module.ROUTER.routes if m in ("POST", "PUT", "PATCH", "DELETE")
        )
        for method, path in write_routes:
            for bad_body in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}'):
                st, payload, _ = self._raw_request(method, path, headers=hdrs, body=bad_body, ident=ADMIN)
                self.assertEqual(
                    st, 400,
                    f"{method} {path} failed to reject {bad_body!r} with 400 (got {st}: {payload})",
                )

    def test_04_every_route_cache_param_is_referenced_by_handler(self):
        svc_root = SRC_ROOT / "controlplane" / "services"
        all_svc_src = {p.stem: p.read_text(encoding="utf-8") for p in svc_root.glob("*.py")}
        for path, params in app_module.ROUTE_CACHE_PARAMS.items():
            self.assertIn(("GET", path), app_module.ROUTER.routes, f"Orphan ROUTE_CACHE_PARAMS entry: {path}")
            fn, _opts = app_module.ROUTER.routes[("GET", path)]
            mod_name = getattr(fn, "__module__", "").rsplit(".", 1)[-1]
            if mod_name == "caps_governance" and getattr(fn, "__closure__", None):
                for cell in fn.__closure__:
                    if callable(cell.cell_contents) and hasattr(cell.cell_contents, "__module__"):
                        mod_name = cell.cell_contents.__module__.rsplit(".", 1)[-1]
                        break
            txt = all_svc_src.get(mod_name, "")
            if mod_name in ("caps_groups", "caps_control", "caps_chargeback"):
                txt += "\n" + all_svc_src.get("caps_governance", "") + "\n" + all_svc_src.get("governance", "")
            for p in params:
                if p == "project":
                    continue
                self.assertTrue(
                    (f'"{p}"' in txt or f"'{p}'" in txt),
                    f"ROUTE_CACHE_PARAMS[{path!r}] declares unused param {p!r} (not in {mod_name}.py)",
                )

    def test_05_every_refreshable_route_prevents_viewer_and_guest_cache_eviction(self):
        refreshable_routes = sorted(
            path for (m, path), (_fn, opts) in app_module.ROUTER.routes.items()
            if m == "GET" and opts.get("refreshable")
        )
        self.assertGreaterEqual(len(refreshable_routes), 4)
        for path in refreshable_routes:
            key = ("GET", path)
            _orig_fn, opts = app_module.ROUTER.routes[key]
            calls = []

            def _stub_handler(ctx, _calls=calls):
                _calls.append(dict(ctx.params))
                return {"ok": True, "seq": len(_calls)}

            self.app.cache.clear()
            with mock.patch.dict(app_module.ROUTER.routes, {key: (_stub_handler, opts)}):
                # Admin warms cache
                st1, _b1, _ = self._raw_request("GET", path, ident=ADMIN)
                self.assertEqual((st1, len(calls)), (200, 1), path)
                # Viewer ?refresh=1&fresh=1 MUST hit cache without calling handler
                st2, b2, _ = self._raw_request("GET", path + "?refresh=1&fresh=1", ident=VIEWER)
                self.assertEqual((st2, b2["meta"]["cached"]), (200, True), path)
                self.assertEqual(len(calls), 1, f"Viewer evicted cache on {path}")
                # Guest ?refresh=1 MUST hit cache without calling handler
                st3, b3, _ = self._raw_request("GET", path + "?refresh=1", ident=GUEST)
                self.assertEqual((st3, b3["meta"]["cached"]), (200, True), path)
                self.assertEqual(len(calls), 1, f"Guest evicted cache on {path}")
                # Admin ?refresh=1 DOES evict cache and recompute
                st4, _b4, _ = self._raw_request("GET", path + "?refresh=1", ident=ADMIN)
                self.assertEqual((st4, len(calls)), (200, 2), path)

    def test_06_every_get_route_passes_strict_output_guard_for_viewer_and_guest(self):
        self.assertTrue(self.app.strict_viewer_output_guard)
        self.app.cache.clear()
        bob_uid = security.uid_for("bob@example.com")
        query_overrides = {
            "/api/v1/users/detail": f"?uid={bob_uid}&part=core",
            "/api/v1/models/detail": "?model=gemini-4-hydrogen",
            "/api/v1/agent-platform/agent": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/agent-platform/agent/telemetry": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/agent-platform/agent/models": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/agent-platform/agent/revisions": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/agent-platform/agent/traces": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/agent-platform/agent/trace": "?project=demo-project&region=us-central1&engine=999&trace=" + ("a" * 32),
            "/api/v1/agent-platform/agent/topology": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/agent-platform/agent/evaluation": "?project=demo-project&region=us-central1&engine=999",
            "/api/v1/telemetry/connectors/data": "?id=conn_liveguard1",
        }
        raw_leak_markers = (
            "secret-proj-1.iam.gserviceaccount.com",
            "org-123456789012.system.id.goog",
            "projects/123456789012/locations",
            _RAW_ORG,
            _RAW_FOLDER,
            _RAW_BILLING,
            "012345_6789AB_CDEF01",
        )
        get_routes = sorted(
            (path, opts) for (m, path), (_fn, opts) in app_module.ROUTER.routes.items() if m == "GET"
        )
        self.assertGreater(len(get_routes), 50)

        for path, opts in get_routes:
            full_path = path + query_overrides.get(path, "")
            # Warm cache as Admin first (except public/session routes) so viewer_view runs on real cached data!
            if not opts.get("public") and path not in ("/api/v1/session", "/api/v1/bootstrap", "/api/v1/layouts"):
                self._raw_request("GET", full_path, ident=ADMIN)

            for role_name, ident in (("viewer", VIEWER), ("guest", GUEST)):
                st, payload, _ = self._raw_request("GET", full_path, ident=ident)
                if opts.get("admin_read"):
                    self.assertEqual(st, 403, f"{role_name} reached admin_read route {path}: {st}")
                    continue
                if path == "/api/v1/governance/antigravity/model-control":
                    self.assertEqual(st, 410, f"Retired route {path} returned {st}")
                    continue
                if path in ("/api/v1/telemetry/connectors/data", "/api/v1/agent-platform/agent/trace"):
                    self.assertIn(st, (200, 404), f"{role_name} {full_path} unexpected status {st}: {payload}")
                else:
                    self.assertEqual(
                        st, 200,
                        f"{role_name} {full_path} failed strict viewer guard or errored (HTTP {st}): {payload}",
                    )
                if st == 200:
                    # Independently verify strict guard passes with zero hits
                    security.sanitize_non_admin_payload(payload, strict=True, route=path)
                    dumped = json.dumps(payload)
                    for marker in raw_leak_markers:
                        self.assertNotIn(
                            marker, dumped,
                            f"{role_name} {full_path} leaked raw marker {marker!r}",
                        )
                    # Verify chargeback org-unit parent IDs are preserved untouched!
                    if path == "/api/v1/org/tree" and role_name == "viewer":
                        units = {u["id"]: u for u in (payload["data"].get("units") or []) if isinstance(u, dict)}
                        self.assertIn("u_0000000002", units)
                        self.assertEqual(units["u_0000000002"]["parent"], "u_0000000001")
                    # Verify multi-layer blockingLayers are present and sanitized for Viewer on bob@example.com
                    if path == "/api/v1/governance/antigravity/status" and role_name == "viewer":
                        bob_rows = [u for u in (payload["data"].get("users") or []) if u.get("uid") == bob_uid]
                        self.assertEqual(len(bob_rows), 1)
                        self.assertTrue(bob_rows[0]["multiLayerBlocked"])
                        self.assertEqual(bob_rows[0]["blockingLayerCount"], 3)
                        for layer in bob_rows[0]["blockingLayers"]:
                            self.assertNotIn("source", layer)
                            self.assertNotIn("projects", layer)
                            self.assertNotIn("reason", layer)
                    if path == "/api/v1/users/detail" and role_name == "viewer":
                        iam = payload["data"].get("iam") or {}
                        self.assertTrue(iam.get("multiLayerBlocked"))
                        self.assertEqual(iam.get("blockingLayerCount"), 3)
                        for layer in iam.get("blockingLayers") or []:
                            self.assertNotIn("source", layer)
                            self.assertNotIn("projects", layer)
                            self.assertNotIn("reason", layer)

    def test_07_state_loaders_survive_malformed_nested_json(self):
        for bad in (123, ["bad"], "bad"):
            a = settings_store.sanitize_auth({
                "requests": bad, "lastLogin": bad, "revoked": bad, "accounts": bad, "blocked": bad,
            })
            self.assertIsInstance(a["requests"], list)
            self.assertIsInstance(a["accounts"], dict)
            self.assertIsInstance(a["blocked"], dict)

            g = settings_store.sanitize_governance({
                "exceptions": bad, "suspensions": bad, "notified": bad, "deny": bad,
            })
            self.assertIsInstance(g["exceptions"], list)
            self.assertIsInstance(g["notified"], dict)

            p = settings_store.sanitize_pricing({
                "models": bad, "sources": bad, "alerts": bad, "catalogServices": bad, "unitPrices": bad,
            })
            self.assertIsInstance(p["models"], dict)
            self.assertIsInstance(p["alerts"], list)

            ctx = support.FakeCtx()
            aux = settings_store.aux_docs(ctx.app)
            aux.mutate(telemetry_routing.STATE_DOC, lambda d, b=bad: d.update({
                "routes": b, "events": b, "lastEnforcement": b,
            }))
            tr = telemetry_routing.load_state(ctx)
            self.assertIsInstance(tr["routes"], list)
            self.assertIsInstance(tr["events"], list)
            self.assertIsInstance(telemetry_routing.alert_summary(ctx.app), dict)

            aux.mutate(maintenance.DOC, lambda d, b=bad: d.update({"runs": b}))
            self.assertIsInstance(maintenance.status(ctx.app), dict)

            aux.mutate(chargeback.CLOSES_DOC, lambda d, b=bad: d.update({"closes": b}))
            self.assertIsInstance(chargeback._closes(ctx), list)  # pylint: disable=protected-access

    def test_09_all_new_viewer_views_redact_live_sa_agent_org_billing_without_mutation(self):
        from controlplane.services import (
            agent_activity, agent_detail, caps_budgets, gemini_enterprise, model_armor, telemetry,
        )
        cases = [
            ("model_armor.events", model_armor.events_viewer_view, {
                "items": [{"email": _RAW_SA, "reason": f"Blocked {_RAW_AGENT} under {_RAW_ORG} ({_RAW_BILLING})"}],
                "total": 1,
            }),
            ("gemini_enterprise.file_uploads", gemini_enterprise.file_uploads_viewer_view, {
                "items": [{"email": _RAW_SA}, {"email": _RAW_AGENT}],
                "total": 2,
            }),
            ("agent_activity.summary", agent_activity.summary_viewer_view, {
                "byUser": [{"email": _RAW_SA}],
                "recent": [{"email": _RAW_AGENT,
                            "resource": f"projects/123456789012/serviceAccounts/{_RAW_SA}/billingAccounts/{_RAW_BILLING}"}],
            }),
            ("agent_detail.evaluation", agent_detail.evaluation_viewer_view, {
                "monitors": [{"id": "m1", "message": f"IAM error for {_RAW_SA} in {_RAW_FOLDER}"}],
            }),
            ("caps_budgets.budgets_no_caps_projects", caps_budgets.budgets_viewer_view, {
                "updatedBy": _RAW_SA, "nodes": [],
            }),
            ("telemetry.connectors_nested", telemetry.connectors_viewer_view, {
                "connectors": [{
                    "id": "c1",
                    "name": f"Conn {_RAW_BILLING}",
                    "createdBy": _RAW_SA,
                    "bigquerySink": f"demo.gcp_billing_export_v1_012345_6789AB_CDEF01",
                    "bigquery": {"dataset": "billing_export", "table": f"t_{_RAW_BILLING}"},
                    "catalog": {
                        "id": f"bq:{_RAW_BILLING}",
                        "titleParams": {"name": f"tbl_{_RAW_BILLING}", "log": f"{_RAW_FOLDER}/logs/audit"},
                        "whatParams": {"log": f"{_RAW_ORG}/logs/admin"},
                        "resources": [f"{_RAW_FOLDER}/res"],
                    },
                    "meta": {"title": f"For {_RAW_SA}", "group": _RAW_ORG},
                }],
            }),
            ("telemetry.connector_data", telemetry.connector_data_viewer_view, {
                "connector": {"id": "c1", "createdBy": _RAW_SA},
                "topUsers": [{"user": _RAW_SA, "count": 3}, {"user": _RAW_AGENT, "count": 1}],
                "topOperations": [{"operation": f"{_RAW_ORG}/ops/{_RAW_SA}", "count": 2}],
                "topStatuses": [{"status": f"ERR:{_RAW_FOLDER}", "count": 1}],
                "recent": [{"user": _RAW_SA, "operation": _RAW_AGENT, "status": _RAW_BILLING}],
                "valueNames": {"operation": {_RAW_ORG: _RAW_SA}},
            }),
        ]
        for label, fn, raw in cases:
            orig = copy.deepcopy(raw)
            cleaned = fn(raw)
            self.assertEqual(raw, orig, f"{label} mutated input")
            security.sanitize_non_admin_payload({"data": cleaned}, strict=True, route="/api/v1/" + label)

    def test_08_zero_emojis_in_src(self):
        offenders = []
        exts = {".py", ".js", ".html", ".css", ".yaml", ".yml", ".json", ".md"}
        for path in sorted(SRC_ROOT.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in exts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for m in _EMOJI_RE.finditer(text):
                offenders.append((str(path.relative_to(REPO_ROOT)), hex(ord(m.group(0)))))
                break
        self.assertEqual(offenders, [], f"Emoji characters found in src/: {offenders}")


if __name__ == "__main__":
    unittest.main()
