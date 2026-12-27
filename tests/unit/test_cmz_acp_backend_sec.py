"""Comprehensive regression tests for CMZ Dec-27 ACP Backend & Security findings.

Covers all 18 assigned findings:
  L2-03, L2-06, L2-07, L1-10, L2-12, L2-13, L1-05, L5-03, L2-11/L5-14,
  L2-15, L3-01, L3-04, L3-05, L3-08, L4-01, L4-06, L4-10, L4-12.
"""

from __future__ import annotations

import base64
import copy
import http.client
import json
import logging
import os
import pathlib
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from unittest import mock

import support  # noqa: F401  (puts src/ and tests/unit/ on sys.path)

from controlplane import app as app_module
from controlplane import ai, auth, caps_client, config, gcp, httpkit, identity, security, settings_store, timeutil
from controlplane.caps_client import CapsApiError
from controlplane.gcp import Gcp, GcpError
from controlplane.httpkit import ApiError
from controlplane.services import access, base as svc_base, caps_identity, oauth_client

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import install_guide  # noqa: E402  pylint: disable=wrong-import-position,import-error


class _Clock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _make_es256_jwt_and_pem(email: str, audience: str, kid: str = "iap-key-1"):
    """Generates a real ECDSA P-256 keypair + real ES256-signed IAP JWT (returns (token, {kid: pem}, priv_key))."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    now = int(time.time())
    header = {"alg": "ES256", "typ": "JWT", "kid": kid}
    payload = {
        "iss": security.IAP_ISSUER,
        "aud": audience,
        "sub": "accounts.google.com:1234567890",
        "email": email,
        "iat": now - 10,
        "exp": now + 600,
    }
    signing_input = ("%s.%s" % (
        _b64u(json.dumps(header, separators=(",", ":")).encode("utf-8")),
        _b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8")),
    )).encode("ascii")
    der_sig = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    token = "%s.%s" % (signing_input.decode("ascii"), _b64u(raw_sig))
    return token, {kid: pub_pem}, priv


# ---------------------------------------------------------------------------
# L2-03 (P0): Non-dict valid JSON must raise StoreError (never coerce to EMPTY_DOC)
# ---------------------------------------------------------------------------

class TestL203NonDictJsonRejection(unittest.TestCase):
    def test_l203_file_store_rejects_non_dict_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            store = settings_store.FileStore(path, durable=True)
            for raw in ("null", "[]", '"hello"', "0", "true", "false"):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(raw)
                with self.assertRaises(settings_store.StoreError, msg="FileStore accepted %s" % raw):
                    store.load()

    def test_l203_gcs_store_rejects_non_dict_valid_json(self):
        for raw in (b"null", b"[]", b'"text"', b"0", b"true"):
            fake_gcp = mock.Mock()
            fake_gcp.request.return_value = (raw, {"x-goog-generation": "42"})
            store = settings_store.GcsStore(fake_gcp, "bkt", "control-plane/settings.json", lambda: "p")
            with self.assertRaises(settings_store.StoreError, msg="GcsStore accepted %r" % raw):
                store.load()

    def test_l203_corrupt_non_dict_does_not_overwrite_and_recovers_cleanly(self):
        """Both directions: corrupt 'null' never unblocks blocked users AND never overwrites the file;
        once restored, blocked users stay blocked and healthy users authenticate normally."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("null")
            base = support.make_settings(security={"auth_mode": "google", "admins": ["owner@example.com"],
                                                   "allowed_users": ["good@example.com", "bad@example.com"]})
            store = settings_store.FileStore(path, durable=True)
            mgr = settings_store.SettingsManager(base, store)
            self.assertFalse(getattr(mgr, "loaded_once", True))
            self.assertIsNotNone(mgr.load_error)
            # Attempting a mutation must fail closed (503) and NEVER overwrite 'null' on disk.
            with self.assertRaises(ApiError) as cm:
                mgr.mutate_auth(lambda a: a["lastLogin"].update({"good@example.com": "2026-12-27T00:00:00Z"}), "test")
            self.assertEqual(cm.exception.status, 503)
            with open(path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "null")

            # Restore valid settings.json containing blocked user -> manager self-heals cleanly.
            valid = copy.deepcopy(settings_store.EMPTY_DOC)
            valid["auth"]["blocked"] = {"bad@example.com": {"at": "2026-12-27T00:00:00Z", "by": "owner@example.com",
                                                            "note": "", "removedRoles": [], "restoreRoles": []}}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(valid, fh)
            mgr.require_loaded(retry=True)
            self.assertTrue(mgr.loaded_once)
            self.assertTrue(mgr.is_blocked("bad@example.com"))
            self.assertFalse(mgr.is_blocked("good@example.com"))


# ---------------------------------------------------------------------------
# L2-06 (P1): Cold-start fail-closed on auth.blocked / auth.revoked when store load fails
# ---------------------------------------------------------------------------

