"""Regression tests for zero-impact security hardening patches (ACP H-1, H-3, M-2, M-3, M-4, M-5)."""

from __future__ import annotations

import pathlib
import subprocess
import unittest
from unittest import mock

import support  # noqa: F401
from controlplane.security import Identity
from controlplane.services import analyst, finops, telemetry
from controlplane.settings_store import SettingsManager


class AnalystParenthesizedJoinGuardTest(unittest.TestCase):
    ALLOW = {("allowed-proj", "ge_analytics")}
    DEFAULT_PROJ = "allowed-proj"

    def test_blocks_parenthesized_cross_join_outside_allowlist(self):
        bad_queries = [
            "SELECT * FROM (other_proj.secret_ds.tbl CROSS JOIN UNNEST([1]))",
            "SELECT * FROM (`other-proj`.`secret_ds`.`tbl` JOIN `allowed-proj.ge_analytics.tbl` ON TRUE)",
            "SELECT * FROM ((other_proj.secret_ds.tbl JOIN `allowed-proj.ge_analytics.tbl` ON TRUE))",
            "SELECT * FROM ((SELECT 1), other_proj.secret_ds.tbl)",
            "SELECT * FROM (EXTERNAL_QUERY('proj.us.conn', 'SELECT 1') CROSS JOIN UNNEST([1]))",
            "SELECT * FROM `allowed-proj.ge_analytics.tbl` JOIN (other_proj.secret_ds.tbl CROSS JOIN UNNEST([1])) ON TRUE",
        ]
        for sql in bad_queries:
            with self.subTest(sql=sql):
                with self.assertRaises(analyst.GuardError):
                    analyst.guard_sql(sql, self.ALLOW, self.DEFAULT_PROJ)

    def test_allows_legitimate_subqueries_and_unnest(self):
        good_queries = [
            "SELECT * FROM (SELECT * FROM `allowed-proj.ge_analytics.tbl`)",
            "SELECT * FROM ((SELECT * FROM `allowed-proj.ge_analytics.tbl`))",
            "SELECT * FROM `allowed-proj.ge_analytics.tbl` CROSS JOIN UNNEST([1, 2]) AS x",
            "WITH cte AS (SELECT 1 AS a) SELECT * FROM (SELECT a FROM cte)",
        ]
        for sql in good_queries:
            with self.subTest(sql=sql):
                cleaned = analyst.guard_sql(sql, self.ALLOW, self.DEFAULT_PROJ)
                self.assertTrue(cleaned)


class FinopsViewerViewTest(unittest.TestCase):
    def test_strips_billing_account_id_without_mutating_cached_dict(self):
        original = {"billingAccountId": "01AAAA-BBBBBB-CCCCCC", "gross": 123.45}
        viewer = finops.summary_viewer_view(original)
        self.assertIsNone(viewer["billingAccountId"])
        self.assertEqual(viewer["gross"], 123.45)
        self.assertEqual(original["billingAccountId"], "01AAAA-BBBBBB-CCCCCC")


class TelemetryRefreshAdminGuardTest(unittest.TestCase):
    def test_non_admin_refresh_param_uses_snapshot_without_forced_write(self):
        viewer_id = Identity("viewer@example.com", "viewer", "google", "user:viewer")
        fake_snap = {"updatedAt": "2099-01-01T00:00:00Z", "configFp": "fp", "data": {"sources": []}}
        ctx = mock.MagicMock()
        ctx.identity = viewer_id
        ctx.params = {"refresh": "1"}
        ctx.app = mock.MagicMock()
        ctx.settings = {}
        with mock.patch.object(telemetry, "_load_discovery_snapshot", return_value=fake_snap) as load_mock, \
             mock.patch.object(telemetry, "_discovery_config_fp", return_value="fp"), \
             mock.patch.object(telemetry, "_live", return_value=True), \
             mock.patch.object(telemetry, "refresh_discovery_snapshot") as refresh_mock, \
             mock.patch.object(telemetry, "_serve_from_snapshot", return_value={"served": True}):
            out = telemetry.discover(ctx)
        self.assertEqual(out, {"served": True})
        load_mock.assert_called_once()
        refresh_mock.assert_not_called()


class SettingsSyncIfStaleTest(unittest.TestCase):
    def test_sync_if_stale_reloads_immediately_when_generation_changes(self):
        class FakeStore:
            def __init__(self):
                self.gen = 1
                self.doc = {"auth": {"accounts": {}, "revoked": {}}}

            def generation(self):
                return self.gen

            def load(self):
                return dict(self.doc), self.gen

        import time as _time
        from controlplane import config as cp_config
        store = FakeStore()
        mgr = SettingsManager(cp_config.DEFAULTS, store)
        self.assertEqual(mgr.revoked_at("admin"), 0)
        # Simulate another instance updating revocations within the same second (inside GENERATION_PROBE_SECONDS)
        now_ms = int(_time.time() * 1000)
        store.gen = 2
        store.doc = {"auth": {"accounts": {}, "revoked": {"admin": now_ms}}}
        mgr.sync_if_stale()
        self.assertEqual(mgr.revoked_at("admin"), now_ms)


class LoginJsOpenRedirectGuardTest(unittest.TestCase):
    def test_is_same_origin_path_blocks_control_characters(self):
        root = pathlib.Path(__file__).resolve().parents[2]
        js_path = root / "src" / "web" / "assets" / "js" / "login.js"
        src = js_path.read_text(encoding="utf-8")
        self.assertIn(r"/[\x00-\x1f\x7f]/", src)
        self.assertIn("window.location.origin", src)
        # If node is installed, execute isSameOriginPath directly against control-char payloads
        try:
            script = (
                "const window = { location: { origin: 'https://dash.example.com' } };\n"
                + src[src.index("function isSameOriginPath"):src.index("/** Removes one-time notice")]
                + "\nconst bad = ['/%09/evil.com', '/\\t/evil.com', '/\\n/evil.com', '/\\r/evil.com', '//evil.com', '/\\\\evil.com'];\n"
                + "const decodedBad = ['/' + String.fromCharCode(9) + '/evil.com', '/' + String.fromCharCode(10) + '/evil.com', '//evil.com', '/\\\\evil.com'];\n"
                + "for (const v of decodedBad) { if (isSameOriginPath(v)) process.exit(2); }\n"
                + "if (!isSameOriginPath('/overview?days=7')) process.exit(3);\n"
                + "console.log('OK');\n"
            )
            res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10, check=False)
            if res.returncode != 127:
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip(), "OK")
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    unittest.main()
