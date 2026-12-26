"""Permanent regression tests for ACP Security, Notification, and Compound Parity fixes (v2.11.5).

Covers:
- SEC-P0-02: Cloud Run stripped OIDC dual-header/IAP rejection, NaN/Infinity/iat/nbf/https validation,
  Terraform & deploy.sh CLOUD_RUN_INVOKER_IAM=false under IAP.
- SEC-P1-01: Viewer/Guest RBAC redaction across all 8 GET endpoints without mutating cached payloads.
- SEC-P1-02: Type-safe dict_field/list_field state-loader resilience on malformed nested JSON.
- SEC-P2-01: Admin-only ?refresh=1/?fresh=1 cache eviction and ROUTE_CACHE_PARAMS handler usage parity.
- SEC-P2-02, SEC-P2-03, SEC-P2-05, SEC-P2-06, SEC-P3-01, SEC-P3-02, SEC-P3-04, SEC-P3-06.
- NTF-P1-08, NTF-P1-09, NTF-P1-10, NTF-P2-08..11, P3-01.
- CMP-P2-03, CMP-P2-04, CMP-P2-06.
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import http.client
import importlib.util
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ and tests/unit/ on sys.path)
import fake_caps_api

from controlplane import app as app_module
from controlplane import caps_client, config, httpkit, security, settings_store
from controlplane.httpkit import ApiError
from controlplane.security import Identity
from controlplane.services import (
    agent_detail,
    base as svc_base,
    budget_alerts,
    budgets,
    caps_chargeback,
    caps_control,
    caps_governance,
    caps_groups,
    caps_wtu,
    chargeback,
    ge_features,
    governance,
    maintenance,
    org_model,
    pricing_sync,
    system,
    telemetry_routing,
    users,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
ADMIN = Identity("admin@example.com", "admin", "google", "google:admin@example.com")
VIEWER = Identity("viewer@example.com", "viewer", "google", "google:viewer@example.com")
GUEST = Identity("", "viewer", "guest", "guest:198.51.100.7")


def _b64(obj):
    raw = obj.encode("utf-8") if isinstance(obj, str) else json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _stripped_jwt(payload_obj_or_str):
    return "%s.%s.%s" % (_b64({"alg": "RS256", "typ": "JWT"}), _b64(payload_obj_or_str),
                         security.STRIPPED_SIGNATURE_SENTINEL)


# ---------------------------------------------------------------------------
# 1. SEC-P0-02: Stripped OIDC, IAP dual-header, JSON constants, iat, https, IaC
# ---------------------------------------------------------------------------

class SecP002StrippedOidcAndIapTest(unittest.TestCase):
    SA = "sched@demo-project.iam.gserviceaccount.com"
    BASE = "https://dash.example.com"

    def _valid_claims(self, **overrides):
        now = int(time.time())
        c = {
            "iss": "https://accounts.google.com",
            "aud": self.BASE,
            "iat": now - 10,
            "exp": now + 300,
            "email": self.SA,
            "email_verified": True,
        }
        c.update(overrides)
        return c

    def _settings(self, auth_mode="google"):
        s = support.make_settings(security={"auth_mode": auth_mode, "public_base_url": self.BASE})
        s["governance"]["antigravity"]["scheduler_invokers"] = [self.SA]
        return s

    def test_stripped_oidc_rejects_iap_mode_and_dual_headers(self):
        verifier = security.IapVerifier()
        env = {"K_SERVICE": "ai-control-plane", "CLOUD_RUN_INVOKER_IAM": "true",
               "RUNTIME_SERVICE_ACCOUNT": self.SA}
        tok = _stripped_jwt(self._valid_claims())

        # Allowed in non-IAP mode without IAP/Serverless headers.
        ident = security.scheduler_identity(
            {"Authorization": "Bearer " + tok}, self._settings("google"), verifier,
            "/api/v1/system/maintenance", environ=env,
        )
        self.assertEqual(ident.email, self.SA)

        # Rejected when auth_mode=iap or auth_mode=auto on Cloud Run (resolves to iap).
        for mode in ("iap", "auto"):
            with self.assertRaises(ApiError) as cm:
                security.scheduler_identity(
                    {"Authorization": "Bearer " + tok}, self._settings(mode), verifier,
                    "/api/v1/system/maintenance", environ=env,
                )
            self.assertEqual(cm.exception.status, 401, mode)

        # Rejected in verify_google_oidc directly when auth_mode="iap", env AUTH_MODE=iap/auto, or IAP/Serverless headers present.
        with self.assertRaises(ValueError):
            verifier.verify_google_oidc(tok, [self.BASE], environ=env, root_audiences=[self.BASE], auth_mode="iap")
        for env_mode in ("iap", "auto"):
            env_with_mode = dict(env, AUTH_MODE=env_mode)
            with self.assertRaises(ValueError, msg=env_mode):
                verifier.verify_google_oidc(tok, [self.BASE], environ=env_with_mode, root_audiences=[self.BASE])
        for hdrs in (
            {security.IAP_HEADER: "iap-jwt"},
            {"X-Serverless-Authorization": "Bearer invoker.SIGNATURE_REMOVED_BY_GOOGLE"},
            {"x-serverless-authorization": "Bearer invoker.SIGNATURE_REMOVED_BY_GOOGLE"},
        ):
            with self.assertRaises(ValueError, msg=hdrs):
                verifier.verify_google_oidc(tok, [self.BASE], environ=env, root_audiences=[self.BASE], headers=hdrs)
            req_hdrs = dict(hdrs, Authorization="Bearer " + tok)
            with self.assertRaises(ApiError) as cm:
                security.scheduler_identity(
                    req_hdrs, self._settings("google"), verifier, "/api/v1/system/maintenance", environ=env,
                )
            self.assertEqual(cm.exception.status, 401, hdrs)

    def test_stripped_oidc_rejects_nan_missing_or_stale_iat_and_http_aud(self):
        verifier = security.IapVerifier()
        env = {"K_SERVICE": "ai-control-plane", "CLOUD_RUN_INVOKER_IAM": "true"}
        now = int(time.time())

        # Non-standard JSON NaN/Infinity in exp/iat/nbf rejected.
        for bad_json in (
            '{"iss":"https://accounts.google.com","aud":"https://dash.example.com","iat":%d,"exp":NaN,"email":"%s","email_verified":true}' % (now - 10, self.SA),
            '{"iss":"https://accounts.google.com","aud":"https://dash.example.com","iat":%d,"exp":Infinity,"email":"%s","email_verified":true}' % (now - 10, self.SA),
            '{"iss":"https://accounts.google.com","aud":"https://dash.example.com","iat":NaN,"exp":%d,"email":"%s","email_verified":true}' % (now + 300, self.SA),
            '{"iss":"https://accounts.google.com","aud":"https://dash.example.com","iat":%d,"exp":%d,"nbf":NaN,"email":"%s","email_verified":true}' % (now - 10, now + 300, self.SA),
        ):
            with self.assertRaises(ValueError, msg=bad_json):
                verifier.verify_google_oidc(_stripped_jwt(bad_json), [self.BASE], environ=env,
                                            root_audiences=[self.BASE])

        # Missing iat, iat <= 0, exp - iat > 86400, cur_time - iat > 86400 rejected.
        missing_iat = self._valid_claims()
        missing_iat.pop("iat")
        for bad_claims in (
            missing_iat,
            self._valid_claims(iat=0),
            self._valid_claims(iat=-5),
            self._valid_claims(iat=now - 10, exp=now + 90000),
            self._valid_claims(iat=now - 90000, exp=now + 300),
        ):
            with self.assertRaises(ValueError, msg=bad_claims):
                verifier.verify_google_oidc(_stripped_jwt(bad_claims), [self.BASE], environ=env,
                                            root_audiences=[self.BASE])

        # http:// audience rejected.
        http_tok = _stripped_jwt(self._valid_claims(aud="http://dash.example.com"))
        with self.assertRaises(ValueError):
            verifier.verify_google_oidc(http_tok, ["http://dash.example.com"], environ=env,
                                        root_audiences=["http://dash.example.com"])

    def test_terraform_and_deploy_disable_cloud_run_invoker_iam_when_iap_enabled(self):
        tf = (REPO_ROOT / "terraform" / "main.tf").read_text(encoding="utf-8")
        self.assertIn('CLOUD_RUN_INVOKER_IAM = (!var.enable_iap && !var.no_invoker_iam_check) ? "true" : "false"', tf)
        deploy_sh = (REPO_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"AUTH_MODE=iap[^\n]*CLOUD_RUN_INVOKER_IAM=true", deploy_sh), [])
        self.assertGreaterEqual(len(re.findall(r"AUTH_MODE=iap[^\n]*CLOUD_RUN_INVOKER_IAM=false", deploy_sh)), 2)
        self.assertNotIn("Direct Cloud Run IAP (setting CLOUD_RUN_INVOKER_IAM=true", deploy_sh)
        self.assertIn("Direct Cloud Run IAP (setting CLOUD_RUN_INVOKER_IAM=false", deploy_sh)
        self.assertIn('_oauth_val_err="$(umask 077; mktemp)"', deploy_sh)
        self.assertIn('_iap_val_err="$(umask 077; mktemp)"', deploy_sh)


# ---------------------------------------------------------------------------
# 2. SEC-P1-01: All 8 GET endpoints Viewer/Guest RBAC redaction
# ---------------------------------------------------------------------------

class SecP101ViewerRbacAllEightEndpointsTest(unittest.TestCase):
    def test_all_eight_routes_register_viewer_view_and_redact_without_mutating_cache(self):
        routes = app_module.ROUTER.routes
        expected_routes = (
            "/api/v1/users",
            "/api/v1/users/detail",
            "/api/v1/governance/antigravity/groups",
            "/api/v1/governance/antigravity/billing-report",
            "/api/v1/governance/antigravity/wtu",
            "/api/v1/governance/antigravity/period-preview",
            "/api/v1/gemini-enterprise/features",
            "/api/v1/agent-platform/agent",
        )
        for path in expected_routes:
            self.assertIsNotNone(routes[("GET", path)][1].get("viewer_view"), f"Missing viewer_view on {path}")

        # 1. GET /api/v1/users (including SA & agent_identity in serviceAccounts, byModel, userModels, users)
        agent_id = ("principal://agents.global.org-123456789012.system.id.goog/resources/aiplatform/"
                    "projects/secret-proj-1/locations/us-central1/reasoningEngines/999")
        raw_users = {
            "users": [{
                "email": "alice@example.com",
                "iam": {
                    "state": "EA", "projects": ["secret-proj-1"], "assignedProjects": ["secret-proj-2"],
                    "protectedReason": "org_admin", "heldProjects": ["secret-proj-1"],
                    "exception": {"type": "allow", "note": "VIP escalation", "createdBy": "admin@example.com"},
                    "aiBlocked": {"active": True, "by": "admin@example.com", "note": "incident",
                                  "removedRoles": ["roles/aiplatform.user"], "restoreRoles": ["roles/aiplatform.user"]},
                },
            }, {
                "email": agent_id,
                "principalType": "agent_identity",
            }],
            "serviceAccounts": [{
                "email": "worker@secret-proj-1.iam.gserviceaccount.com",
                "protectedReason": "runtime_sa", "heldProjects": ["secret-proj-1"],
                "projects": ["secret-proj-1"], "assignedProjects": ["secret-proj-1"],
                "exception": {"note": "SA note", "createdBy": "admin@example.com"},
                "byModel": [{"email": "worker@secret-proj-1.iam.gserviceaccount.com", "model": "gemini-4-hydrogen"}],
                "iam": {"protectedReason": "runtime_sa", "heldProjects": ["secret-proj-1"],
                        "projects": ["secret-proj-1"], "assignedProjects": ["secret-proj-1"]},
            }, {
                "email": agent_id,
                "principalType": "agent_identity",
                "byModel": [{"email": agent_id, "model": "gemini-4-hydrogen"}],
            }],
            "userModels": [
                {"email": "worker@secret-proj-1.iam.gserviceaccount.com", "model": "gemini-4-hydrogen"},
                {"email": agent_id, "model": "gemini-4-hydrogen"},
            ],
        }
        orig = copy.deepcopy(raw_users)
        uv = users.users_viewer_view(raw_users)
        self.assertEqual(raw_users, orig)
        dumped = json.dumps(security.mask_for_viewer(uv, mask_emails=False))
        for leak in ("secret-proj-1", "secret-proj-2", "worker@secret-proj-1", "123456789012",
                     "reasoningEngines/999", "runtime_sa", "org_admin", "VIP escalation",
                     "SA note", "incident", "roles/aiplatform.user"):
            self.assertNotIn(leak, dumped)
        self.assertEqual(uv["serviceAccounts"][1]["email"], "principal://agents.***")
        self.assertEqual(uv["serviceAccounts"][1]["byModel"][0]["email"], "principal://agents.***")
        self.assertEqual(uv["userModels"][1]["email"], "principal://agents.***")
        self.assertEqual(uv["users"][1]["email"], "principal://agents.***")

        # 2. GET /api/v1/users/detail (including SA and agent_identity on both full detail and part=activity)
        raw_detail = {
            "user": {"uid": "0123456789abcdef", "email": "runner@secret-proj-1.iam.gserviceaccount.com"},
            "projectsBreakdown": [{"project": "secret-proj-1", "cost": 10.0}],
            "groupsInfo": [{"id": "g1", "googleGroup": "eng@example.com"}],
            "iam": {
                "state": "BLOCKED_BY_ADMIN", "actions": {"block": True}, "isAdminTarget": True,
                "projects": ["secret-proj-1"], "assignedProjects": ["secret-proj-2"],
                "protectedReason": "builtin", "heldProjects": ["secret-proj-1"],
                "exception": {"note": "ticket", "createdBy": "admin@example.com"},
                "aiBlocked": {"active": True, "by": "admin@example.com", "note": "block",
                              "removedRoles": ["roles/owner"], "restoreRoles": ["roles/owner"]},
            },
        }
        orig_d = copy.deepcopy(raw_detail)
        dv = users.detail_viewer_view(raw_detail)
        self.assertEqual(raw_detail, orig_d)
        self.assertNotIn("secret-proj-1", json.dumps(security.mask_for_viewer(dv, mask_emails=True)))
        self.assertEqual(dv["user"]["email"], "ru***@***.iam.gserviceaccount.com")
        self.assertIsNone(dv["projectsBreakdown"])
        self.assertIsNone(dv["groupsInfo"])
        for k in ("projects", "assignedProjects", "protectedReason", "heldProjects", "exception", "aiBlocked", "actions"):
            self.assertFalse(dv["iam"].get(k), k)
        self.assertNotIn("isAdminTarget", dv["iam"])

        # Early-return part=activity path MUST still mask SA & agent_identity user.email without mutating cache.
        for raw_email, expected_masked in (
            ("runner@secret-proj-1.iam.gserviceaccount.com", "ru***@***.iam.gserviceaccount.com"),
            (agent_id, "principal://agents.***"),
        ):
            act_detail = {"part": "activity", "user": {"uid": "u1", "email": raw_email}, "iam": None}
            orig_act = copy.deepcopy(act_detail)
            dv_act = users.detail_viewer_view(act_detail)
            self.assertEqual(act_detail, orig_act)
            self.assertEqual(dv_act["user"]["email"], expected_masked)
            self.assertNotIn("secret-proj-1", json.dumps(dv_act))
        self.assertNotIn("123456789012", security.mask_text_emails("agent %s ran" % agent_id))

        # 3. GET /api/v1/governance/antigravity/groups (all 6 viewer redaction fields)
        sa_email = "sa@secret-proj-1.iam.gserviceaccount.com"
        excl_sa = "excluded-sa@secret-proj-1.iam.gserviceaccount.com"
        raw_groups = {
            "capsServiceAccount": "caps@secret-proj-1.iam.gserviceaccount.com",
            "iamGroups": ["sec@example.com"],
            "groups": [{
                "id": "g1",
                "name": "ml@example.com",  # inherited group without displayName
                "members": [sa_email, agent_id],
                "syncedMembers": [sa_email, agent_id],
                "excluded": [excl_sa],
                "effectiveMembers": [sa_email, agent_id],
                "iamProjects": ["secret-proj-1"], "iamRoles": ["roles/aiplatform.user"],
                "googleGroup": "ml@example.com", "overProjects": ["secret-proj-1"],
                "syncError": "403 on secret-proj-1", "updatedBy": "admin@example.com",
                "capRule": {"type": "limit", "costCap": 100, "note": "Internal incident SEC-9999",
                            "projectCaps": {"secret-proj-1": 50}, "projects": ["secret-proj-1"]},
                "block": {
                    "active": True,
                    "services": ["antigravity"],
                    "until": "2026-12-31T00:00:00Z",
                    "projects": ["secret-proj-1"],
                    "holds": {"secret-proj-1": ["antigravity"]},
                    "reason": "Suspended due to leaked key on secret-proj-1",
                    "note": "Private ops note",
                    "by": "admin@example.com",
                },
                "memberDetails": [
                    {"email": sa_email, "uid": "u1", "principalType": "service_account", "status": "active"},
                    {"email": agent_id, "uid": "u2", "principalType": "agent_identity", "status": "active"},
                ],
                "memberUsage": [
                    {"email": sa_email, "protectedReason": "org_admin"},
                    {"email": agent_id, "protectedReason": "runtime_agent"},
                ],
            }, {
                "id": "g2",
                "name": "Engineering",
                "googleGroup": "eng@example.com",
            }],
        }
        orig_g = copy.deepcopy(raw_groups)
        gv = caps_groups.groups_viewer_view(raw_groups)
        self.assertEqual(raw_groups, orig_g)
        dumped_g = json.dumps(security.mask_for_viewer(gv, mask_emails=False))
        for leak in ("secret-proj-1", "ml@example.com", "eng@example.com", "sec@example.com",
                     "403 on", "admin@example.com", "org_admin", "SEC-9999", "leaked key",
                     "Private ops note", "excluded-sa@", "123456789012"):
            self.assertNotIn(leak, dumped_g)
        self.assertEqual(gv["groups"][0]["name"], "g1")
        self.assertEqual(gv["groups"][1]["name"], "Engineering")
        self.assertEqual(gv["groups"][0]["capRule"], {"type": "limit", "costCap": 100})
        self.assertEqual(gv["groups"][0]["block"], {
            "active": True, "services": ["antigravity"], "until": "2026-12-31T00:00:00Z",
        })
        self.assertEqual(gv["groups"][0]["syncedMembers"], ["s***@***.iam.gserviceaccount.com", "principal://agents.***"])
        self.assertEqual(gv["groups"][0]["excluded"], ["ex***@***.iam.gserviceaccount.com"])
        self.assertEqual(gv["groups"][0]["memberDetails"][0]["email"], "s***@***.iam.gserviceaccount.com")
        self.assertEqual(gv["groups"][0]["memberDetails"][1]["email"], "principal://agents.***")

        # 4. GET /api/v1/governance/antigravity/billing-report
        raw_br = {"users": [{"email": "alice@example.com", "cost": 12.0, "byProject": [{"project": "secret-proj-1"}]}]}
        orig_br = copy.deepcopy(raw_br)
        bv = caps_chargeback.billing_report_viewer_view(raw_br)
        self.assertEqual(raw_br, orig_br)
        self.assertEqual(bv["users"][0]["byProject"], [])

        # 5. GET /api/v1/governance/antigravity/wtu
        raw_wtu = {"projects": [{"project": "secret-proj-1"}],
                   "summary": {"total_pools": 1, "unreadable_projects": ["secret-proj-2"],
                               "unreadableProjects": ["secret-proj-3"]},
                   "policy": {"anchorProject": "secret-proj-1"}}
        wv = caps_wtu.pools_viewer_view(raw_wtu)
        self.assertNotIn("unreadable_projects", wv["summary"])
        self.assertNotIn("unreadableProjects", wv["summary"])
        self.assertIsNone(wv["policy"]["anchorProject"])

        # 6. GET /api/v1/governance/antigravity/period-preview
        raw_pp = {"period": "wtu_cycle", "anchorProject": "secret-proj-1", "periods": []}
        pv = caps_governance.period_preview_viewer_view(raw_pp)
        self.assertIsNone(pv["anchorProject"])
        self.assertEqual(raw_pp["anchorProject"], "secret-proj-1")

        # 7. GET /api/v1/gemini-enterprise/features
        raw_fe = {"apps": [], "projects": ["secret-proj-1"], "unreadableProjects": ["secret-proj-2"]}
        fv = ge_features.features_viewer_view(raw_fe)
        self.assertEqual(fv["projects"], [])
        self.assertEqual(fv["unreadableProjects"], [])
        self.assertEqual(raw_fe["projects"], ["secret-proj-1"])

        # 8. GET /api/v1/agent-platform/agent
        raw_ag = {"agent": {"id": "e1", "identity": "ag@secret-proj-1.iam.gserviceaccount.com",
                            "resourceName": "projects/123456789012/locations/us-central1/reasoningEngines/1"}}
        av = agent_detail.overview_viewer_view(raw_ag)
        self.assertIsNone(av["agent"]["identity"])
        self.assertIsNone(av["agent"]["resourceName"])
        self.assertIsNotNone(raw_ag["agent"]["identity"])


# ---------------------------------------------------------------------------
# 3. SEC-P1-02: Malformed nested JSON state loaders
# ---------------------------------------------------------------------------

class SecP102MalformedStateLoadersTest(unittest.TestCase):
    def test_sanitizers_and_aux_loaders_tolerate_wrong_type_nested_fields(self):
        a = settings_store.sanitize_auth({
            "requests": 123, "lastLogin": ["bad"], "revoked": "bad",
            "accounts": ["bad"], "blocked": 999,
        })
        self.assertEqual(a["requests"], [])
        self.assertEqual(a["accounts"], {})
        self.assertEqual(a["blocked"], {})

        g = settings_store.sanitize_governance({
            "exceptions": 123, "suspensions": [{"email": "alice@example.com", "reasons": 123}],
            "notified": ["bad"], "deny": {"attachments": 123, "at": "2026-12-26T00:00:00Z"},
        })
        self.assertEqual(g["exceptions"], [])
        self.assertEqual(g["notified"], {})
        self.assertEqual(g["suspensions"][0]["reasons"], [])

        p = settings_store.sanitize_pricing({
            "models": ["bad"], "sources": 123, "alerts": 123, "catalogServices": "bad", "unitPrices": 42,
        })
        self.assertEqual(p["models"], {})
        self.assertEqual(p["alerts"], [])

        # Aux loaders: telemetry_routing (incl. alert_summary), maintenance, chargeback (incl. close mutator)
        ctx = support.FakeCtx()
        aux = settings_store.aux_docs(ctx.app)
        aux.mutate(telemetry_routing.STATE_DOC, lambda d: d.update({
            "routes": 123, "events": "bad", "lastEnforcement": "bad",
        }))
        st = telemetry_routing.load_state(ctx)
        self.assertEqual((st["routes"], st["events"]), ([], []))
        self.assertEqual(telemetry_routing.alert_summary(ctx.app),
                         {"routes": 0, "paused": 0, "lastEnforcement": None})

        aux.mutate(telemetry_routing.STATE_DOC, lambda d: d.update({
            "routes": ["not-a-dict", {"id": "rt_1", "status": "paused_budget"}], "lastEnforcement": "bad",
        }))
        self.assertEqual(telemetry_routing.alert_summary(ctx.app),
                         {"routes": 1, "paused": 1, "lastEnforcement": None})

        aux.mutate(maintenance.DOC, lambda d: d.update({"runs": ["bad"]}))
        self.assertEqual(maintenance.status(ctx.app), {})

        aux.mutate(chargeback.CLOSES_DOC, lambda d: d.update({"closes": 123}))
        self.assertEqual(chargeback._closes(ctx), [])  # pylint: disable=protected-access
        ctx_cb = support.FakeCtx(role="admin", body={"month": "2026-11"})
        settings_store.aux_docs(ctx_cb.app).mutate(chargeback.CLOSES_DOC, lambda d: d.update({"closes": 123}))
        with mock.patch.object(chargeback, "build", return_value={
            "summary": {"month": "2026-11", "totals": {}}, "users": [], "facts": [], "orgVersion": 1,
        }), mock.patch.object(governance, "write_audit", return_value=True):
            closed = chargeback.close(ctx_cb)
        self.assertEqual(closed["status"], "closed")


# ---------------------------------------------------------------------------
# 4. SEC-P2-01, P2-02, P2-03, P2-05, P2-06, P3-01/02/04/06
# ---------------------------------------------------------------------------

class SecP2AndP3HardeningTest(unittest.TestCase):
    def test_viewer_refresh_cannot_evict_shared_cache_or_forward_fresh(self):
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

        seen_params = []

        def fake_handler(ctx):
            seen_params.append(dict(ctx.params))
            return {"apps": [], "projects": ["secret-proj"], "unreadableProjects": ["secret-2"], "call": len(seen_params)}

        key = ("GET", "/api/v1/gemini-enterprise/features")
        _, opts = app_module.ROUTER.routes[key]

        def req(path, ident):
            with mock.patch.dict(app_module.ROUTER.routes, {key: (fake_handler, opts)}), \
                    mock.patch.object(app_module, "authenticate", return_value=ident):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("GET", path)
                    r = conn.getresponse()
                    return r.status, json.loads(r.read())
                finally:
                    conn.close()

        # Admin warms cache (call #1).
        st1, b1 = req("/api/v1/gemini-enterprise/features", ADMIN)
        self.assertEqual((st1, b1["data"]["call"]), (200, 1))
        # Viewer requests ?refresh=1 and ?fresh=1 -> MUST hit cache (still call #1), never recompute!
        st2, b2 = req("/api/v1/gemini-enterprise/features?refresh=1&fresh=1", VIEWER)
        self.assertEqual((st2, b2["data"]["call"], b2["meta"]["cached"]), (200, 1, True))
        self.assertEqual(b2["data"]["projects"], [])
        self.assertEqual(len(seen_params), 1)
        # Admin requests ?refresh=1 -> DOES evict cache and recompute (call #2).
        st3, b3 = req("/api/v1/gemini-enterprise/features?refresh=1", ADMIN)
        self.assertEqual((st3, b3["data"]["call"]), (200, 2))
        self.assertEqual(len(seen_params), 2)

    def test_every_route_cache_param_is_referenced_by_its_handler_module(self):
        self.assertNotIn("unitId", app_module.ROUTE_CACHE_PARAMS["/api/v1/chargeback/report"])
        self.assertNotIn("cursor", app_module.ROUTE_CACHE_PARAMS["/api/v1/agent-platform/agent/traces"])
        self.assertNotIn("limit", app_module.ROUTE_CACHE_PARAMS["/api/v1/agent-platform/agent/traces"])
        self.assertNotIn("email", app_module.ROUTE_CACHE_PARAMS["/api/v1/model-armor/events"])
        self.assertNotIn("/api/v1/agent-platform/gateway", app_module.ROUTE_CACHE_PARAMS)
        self.assertNotIn("/api/v1/gemini-enterprise/file-uploads", app_module.ROUTE_CACHE_PARAMS)
        # Verify every declared parameter in ROUTE_CACHE_PARAMS (except global `project`, handled by Ctx.selected_project)
        # is referenced in the service module of that route (or its delegated module).
        src_root = REPO_ROOT / "src" / "controlplane" / "services"
        all_svc_src = {p.stem: p.read_text(encoding="utf-8") for p in src_root.glob("*.py")}
        for path, params in app_module.ROUTE_CACHE_PARAMS.items():
            fn, _opts = app_module.ROUTER.routes[("GET", path)]
            mod_name = getattr(fn, "__module__", "").rsplit(".", 1)[-1]
            # caps_governance.require wraps the inner function in closure
            if mod_name == "caps_governance" and getattr(fn, "__closure__", None):
                for cell in fn.__closure__:
                    if callable(cell.cell_contents) and hasattr(cell.cell_contents, "__module__"):
                        mod_name = cell.cell_contents.__module__.rsplit(".", 1)[-1]
                        break
            txt = all_svc_src.get(mod_name, "")
            # Some modules delegate date parsing to caps_governance._resolve_history_dates or governance.
            if mod_name in ("caps_groups", "caps_control", "caps_chargeback"):
                txt += "\n" + all_svc_src.get("caps_governance", "") + "\n" + all_svc_src.get("governance", "")
            for p in params:
                if p == "project":
                    continue
                self.assertTrue(
                    (f'"{p}"' in txt or f"'{p}'" in txt),
                    f"Unused ROUTE_CACHE_PARAMS key {path}?{p} not referenced in {mod_name}.py",
                )

    def test_parse_json_object_rejects_nan_and_infinity(self):
        for raw in (b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}'):
            with self.assertRaises(ApiError) as cm:
                httpkit.parse_json_object(raw)
            self.assertEqual(cm.exception.code, "bad_request")

    def test_prepublish_scan_catches_new_secret_patterns(self):
        spec = importlib.util.spec_from_file_location("prepublish_scan_test", REPO_ROOT / "scripts" / "prepublish_scan.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        samples = [
            "whsec_" + "0123456789abcdef" * 3,
            "acp-init-" + "AbCdEf1234567890",
            "Bearer " + "eyJhbGciOiJSUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ" + "." + "sig1234567890",
            "sk-" + "ant-" + "api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123",
            "sk-" + "proj-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123",
        ]
        for tok in samples:
            problems, _ = mod.check_text("src/example.py", tok, ())
            self.assertTrue(problems, f"prepublish_scan missed secret pattern: {tok[:12]}...")

    def test_viewer_warnings_redact_gcp_resource_ids_and_config_hardening(self):
        msg = "Missing on organizations/123456789012, folders/987654321, projects/secret-prod-proj."
        redacted = security.redact_gcp_resource_ids(msg)
        self.assertNotIn("123456789012", redacted)
        self.assertNotIn("987654321", redacted)
        self.assertNotIn("secret-prod-proj", redacted)
        self.assertIn("organizations/***", redacted)
        self.assertIn("folders/***", redacted)
        self.assertIn("projects/***", redacted)

        # SEC-P3-01: caps_api.base_url UI-locked
        self.assertIn("caps_api.base_url", config.UI_LOCKED_KEYS)
        # SEC-P3-04: DOMAIN_PROJECT_RE strictness
        self.assertTrue(config.valid_project("example.com:my-proj"))
        for bad in ("foo:../bar", "a..:..b", "a:b:c"):
            self.assertFalse(config.valid_project(bad), bad)
        # SEC-P3-02: UID_SECRET does not reuse CAPS_API_KEY on Cloud Run
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = os.path.join(tmp.name, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: iap\n"
                     "  iap_audience: /projects/123/locations/us-central1/services/s\nstorage:\n  backend: memory\n")
        fake_caps_key = "gcpai_test_key_not_a_secret"
        app = app_module.App(environ={"CONFIG_PATH": cfg, "K_SERVICE": "svc", "CAPS_API_KEY": fake_caps_key})
        self.assertIsNotNone(app._uid_secret)  # pylint: disable=protected-access
        self.assertNotEqual(app._uid_secret, fake_caps_key)  # pylint: disable=protected-access
        security.set_uid_secret(None)

        # SEC-P3-06: every mktemp in common.sh and teardown.sh wrapped with umask 077
        for rel in ("scripts/lib/common.sh", "scripts/teardown.sh"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for lineno, line in enumerate(txt.splitlines(), 1):
                if "mktemp" in line and not line.lstrip().startswith("#"):
                    self.assertIn("umask 077", line, f"{rel}:{lineno} missing umask 077 around mktemp")


# ---------------------------------------------------------------------------
# 5. Notification Fixes: NTF-P1-08, P1-09, P1-10, P2-08..11
# ---------------------------------------------------------------------------

class NotificationFixesTest(unittest.TestCase):
    def test_budget_alerts_batches_over_20_and_only_records_delivered_batches(self):
        settings = support.make_settings()
        settings["governance"]["antigravity"]["webhook_url"] = "https://hooks.slack.com/services/T1/B1/TEST"
        ctx = support.FakeCtx(settings=settings)
        nodes = [{
            "id": budgets.node_id("project", f"proj-{i:02d}"),
            "scope": "project", "project": f"proj-{i:02d}",
            "monthlyPaidUsd": 100.0, "action": "notify", "thresholds": [100],
        } for i in range(25)]
        settings_store.aux_docs(ctx.app).mutate(budgets.DOC, lambda d: d.update({"version": 1, "nodes": nodes}))
        facts = [{"project": f"proj-{i:02d}", "unit": org_model.UNASSIGNED, "chargeable": 12000, "cost": 12000}
                 for i in range(25)]
        status = budgets.evaluate(budgets.load(ctx), org_model.OrgModel({}), facts)

        # Case A: batch 1 succeeds (20), batch 2 fails -> ONLY 20 recorded; proj-24 stays pending & retried!
        sent = []
        def fail_second(_ctx, text):
            if len(sent) == 1:
                return False
            sent.append(text)
            return True

        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(governance, "_unit_budgets", return_value=({}, status)), \
                mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(budget_alerts, "send_webhook", side_effect=fail_second):
            r1 = budget_alerts.run(ctx)
        self.assertEqual((r1["sent"], r1["recorded"], r1["pending"], r1.get("error")), (20, 20, 5, "webhook_failed"))
        self.assertIn("\n", sent[0])
        self.assertNotIn("proj-24", sent[0])
        self.assertNotIn(budgets.node_id("project", "proj-24"), budgets.load_alerts(ctx)["notified"])

        # Retry tick -> remaining 5 (including proj-24) delivered and recorded!
        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(governance, "_unit_budgets", return_value=({}, status)), \
                mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(budget_alerts, "send_webhook", side_effect=lambda _c, txt: sent.append(txt) or True):
            r2 = budget_alerts.run(ctx)
        self.assertEqual((r2["sent"], r2["recorded"], r2["pending"]), (5, 5, 0))
        self.assertIn("proj-24", sent[1])
        self.assertIn(budgets.node_id("project", "proj-24"), budgets.load_alerts(ctx)["notified"])

    def test_non_usd_budgets_convert_with_fx_and_skip_cleanly_without_fx(self):
        settings = support.make_settings()
        settings["governance"]["antigravity"]["webhook_url"] = "https://hooks.slack.com/services/T1/B1/TEST"
        ctx = support.FakeCtx(settings=settings)
        ctx.app.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        node = {"id": budgets.node_id("project", "proj-a"), "scope": "project", "project": "proj-a",
                "monthlyPaidUsd": 100.0, "action": "notify", "thresholds": [100]}
        settings_store.aux_docs(ctx.app).mutate(budgets.DOC, lambda d: d.update({"version": 1, "nodes": [node]}))

        # 1) With synced KRW FX (1400 KRW/USD): 168,000 KRW (= $120 USD) triggers $100 budget!
        krw_facts = [{"project": "proj-a", "unit": org_model.UNASSIGNED,
                      "chargeable": 16800000, "cost": 16800000}]  # cents in KRW
        ctx.app.settings.mutate_pricing(
            lambda st: st.update({"fx": {"base": "USD", "rates": {"KRW": {"rate": 1400.0, "source": "feed"}}}}) or st,
            "system",
        )
        sent = []
        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(chargeback, "build", return_value={"summary": {"currency": "KRW"}, "facts": krw_facts}), \
                mock.patch.object(governance, "write_audit", return_value=True), \
                mock.patch.object(budget_alerts, "send_webhook", side_effect=lambda _c, txt: sent.append(txt) or True):
            r_ok = budget_alerts.run(ctx)
        self.assertEqual((r_ok["sent"], r_ok["pending"]), (1, 0))
        self.assertIn("proj-a", sent[0])

        # 2) Without FX (JPY missing): returns skipped="currency_mismatch" (NOT error!) even when co-occurring
        # warnings like scope_filtered exist, so maintenance.tick does not hot-loop.
        ctx2 = support.FakeCtx(settings=settings)
        ctx2.app.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        settings_store.aux_docs(ctx2.app).mutate(budgets.DOC, lambda d: d.update({"version": 1, "nodes": [node]}))

        def build_jpy_with_scope_warn(child, _month):
            child.warn("caps_api:/v1/billing/users", "scope_filtered", "Chargeback covers Antigravity only.")
            return {"summary": {"currency": "JPY"}, "facts": krw_facts}

        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(chargeback, "build", side_effect=build_jpy_with_scope_warn):
            r_skip = budget_alerts.run(ctx2)
        self.assertEqual(r_skip.get("skipped"), "currency_mismatch")
        self.assertNotIn("error", r_skip)
        self.assertIn("scope_filtered", r_skip.get("warnings") or [])

        # 3) Real budgets:status error alongside non-budget currency_mismatch must still report error!
        ctx3 = support.FakeCtx(settings=settings)
        ctx3.app.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        settings_store.aux_docs(ctx3.app).mutate(budgets.DOC, lambda d: d.update({"version": 1, "nodes": [node]}))

        def fail_after_seat_warn(child, _month):
            child.warn("chargeback:seats", "currency_mismatch", "Seat price is in USD.")
            raise ApiError("upstream", "Caps API unreachable")

        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(chargeback, "build", side_effect=fail_after_seat_warn):
            r_err = budget_alerts.run(ctx3)
        self.assertEqual(r_err.get("error"), "status_unavailable")

    def test_telemetry_routing_retries_failed_webhook_batches_and_passes_allowed_hosts(self):
        settings = support.make_settings()
        settings["telemetry"]["routing"]["notify_webhook_url"] = "https://hooks.slack.com/services/T1/B1/ROUTE"
        settings["telemetry"]["routing"]["daily_budget_gb"] = 1.0
        settings["telemetry"]["routing"]["sink_daily_gb"] = 0.5
        settings["telemetry"]["routing"]["over_budget_action"] = "pause"
        ctx = support.FakeCtx(settings=settings)
        routes = [
            {"id": "rt_11111111", "project": "demo-project", "title": "Route 1", "sink": "acp-r1",
             "logs": ["projects/demo-project/logs/a"], "status": "active", "policy": {}},
            {"id": "rt_22222222", "project": "demo-project", "title": "Route 2", "sink": "acp-r2",
             "logs": ["projects/demo-project/logs/b"], "status": "active", "policy": {}},
        ]
        settings_store.aux_docs(ctx.app).mutate(telemetry_routing.STATE_DOC,
                                                lambda d: d.update({"routes": routes, "events": []}))

        calls = []
        fail_mode = {"fail": True}

        class _Resp:
            status = 200
            def read(self, _n=None): return b"ok"
            def __enter__(self): return self
            def __exit__(self, *_a): return False

        def fake_open(url, **kwargs):
            calls.append((url, kwargs))
            if fail_mode["fail"]:
                raise OSError("transient 500")
            return _Resp()

        usage = {"acp-r1": int(2 * telemetry_routing.GIB), "acp-r2": int(2 * telemetry_routing.GIB)}
        with mock.patch.object(telemetry_routing, "exported_bytes_today", return_value=usage), \
                mock.patch.object(telemetry_routing, "set_disabled", return_value=None), \
                mock.patch.object(svc_base, "open_pinned_https", side_effect=fake_open):
            with self.assertLogs("controlplane.telemetry_routing", level="WARNING"):
                s1 = telemetry_routing.run_enforcement(ctx, trigger="scheduled")
            self.assertEqual(s1["paused"], 2)
            # Both routes batched into 1 webhook attempt, with allowed_hosts=config.WEBHOOK_HOSTS!
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1].get("allowed_hosts"), config.WEBHOOK_HOSTS)
            body1 = json.loads(calls[0][1]["body"].decode("utf-8"))["text"]
            self.assertIn("Route 1", body1)
            self.assertIn("Route 2", body1)

            # Tick 2: webhook recovers -> pendingNotify retried and cleared!
            fail_mode["fail"] = False
            telemetry_routing.run_enforcement(ctx, trigger="scheduled")
            self.assertEqual(len(calls), 2)

            # Tick 3: already notified -> 0 duplicate calls!
            telemetry_routing.run_enforcement(ctx, trigger="scheduled")
            self.assertEqual(len(calls), 2)

    def test_caps_scheduler_stale_and_configured_computed_from_enforcer_and_last_run(self):
        ctx = support.FakeCtx()
        now = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
        fresh_run = {"at": "2026-12-26T11:30:00Z", "trigger": "scheduler"}
        stale_run = {"at": "2026-12-26T08:00:00Z", "trigger": "scheduler"}

        with mock.patch.object(caps_governance, "caps_api_status",
                               return_value={"enforcer": {"ready": True, "lastRunAt": "2026-12-26T11:30:00Z"}}):
            res_ok = caps_governance._caps_scheduler_status(ctx, fresh_run, fresh_run, now)  # pylint: disable=protected-access
        self.assertEqual((res_ok["configured"], res_ok["stale"]), (True, False))

        with mock.patch.object(caps_governance, "caps_api_status",
                               return_value={"enforcer": {"ready": False, "lastRunAt": "2026-12-26T11:30:00Z"}}):
            res_unready = caps_governance._caps_scheduler_status(ctx, fresh_run, fresh_run, now)  # pylint: disable=protected-access
        self.assertTrue(res_unready["stale"])

        with mock.patch.object(caps_governance, "caps_api_status",
                               return_value={"enforcer": {"ready": True, "lastRunAt": "2026-12-26T08:00:00Z"}}):
            res_stale = caps_governance._caps_scheduler_status(ctx, stale_run, stale_run, now)  # pylint: disable=protected-access
        self.assertTrue(res_stale["stale"])

        # Recent manual last_run must NOT mask a dead/stale scheduler!
        dead_sched = {"at": "2026-12-20T00:00:00Z", "trigger": "scheduler"}
        recent_manual = {"at": "2026-12-26T11:55:00Z", "trigger": "manual"}
        with mock.patch.object(caps_governance, "caps_api_status",
                               return_value={"enforcer": {"ready": True, "lastRunAt": "2026-12-20T00:00:00Z"}}):
            res_dead = caps_governance._caps_scheduler_status(ctx, dead_sched, recent_manual, now)  # pylint: disable=protected-access
        self.assertTrue(res_dead["stale"])

        # Fallback to last_run ONLY when both enforcer.lastRunAt and sched_run are None.
        with mock.patch.object(caps_governance, "caps_api_status", return_value={"enforcer": {"ready": True}}):
            res_fb_fresh = caps_governance._caps_scheduler_status(ctx, None, recent_manual, now)  # pylint: disable=protected-access
            res_fb_stale = caps_governance._caps_scheduler_status(ctx, None, stale_run, now)  # pylint: disable=protected-access
        self.assertFalse(res_fb_fresh["stale"])
        self.assertTrue(res_fb_stale["stale"])

        with mock.patch.object(caps_governance, "caps_api_status",
                               return_value={"enforcer": {"ready": False, "reason": "not_configured"}}):
            res_unconf = caps_governance._caps_scheduler_status(ctx, None, None, now)  # pylint: disable=protected-access
        self.assertFalse(res_unconf["configured"])

    def test_webhook_test_pricing_alert_webhook_and_banner_guards(self):
        settings = support.make_settings()
        settings["governance"]["antigravity"]["webhook_url"] = "https://hooks.slack.com/services/T1/B1/TEST"
        ctx = support.FakeCtx(settings=settings, body={"target": "governance"})

        class _Resp:
            status = 200
            def read(self, _n=None): return b"ok"
            def __enter__(self): return self
            def __exit__(self, *_a): return False

        with mock.patch.object(svc_base, "open_pinned_https", return_value=_Resp()) as m_open:
            res = system.webhook_test(ctx)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], 200)
        self.assertEqual(m_open.call_args.kwargs["allowed_hosts"], config.WEBHOOK_HOSTS)
        self.assertFalse(m_open.call_args.kwargs["allow_redirects"])

        # Disallowed host rejected with 400
        bad_ctx = support.FakeCtx(settings=settings, body={"target": "governance", "url": "https://evil.example.com/hook"})
        with self.assertRaises(ApiError) as cm:
            system.webhook_test(bad_ctx)
        self.assertEqual(cm.exception.code, "bad_request")

        # Pricing sync webhook dispatch deduplicated by alert id
        app = support.FakeApp()
        app.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        app.settings.mutate_pricing(lambda st: st.update({
            "syncedAt": "2026-12-25T00:00:00Z",
            "fx": {"base": "USD", "rates": {"KRW": {"rate": 1350.0, "source": "feed"}}},
            "models": {},
        }) or st, "system")
        dispatched = []
        with mock.patch.object(budget_alerts, "send_webhook", side_effect=lambda _c, txt: dispatched.append(txt) or True):
            pricing_sync._dispatch_pricing_alerts_webhook(  # pylint: disable=protected-access
                app, settings, 1, app.settings, "system",
                {"alerts": [{"id": "chg_abc123", "kind": "fx", "target": "USD/KRW", "label": "USD/KRW",
                             "before": 1350.0, "after": 1400.0, "pctChange": 3.7}]},
            )
            # Second call with marked alert must NOT duplicate
            pricing_sync._dispatch_pricing_alerts_webhook(  # pylint: disable=protected-access
                app, settings, 1, app.settings, "system",
                {"alerts": [{"id": "chg_abc123", "kind": "fx", "target": "USD/KRW", "label": "USD/KRW",
                             "before": 1350.0, "after": 1400.0, "pctChange": 3.7,
                             "webhookNotifiedAt": "2026-12-26T00:00:00Z"}]},
            )
        self.assertEqual(len(dispatched), 1)
        self.assertIn("USD/KRW", dispatched[0])

        # system.bootstrap hides telemetryRouting for viewers
        app_b = support.FakeApp()
        app_b.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        settings_store.aux_docs(app_b).mutate(telemetry_routing.STATE_DOC, lambda d: d.update({
            "routes": [{"id": "rt_12345678", "status": "paused_budget"}], "events": []
        }))
        handler = types.SimpleNamespace(headers={}, is_https=False)
        for ident, expect_present in ((ADMIN, True), (VIEWER, False)):
            bctx = support.FakeCtx(settings=settings, role=ident.role)
            bctx.app = app_b
            bctx.identity = ident
            with mock.patch.object(system, "_caps_status", return_value={"configured": False}):
                bdata, _ = system.bootstrap(bctx, handler)
            if expect_present:
                self.assertIsNotNone(bdata["telemetryRouting"])
            else:
                self.assertIsNone(bdata["telemetryRouting"])

        # Frontend guards in main.js & settings.js
        main_js = (REPO_ROOT / "src" / "web" / "assets" / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn("isModuleEnabled('finops') ? button(", main_js)
        self.assertIn("isModuleEnabled('telemetry') && isAdmin()", main_js)
        settings_js = (REPO_ROOT / "src" / "web" / "assets" / "js" / "pages" / "settings.js").read_text(encoding="utf-8")
        icons_js = (REPO_ROOT / "src" / "web" / "assets" / "js" / "core" / "icons.js").read_text(encoding="utf-8")
        icon_keys = set(re.findall(r"^\s*'?([a-z0-9-]+)'?\s*:", icons_js, re.M))
        self.assertIn("isAllowedWebhookUrl(", settings_js)
        self.assertIn("/api/v1/settings/webhook-test", settings_js)
        self.assertNotIn("icon: 'bell'", settings_js)
        self.assertIn("icon: 'send'", settings_js)
        self.assertIn("send", icon_keys)


# ---------------------------------------------------------------------------
# 6. Compound Parity Fixes: CMP-P2-03, CMP-P2-04, CMP-P2-06
# ---------------------------------------------------------------------------

class CompoundParityFixesTest(unittest.TestCase):
    def test_cmp_p2_03_project_caps_scales_trends_currency(self):
        state = fake_caps_api.FakeCapsState(v191=True)
        state.hub_project = "demo-project"
        state.managed_projects = {"spoke-b-proj"}
        state.policy["currency"] = "USD"
        state.currency = "USD"
        now = dt.datetime.now(dt.timezone.utc)
        state.atoms.append(fake_caps_api.fact(
            "alice@example.com", "antigravity", "gemini-4-hydrogen", now,
            requests=10, input_tokens=100000, output_tokens=100000, project="spoke-b-proj", list_cost=50.0,
        ))
        srv, _, base_url = fake_caps_api.start_fake_caps(state)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        settings = support.make_settings(workspace={"project_id": "demo-project", "projects": ["spoke-b-proj"]})
        ctx = support.FakeCtx(settings=settings)
        ctx.app.caps_client = caps_client.CapsClient(base_url, fake_caps_api.API_KEY, cache_ttl=0)
        orig_get = ctx.app.caps_client.get

        def patched_get(path, params=None, fresh=False):
            if path == "/v1/caps/projects":
                return caps_client.CapsReply({
                    "object": "list", "enforcement_mode": "log_iam_deny", "data": [{
                        "project_id": "spoke-b-proj", "in_workspace": True,
                        "configured": {"project_id": "spoke-b-proj", "amount": 140000, "currency": "KRW",
                                       "action": "hard_cap", "service_accounts": "block",
                                       "services": ["antigravity"]},
                        "iam_deny_cap": {"state": "CONFIGURED", "amount": 140000, "currency": "KRW",
                                         "current_spend": 70000.0, "current_spend_usd": 50.0,
                                         "utilization_pct": 50.0, "policy_exists": False},
                        "exempt_identities": [],
                    }],
                })
            return orig_get(path, params=params, fresh=fresh)

        ctx.app.caps_client.get = patched_get
        with mock.patch.object(pricing_sync, "fx_rate",
                               side_effect=lambda _c, ccy: {"rate": 1400.0} if ccy == "KRW" else {"rate": 1.0}):
            res = caps_control.project_caps(ctx)
        self.assertEqual(res["currency"], "KRW")
        self.assertAlmostEqual(res["projects"][0]["spent"], 70000.0, places=1)
        self.assertAlmostEqual(res["trends"]["totals"]["cost"], 70000.0, places=1)
        self.assertEqual(res["trends"]["currency"], "KRW")

    def test_cmp_p2_04_priority_zero_usage_allow_shields_lower_group_block(self):
        state = fake_caps_api.FakeCapsState(v191=True)
        state.hub_project = "demo-project"
        state.managed_projects = {"demo-project"}
        state.policy["group_resolution"] = "priority"
        alice = "alice@example.com"
        state.groups["g-allow"] = {"id": "g-allow", "name": "Allow", "priority": 10, "members": [alice], "excluded": []}
        state.group_caps["g-allow"] = {"group": "g-allow", "type": "allow"}
        state.groups["g-block"] = {"id": "g-block", "name": "Block", "priority": 20, "members": [alice], "excluded": []}
        state.group_blocks["g-block"] = {"group": "g-block", "services": ["antigravity"], "reason": "dept"}
        srv, _, base_url = fake_caps_api.start_fake_caps(state)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        ctx = support.FakeCtx()
        ctx.app.caps_client = caps_client.CapsClient(base_url, fake_caps_api.API_KEY, cache_ttl=0)
        orig_get_all = ctx.app.caps_client.get_all
        ctx.app.caps_client.get_all = lambda path, params=None, data_key="data", max_pages=20, fresh=False: (
            caps_client.CapsReply({"data": [], "truncated": False}, False, 0)
            if path == "/v1/caps/users"
            else orig_get_all(path, params=params, data_key=data_key, max_pages=max_pages, fresh=fresh)
        )
        payload, _ = caps_governance.compute_status(ctx)
        row = next(u for u in payload["users"] if u["email"] == alice)
        self.assertNotIn(row["state"], ("blocked", "BLOCKED_BY_ADMIN"))
        self.assertIsNone(row["blockSource"])

    def test_cmp_p2_06_strictest_and_priority_group_caps_match_caps_api_sa_semantics(self):
        groups_by_id = {
            "g-skip": {"id": "g-skip", "priority": 10, "capRule": {"type": "limit", "pool": "per_member",
                                                                   "costCap": 10.0, "serviceAccountAction": "skip"}},
            "g-notify": {"id": "g-notify", "priority": 15, "capRule": {"type": "limit", "pool": "per_member",
                                                                       "costCap": 20.0, "serviceAccountAction": "notify"}},
            "g-unset": {"id": "g-unset", "priority": 18, "capRule": {"type": "limit", "pool": "per_member",
                                                                     "costCap": 30.0}},
            "g-blk-limit": {"id": "g-blk-limit", "priority": 20, "capRule": {"type": "limit", "pool": "per_member",
                                                                             "costCap": 50.0, "serviceAccountAction": "block"}},
            "g-block-notify": {"id": "g-block-notify", "priority": 5, "capRule": {"type": "block",
                                                                                  "serviceAccountAction": "notify"}},
            "g-block-active": {"id": "g-block-active", "priority": 25, "capRule": {"type": "block",
                                                                                   "serviceAccountAction": "block"}},
        }
        mg_limits = [{"id": "g-skip"}, {"id": "g-notify"}, {"id": "g-unset"}, {"id": "g-blk-limit"}]

        # Service account: ONLY 'skip' drops type='limit'; 'notify' ($20) and unset ($30) still apply (alert-only)!
        _, _, ccap_sa_s, src_sa_s = caps_governance._strictest_group_caps(  # pylint: disable=protected-access
            mg_limits, groups_by_id, (0, 0, 80.0), credit=False, is_sa=True)
        self.assertEqual((ccap_sa_s, src_sa_s), (20.0, "group:g-notify"))

        _, _, ccap_sa_p, src_sa_p = caps_governance._effective_group_caps(  # pylint: disable=protected-access
            mg_limits, groups_by_id, 0, 0, 80.0, credit=False, resolution="priority", is_sa=True)
        self.assertEqual((ccap_sa_p, src_sa_p), (20.0, "group:g-notify"))

        # Unset serviceAccountAction also applies for type='limit' (Caps API default is 'notify').
        _, _, ccap_unset, src_unset = caps_governance._effective_group_caps(  # pylint: disable=protected-access
            [{"id": "g-unset"}], groups_by_id, 0, 0, 80.0, credit=False, resolution="priority", is_sa=True)
        self.assertEqual((ccap_unset, src_unset), (30.0, "group:g-unset"))

        # type='block' ignores 'notify' for SAs, but applies when serviceAccountAction == 'block'.
        _, _, ccap_bn, src_bn = caps_governance._effective_group_caps(  # pylint: disable=protected-access
            [{"id": "g-block-notify"}, {"id": "g-unset"}], groups_by_id, 0, 0, 80.0,
            credit=False, resolution="priority", is_sa=True)
        self.assertEqual((ccap_bn, src_bn), (30.0, "group:g-unset"))

        _, _, ccap_ba, src_ba = caps_governance._strictest_group_caps(  # pylint: disable=protected-access
            [{"id": "g-notify"}, {"id": "g-block-active"}], groups_by_id, (0, 0, 80.0),
            credit=False, is_sa=True)
        self.assertEqual((ccap_ba, src_ba), (80.0, "group:g-block-active"))

        # Human user: g-skip's $10 cap still applies normally!
        _, _, ccap_human, src_human = caps_governance._strictest_group_caps(  # pylint: disable=protected-access
            mg_limits, groups_by_id, (0, 0, 80.0), credit=False, is_sa=False)
        self.assertEqual((ccap_human, src_human), (10.0, "group:g-skip"))

    def test_live_p1_01_viewer_redacts_gcp_org_parent_in_bootstrap_and_scope_projects(self):
        from controlplane.services import scope as scope_svc
        from controlplane.services import system as system_svc

        # 1. scope_projects_viewer_view strips parent on projects & excludedProjects and unconditionally clears scopeIds.
        raw_scope = {
            "scopeType": "organization",
            "scopeIds": ["123456789012"],
            "projects": [{"id": "proj-a", "displayName": "Proj A", "parent": "organizations/123456789012"}],
            "excludedProjects": [{"id": "proj-b", "displayName": "Proj B", "parent": "folders/999888777"}],
        }
        redacted_scope = scope_svc.scope_projects_viewer_view(raw_scope)
        self.assertEqual(redacted_scope["scopeIds"], [])
        self.assertNotIn("parent", redacted_scope["projects"][0])
        self.assertNotIn("parent", redacted_scope["excludedProjects"][0])
        # Admin original dict untouched (no mutation of cached dict).
        self.assertEqual(raw_scope["projects"][0]["parent"], "organizations/123456789012")
        self.assertEqual(raw_scope["scopeIds"], ["123456789012"])

        # Retained numeric org/folder scopeIds when scopeType == 'projects' must also be cleared for viewers.
        raw_projects_mode = {
            "scopeType": "projects",
            "scopeIds": ["987654321098"],
            "projects": [{"id": "proj-a", "displayName": "Proj A", "parent": "organizations/987654321098"}],
            "excludedProjects": [],
        }
        redacted_projects_mode = scope_svc.scope_projects_viewer_view(raw_projects_mode)
        self.assertEqual(redacted_projects_mode["scopeIds"], [])
        self.assertNotIn("parent", redacted_projects_mode["projects"][0])
        self.assertEqual(raw_projects_mode["scopeIds"], ["987654321098"])

        # 2. bootstrap strips projectDetails[*].parent for viewers while keeping it for admins.
        settings = config.load_base_settings({})[0]
        app_b = support.FakeApp()
        app_b.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        handler = types.SimpleNamespace(headers={}, is_https=True)
        detail_list = [{"id": "proj-a", "name": "Proj A", "parent": "organizations/123456789012", "source": "hub"}]

        class _DetailCtx(support.FakeCtx):
            @property
            def project_details(self):
                return detail_list

        viewer_ctx = _DetailCtx(settings=settings, role="viewer")
        viewer_ctx.app = app_b
        viewer_ctx.identity = VIEWER
        with mock.patch.object(system_svc, "_caps_status", return_value={"configured": False}):
            v_boot, _ = system_svc.bootstrap(viewer_ctx, handler)
        self.assertNotIn("parent", v_boot["workspace"]["projectDetails"][0])
        self.assertNotIn("123456789012", json.dumps(v_boot))

        admin_ctx = _DetailCtx(settings=settings, role="admin")
        admin_ctx.app = app_b
        admin_ctx.identity = ADMIN
        with mock.patch.object(system_svc, "_caps_status", return_value={"configured": False}):
            a_boot, _ = system_svc.bootstrap(admin_ctx, handler)
        self.assertEqual(a_boot["workspace"]["projectDetails"][0]["parent"], "organizations/123456789012")


if __name__ == "__main__":
    unittest.main()