class TestL206ColdStartFailClosed(unittest.TestCase):
    def test_l206_cold_start_gcs_503_and_malformed_json_fail_closed_503(self):
        base = support.make_settings(security={
            "auth_mode": "google",
            "admins": ["owner@example.com"],
            "allowed_users": ["bad@example.com", "good@example.com"],
            "iap_audience": "/projects/1/locations/us-central1/services/acp",
        })
        env = {"SESSION_SECRET": "s" * 48}
        failing_gcp = mock.Mock()
        failing_gcp.request.side_effect = GcpError("unavailable", status=503, message="Backend Error")
        store = settings_store.GcsStore(failing_gcp, "bkt", "control-plane/settings.json", lambda: "p")
        mgr = settings_store.SettingsManager(base, store)
        self.assertFalse(getattr(mgr, "loaded_once", True))
        sign_in = auth.GoogleSignIn(base, env, mgr)

        # Issue a signed session cookie for bad@example.com (simulating a pre-existing revoked/blocked cookie).
        tok = sign_in.sessions.sign({"email": "bad@example.com", "ims": int(time.time() * 1000) - 5000}, 3600)
        headers = {"Cookie": "cp_session=%s" % tok}

        # 1. Google mode user_from_headers & authenticate fail closed with 503 (never bypass auth.blocked/revoked).
        with self.assertRaises(ApiError) as cm:
            sign_in.user_from_headers(headers, base)
        self.assertEqual(cm.exception.status, 503)
        with self.assertRaises(ApiError) as cm2:
            security.authenticate(headers, "127.0.0.1", base, mock.Mock(), env, sessions=sign_in, settings_mgr=mgr)
        self.assertEqual(cm2.exception.status, 503)

        # 2. IAP mode authenticate also fails closed with 503 when store never loaded.
        iap_settings = copy.deepcopy(base)
        iap_settings["security"]["auth_mode"] = "iap"
        fake_verifier = mock.Mock()
        fake_verifier.verify.return_value = "bad@example.com"
        with self.assertRaises(ApiError) as cm3:
            security.authenticate({security.IAP_HEADER: "tok"}, "127.0.0.1", iap_settings, fake_verifier, env,
                                  settings_mgr=mgr)
        self.assertEqual(cm3.exception.status, 503)

        # 3. HTTP /health & /healthz remain 200 (liveness isolation), while /readyz returns 503!
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: google\n"
                         "  admins: [owner@example.com]\nstorage:\n  backend: file\n  file_path: %s\n"
                         % os.path.join(tmp, "corrupt.json"))
            with open(os.path.join(tmp, "corrupt.json"), "w", encoding="utf-8") as fh:
                fh.write("{corrupt truncated json")
            app = app_module.App(environ={"CONFIG_PATH": cfg, "SESSION_SECRET": "s" * 48})
            srv = app_module.make_server(app, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                for path, want in (("/health", 200), ("/healthz", 200), ("/readyz", 503), ("/api/v1/bootstrap", 503)):
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, want, path)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

        # 4. Once GCS recovers with real blocked/revoked state, blocked stays blocked & healthy works!
        doc = copy.deepcopy(settings_store.EMPTY_DOC)
        doc["auth"]["blocked"] = {"bad@example.com": {"at": "2026-12-27T00:00:00Z", "by": "owner@example.com",
                                                      "note": "", "removedRoles": [], "restoreRoles": []}}
        failing_gcp.request.side_effect = None
        failing_gcp.request.return_value = (json.dumps(doc).encode("utf-8"), {"x-goog-generation": "9"})
        self.assertIsNone(sign_in.user_from_headers(headers, base))  # bad@example.com is blocked
        good_tok = sign_in.sessions.sign({"email": "good@example.com", "ims": int(time.time() * 1000)}, 3600)
        good_claims = sign_in.user_from_headers({"Cookie": "cp_session=%s" % good_tok}, base)
        self.assertEqual(good_claims["email"], "good@example.com")

    def test_l206_fresh_install_404_allows_first_login_and_post_load_outage_keeps_serving(self):
        # Part A: Fresh install (GCS 404 — no settings.json yet) starts ready, allows first login & initial save.
        base = support.make_settings(security={
            "auth_mode": "google",
            "admins": ["owner@example.com"],
            "allowed_users": ["bad@example.com", "good@example.com"],
            "google_client_id": "123456789012-fresh.apps.googleusercontent.com",
            "public_base_url": "https://dash.example.com",
        })
        saved_writes = []
        state = {"doc": None, "gen": 0, "outage": False}

        class _MockGcp:
            def request(self, method, url, **kwargs):
                if state["outage"]:
                    raise GcpError("unavailable", status=503, message="GCS Outage")
                if method == "GET":
                    if state["doc"] is None:
                        raise GcpError("not_found", status=404, message="No such object")
                    if (kwargs.get("params") or {}).get("fields") == "generation":
                        return {"generation": str(state["gen"])}, {}
                    return json.dumps(state["doc"]).encode("utf-8"), {"x-goog-generation": str(state["gen"])}
                if method == "POST":
                    if_gen = str((kwargs.get("params") or {}).get("ifGenerationMatch"))
                    saved_writes.append(if_gen)
                    state["doc"] = json.loads(kwargs["data"].decode("utf-8"))
                    state["gen"] += 1
                    return {"generation": str(state["gen"])}, {}
                raise AssertionError("unexpected method %s" % method)

        store = settings_store.GcsStore(_MockGcp(), "bkt", "control-plane/settings.json", lambda: "p")
        mgr = settings_store.SettingsManager(base, store)
        self.assertTrue(mgr.loaded_once)
        self.assertIsNone(mgr.load_error)

        env = {"SESSION_SECRET": "s" * 48, "GOOGLE_OAUTH_CLIENT_SECRET": "sec-123",
               "ADMIN_INITIAL_PASSWORD": "Fresh-Install-Secret-2026"}
        sign_in = auth.GoogleSignIn(base, env, mgr)
        user, _redir, _cookies = sign_in.password_login("admin", "Fresh-Install-Secret-2026", "/", {}, base)
        self.assertEqual(user["email"], "admin")
        self.assertEqual(saved_writes[0], "0")  # First write created settings.json with ifGenerationMatch=0!

        # Verify HTTP /readyz returns 200 on fresh install with missing file.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: google\n"
                         "  admins: [owner@example.com]\nstorage:\n  backend: file\n  file_path: %s\n"
                         % os.path.join(tmp, "does_not_exist_yet.json"))
            app = app_module.App(environ={"CONFIG_PATH": cfg, "SESSION_SECRET": "s" * 48})
            self.assertTrue(app.settings.loaded_once)
            srv = app_module.make_server(app, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                conn.request("GET", "/readyz")
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

        # Part B: Populate blocked + revoked state, then trigger a later GCS 503 outage.
        now_ms = int(time.time() * 1000)
        mgr.mutate_auth(lambda a: (
            a["blocked"].update({"bad@example.com": {"at": "2026-12-27T00:00:00Z", "by": "owner@example.com",
                                                     "note": "", "removedRoles": [], "restoreRoles": []}}),
            a["revoked"].update({"good@example.com": now_ms - 1000}),
        ), "owner@example.com")

        state["outage"] = True
        mgr.reload()  # Later outage fails reload, sets load_error, MUST keep loaded_once=True & last-good _doc!
        self.assertTrue(mgr.loaded_once)
        self.assertIsNotNone(mgr.load_error)

        # Healthy user with fresh session continues to be served; blocked & revoked users stay rejected!
        fresh_good = sign_in.sessions.sign({"email": "good@example.com", "ims": now_ms + 5000}, 3600)
        stale_good = sign_in.sessions.sign({"email": "good@example.com", "ims": now_ms - 5000}, 3600)
        bad_tok = sign_in.sessions.sign({"email": "bad@example.com", "ims": now_ms + 5000}, 3600)
        self.assertEqual(sign_in.user_from_headers({"Cookie": "cp_session=%s" % fresh_good}, base)["email"],
                         "good@example.com")
        self.assertIsNone(sign_in.user_from_headers({"Cookie": "cp_session=%s" % stale_good}, base))
        self.assertIsNone(sign_in.user_from_headers({"Cookie": "cp_session=%s" % bad_tok}, base))

        # Recovery: once GCS returns 200 again, sync_if_stale reloads new changes cleanly after backoff expires.
        state["outage"] = False
        state["doc"]["auth"]["blocked"].pop("bad@example.com", None)
        state["gen"] += 1
        mgr._probe_failed_at = 0.0  # pylint: disable=protected-access
        mgr.sync_if_stale()
        self.assertIsNone(mgr.load_error)
        self.assertFalse(mgr.is_blocked("bad@example.com"))

    def test_g206_post_load_gcs_503_probe_fails_fast_and_backs_off(self):
        base = support.make_settings()
        doc_bytes = json.dumps(settings_store.EMPTY_DOC).encode("utf-8")
        sleeps = []
        http_calls = []
        state = {"outage": False}

        class _FakeResp:
            def __init__(self, status, payload=None, content=b"", headers=None):
                self.status_code = status
                self._payload = payload
                self.content = content
                self.headers = headers or {}

            def json(self):
                return self._payload

        g = Gcp(sleep=lambda s: sleeps.append(s))
        g.auth_headers = lambda _qp: {"Authorization": "Bearer fake"}

        class _FakeSess:
            def request(self, method, url, **kwargs):
                http_calls.append((method, url, kwargs.get("timeout"), kwargs.get("params")))
                if state["outage"]:
                    return _FakeResp(503, {"error": {"message": "down", "status": "UNAVAILABLE"}}, b"{}")
                if (kwargs.get("params") or {}).get("fields") == "generation":
                    return _FakeResp(200, {"generation": "7"}, b'{"generation":"7"}')
                return _FakeResp(200, None, doc_bytes, {"x-goog-generation": "7"})

        g._session = lambda: _FakeSess()  # pylint: disable=protected-access
        store = settings_store.GcsStore(g, "bkt", "control-plane/settings.json", lambda: "p")
        mgr = settings_store.SettingsManager(base, store)
        self.assertTrue(mgr.loaded_once)

        # Trigger GCS 503 outage and call sync_if_stale() 10 times consecutively.
        http_calls.clear()
        sleeps.clear()
        state["outage"] = True
        for _ in range(10):
            mgr.sync_if_stale()
        # Only 1 fail-fast probe (timeout=3, retry_on_429=False), 0 seconds of sleep!
        self.assertEqual(len(http_calls), 1)
        self.assertEqual(http_calls[0][2], 3)
        self.assertEqual(sleeps, [])
        self.assertEqual(mgr._probe_backoff, settings_store.GENERATION_PROBE_SECONDS)  # pylint: disable=protected-access

        # Second probe after 3s backoff grows backoff to 6s; once GCS recovers, backoff resets to 0.
        mgr._probe_failed_at -= 4.0  # pylint: disable=protected-access
        mgr.sync_if_stale()
        self.assertEqual(len(http_calls), 2)
        self.assertEqual(mgr._probe_backoff, settings_store.GENERATION_PROBE_SECONDS * 2)  # pylint: disable=protected-access

        state["outage"] = False
        mgr._probe_failed_at -= 10.0  # pylint: disable=protected-access
        mgr.sync_if_stale()
        self.assertEqual(mgr._probe_backoff, 0.0)  # pylint: disable=protected-access
        self.assertEqual(mgr._probe_failed_at, 0.0)  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# L2-07 (P1): Break-glass admin reset, cross-IP LoginThrottle DoS, env ADMIN_EMAILS bypass
# ---------------------------------------------------------------------------

class TestL207BreakGlassAndThrottle(unittest.TestCase):
    def test_l207_break_glass_acp_reset_token_one_time_and_forced_change(self):
        base = support.make_settings(security={"auth_mode": "google", "admins": ["owner@example.com"]})
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        # Admin already has a stored passwordHash (simulating forgotten password).
        old_hash = auth.hash_password("Forgotten-Pass-99")
        mgr.mutate_auth(lambda a: a["accounts"].update({
            "admin": {"role": "admin", "passwordHash": old_hash, "name": "Administrator",
                      "updatedAt": "2026-12-01T00:00:00Z"}
        }), "admin")

        reset_tok = "acp-reset-OneTimeBreakGlassToken123456"
        env = {"SESSION_SECRET": "s" * 48, "ADMIN_INITIAL_PASSWORD": reset_tok}
        sign_in = auth.GoogleSignIn(base, env, mgr)

        # 1. Reset token is active even though passwordHash exists, and forces password change.
        self.assertTrue(sign_in.admin_reset_password_active())
        self.assertTrue(sign_in.default_admin_password_active())
        self.assertTrue(sign_in.must_change_password("admin"))

        user, redirect_to, cookies = sign_in.password_login("admin", reset_tok, "/", {}, base)
        self.assertEqual(user["role"], "admin")
        self.assertTrue(user["mustChangePassword"])
        self.assertEqual(redirect_to, "/login?change_password=1")

        # Extract session cookie for change_password.
        sess_cookie = next(c for c in cookies if c.startswith("cp_session=")).split(";", 1)[0]
        ident = security.Identity("admin", "admin", "google", "google:admin", name="Administrator")
        res, _new_cookies = sign_in.change_password(
            ident, reset_tok, "BrandNew-Admin-Pass-2027", "/", {"Cookie": sess_cookie}, base
        )
        self.assertTrue(res["ok"])

        # 2. Reset token is strictly one-time: consumedResetHash blocks replay even BEFORE restart!
        self.assertFalse(sign_in.admin_reset_password_active())
        self.assertFalse(sign_in.default_admin_password_active())
        self.assertFalse(sign_in.must_change_password("admin"))
        with self.assertRaises(ApiError) as cm:
            sign_in.password_login("admin", reset_tok, "/", {}, base)
        self.assertEqual(cm.exception.status, 401)
        # New password works cleanly.
        user2, redir2, _ = sign_in.password_login("admin", "BrandNew-Admin-Pass-2027", "/", {}, base)
        self.assertFalse(user2["mustChangePassword"])
        self.assertEqual(redir2, "/")

        # 3. G2B3-01: ACP_ALLOW_ADMIN_SECRET_RESET is completely removed — only generated acp-reset- tokens
        #    (>= 20 chars) can trigger break-glass recovery; short/custom secrets are strictly ignored.
        self.assertFalse(hasattr(auth, "ALLOW_ADMIN_SECRET_RESET_ENV"))
        env2 = {"SESSION_SECRET": "s" * 48, "ADMIN_INITIAL_PASSWORD": "Summer26",
                "ACP_ALLOW_ADMIN_SECRET_RESET": "true"}
        sign_in2 = auth.GoogleSignIn(base, env2, mgr)
        self.assertFalse(sign_in2.admin_reset_password_active())
        self.assertFalse(sign_in2.matches_active_reset_token("Summer26"))
        with self.assertRaises(ApiError) as cm_deny:
            sign_in2.password_login("admin", "Summer26", "/", {}, base)
        self.assertEqual(cm_deny.exception.status, 401)

    def test_l207_login_throttle_prevents_cross_ip_admin_global_dos(self):
        clock = _Clock()
        lt = security.LoginThrottle(clock=clock)

        # 1. G2-02: Attacker with 1,000 untrusted IPv4 addresses is hard-capped at 100 guesses/hour total on 'admin'.
        accepted_botnet = 0
        for i in range(1000):
            ip = "198.%d.%d.%d" % (51 + (i // 250), (i // 50) % 5, (i % 50) + 1)
            if lt.retry_after("admin", ip) == 0:
                accepted_botnet += 1
                lt.fail("admin", ip)
        self.assertEqual(accepted_botnet, 100)
        with self.assertRaises(ApiError) as cm:
            lt.check("admin", "198.51.100.244")
        self.assertEqual(cm.exception.status, 429)

        # 2. R2-03: Bare IP 203.0.113.9 WITHOUT statelessly verified '|tdev:' token CANNOT bypass account lockout!
        with self.assertRaises(ApiError) as cm_forged:
            lt.check("admin", "203.0.113.9")
        self.assertEqual(cm_forged.exception.status, 429)

        # 3. G2B2-01: Someone else fails 10 times on 'admin' behind 203.0.113.9 -> trusted device STILL has 0s wait!
        for _ in range(10):
            lt.fail("admin", "203.0.113.9")
        self.assertGreater(lt.retry_after("admin", "203.0.113.9"), 0)
        self.assertEqual(lt.retry_after("admin", "203.0.113.9|tdev:dev-admin-ok-1"), 0)
        lt.check("admin", "203.0.113.9|tdev:dev-admin-ok-1")
        # Even a trusted device under active attack is tightly capped at under_attack_per_client=2 / 900s!
        lt.fail("admin", "203.0.113.9|tdev:dev-admin-ok-1")
        lt.fail("admin", "203.0.113.9|tdev:dev-admin-ok-1")
        with self.assertRaises(ApiError):
            lt.check("admin", "203.0.113.9|tdev:dev-admin-ok-1")

        # 4. Global trusted ceiling (per_account_trusted=20) bounds ALL trusted devices combined (never unlimited!).
        lt_cap = security.LoginThrottle(clock=clock, per_account=5, per_account_trusted=4, under_attack_per_client=2)
        for i in range(5):
            lt_cap.fail("admin", "198.51.100.%d" % i)
        accepted_trusted = 0
        for d in range(10):
            client = "203.0.113.%d|tdev:dev-tok-%02d" % (d + 1, d)
            for _ in range(2):
                if lt_cap.retry_after("admin", client) == 0:
                    accepted_trusted += 1
                    lt_cap.fail("admin", client)
        self.assertEqual(accepted_trusted, 4)

    def test_r203_forged_xff_direct_run_app_and_vpc_cannot_claim_prior_login_trust(self):
        # 1. ADMIN_TRUSTED_CIDRS is removed completely (never accepted by LoginThrottle or App).
        with self.assertRaises(TypeError):
            security.LoginThrottle(trusted_cidrs="10.0.0.0/8")

        # 2. client_key() refuses hops=2 behind private/VPC last hop (direct VPC call with forged XFF).
        lb_env = {"K_SERVICE": "acp-prod", "TRUST_PROXY_HOPS": "2", "PUBLIC_BASE_URL": "https://ai.example.com"}
        self.assertEqual(
            security.client_key({"Host": "ai.example.com", "X-Forwarded-For": "198.51.100.1, 10.0.0.5"},
                                "169.254.1.1", lb_env),
            "10.0.0.5",
        )
        run_host = "acp-prod-" + "123456789012" + ".us-central1.run.app"
        self.assertEqual(
            security.client_key({"Host": run_host, "X-Forwarded-For": "203.0.113.9, 198.51.100.77"},
                                "169.254.1.1", lb_env),
            "198.51.100.77",
        )
        self.assertEqual(
            security.client_key({"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1"},
                                "169.254.1.1", lb_env),
            "203.0.113.9",
        )

        # 3. End-to-end TWO App instances + restart + change-password + revocation + same-NAT-peer + reset token:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            store_path = os.path.join(tmp, "shared_settings.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: google\n"
                         "  admins: [owner@example.com]\nstorage:\n  backend: file\n  file_path: %s\n" % store_path)
            reset_tok = "acp-reset-RecoveryDuringAttack9988"
            env = {
                "CONFIG_PATH": cfg,
                "SESSION_SECRET": "s" * 48,
                "K_SERVICE": "acp-prod",
                "TRUST_PROXY_HOPS": "2",
                "PUBLIC_BASE_URL": "https://ai.example.com",
                "ADMIN_INITIAL_PASSWORD": "Strong-Init-Pass-2026!",
                "ADMIN_TRUSTED_CIDRS": "10.0.0.0/8",
            }
            app_a = app_module.App(environ=env)
            app_b = app_module.App(environ=env)  # Separate fresh instance / restart — ZERO shared memory!
            app_b.login_throttle = security.LoginThrottle(per_client=10, per_account=5)
            srv_a = app_module.make_server(app_a, "127.0.0.1", 0)
            srv_b = app_module.make_server(app_b, "127.0.0.1", 0)
            threading.Thread(target=srv_a.serve_forever, daemon=True).start()
            threading.Thread(target=srv_b.serve_forever, daemon=True).start()
            try:
                def _post(port, path, hdrs, payload):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    body = json.dumps(payload).encode("utf-8")
                    csrf_tok = "t" * 32
                    full = {"Content-Type": "application/json", "X-Forwarded-Proto": "https",
                            "X-CSRF-Token": csrf_tok, "Cookie": "__Host-cp_csrf=" + csrf_tok}
                    if "Cookie" in hdrs:
                        full["Cookie"] = full["Cookie"] + "; " + hdrs["Cookie"]
                    for k, v in hdrs.items():
                        if k != "Cookie":
                            full[k] = v
                    conn.request("POST", path, body=body, headers=full)
                    resp = conn.getresponse()
                    raw = resp.read()
                    set_cookies = resp.headers.get_all("Set-Cookie") or []
                    conn.close()
                    return resp.status, json.loads(raw.decode("utf-8")), set_cookies

                port_a = srv_a.server_address[1]
                port_b = srv_b.server_address[1]

                # (1) Legitimate admin signs in on Instance A -> gets signed __Host-cp_known + __Host-cp_session.
                st, _, sc = _post(port_a, "/api/v1/auth/login",
                                  {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1"},
                                  {"username": "admin", "password": "Strong-Init-Pass-2026!"})
                self.assertEqual(st, 200)
                known_cookie_1 = next(c for c in sc if c.startswith("__Host-cp_known=")).split(";", 1)[0]
                sess_cookie_1 = next(c for c in sc if c.startswith("__Host-cp_session=")).split(";", 1)[0]

                # (2) On FRESH Instance B: botnet exhausts per_account=5 AND a peer on the SAME NAT IP fails 10x!
                for idx in range(5):
                    st_f, _, _ = _post(port_b, "/api/v1/auth/login",
                                       {"Host": "ai.example.com",
                                        "X-Forwarded-For": "198.51.100.%d, 35.191.0.1" % (idx + 10)},
                                       {"username": "admin", "password": "wrong-pass"})
                    self.assertEqual(st_f, 401)
                for _ in range(10):
                    app_b.login_throttle.fail("admin", "anon:203.0.113.9")

                # (3) Forged XFF (direct VPC, direct run.app, same NAT w/o cookie or forged cookie) -> ALL 429!
                for hdrs in (
                    {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 10.0.0.5"},
                    {"Host": run_host, "X-Forwarded-For": "203.0.113.9, 198.51.100.77"},
                    {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1"},
                    {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1",
                     "Cookie": "__Host-cp_known=eyJkIjoiZmFrZSJ9." + ("A" * 43)},
                ):
                    st_blk, _, _ = _post(port_b, "/api/v1/auth/login", hdrs,
                                         {"username": "admin", "password": "Strong-Init-Pass-2026!"})
                    self.assertEqual(st_blk, 429, hdrs)

                # (4) G2B2-01: Legitimate admin cookie from Instance A works on FRESH Instance B despite
                #     100-IP botnet AND 10 peer failures on the same NAT IP!
                st_ok, _, _ = _post(port_b, "/api/v1/auth/login",
                                    {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1",
                                     "Cookie": known_cookie_1},
                                    {"username": "admin", "password": "Strong-Init-Pass-2026!"})
                self.assertEqual(st_ok, 200)

                # (5) G2B2-01: change-password works during attack (carries verified device ID) AND revokes old cookie!
                st_chg, _, sc_chg = _post(port_b, "/api/v1/auth/change-password",
                                          {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1",
                                           "Cookie": sess_cookie_1 + "; " + known_cookie_1},
                                          {"currentPassword": "Strong-Init-Pass-2026!",
                                           "newPassword": "Rotated-Admin-Pass-2027!"})
                self.assertEqual(st_chg, 200)
                known_cookie_2 = next(c for c in sc_chg if c.startswith("__Host-cp_known=")).split(";", 1)[0]

                # Old cp_known cookie from BEFORE password change is IMMEDIATELY REVOKED (429 under attack)!
                st_rev, _, _ = _post(port_b, "/api/v1/auth/login",
                                     {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1",
                                      "Cookie": known_cookie_1},
                                     {"username": "admin", "password": "Rotated-Admin-Pass-2027!"})
                self.assertEqual(st_rev, 429)
                # Fresh rotated cp_known cookie works cleanly!
                st_new, _, _ = _post(port_b, "/api/v1/auth/login",
                                     {"Host": "ai.example.com", "X-Forwarded-For": "203.0.113.9, 35.191.0.1",
                                      "Cookie": known_cookie_2},
                                     {"username": "admin", "password": "Rotated-Admin-Pass-2027!"})
                self.assertEqual(st_new, 200)

                # (6) G2B2-01: Brand-new revision with active acp-reset-... token allows recovery login even
                #     with NO cp_known cookie during an active attack (wrong guess still gets 429)!
                env_reset = dict(env, ADMIN_INITIAL_PASSWORD=reset_tok)
                app_c = app_module.App(environ=env_reset)
                app_c.login_throttle = security.LoginThrottle(per_client=10, per_account=5)
                for idx in range(5):
                    app_c.login_throttle.fail("admin", "anon:198.51.100.%d" % idx)
                srv_c = app_module.make_server(app_c, "127.0.0.1", 0)
                threading.Thread(target=srv_c.serve_forever, daemon=True).start()
                try:
                    port_c = srv_c.server_address[1]
                    st_wrong, _, _ = _post(port_c, "/api/v1/auth/login",
                                           {"Host": "ai.example.com", "X-Forwarded-For": "198.51.100.99, 35.191.0.1"},
                                           {"username": "admin", "password": "not-the-reset-token"})
                    self.assertEqual(st_wrong, 429)
                    st_rec, body_rec, _ = _post(port_c, "/api/v1/auth/login",
                                                {"Host": "ai.example.com", "X-Forwarded-For": "198.51.100.99, 35.191.0.1"},
                                                {"username": "admin", "password": reset_tok})
                    self.assertEqual(st_rec, 200)
                    self.assertTrue(body_rec["data"]["mustChangePassword"])
                finally:
                    srv_c.shutdown()
                    srv_c.server_close()
            finally:
                srv_a.shutdown()
                srv_a.server_close()
                srv_b.shutdown()
                srv_b.server_close()

    def test_g2b2_02_real_password_change_consumes_unused_active_reset_token(self):
        base = support.make_settings(security={"auth_mode": "google", "admins": ["owner@example.com"]})
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        real_pw = "Existing-Real-Admin-Pass-1"
        mgr.mutate_auth(lambda a: a["accounts"].update({
            "admin": {"role": "admin", "passwordHash": auth.hash_password(real_pw),
                      "name": "Administrator", "updatedAt": "2026-12-01T00:00:00Z"}
        }), "admin")
        reset_tok = "acp-reset-UnusedActiveToken123456"
        sign_in = auth.GoogleSignIn(base, {"SESSION_SECRET": "s" * 48, "ADMIN_INITIAL_PASSWORD": reset_tok}, mgr)

        # Admin signs in using their REAL password while an unused reset token is active.
        user, redir, cookies = sign_in.password_login("admin", real_pw, "/", {}, base)
        self.assertTrue(user["mustChangePassword"])
        self.assertEqual(redir, "/login?change_password=1")

        # Changing password via real password MUST clear must_change_password AND retire the unused reset token!
        sess = next(c for c in cookies if c.startswith("cp_session=")).split(";", 1)[0]
        ident = security.Identity("admin", "admin", "google", "google:admin", name="Administrator")
        res, _ = sign_in.change_password(ident, real_pw, "Updated-Real-Admin-Pass-2", "/", {"Cookie": sess}, base)
        self.assertTrue(res["ok"])
        self.assertFalse(sign_in.must_change_password("admin"))
        self.assertFalse(sign_in.admin_reset_password_active())

        # Subsequent login with updated password opens dashboard directly (no loop!) and unused token is refused!
        user2, redir2, _ = sign_in.password_login("admin", "Updated-Real-Admin-Pass-2", "/", {}, base)
        self.assertFalse(user2["mustChangePassword"])
        self.assertEqual(redir2, "/")
        with self.assertRaises(ApiError) as cm:
            sign_in.password_login("admin", reset_tok, "/", {}, base)
        self.assertEqual(cm.exception.status, 401)

    def test_g202_g207_ipv6_64_cap_and_shared_nat_no_collateral_lockout(self):
        clock = _Clock()
        lt = security.LoginThrottle(clock=clock)
        # 1. G2-02: 5,000 guesses against 'admin' rotating addresses inside ONE IPv6 /64 -> only 10 accepted!
        accepted_v6 = 0
        for i in range(5000):
            ip6 = "anon:2001:db8:abcd:1234::%x" % (i + 1)
            if lt.retry_after("admin", ip6) == 0:
                accepted_v6 += 1
                lt.fail("admin", ip6)
        self.assertEqual(accepted_v6, 10)
        with self.assertRaises(ApiError) as cm:
            lt.check("admin", "anon:2001:db8:abcd:1234:ffff:eeee:dddd:cccc")
        self.assertEqual(cm.exception.status, 429)

        # 2. Dual-stack IPv4-mapped IPv6 maps to the exact same bucket as IPv4.
        lt2 = security.LoginThrottle(clock=clock)
        for _ in range(10):
            lt2.fail("admin", "198.51.100.7")
        with self.assertRaises(ApiError):
            lt2.check("admin", "::ffff:198.51.100.7")

        # 3. G2-07: 25 failures on made-up accounts from a shared NAT / LB IP NEVER lock out alice or admin!
        lt3 = security.LoginThrottle(clock=clock)
        for idx in range(25):
            lt3.fail("fake-%d@example.com" % idx, "anon:203.0.113.55")
        self.assertEqual(lt3.retry_after("alice@example.com", "anon:203.0.113.55"), 0)
        self.assertEqual(lt3.retry_after("admin", "anon:203.0.113.55"), 0)
        lt3.check("alice@example.com", "anon:203.0.113.55")
        lt3.check("admin", "anon:203.0.113.55")

    def test_g212_concurrent_reset_token_race_allows_only_one_winner(self):
        base = support.make_settings(security={"auth_mode": "google", "admins": ["owner@example.com"]})
        reset_tok = "acp-reset-ConcurrentRaceToken123456"
        env = {"SESSION_SECRET": "s" * 48, "ADMIN_INITIAL_PASSWORD": reset_tok}
        barrier = threading.Barrier(2, timeout=5)

        class _SharedCasStore(settings_store.MemoryStore):
            backend = "gcs"
            durable = True

            def __init__(self):
                super().__init__()
                self.first_save_barrier = True

            def save(self, doc, generation):
                # Synchronize both concurrent change_password callers right before the first CAS commit!
                if self.first_save_barrier and generation == 1:
                    try:
                        barrier.wait()
                    except threading.BrokenBarrierError:
                        pass
                return super().save(doc, generation)

        store = _SharedCasStore()
        mgr1 = settings_store.SettingsManager(base, store)
        old_hash = auth.hash_password("Old-Admin-Password-1")
        mgr1.mutate_auth(lambda a: a["accounts"].update({
            "admin": {"role": "admin", "passwordHash": old_hash, "name": "Administrator",
                      "updatedAt": "2026-12-01T00:00:00Z"}
        }), "admin")
        mgr2 = settings_store.SettingsManager(base, store)
        sign1 = auth.GoogleSignIn(base, env, mgr1)
        sign2 = auth.GoogleSignIn(base, env, mgr2)
        ident = security.Identity("admin", "admin", "google", "google:admin", name="Administrator")
        results = []

        def _worker(sign_in, new_pw):
            try:
                res, _ = sign_in.change_password(ident, reset_tok, new_pw, "/", {}, base)
                results.append(("ok", new_pw, res))
            except ApiError as err:
                results.append(("err", new_pw, err.status))

        t1 = threading.Thread(target=_worker, args=(sign1, "Winner-Pass-Alpha-99"))
        t2 = threading.Thread(target=_worker, args=(sign2, "Loser-Pass-Beta-88"))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1, results)
        self.assertEqual(len(errs), 1, results)
        self.assertEqual(errs[0][2], 400)
        # Stored password hash MUST match the single winner (never overwritten by the second caller).
        mgr1.reload()
        winner_pw = oks[0][1]
        loser_pw = errs[0][1]
        final_hash = mgr1.auth_state()["accounts"]["admin"]["passwordHash"]
        self.assertTrue(auth.verify_password(winner_pw, final_hash))
        self.assertFalse(auth.verify_password(loser_pw, final_hash))

    def test_l207_env_admin_emails_break_glass_bypasses_auth_blocked_in_google_mode(self):
        base = support.make_settings(security={
            "auth_mode": "google",
            "admins": ["breakglass@example.com", "*@corp.example.com"],
            "allowed_users": ["regular@example.com"],
            "google_client_id": "123456789012-abcdefghijklmnop.apps.googleusercontent.com",
            "public_base_url": "https://dash.example.com",
        })
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        mgr.mutate_auth(lambda a: a["blocked"].update({
            "breakglass@example.com": {"at": "2026-12-27T00:00:00Z", "by": "other", "note": "",
                                       "removedRoles": [], "restoreRoles": []},
            "fired@corp.example.com": {"at": "2026-12-27T00:00:00Z", "by": "owner", "note": "",
                                       "removedRoles": [], "restoreRoles": []},
            "regular@example.com": {"at": "2026-12-27T00:00:00Z", "by": "owner", "note": "",
                                    "removedRoles": [], "restoreRoles": []},
        }), "test")
        env = {"SESSION_SECRET": "s" * 48, "GOOGLE_OAUTH_CLIENT_SECRET": "sec-123",
               "ADMIN_EMAILS": "breakglass@example.com"}
        sign_in = auth.GoogleSignIn(base, env, mgr)

        # 1. Session cookie for exact env break-glass admin is NOT blocked; wildcard-domain & regular users ARE blocked.
        now_ms = int(time.time() * 1000)
        bg_tok = sign_in.sessions.sign({"email": "breakglass@example.com", "ims": now_ms}, 3600)
        fired_tok = sign_in.sessions.sign({"email": "fired@corp.example.com", "ims": now_ms}, 3600)
        reg_tok = sign_in.sessions.sign({"email": "regular@example.com", "ims": now_ms}, 3600)
        self.assertEqual(sign_in.user_from_headers({"Cookie": "cp_session=%s" % bg_tok}, base)["email"],
                         "breakglass@example.com")
        self.assertIsNone(sign_in.user_from_headers({"Cookie": "cp_session=%s" % fired_tok}, base))
        self.assertIsNone(sign_in.user_from_headers({"Cookie": "cp_session=%s" % reg_tok}, base))

        # 2. OAuth callback for break-glass admin succeeds despite auth.blocked; fired@corp.example.com stays blocked.
        loc, start_cookies = sign_in.start({"Host": "dash.example.com"}, "")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
        txn_cookie = next(c for c in start_cookies if c.startswith("cp_oauth=")).split(";", 1)[0]
        with mock.patch.object(sign_in, "_exchange_and_verify",
                               return_value={"email": "breakglass@example.com", "name": "BG", "sub": "s1"}):
            cb_loc, _ = sign_in.callback({"Host": "dash.example.com", "Cookie": txn_cookie},
                                         "state=%s&code=abc" % q["state"][0], base)
        self.assertEqual(cb_loc, "/")
        with mock.patch.object(sign_in, "_exchange_and_verify",
                               return_value={"email": "fired@corp.example.com", "name": "Fired", "sub": "s2"}):
            cb_loc2, _ = sign_in.callback({"Host": "dash.example.com", "Cookie": txn_cookie},
                                          "state=%s&code=abc" % q["state"][0], base)
        self.assertEqual(cb_loc2, "/login?error=blocked")

    def test_l207_env_admin_block_bypass_is_audited_visible_in_access_api_and_revocation_still_applies(self):
        base = support.make_settings(security={
            "auth_mode": "google",
            "admins": ["breakglass@example.com"],
            "google_client_id": "123456789012-audit.apps.googleusercontent.com",
            "public_base_url": "https://dash.example.com",
            "iap_audience": "/projects/1/locations/us-central1/services/acp",
        })
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        pw_hash = auth.hash_password("BreakGlass-Pass-2026")
        mgr.mutate_auth(lambda a: (
            a["blocked"].update({
                "breakglass@example.com": {"at": "2026-12-27T00:00:00Z", "by": "other", "note": "stale",
                                           "removedRoles": [], "restoreRoles": []},
            }),
            a["accounts"].update({
                "breakglass@example.com": {"role": "admin", "passwordHash": pw_hash, "name": "BG"},
            }),
        ), "test")
        env = {"SESSION_SECRET": "s" * 48, "GOOGLE_OAUTH_CLIENT_SECRET": "sec-123",
               "ADMIN_EMAILS": "breakglass@example.com"}
        sign_in = auth.GoogleSignIn(base, env, mgr)

        # 1. Audit WARNING logged on password_login, session check, Google OAuth callback, AND IAP mode!
        with self.assertLogs("controlplane.auth", level="WARNING") as lg_pw:
            sign_in.password_login("breakglass@example.com", "BreakGlass-Pass-2026", "/", {}, base)
        self.assertTrue(any("break-glass admin" in line and "password_login" in line for line in lg_pw.output),
                        lg_pw.output)

        now_ms = int(time.time() * 1000)
        bg_tok = sign_in.sessions.sign({"email": "breakglass@example.com", "ims": now_ms}, 3600)
        with self.assertLogs("controlplane.auth", level="WARNING") as lg_sess:
            claims = sign_in.user_from_headers({"Cookie": "cp_session=%s" % bg_tok}, base)
        self.assertEqual(claims["email"], "breakglass@example.com")
        self.assertTrue(any("break-glass admin" in line and "session" in line for line in lg_sess.output),
                        lg_sess.output)

        iap_settings = copy.deepcopy(base)
        iap_settings["security"]["auth_mode"] = "iap"
        fake_verifier = mock.Mock()
        fake_verifier.verify.return_value = "breakglass@example.com"
        with self.assertLogs("controlplane.security", level="WARNING") as lg_iap:
            ident = security.authenticate({security.IAP_HEADER: "tok"}, "127.0.0.1", iap_settings, fake_verifier, env,
                                          settings_mgr=mgr)
        self.assertEqual(ident.email, "breakglass@example.com")
        self.assertTrue(any("break-glass admin" in line and "iap" in line for line in lg_iap.output), lg_iap.output)

        # 2. Access API summary surfaces breakGlassAdmin, blockedInStore, blockBypassedByBreakGlass, blockNotice,
        #    breakGlassBlockBypasses, AND emits ctx.warnings so the UI shows it clearly.
        app = types.SimpleNamespace(settings=mgr, environ=env, gcp=mock.Mock(), auth=sign_in)
        caller = security.Identity("admin", "admin", "google", "google:admin")
        ctx = svc_base.Ctx(app, mgr.snapshot()[0], 1, caller)
        with mock.patch("controlplane.services.access.iap_access.status", return_value={"enabled": False}):
            out = access.summary(ctx)
        self.assertEqual(out["breakGlassBlockBypasses"], ["breakglass@example.com"])
        bg_row = next(u for u in out["users"] if u["email"] == "breakglass@example.com")
        self.assertTrue(bg_row["breakGlassAdmin"])
        self.assertTrue(bg_row["blockedInStore"])
        self.assertTrue(bg_row["blockBypassedByBreakGlass"])
        self.assertIn("ADMIN_EMAILS", bg_row["blockNotice"])
        self.assertTrue(any(w["code"] == "break_glass_block_bypass" for w in ctx.warnings), ctx.warnings)

        # 3. Session revocation (auth['revoked']) STILL applies unconditionally to env ADMIN_EMAILS and 'admin'!
        admin_tok = sign_in.sessions.sign({"email": "admin", "pw": True, "role": "admin", "ims": now_ms}, 3600)
        self.assertEqual(sign_in.user_from_headers({"Cookie": "cp_session=%s" % admin_tok}, base)["email"], "admin")
        mgr.mutate_auth(lambda a: a["revoked"].update({
            "breakglass@example.com": now_ms + 100,
            "admin": now_ms + 100,
        }), "test")
        self.assertIsNone(sign_in.user_from_headers({"Cookie": "cp_session=%s" % bg_tok}, base))
        self.assertIsNone(sign_in.user_from_headers({"Cookie": "cp_session=%s" % admin_tok}, base))


# ---------------------------------------------------------------------------
# L1-10 (P1): Jittered multi-retry on CAS 412 + lastLogin 5-minute debounce
# ---------------------------------------------------------------------------

class TestL110CasJitterAndLastLoginDebounce(unittest.TestCase):
    def test_l110_settings_manager_retries_up_to_5_conflicts_with_jitter(self):
        class _FlakyConflictStore(settings_store.MemoryStore):
            backend = "gcs"
            durable = True

            def __init__(self, fail_times):
                super().__init__()
                self.fail_times = fail_times
                self.save_calls = 0

            def save(self, doc, generation):
                self.save_calls += 1
                if self.save_calls <= self.fail_times:
                    raise settings_store.StoreConflict()
                return super().save(doc, generation)

        sleeps = []
        base = support.make_settings()
        store = _FlakyConflictStore(fail_times=4)
        mgr = settings_store.SettingsManager(base, store)
        with mock.patch.object(settings_store, "_SLEEP", sleeps.append, create=True):
            mgr.mutate_auth(lambda a: a["lastLogin"].update({"alice@example.com": "2026-12-27T00:00:00Z"}), "test")
        self.assertEqual(store.save_calls, 5)
        self.assertEqual(len(sleeps), 4)
        self.assertTrue(all(s > 0 for s in sleeps), sleeps)

    def test_l110_record_login_debounces_repeated_writes_within_5_minutes(self):
        base = support.make_settings(security={"auth_mode": "google", "admins": ["alice@example.com"]})
        store = settings_store.MemoryStore()
        save_count = {"n": 0}
        orig_save = store.save

        def _counting_save(doc, gen):
            save_count["n"] += 1
            return orig_save(doc, gen)

        store.save = _counting_save
        mgr = settings_store.SettingsManager(base, store)
        sign_in = auth.GoogleSignIn(base, {"SESSION_SECRET": "s" * 48}, mgr)

        # 20 rapid logins within 5 minutes -> exactly 1 settings.json write!
        for _ in range(20):
            sign_in._record_login("alice@example.com")  # pylint: disable=protected-access
        self.assertEqual(save_count["n"], 1)
        self.assertIn("alice@example.com", mgr.auth_state()["lastLogin"])


# ---------------------------------------------------------------------------
# L2-12 (P2): Preserve unknown future top-level & nested schema keys on save
# ---------------------------------------------------------------------------

class TestL212PreserveFutureSchemaKeys(unittest.TestCase):
    def test_l212_routine_saves_preserve_future_version_and_unknown_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            future_doc = {
                "version": 2,
                "futureTopLevelKey": {"featureFlag": True, "items": [1, 2, 3]},
                "overrides": {
                    "branding": {"organization_name": "Acme", "accent_color": "NOT-A-COLOR", "future_brand_opt": "v2"},
                    "future_section": {"enabled": True, "threshold": 99},
                },
                "connectors": [],
                "auth": {
                    "requests": [], "lastLogin": {}, "revoked": {}, "accounts": {}, "blocked": {},
                    "future_auth_flag": "preserve-me",
                },
                "governance": {
                    "exceptions": [], "suspensions": [], "notified": {},
                    "future_gov_key": {"mode": "v3"},
                },
                "pricing": {
                    "models": {}, "future_pricing_key": "keep-v2",
                },
                "updatedAt": "2026-12-27T00:00:00Z",
                "updatedBy": "admin",
            }
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(future_doc, fh)

            base = support.make_settings()
            mgr = settings_store.SettingsManager(base, settings_store.FileStore(path, durable=True))
            # Runtime view stays clean & sanitized.
            self.assertNotIn("future_auth_flag", mgr.auth_state())
            self.assertNotIn("future_section", mgr.overrides())
            # Routine login write (mutate_auth) must NOT destroy future keys or downgrade version!
            mgr.mutate_auth(lambda a: a["lastLogin"].update({"alice@example.com": "2026-12-27T01:00:00Z"}), "sign-in")
            with open(path, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["futureTopLevelKey"], {"featureFlag": True, "items": [1, 2, 3]})
            self.assertEqual(saved["overrides"]["future_section"], {"enabled": True, "threshold": 99})
            self.assertEqual(saved["overrides"]["branding"]["future_brand_opt"], "v2")
            # Invalid value for a KNOWN key was dropped, not preserved!
            self.assertNotIn("accent_color", saved["overrides"]["branding"])
            self.assertEqual(saved["auth"]["future_auth_flag"], "preserve-me")
            self.assertEqual(saved["governance"]["future_gov_key"], {"mode": "v3"})
            self.assertEqual(saved["pricing"]["future_pricing_key"], "keep-v2")
            self.assertEqual(saved["auth"]["lastLogin"]["alice@example.com"], "2026-12-27T01:00:00Z")


# ---------------------------------------------------------------------------
# L2-13 (P2): GCS 429 retry/backoff in GcsStore.save() + 429/503 retry in Gcp.request()
# ---------------------------------------------------------------------------

class TestL213Gcs429AndGcpRequestRetries(unittest.TestCase):
    def test_l213_gcs_store_save_retries_429_and_503_with_jitter(self):
        calls = {"n": 0}
        sleeps = []

        class _FakeGcp:
            def request(self, method, url, **kwargs):
                calls["n"] += 1
                if calls["n"] <= 3:
                    raise GcpError("unavailable", status=429, message="Rate Limit Exceeded")
                return {"generation": "77"}, {}

        store = settings_store.GcsStore(_FakeGcp(), "bkt", "control-plane/settings.json", lambda: "p")
        with mock.patch.object(settings_store, "_SLEEP", sleeps.append, create=True):
            gen = store.save(copy.deepcopy(settings_store.EMPTY_DOC), 76)
        self.assertEqual(gen, 77)
        self.assertEqual(calls["n"], 4)
        self.assertEqual(len(sleeps), 3)
        self.assertTrue(all(s > 0 for s in sleeps))

    def test_l213_gcp_request_retries_idempotent_get_on_429_and_503_not_post(self):
        sleeps = []
        g = Gcp()
        g._sleep = sleeps.append  # pylint: disable=protected-access
        g.auth_headers = lambda _qp: {"Authorization": "Bearer tok"}
        responses = [
            mock.Mock(status_code=429, headers={"Retry-After": "1"}, content=b'{"error":{"message":"rate"}}',
                      json=lambda: {"error": {"message": "rate"}}),
            mock.Mock(status_code=503, headers={}, content=b'{"error":{"message":"temp"}}',
                      json=lambda: {"error": {"message": "temp"}}),
            mock.Mock(status_code=200, headers={}, content=b'{"ok":true}',
                      json=lambda: {"ok": True}),
        ]
        sess = mock.Mock()
        sess.request.side_effect = responses
        g._session = lambda: sess  # pylint: disable=protected-access
        payload, _ = g.request("GET", "https://storage.googleapis.com/storage/v1/b/bkt/o/obj", quota_project="p")
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(sess.request.call_count, 3)
        self.assertEqual(len(sleeps), 2)

        # POST on 429 is NOT blindly retried in Gcp.request().
        sess2 = mock.Mock()
        sess2.request.return_value = mock.Mock(
            status_code=429, headers={}, content=b'{"error":{"message":"rate"}}',
            json=lambda: {"error": {"message": "rate"}},
        )
        g._session = lambda: sess2  # pylint: disable=protected-access
        with self.assertRaises(GcpError) as cm:
            g.request("POST", "https://storage.googleapis.com/upload/storage/v1/b/bkt/o", quota_project="p")
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(sess2.request.call_count, 1)


# ---------------------------------------------------------------------------
# L1-05 (P1): CapsClient read timeout alignment + deadline header propagation
# ---------------------------------------------------------------------------

class TestL105CapsClientTimeoutAlignment(unittest.TestCase):
    def test_l105_caps_client_read_timeout_aligned_above_caps_bq_and_propagates_header(self):
        self.assertGreater(caps_client.READ_TIMEOUT, 35)
        self.assertEqual(caps_client.READ_TIMEOUT, 45)
        self.assertLess(caps_client.READ_TIMEOUT, 60)
        self.assertEqual(config.DEFAULTS["caps_api"]["read_timeout_seconds"], 45)
        base_cfg, _ = config.load_base_settings({})
        self.assertEqual(base_cfg["caps_api"]["read_timeout_seconds"], 45)

        seen_headers = {}

        class _FakeResp:
            headers = {}

            def read(self):
                return b'{"ok":true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        client = caps_client.CapsClient("http://127.0.0.1:1", "gcpai_test_key", environ={})

        def _fake_open(req, timeout=None):
            seen_headers.update({k.lower(): v for k, v in req.header_items()})
            seen_headers["_timeout"] = timeout
            return _FakeResp()

        client._opener.open = _fake_open  # pylint: disable=protected-access
        client.get("/v1/health")
        self.assertEqual(seen_headers.get("x-caps-timeout-seconds"), "45")
        self.assertEqual(seen_headers.get("_timeout"), 45)


# ---------------------------------------------------------------------------
# L5-03 (P1): Distinguish GET read copy vs POST write copy in caps_client.api_error_for
# ---------------------------------------------------------------------------

class TestL503CapsClientReadVsWriteErrorCopy(unittest.TestCase):
    def test_l503_get_unavailable_and_429_use_read_copy_not_mutation_copy(self):
        err_503 = CapsApiError(503, "unavailable", "down")
        read_err = caps_client.api_error_for(err_503, saving=False)
        self.assertEqual(read_err.status, 503)
        self.assertEqual(read_err.message, "The Caps API is temporarily unavailable. Try again later.")
        self.assertNotIn("change was not applied", read_err.message)

        write_err = caps_client.api_error_for(err_503, saving=True)
        self.assertEqual(write_err.message, "The Caps API is unavailable, so the change was not applied. Try again later.")

        err_429 = CapsApiError(429, "rate_limited", "slow down")
        err_429.retry_after = 12
        read_429 = caps_client.api_error_for(err_429, saving=False)
        self.assertEqual(read_429.message, "The Caps API received too many requests. Try again in 12 seconds.")
        self.assertNotIn("nothing was saved", read_429.message)
        write_429 = caps_client.api_error_for(err_429, saving=True)
        self.assertIn("nothing was saved", write_429.message)

    def test_l503_preview_flag_preserves_save_preview_copy_without_result_unknown(self):
        late = CapsApiError(0, "caps_api_timeout", "The Caps API timed out.")
        # Actual write timeout -> resultUnknown=True.
        save_late = caps_client.api_error_for(late, saving=True)
        self.assertTrue((save_late.details or {}).get("resultUnknown"))
        # Save preview timeout (nothing was written yet) -> "was not applied", NOT resultUnknown!
        preview_late = caps_client.api_error_for(late, saving=False, preview=True)
        self.assertIn("was not applied", preview_late.message)
        self.assertFalse((preview_late.details or {}).get("resultUnknown"))
        # Save preview 429 -> "so nothing was saved".
        err_429 = CapsApiError(429, "rate_limited", "slow")
        err_429.retry_after = 37
        preview_429 = caps_client.api_error_for(err_429, saving=False, preview=True)
        self.assertIn("too many requests, so nothing was saved. Try again in 37 seconds.", preview_429.message)
        # Pure GET read timeout -> plain read copy (no "was not applied", no resultUnknown).
        read_late = caps_client.api_error_for(late, saving=False, preview=False)
        self.assertEqual(read_late.message, "The Caps API is temporarily unavailable. Try again later.")
        self.assertFalse((read_late.details or {}).get("resultUnknown"))


# ---------------------------------------------------------------------------
# L2-11 / L5-14 (P1): Latest-generation model defaults & fallbacks (zero legacy)
# ---------------------------------------------------------------------------

class TestL211L514LatestGenerationModels(unittest.TestCase):
    LEGACY_PREFIXES = ("gemini-2.5", "gemini-3.5", "gemini-3.8", "gemini-3-flash")

    def test_l211_l514_zero_legacy_model_defaults_or_fallbacks(self):
        ai_def = config.DEFAULTS["ai_engine"]
        self.assertEqual(ai_def["default_model"], "gemini-helium")
        for m in [ai_def["default_model"]] + list(ai_def["models"]) + list(ai_def["fallback_models"]):
            for legacy in self.LEGACY_PREFIXES:
                self.assertFalse(m.startswith(legacy), "Legacy model in config.DEFAULTS: %s" % m)
        cfg_yaml = (ROOT / "config.yaml").read_text(encoding="utf-8")
        for legacy in self.LEGACY_PREFIXES:
            self.assertNotIn(legacy, cfg_yaml, "Legacy model in config.yaml: %s" % legacy)
        ai_py = (ROOT / "src" / "controlplane" / "ai.py").read_text(encoding="utf-8")
        for legacy in self.LEGACY_PREFIXES:
            self.assertNotIn(legacy, ai_py, "Legacy model in ai.py: %s" % legacy)

        # ThinkingConfig applies to gemini-helium and gemini-4-* cleanly.
        fake_types = types.SimpleNamespace(ThinkingConfig=lambda **kw: kw)
        for model_id in ("gemini-helium", "gemini-4-hydrogen", "gemini-4-neon"):
            cfg = {}
            ai._apply_thinking(cfg, fake_types, model_id, "LOW")  # pylint: disable=protected-access
            self.assertEqual(cfg.get("thinking_config"), {"thinking_level": "LOW"}, model_id)

    def test_ai_fallback_model_never_picks_legacy_discovered_model_and_names_setting(self):
        settings = copy.deepcopy(config.DEFAULTS)
        settings["workspace"]["project_id"] = "demo-project"
        settings["ai_engine"]["discover_models"] = True
        settings["ai_engine"]["default_model"] = "gemini-helium"
        settings["ai_engine"]["models"] = ["gemini-helium"]
        settings["ai_engine"]["fallback_models"] = []

        g = Gcp.__new__(Gcp)
        engine = ai.AiEngine(g)

        # 1. When Vertex discovery returns ONLY legacy models, fallback_model() MUST return None (never downgrade!).
        with mock.patch.object(engine, "discover",
                               return_value=(["gemini-2.5-flash", "gemini-3.5-pro", "gemini-3.8-flash"], "ok")):
            self.assertIsNone(engine.fallback_model(settings, "gemini-helium"))

        # 2. When discovery includes a current-gen model, fallback_model() picks it (never legacy).
        with mock.patch.object(engine, "discover",
                               return_value=(["gemini-2.5-flash", "gemini-3.8-pro", "gemini-4-hydrogen"], "ok")):
            self.assertEqual(engine.fallback_model(settings, "gemini-helium"), "gemini-4-hydrogen")

        # 3. When generate() fails with 404 and no configured/current-gen fallback exists, error names the setting!
        class _Err404(Exception):
            code = 404

        class _Models404:
            def generate_content(self, **_kw):
                raise _Err404("not found")

        fake_types = types.SimpleNamespace(GenerateContentConfig=lambda **kw: kw)
        fake_genai = types.SimpleNamespace(types=fake_types)
        fake_google = types.SimpleNamespace(genai=fake_genai)
        engine._client = lambda *_a: types.SimpleNamespace(models=_Models404())  # pylint: disable=protected-access
        with mock.patch.object(engine, "discover", return_value=(["gemini-2.5-flash", "gemini-3.8-flash"], "ok")), \
                mock.patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai}):
            with self.assertRaises(GcpError) as cm:
                engine.generate(settings, "gemini-helium", "hello")
        self.assertEqual(cm.exception.kind, "not_found")
        self.assertIn("ai_engine.default_model", cm.exception.message)
        self.assertIn("ai_engine.fallback_models", cm.exception.message)


# ---------------------------------------------------------------------------
# L2-15 (P2): timeutil.get_zone logs warning on unresolved timezone fallback to UTC
# ---------------------------------------------------------------------------

class TestL215TimezoneFallbackWarning(unittest.TestCase):
    def test_l215_get_zone_logs_warning_on_unresolved_timezone(self):
        with self.assertLogs("controlplane.timeutil", level="WARNING") as cm:
            tz = timeutil.get_zone("Mars/Base")
        self.assertIs(tz, timeutil.UTC)
        self.assertTrue(any("Mars/Base" in line and "UTC" in line for line in cm.output), cm.output)

        # UTC and empty string do not emit spurious warnings.
        with mock.patch.object(timeutil.LOG, "warning") as warn:
            self.assertIs(timeutil.get_zone("UTC"), timeutil.UTC)
            self.assertIs(timeutil.get_zone(""), timeutil.UTC)
            self.assertIs(timeutil.get_zone(None), timeutil.UTC)
            warn.assert_not_called()


# ---------------------------------------------------------------------------
# L3-01 (MEDIUM): Structured log sanitization (CRLF, quotes, ANSI escapes)
# ---------------------------------------------------------------------------

class TestL301LogSanitization(unittest.TestCase):
    def test_l301_sanitize_log_value_safe_path_log_safe_and_formatter(self):
        evil = '/api/v1/test"\r\nlevel=INFO module=x msg="forged\x1b[31mRED\x1b[0m\u2028\u2029'
        cleaned = httpkit.sanitize_log_value(evil)
        for forbidden in ("\r", "\n", "\x1b", "\u2028", "\u2029"):
            self.assertNotIn(forbidden, cleaned)
        self.assertNotIn('level=INFO module=x msg="forged', cleaned.replace('\\"', ""))

        # gcp.log_safe neutralizes CRLF & ANSI escapes.
        safe_err = gcp.log_safe("Upstream fail\nlevel=ERROR msg=\"spoof\"\x1b[31m")
        for forbidden in ("\r", "\n", "\x1b"):
            self.assertNotIn(forbidden, safe_err)

        # _SafeKvFormatter ensures single-line safe stdout formatting for any LOG.* record.
        fmt = app_module._SafeKvFormatter()  # pylint: disable=protected-access
        rec = logging.LogRecord("controlplane.http", logging.INFO, "x.py", 1,
                                'GET /a\nlevel=INFO module=auth msg="fake" \x1b[31m', (), None)
        line = fmt.format(rec)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertNotIn("\x1b", line)
        self.assertNotIn('msg="fake"', line)

    def test_g211_safe_kv_formatter_preserves_root_cause_tail_of_long_traceback(self):
        fmt = app_module._SafeKvFormatter()  # pylint: disable=protected-access
        # Build a genuine non-repeating multi-frame call stack > 5,000 chars (Python 3.13 folds identical frames).
        ns = {}
        for i in range(60):
            nxt = "step_%d()" % (i + 1) if i < 59 else 'raise ValueError("ROOT-CAUSE-SENTINEL-999")'
            src = ("def step_%d():\n    return %s\n" % (i, nxt)) if i < 59 else ("def step_%d():\n    %s\n" % (i, nxt))
            exec(compile(src, "/app/src/controlplane/deep/module_frame_%02d.py" % i, "exec"), ns)
        try:
            ns["step_0"]()
        except ValueError:
            exc_info = sys.exc_info()
        rec = logging.LogRecord("controlplane.app", logging.ERROR, "x.py", 1, "handler failed", (), exc_info)
        raw_tb = fmt.formatException(exc_info)
        self.assertGreater(len(raw_tb), 4000)
        line = fmt.format(rec)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertIn("ValueError: ROOT-CAUSE-SENTINEL-999", line)
        self.assertIn("...[truncated]...", line)


# ---------------------------------------------------------------------------
# L3-04 (MEDIUM): HTTP->HTTPS redirect behind proxy + OAuth Host header hardening
# ---------------------------------------------------------------------------

class TestL304HttpsRedirectAndOAuthHostHardening(unittest.TestCase):
    def test_l304_handle_page_redirects_http_to_https_behind_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: google\n"
                         "  admins: [owner@example.com]\nstorage:\n  backend: memory\n")
            app = app_module.App(environ={
                "CONFIG_PATH": cfg,
                "SESSION_SECRET": "s" * 48,
                "PUBLIC_BASE_URL": "https://dash.example.com",
                "TRUST_PROXY_HTTPS": "true",
            })
            srv = app_module.make_server(app, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                # Canonical Host with X-Forwarded-Proto: http MUST redirect to https:// (no cleartext cookies!).
                conn.request("GET", "/login?next=%2F",
                             headers={"Host": "dash.example.com", "X-Forwarded-Proto": "http"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 302)
                self.assertEqual(resp.getheader("Location"), "https://dash.example.com/login?next=%2F")
                self.assertIsNone(resp.getheader("Set-Cookie"))
                # Same Host with X-Forwarded-Proto: https serves 200 with HSTS.
                conn.request("GET", "/login",
                             headers={"Host": "dash.example.com", "X-Forwarded-Proto": "https"})
                resp2 = conn.getresponse()
                resp2.read()
                self.assertEqual(resp2.status, 200)
                self.assertIsNotNone(resp2.getheader("Strict-Transport-Security"))
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_l304_callback_uri_rejects_untrusted_host_when_public_base_url_unset(self):
        base = support.make_settings(security={"auth_mode": "google", "public_base_url": ""})
        # On Cloud Run without PUBLIC_BASE_URL: reject forged Host and other-service run.app; accept own run.app.
        cr_sign_in = auth.GoogleSignIn(base, {"SESSION_SECRET": "s" * 48, "K_SERVICE": "acp-prod"})
        for bad_host in ("evil.attacker.com", "other-svc-12345.us-central1.run.app", "127.0.0.1:8080", "localhost"):
            with self.assertRaises(ApiError, msg=bad_host):
                cr_sign_in.callback_uri({"Host": bad_host})
            fake_app = types.SimpleNamespace(auth=cr_sign_in)
            self.assertIsNone(oauth_client.redirect_uri(fake_app, {"Host": bad_host}))
        own_run_host = "acp-prod-" + "123456789012" + ".us-central1.run.app"
        ok_uri = cr_sign_in.callback_uri({"Host": own_run_host})
        self.assertEqual(ok_uri, "https://" + own_run_host + "/auth/google/callback")

        # Outside Cloud Run: reject arbitrary non-loopback Host; accept loopback.
        local_sign_in = auth.GoogleSignIn(base, {"SESSION_SECRET": "s" * 48})
        with self.assertRaises(ApiError):
            local_sign_in.callback_uri({"Host": "evil.attacker.com"})
        self.assertEqual(local_sign_in.callback_uri({"Host": "127.0.0.1:8088"}),
                         "http://127.0.0.1:8088/auth/google/callback")

    def test_l304_custom_domain_upgrade_without_public_base_url_warns_and_fails_loudly(self):
        base = support.make_settings(security={
            "auth_mode": "google",
            "google_client_id": "123456789012-upgrade.apps.googleusercontent.com",
            "public_base_url": "",
        })
        env = {"SESSION_SECRET": "s" * 48, "GOOGLE_OAUTH_CLIENT_SECRET": "sec-123", "K_SERVICE": "acp-prod"}
        # 1. Startup logs an explicit WARNING explaining custom domains / LBs fail with HTTP 400 until configured.
        with self.assertLogs("controlplane.auth", level="WARNING") as boot_logs:
            sign_in = auth.GoogleSignIn(base, env)
        self.assertTrue(
            any("PUBLIC_BASE_URL" in line and "HTTP 400" in line and "ALLOWED_OAUTH_HOSTS" in line
                for line in boot_logs.output),
            boot_logs.output,
        )
        # 2. Custom domain / LB Host header fails loudly (HTTP 400 + sanitized host warning + exact remediation).
        with self.assertLogs("controlplane.auth", level="WARNING") as req_logs:
            with self.assertRaises(ApiError) as cm:
                sign_in.start({"Host": "ai.customer.example.com", "X-Forwarded-Proto": "https"}, "")
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("PUBLIC_BASE_URL", cm.exception.message)
        self.assertIn("ALLOWED_OAUTH_HOSTS", cm.exception.message)
        self.assertTrue(any("ai.customer.example.com" in line for line in req_logs.output), req_logs.output)

        # 3. Configuring ALLOWED_OAUTH_HOSTS (or PUBLIC_BASE_URL) immediately enables the custom domain.
        env_ok = dict(env, ALLOWED_OAUTH_HOSTS="ai.customer.example.com")
        sign_in_ok = auth.GoogleSignIn(base, env_ok)
        loc, _ = sign_in_ok.start({"Host": "ai.customer.example.com", "X-Forwarded-Proto": "https"}, "")
        self.assertIn(urllib.parse.quote("https://ai.customer.example.com/auth/google/callback", safe=""), loc)


# ---------------------------------------------------------------------------
# L3-05 (MEDIUM): Immediate sync_if_stale on admin routes, downgrade revocation, SESSION_SECRET_PREVIOUS
# ---------------------------------------------------------------------------

class TestL305MultiInstanceRevocationAndDualSecret(unittest.TestCase):
    def test_l305_privileged_admin_routes_call_sync_if_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            store_path = os.path.join(tmp, "shared_settings.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: google\n"
                         "  admins: [root@example.com]\nstorage:\n  backend: file\n  file_path: %s\n" % store_path)
            env = {"CONFIG_PATH": cfg, "SESSION_SECRET": "s" * 48}
            app_a = app_module.App(environ=env)
            app_b = app_module.App(environ=env)
            # Instance A promotes bob@example.com to admin.
            app_a.settings.update_section("security", {"admins": ["bob@example.com"]}, "root@example.com")
            app_b.settings.sync_if_stale()
            now_ms = int(time.time() * 1000)
            bob_tok = app_b.auth.sessions.sign({"email": "bob@example.com", "ims": now_ms}, 3600)

            srv_b = app_module.make_server(app_b, "127.0.0.1", 0)
            threading.Thread(target=srv_b.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv_b.server_address[1], timeout=5)
                # Confirm bob can read /api/v1/access on Instance B (also sets Instance B's _probed_at = now!).
                conn.request("GET", "/api/v1/access", headers={"Cookie": "cp_session=%s" % bob_tok})
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 200)

                # Immediately (0ms later — well inside the 3s GENERATION_PROBE_SECONDS window!)
                # Instance A downgrades bob to viewer and revokes his session.
                app_a.settings.update_section("security", {"admins": [], "allowed_users": ["bob@example.com"]},
                                              "root@example.com")
                app_a.settings.mutate_auth(lambda a: a["revoked"].update({"bob@example.com": now_ms + 10}),
                                           "root@example.com")

                # Instance B MUST reject bob IMMEDIATELY on privileged admin route (zero 3s-30s lag!).
                conn.request("GET", "/api/v1/access", headers={"Cookie": "cp_session=%s" % bob_tok})
                r2 = conn.getresponse()
                r2.read()
                self.assertIn(r2.status, (401, 403))
                conn.close()
            finally:
                srv_b.shutdown()
                srv_b.server_close()

    def test_l305_access_save_user_revokes_sessions_on_role_downgrade(self):
        base = support.make_settings(security={"auth_mode": "google", "admins": ["root@example.com"]})
        mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
        mgr.update_section("security", {"admins": ["subadmin@example.com"]}, "root@example.com")
        app = types.SimpleNamespace(
            settings=mgr,
            environ={"SESSION_SECRET": "s" * 48},
            gcp=mock.Mock(),
            auth=auth.GoogleSignIn(base, {"SESSION_SECRET": "s" * 48}, mgr),
            on_settings_changed=mock.Mock(),
        )
        ident = security.Identity("root@example.com", "admin", "google", "google:root@example.com")
        # Downgrade subadmin@example.com from admin -> viewer (without setting a password).
        ctx = svc_base.Ctx(app, mgr.snapshot()[0], 1, ident, body={"email": "subadmin@example.com", "role": "viewer"})
        with mock.patch("controlplane.services.access.iap_access.grant", return_value=[]), \
                mock.patch("controlplane.services.access.iap_access.status", return_value={"enabled": False}):
            access.save_user(ctx)
        self.assertGreater(mgr.revoked_at("subadmin@example.com"), 0)

    def test_l305_signer_supports_session_secret_previous_rotation(self):
        old_secret = b"o" * 48
        new_secret = b"n" * 48
        old_signer = auth.Signer(old_secret, "session")
        old_tok = old_signer.sign({"email": "alice@example.com"}, 3600)

        rotated = auth.Signer(new_secret, "session", previous_secret=old_secret)
        self.assertEqual(rotated.verify(old_tok)["email"], "alice@example.com")
        new_tok = rotated.sign({"email": "bob@example.com"}, 3600)
        self.assertEqual(rotated.verify(new_tok)["email"], "bob@example.com")
        # New tokens are signed with new_secret (old_signer must reject them).
        self.assertIsNone(old_signer.verify(new_tok))
        # Short SESSION_SECRET_PREVIOUS is rejected fail-closed.
        with self.assertRaises(ValueError):
            auth.load_previous_session_secret({"SESSION_SECRET_PREVIOUS": "too-short"})
        self.assertEqual(auth.load_previous_session_secret({"SESSION_SECRET_PREVIOUS": "p" * 40}), b"p" * 40)


# ---------------------------------------------------------------------------
# L3-08 (LOW): Hex/octal IPv4 rejection in public_https_host + install_guide masking
# ---------------------------------------------------------------------------

class TestL308HexOctalIpAndInstallGuideMasking(unittest.TestCase):
    def test_l308_public_https_host_rejects_hex_octal_integer_ipv4(self):
        for bad in (
            "https://0xa9.0xfe.0xa9.0xfe/",
            "https://0x7f.0.0.1/",
            "https://0177.0.0.1/",
            "https://0251.0376.0251.0376/",
            "https://2130706433/",
            "https://0x7f000001/",
        ):
            self.assertIsNone(config.public_https_host(bad), bad)
        self.assertEqual(config.public_https_host("https://api.frankfurter.dev/v1/latest"), "api.frankfurter.dev")

    def test_l308_install_guide_masks_whsec_acp_init_and_acp_reset(self):
        tok_wh = "whsec_" + "SecretWebhook123456"
        tok_init = "acp-init-" + "RandomInitToken987654"
        tok_reset = "acp-reset-" + "BreakGlassToken987654"
        text = "sig=%s init=%s reset=%s" % (tok_wh, tok_init, tok_reset)
        masked = install_guide.mask(text)
        self.assertNotIn("SecretWebhook123456", masked)
        self.assertNotIn("RandomInitToken987654", masked)
        self.assertNotIn("BreakGlassToken987654", masked)
        self.assertIn("whsec_****", masked)
        self.assertIn("acp-init-****", masked)
        self.assertIn("acp-reset-****", masked)

    def test_g2i08_install_guide_mask_args_preserves_flag_after_reset_admin_password(self):
        argv = ["--config", "deploy.env", "--reset-admin-password", "--caps-api-project", "demo-caps-proj",
                "--admin-password", "TopSecret999"]
        masked = install_guide.mask_args(argv)
        self.assertEqual(masked, ["--config", "deploy.env", "--reset-admin-password",
                                  "--caps-api-project", "demo-caps-proj", "--admin-password", "****"])


# ---------------------------------------------------------------------------
# L4-01 (P1): CMEK (BIGQUERY_KMS_KEY / KMS_KEY) + no hardcoded 'US' fallback
# ---------------------------------------------------------------------------

class TestL401BigQueryCmekAndLocation(unittest.TestCase):
    KMS = "projects/my-proj/locations/asia-northeast3/keyRings/kr/cryptoKeys/bq-key"

    def test_l401_config_reads_bigquery_kms_key_and_kms_key_and_location(self):
        l1 = config.env_layer({"BIGQUERY_KMS_KEY": self.KMS, "DATASET_LOCATION": "asia-northeast3"})
        self.assertEqual(l1["bigquery"]["kms_key"], self.KMS)
        self.assertEqual(l1["bigquery"]["location"], "asia-northeast3")
        self.assertEqual(l1["telemetry"]["routing"]["dataset_location"], "asia-northeast3")

        l2 = config.env_layer({"KMS_KEY": self.KMS})
        self.assertEqual(l2["bigquery"]["kms_key"], self.KMS)

        # "auto" is ignored cleanly; no hardcoded "US" fallback anywhere.
        self.assertEqual(config.bigquery_kms_key({}, {"KMS_KEY": "auto"}), "")
        self.assertEqual(config.bigquery_location({}, {}), "")
        self.assertEqual(config.default_dataset_location({}, {"REGION": "asia-northeast3"}), "asia-northeast3")
        self.assertEqual(config.default_dataset_location({}, {}), "")

    def test_l401_gcp_query_passes_destination_encryption_configuration_and_no_us_fallback(self):
        captured = {}

        class _FakeJobConfig:
            def __init__(self, **kw):
                self.__dict__.update(kw)
                self.destination_encryption_configuration = None

        class _FakeEncConfig:
            def __init__(self, kms_key_name):
                self.kms_key_name = kms_key_name

        class _FakeRows:
            schema = []
            total_rows = 0

            def __iter__(self):
                return iter([])

        class _FakeJob:
            total_bytes_processed = 0

            def result(self, timeout=None, max_results=None):
                return _FakeRows()

        class _FakeClient:
            def query(self, sql, **kw):
                captured["sql"] = sql
                captured["kwargs"] = kw
                return _FakeJob()

        fake_bq = types.SimpleNamespace(
            QueryJobConfig=_FakeJobConfig,
            EncryptionConfiguration=_FakeEncConfig,
            ScalarQueryParameter=lambda *a: a,
            ArrayQueryParameter=lambda *a: a,
        )
        fake_gexc = types.SimpleNamespace(GoogleAPICallError=type("GoogleAPICallError", (Exception,), {}))
        fake_cloud = types.SimpleNamespace(bigquery=fake_bq)
        fake_api_core = types.SimpleNamespace(exceptions=fake_gexc)
        fake_google = types.SimpleNamespace(cloud=fake_cloud, api_core=fake_api_core)

        g = Gcp()
        g.bq_client = lambda _qp: _FakeClient()
        with mock.patch.dict(os.environ, {"BIGQUERY_KMS_KEY": self.KMS, "DATASET_LOCATION": "asia-northeast3"},
                             clear=False), \
                mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_cloud,
            "google.cloud.bigquery": fake_bq,
            "google.api_core": fake_api_core,
            "google.api_core.exceptions": fake_gexc,
        }):
            # G2B2-03: Table-less query without explicit matching location omits CMEK & never pins location.
            g.query("SELECT 1", quota_project="my-proj", module="test", max_bytes=1000)
            self.assertIsNone(captured["kwargs"]["job_config"].destination_encryption_configuration)
            self.assertNotIn("location", captured["kwargs"])

        # G2-01/G2I-02/G2B2-03 multi-region test: Seoul hub + US billing export + EU audit dataset + all SQL spellings.
        ds_locations = {
            "hub-proj.seoul_telemetry": "asia-northeast3",
            "billing-proj.billing_us": "US",
            "bill-proj.us_ds": "US",
            "hub-proj.us_ds": "US",
            "audit-proj.audit_eu": "EU",
        }
        get_ds_calls = []

        class _MultiRegionClient(_FakeClient):
            def get_dataset(self, ref, timeout=10):
                get_ds_calls.append(ref)
                if ref not in ds_locations:
                    raise KeyError(ref)
                return types.SimpleNamespace(location=ds_locations[ref])

        g_mr = Gcp(kms_key=self.KMS, default_bq_location="asia-northeast3")
        g_mr.bq_client = lambda _qp: _MultiRegionClient()
        with mock.patch.dict(os.environ, {"BIGQUERY_KMS_KEY": self.KMS, "DATASET_LOCATION": "asia-northeast3"},
                             clear=False), \
                mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_cloud,
            "google.cloud.bigquery": fake_bq,
            "google.api_core": fake_api_core,
            "google.api_core.exceptions": fake_gexc,
        }):
            # 1. Seoul hub table (all quoting styles + G2B3-02 EXTRACT/IS DISTINCT FROM/SELECT a.b.c/UNNEST) ->
            #    location omitted, Seoul CMEK key ATTACHED!
            for seoul_sql in (
                "SELECT * FROM `hub-proj.seoul_telemetry.events`",
                "SELECT * FROM hub-proj.seoul_telemetry.events",
                "SELECT * FROM `hub-proj`.`seoul_telemetry`.`events`",
                "SELECT * FROM `seoul_telemetry.events`",
                "SELECT EXTRACT(DATE FROM a.ts), protoPayload.authenticationInfo.principalEmail "
                "FROM `hub-proj.seoul_telemetry.events` a WHERE a.x IS DISTINCT FROM a.y",
                "SELECT a.id, a.nested.col FROM `hub-proj.seoul_telemetry.events` a, UNNEST(a.labels) lbl "
                "WHERE lbl.key IS NOT DISTINCT FROM a.k",
            ):
                captured.clear()
                g_mr.query(seoul_sql, quota_project="hub-proj", module="telemetry", max_bytes=1000)
                self.assertNotIn("location", captured["kwargs"], seoul_sql)
                enc_seoul = captured["kwargs"]["job_config"].destination_encryption_configuration
                self.assertIsNotNone(enc_seoul, seoul_sql)
                self.assertEqual(enc_seoul.kms_key_name, self.KMS, seoul_sql)

            # 2. G2B2-03: Every US / EU / unknown / region-us table spelling omits the Seoul CMEK key!
            for cross_sql in (
                "SELECT * FROM `billing-proj.billing_us.gcp_billing_export_v1_012345`",
                "SELECT * FROM `audit-proj.audit_eu.cloudaudit_googleapis_com_data_access_20261227`",
                "SELECT * FROM bill-proj.us_ds.t",
                "SELECT * FROM `bill-proj`.us_ds.t",
                "SELECT * FROM `bill-proj`.`us_ds`.`t`",
                "SELECT * FROM `us_ds.t`",
                "SELECT * FROM `region-us`.INFORMATION_SCHEMA.JOBS",
                "SELECT * FROM `hub-proj.seoul_telemetry.events`, bill-proj.us_ds.t",
                "SELECT * FROM `unknown-proj.unknown_ds.t`",
            ):
                captured.clear()
                g_mr.query(cross_sql, quota_project="hub-proj", module="analyst", max_bytes=1000)
                self.assertNotIn("location", captured["kwargs"], cross_sql)
                self.assertIsNone(captured["kwargs"]["job_config"].destination_encryption_configuration, cross_sql)

            # 3. Cached dataset locations -> repeated Seoul query performs 0 additional get_dataset RPCs!
            before_calls = len(get_ds_calls)
            g_mr.query("SELECT * FROM `hub-proj.seoul_telemetry.events`", quota_project="hub-proj",
                       module="telemetry", max_bytes=1000)
            self.assertEqual(len(get_ds_calls), before_calls)

            # 4. Explicit location="US" with Seoul key omits CMEK; explicit location="asia-northeast3" attaches it.
            captured.clear()
            g_mr.query("SELECT 1", quota_project="hub-proj", module="test", max_bytes=1000, location="US")
            self.assertEqual(captured["kwargs"].get("location"), "US")
            self.assertIsNone(captured["kwargs"]["job_config"].destination_encryption_configuration)

            captured.clear()
            g_mr.query("SELECT 1", quota_project="hub-proj", module="test", max_bytes=1000,
                       location="asia-northeast3")
            self.assertEqual(captured["kwargs"].get("location"), "asia-northeast3")
            self.assertEqual(captured["kwargs"]["job_config"].destination_encryption_configuration.kms_key_name,
                             self.KMS)

    def test_kms_location_matches_eu_us_regional_global_and_case_differences(self):
        from controlplane.gcp import bq_to_kms_location, kms_location_matches

        eu_key = "projects/my-proj/locations/europe/keyRings/kr/cryptoKeys/eu-key"
        eu_key_upper = "projects/my-proj/locations/EUROPE/keyRings/kr/cryptoKeys/eu-key"
        bogus_eu_key = "projects/my-proj/locations/eu/keyRings/kr/cryptoKeys/bad-key"
        us_key = "projects/my-proj/locations/us/keyRings/kr/cryptoKeys/us-key"
        us_key_upper = "projects/my-proj/locations/US/keyRings/kr/cryptoKeys/us-key"
        ew4_key = "projects/my-proj/locations/europe-west4/keyRings/kr/cryptoKeys/ew4-key"
        seoul_key_mixed = "projects/my-proj/locations/Asia-Northeast3/keyRings/kr/cryptoKeys/kr-key"
        global_key = "projects/my-proj/locations/global/keyRings/kr/cryptoKeys/global-key"

        # Mapping helper
        self.assertEqual(bq_to_kms_location("EU"), "europe")
        self.assertEqual(bq_to_kms_location("eu"), "europe")
        self.assertEqual(bq_to_kms_location("US"), "us")
        self.assertEqual(bq_to_kms_location("us"), "us")
        self.assertEqual(bq_to_kms_location("Europe-West4"), "europe-west4")
        self.assertEqual(bq_to_kms_location(""), "")

        # Positive matches: EU <-> europe, US <-> us, regional, global, case-insensitive, full key or bare location
        for kms_ref, bq_loc in (
            (eu_key, "EU"),
            (eu_key, "eu"),
            (eu_key_upper, "EU"),
            ("europe", "EU"),
            ("EUROPE", "eu"),
            (us_key, "US"),
            (us_key, "us"),
            (us_key_upper, "us"),
            ("US", "us"),
            (ew4_key, "europe-west4"),
            (ew4_key, "EUROPE-WEST4"),
            (seoul_key_mixed, "asia-northeast3"),
            (seoul_key_mixed, "ASIA-NORTHEAST3"),
            (global_key, "EU"),
            (global_key, "US"),
            (global_key, "asia-northeast3"),
            ("GLOBAL", "EU"),
        ):
            self.assertTrue(kms_location_matches(kms_ref, bq_loc), f"expected match: {kms_ref} vs {bq_loc}")

        # Negative matches: cross-region, multi-region vs single-region, non-existent 'eu' KMS location, empty/malformed
        for kms_ref, bq_loc in (
            (eu_key, "US"),
            (eu_key, "europe-west4"),
            (ew4_key, "EU"),
            (bogus_eu_key, "EU"),
            (us_key, "EU"),
            (us_key, "us-central1"),
            (self.KMS, "US"),
            (self.KMS, "EU"),
            (self.KMS, "asia-northeast1"),
            (global_key, ""),
            (eu_key, ""),
            ("", "EU"),
            ("not/a/valid/kms/key", "EU"),
        ):
            self.assertFalse(kms_location_matches(kms_ref, bq_loc), f"expected mismatch: {kms_ref} vs {bq_loc}")

        # End-to-end Gcp.query(): EU dataset + 'europe' KMS key attaches CMEK (including region-eu INFORMATION_SCHEMA),
        # while US and europe-west4 queries omit the 'europe' key; US key attaches to US; global key attaches to any known.
        captured = {}

        class _FakeJobConfig:
            def __init__(self, **kw):
                self.__dict__.update(kw)
                self.destination_encryption_configuration = None

        class _FakeEncConfig:
            def __init__(self, kms_key_name):
                self.kms_key_name = kms_key_name

        class _FakeRows:
            schema = []
            total_rows = 0

            def __iter__(self):
                return iter(())

        class _FakeJob:
            total_bytes_processed = 0

            def result(self, **_kw):
                return _FakeRows()

        ds_locs = {
            "eu-proj.eu_audit": "EU",
            "eu-proj.eu_lower": "eu",
            "eu-proj.ew4_ds": "europe-west4",
            "us-proj.us_billing": "US",
        }

        class _FakeClient:
            def query(self, sql, **kw):
                captured["sql"] = sql
                captured["kwargs"] = kw
                return _FakeJob()

            def get_dataset(self, ref, timeout=10):
                if ref not in ds_locs:
                    raise KeyError(ref)
                return types.SimpleNamespace(location=ds_locs[ref])

        fake_bq = types.SimpleNamespace(QueryJobConfig=_FakeJobConfig, EncryptionConfiguration=_FakeEncConfig)
        fake_gexc = types.SimpleNamespace(GoogleAPICallError=Exception)
        fake_cloud = types.SimpleNamespace(bigquery=fake_bq)
        fake_api_core = types.SimpleNamespace(exceptions=fake_gexc)
        fake_google = types.SimpleNamespace(cloud=fake_cloud, api_core=fake_api_core)

        with mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_cloud,
            "google.cloud.bigquery": fake_bq,
            "google.api_core": fake_api_core,
            "google.api_core.exceptions": fake_gexc,
        }):
            g_eu = Gcp(kms_key=eu_key)
            g_eu.bq_client = lambda _qp: _FakeClient()
            for matching_sql in (
                "SELECT * FROM `eu-proj.eu_audit.events`",
                "SELECT * FROM `eu-proj.eu_lower.events`",
                "SELECT * FROM `region-eu`.INFORMATION_SCHEMA.JOBS_BY_PROJECT",
                "SELECT * FROM `region-EU`.INFORMATION_SCHEMA.JOBS_BY_PROJECT",
            ):
                captured.clear()
                g_eu.query(matching_sql, quota_project="eu-proj", module="telemetry", max_bytes=1000)
                enc = captured["kwargs"]["job_config"].destination_encryption_configuration
                self.assertIsNotNone(enc, matching_sql)
                self.assertEqual(enc.kms_key_name, eu_key, matching_sql)

            captured.clear()
            g_eu.query("SELECT 1", quota_project="eu-proj", module="test", max_bytes=1000, location="EU")
            self.assertEqual(captured["kwargs"]["job_config"].destination_encryption_configuration.kms_key_name, eu_key)

            for non_matching_sql in (
                "SELECT * FROM `us-proj.us_billing.export`",
                "SELECT * FROM `eu-proj.ew4_ds.events`",
                "SELECT * FROM `region-us`.INFORMATION_SCHEMA.JOBS_BY_PROJECT",
                "SELECT * FROM `eu-proj.unknown_ds.events`",
            ):
                captured.clear()
                g_eu.query(non_matching_sql, quota_project="eu-proj", module="analyst", max_bytes=1000)
                self.assertIsNone(captured["kwargs"]["job_config"].destination_encryption_configuration, non_matching_sql)

            g_us = Gcp(kms_key=us_key)
            g_us.bq_client = lambda _qp: _FakeClient()
            captured.clear()
            g_us.query("SELECT * FROM `us-proj.us_billing.export`", quota_project="us-proj", module="billing", max_bytes=1000)
            self.assertEqual(captured["kwargs"]["job_config"].destination_encryption_configuration.kms_key_name, us_key)

            g_global = Gcp(kms_key=global_key)
            g_global.bq_client = lambda _qp: _FakeClient()
            for any_known_sql in (
                "SELECT * FROM `eu-proj.eu_audit.events`",
                "SELECT * FROM `us-proj.us_billing.export`",
                "SELECT * FROM `eu-proj.ew4_ds.events`",
            ):
                captured.clear()
                g_global.query(any_known_sql, quota_project="eu-proj", module="telemetry", max_bytes=1000)
                self.assertEqual(
                    captured["kwargs"]["job_config"].destination_encryption_configuration.kms_key_name,
                    global_key,
                    any_known_sql,
                )

    def test_bq_job_timeout_ms_config_cancel_fallback_and_timeout_classification(self):
        self.assertEqual(config.DEFAULTS["analyst"]["job_timeout_ms"], 60000)
        clean = config.validate_layer({"analyst": {"job_timeout_ms": 45000}}, "test")
        self.assertEqual(clean["analyst"]["job_timeout_ms"], 45000)
        bad = config.validate_layer({"analyst": {"job_timeout_ms": 500}}, "test")
        self.assertNotIn("job_timeout_ms", bad.get("analyst") or {})

        class _FakeApiErr(Exception):
            def __init__(self, code, message, errors=()):
                super().__init__(message)
                self.code = code
                self.message = message
                self.errors = list(errors)

        events = []

        class _FakeJobConfig:
            def __init__(self, **kw):
                self.__dict__.update(kw)
                self.job_timeout_ms = None

        class _HangingJob:
            job_id = "job-hanging-1"
            location = "US"
            state = "RUNNING"

            def result(self, timeout=None, max_results=None):
                raise TimeoutError("wait exceeded")

            def cancel(self):
                events.append("job.cancel")
                raise RuntimeError("transient cancel failure")

        class _ServerTimedOutJob:
            job_id = "job-srv-timeout-2"
            location = "EU"
            state = "RUNNING"

            def result(self, timeout=None, max_results=None):
                raise _FakeApiErr(400, "Job exceeded jobTimeoutMs limit", [{"reason": "stopped"}])

            def cancel(self):
                events.append("srv.job.cancel")

        class _FakeClient:
            def __init__(self, job_obj):
                self._job_obj = job_obj
                self.last_cfg = None

            def query(self, sql, **kw):
                self.last_cfg = kw["job_config"]
                return self._job_obj

            def cancel_job(self, job_id, location=None):
                events.append(("client.cancel_job", job_id, location))

        fake_bq = types.SimpleNamespace(
            QueryJobConfig=_FakeJobConfig,
            ScalarQueryParameter=lambda *a: a,
            ArrayQueryParameter=lambda *a: a,
        )
        fake_gexc = types.SimpleNamespace(GoogleAPICallError=_FakeApiErr)
        fake_cloud = types.SimpleNamespace(bigquery=fake_bq)
        fake_api_core = types.SimpleNamespace(exceptions=fake_gexc)
        fake_google = types.SimpleNamespace(cloud=fake_cloud, api_core=fake_api_core)

        with mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_cloud,
            "google.cloud.bigquery": fake_bq,
            "google.api_core": fake_api_core,
            "google.api_core.exceptions": fake_gexc,
        }):
            c1 = _FakeClient(_HangingJob())
            g1 = Gcp()
            g1.bq_client = lambda _qp: c1
            with self.assertRaises(GcpError) as cm1:
                g1.query("SELECT 1", quota_project="p", module="analyst", max_bytes=1000, job_timeout_ms=30000)
            self.assertEqual(cm1.exception.kind, "timeout")
            self.assertEqual(c1.last_cfg.job_timeout_ms, 30000)
            self.assertIn("job.cancel", events)
            self.assertIn(("client.cancel_job", "job-hanging-1", "US"), events)

            events.clear()
            c2 = _FakeClient(_ServerTimedOutJob())
            g2 = Gcp()
            g2.bq_client = lambda _qp: c2
            with self.assertRaises(GcpError) as cm2:
                g2.query("SELECT 1", quota_project="p", module="analyst", max_bytes=1000, job_timeout_ms=15000)
            self.assertEqual(cm2.exception.kind, "timeout")
            self.assertEqual(c2.last_cfg.job_timeout_ms, 15000)
            self.assertIn("srv.job.cancel", events)
            self.assertIn(("client.cancel_job", "job-srv-timeout-2", "EU"), events)


