"""Unit test wrapper for tests/ui/smoke_chrome.py.

Always validates smoke_chrome's pure-Python detection helpers (SA leak, raw i18n, emoji) without
requiring Chrome so `unittest discover -s tests/unit` stays fast on headless-less machines. Runs the
full live Headless Chrome CDP smoke when ACP_RUN_CHROME_SMOKE=1 and Chrome is available.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import unittest

import support  # noqa: F401  (puts src/ and tests/unit/ on sys.path)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SMOKE_PATH = REPO_ROOT / "tests" / "ui" / "smoke_chrome.py"


def _load_smoke_module():
    spec = importlib.util.spec_from_file_location("acp_ui_smoke_chrome", SMOKE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class UiSmokeChromeWrapperTest(unittest.TestCase):
    def test_helpers_detect_raw_sa_i18n_and_emojis(self):
        mod = _load_smoke_module()
        self.assertEqual(mod.has_raw_sa_email("wo***@***.iam.gserviceaccount.com"), [])
        self.assertEqual(
            mod.has_raw_sa_email("worker@secret-proj-1.iam.gserviceaccount.com"),
            ["worker@secret-proj-1.iam.gserviceaccount.com"],
        )
        self.assertEqual(mod.find_raw_i18n_placeholders("All clean text"), [])
        self.assertEqual(mod.find_raw_i18n_placeholders("Total {n} users until {time}"), ["{n}", "{time}"])
        self.assertEqual(mod.find_emojis("Clean UI text with check \u2713"), [])
        self.assertTrue(mod.find_emojis("Bad emoji \U0001F680"))

    def test_live_headless_chrome_smoke_optional(self):
        if str(os.environ.get("ACP_RUN_CHROME_SMOKE") or "").strip().lower() not in ("1", "true", "yes"):
            self.skipTest("Set ACP_RUN_CHROME_SMOKE=1 (or run python tests/ui/smoke_chrome.py directly) for live Chrome UI smoke")
        mod = _load_smoke_module()
        if not mod.find_chrome():
            self.skipTest("No Chrome/Chromium binary available in this environment")
        summary = mod.run_smoke(verbose=False)
        self.assertGreaterEqual(summary["checks"], 30)
        self.assertEqual(summary["drawerVerified"], ["en", "ko"])


if __name__ == "__main__":
    unittest.main()
