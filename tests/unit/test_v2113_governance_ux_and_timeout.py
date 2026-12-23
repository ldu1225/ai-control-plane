"""Regression tests for v2.11.3 Governance UX overhaul, Project Spend Caps route, and 35s CapsClient timeout."""

from __future__ import annotations

import pathlib
import unittest

import support  # noqa: F401

from controlplane import caps_client, config

ROOT = pathlib.Path(__file__).resolve().parents[2]
JS_ROOT = ROOT / "src" / "web" / "assets" / "js"


class V2113GovernanceUxAndTimeoutTest(unittest.TestCase):
    def test_caps_client_default_read_timeout_is_35s(self):
        self.assertEqual(caps_client.READ_TIMEOUT, 35)
        self.assertEqual(config.DEFAULTS["caps_api"]["read_timeout_seconds"], 35)
        cfg_yaml = (ROOT / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("read_timeout_seconds: 35", cfg_yaml)

    def test_governance_sidebar_exposes_ai_caps_and_first_class_project_caps_route(self):
        main_js = (JS_ROOT / "main.js").read_text(encoding="utf-8")
        self.assertIn("path: 'antigravity', label: 'AI Usage & Spend Caps'", main_js)
        self.assertIn("path: 'project-caps', label: 'Project Spend Caps'", main_js)
        self.assertIn("import('./pages/project_caps.js')", main_js)
        self.assertIn("p: 'project-caps'", main_js)
        self.assertIn("'project-caps':", main_js)
        # No duplicate Cmd+K subpage entry for top-level project-caps route
        self.assertNotIn("route: 'project-caps'", main_js)

    def test_project_caps_page_mounts_directly_without_blocking_on_status(self):
        pc_js = (JS_ROOT / "pages" / "project_caps.js").read_text(encoding="utf-8")
        self.assertIn("import { projectCapsTabSection } from './antigravity.js';", pc_js)
        self.assertIn("title: t('Project Spend Caps')", pc_js)
        self.assertIn("projectCapsTabSection(ctx, fallbackStatus)", pc_js)
        self.assertNotIn("/api/v1/governance/antigravity/status", pc_js)
        self.assertNotIn("err.status === 503", pc_js)

    def test_antigravity_page_shows_unified_scope_bar_and_sa_exempt_card_badge(self):
        agy_js = (JS_ROOT / "pages" / "antigravity.js").read_text(encoding="utf-8")
        self.assertIn("title: t('AI Usage & Spend Caps')", agy_js)
        self.assertIn("export function projectCapsTabSection", agy_js)
        self.assertIn("ag-scope-bar", agy_js)
        self.assertIn("const notifyOnly = (enforcement.backend || policy.enforcementBackend) === 'notify_only';", agy_js)
        self.assertIn("function projectCapServiceAccountChip", agy_js)
        self.assertIn("if (!p || !p.hasCap || p.action === 'notify' || !p.serviceAccounts) return null;", agy_js)
        self.assertIn("t('SA exempt')", agy_js)
        self.assertIn("t('SA also stopped')", agy_js)
        self.assertIn("projectCapServiceAccountChip(p)", agy_js)
        self.assertIn("label: t('Users & SA caps')", agy_js)

    def test_users_page_prioritizes_ai_usage_above_login_accounts_and_guards_caps_links(self):
        users_js = (JS_ROOT / "pages" / "users.js").read_text(encoding="utf-8")
        self.assertIn("isModuleEnabled('antigravity')", users_js)
        self.assertIn("#/antigravity", users_js)
        self.assertIn("#/project-caps", users_js)
        # AI Users card must be appended BEFORE the dashboard login accounts card (accessMembers)
        users_card_idx = users_js.index("title: t('Users')")
        accounts_card_idx = users_js.index("accessMembers({")
        self.assertLess(users_card_idx, accounts_card_idx)

    def test_overview_project_cap_ctas_link_directly_to_project_caps_route(self):
        ov_js = (JS_ROOT / "pages" / "overview.js").read_text(encoding="utf-8")
        self.assertIn("onclick: nav('#/project-caps') }, `${t('Set a project cap')}", ov_js)
        self.assertIn("class: ['gv-alert-chip', p.paused ? 'danger' : 'warning'], onclick: nav('#/project-caps')", ov_js)

    def test_readmes_document_35s_caps_api_read_timeout(self):
        for name in ("README.md", "README.en.md"):
            txt = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn("`read_timeout_seconds` (15)", txt)
            self.assertNotIn("`read_timeout_seconds`(15)", txt)
            self.assertIn("read_timeout_seconds", txt)


if __name__ == "__main__":
    unittest.main()