# ---------------------------------------------------------------------------
# L4-06 (P1): Air-gapped / VPC-SC IAP JWKS verification resilience
# ---------------------------------------------------------------------------

class TestL406AirgappedIapJwksResilience(unittest.TestCase):
    AUD = "/projects/123456789012/locations/us-central1/services/acp"

    def test_l406_iap_verifier_works_offline_with_iap_public_keys_json(self):
        token, certs_dict, _ = _make_es256_jwt_and_pem("alice@example.com", self.AUD)

        def _offline_boom(*_args, **_kwargs):
            raise ConnectionError("www.gstatic.com unreachable in air-gapped VPC")

        verifier = security.IapVerifier(
            environ={"IAP_PUBLIC_KEYS_JSON": json.dumps(certs_dict)},
            inner_request=_offline_boom,
        )
        self.assertEqual(verifier.verify(token, self.AUD), "alice@example.com")
        # Tampered signature is still strictly rejected (zero signature bypass).
        parts = token.split(".")
        tampered = "%s.%s.%s" % (parts[0], parts[1], _b64u(b"\x00" * 64))
        with self.assertRaises(Exception):
            verifier.verify(tampered, self.AUD)

    def test_l406_iap_verifier_supports_iap_jwks_url_and_gcs_aux_cache_fallback(self):
        token, certs_dict, _ = _make_es256_jwt_and_pem("bob@example.com", self.AUD, kid="k-mirror")
        aux = settings_store.AuxDocStore(settings_store.MemoryStore())
        mirror_url = "https://jwks-mirror.internal.example/iap/public_key"
        seen_urls = []

        def _mirror_fetch(url, **_kwargs):
            seen_urls.append(url)
            return security._StaticCertResponse(json.dumps(certs_dict).encode("utf-8"))  # pylint: disable=protected-access

        # Step 1: Online fetch from custom IAP_JWKS_URL succeeds and persists last-good certs to aux/iap_certs.json.
        v1 = security.IapVerifier(environ={"IAP_JWKS_URL": mirror_url}, aux_docs=aux, inner_request=_mirror_fetch)
        self.assertEqual(v1.verify(token, self.AUD), "bob@example.com")
        self.assertEqual(seen_urls, [mirror_url])
        cached_doc, _ = aux.load(security.IAP_CACHE_DOC, fresh=True)
        self.assertIn("k-mirror", cached_doc.get("keys_doc") or {})

        # Step 2: Cold instance when network is completely down recovers from aux/iap_certs.json cleanly!
        def _offline(*_args, **_kwargs):
            raise ConnectionError("egress blocked")

        v2 = security.IapVerifier(environ={}, aux_docs=aux, inner_request=_offline)
        self.assertEqual(v2.verify(token, self.AUD), "bob@example.com")

    def test_g210_iap_fallback_is_cached_and_in_memory_stale_expires(self):
        _, certs_dict, _ = _make_es256_jwt_and_pem("carol@example.com", self.AUD, kid="k-fb")
        raw_certs = json.dumps(certs_dict).encode("utf-8")
        mono = [1000.0]
        wall = [1_800_000_000.0]
        net_calls = []
        state = {"down": False}

        def _fake_inner(url, **_kw):
            net_calls.append(url)
            if state["down"]:
                raise ConnectionError("endpoint unreachable")
            return security._StaticCertResponse(raw_certs)  # pylint: disable=protected-access

        req = security._CachingRequest(  # pylint: disable=protected-access
            ttl_seconds=3600,
            fallback_ttl_seconds=60,
            environ={},
            inner=_fake_inner,
            clock=lambda: mono[0],
            wall_clock=lambda: wall[0],
        )
        # 1. Warm cache online.
        r0 = req(security.IAP_CERTS_URL)
        self.assertEqual(r0.status, 200)
        self.assertEqual(len(net_calls), 1)

        # 2. Normal TTL expires AND endpoint goes down -> 20 requests make only 1 network attempt (cached 60s)!
        mono[0] += 3601.0
        wall[0] += 3601.0
        state["down"] = True
        for _ in range(20):
            r = req(security.IAP_CERTS_URL)
            self.assertEqual(r.status, 200)
        self.assertEqual(len(net_calls), 2)  # 1 warm + 1 failed refresh, 19 served from cached fallback!

        # 3. After fallback TTL (60s) passes, probes once again and caches for another 60s.
        mono[0] += 61.0
        wall[0] += 61.0
        self.assertEqual(req(security.IAP_CERTS_URL).status, 200)
        self.assertEqual(len(net_calls), 3)

        # 4. After IAP_CACHE_MAX_AGE_SECONDS (7 days), in-memory stale cache expires and fails closed!
        mono[0] += security.IAP_CACHE_MAX_AGE_SECONDS + 100.0
        wall[0] += security.IAP_CACHE_MAX_AGE_SECONDS + 100.0
        with self.assertRaises(ConnectionError):
            req(security.IAP_CERTS_URL)


# ---------------------------------------------------------------------------
# L4-10 (P1): WIF principal max length unified to 700
# ---------------------------------------------------------------------------

class TestL410WifMaxLength700(unittest.TestCase):
    def test_l410_parse_query_and_settings_person_accept_647_char_wif_up_to_700(self):
        pool = "p" * 63
        subj = "s" * 512
        wif = "principal://iam.googleapis.com/locations/global/workforcePools/%s/subject/%s" % (pool, subj)
        self.assertEqual(len(wif), 647)
        parsed = httpkit.parse_query("email=" + urllib.parse.quote(wif, safe=""))
        self.assertEqual(parsed["email"], wif)
        self.assertEqual(settings_store._person(wif), wif.lower())  # pylint: disable=protected-access
        with self.assertRaises(ApiError):
            httpkit.parse_query("email=" + "a" * 701)


# ---------------------------------------------------------------------------
# L4-12 (P2): Parse deny-form service account URIs cleanly
# ---------------------------------------------------------------------------

class TestL412DenyFormServiceAccountUri(unittest.TestCase):
    def test_l412_identity_parses_deny_form_sa_uri_and_marks_protected(self):
        sa_email = "ai-control-plane-sa@my-prod-project.iam.gserviceaccount.com"
        deny_uri = "principal://iam.googleapis.com/projects/-/serviceAccounts/" + sa_email
        found = identity.parse(deny_uri)
        self.assertIsNotNone(found)
        self.assertEqual(found.kind, identity.SERVICE_ACCOUNT)
        self.assertEqual(found.key, sa_email)
        self.assertEqual(found.display, sa_email)
        self.assertFalse(found.is_person)
        self.assertTrue(security.is_service_account(deny_uri))
        self.assertEqual(caps_identity._account_key(deny_uri), sa_email)  # pylint: disable=protected-access
        # Malformed deny-form URI stays OTHER.
        bad = identity.parse("principal://iam.googleapis.com/projects/-/serviceAccounts/not-an-sa@example.com")
        self.assertEqual(bad.kind, identity.OTHER)


if __name__ == "__main__":
    unittest.main()
