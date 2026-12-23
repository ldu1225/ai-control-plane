"""Regression tests for v2.11.3–v2.11.4 Governance UX overhaul, Project Spend Caps route, responsive layout, and 35s CapsClient timeout."""

from __future__ import annotations

import pathlib
import unittest

import support  # noqa: F401

from controlplane import caps_client, config
from controlplane.services import caps_control

ROOT = pathlib.Path(__file__).resolve().parents[2]
JS_ROOT = ROOT / "src" / "web" / "assets" / "js"
CSS_PATH = ROOT / "src" / "web" / "assets" / "css" / "app.css"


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
        # Active nav scrolls cleanly into view on short 768p laptops and rangeMonthScope covers project-caps
        self.assertIn("activeNav.scrollIntoView({ block: 'nearest' })", main_js)
        self.assertIn("path === 'antigravity' || path === 'project-caps' || path === 'chargeback'", main_js)

    def test_project_caps_page_mounts_directly_without_blocking_on_status(self):
        pc_js = (JS_ROOT / "pages" / "project_caps.js").read_text(encoding="utf-8")
        self.assertIn("import { projectCapsTabSection } from './antigravity.js';", pc_js)
        self.assertIn("title: t('Project Spend Caps')", pc_js)
        self.assertIn("projectCapsTabSection(ctx, null)", pc_js)
        self.assertNotIn("/api/v1/governance/antigravity/status", pc_js)
        self.assertNotIn("err.status === 503", pc_js)
        self.assertNotIn("store.boot.currency", pc_js)

    def test_antigravity_page_scope_bar_currency_drilldown_and_sa_badges(self):
        agy_js = (JS_ROOT / "pages" / "antigravity.js").read_text(encoding="utf-8")
        self.assertIn("title: t('AI Usage & Spend Caps')", agy_js)
        self.assertIn("export function projectCapsTabSection", agy_js)
        self.assertIn("function isCapsGovernanceHash()", agy_js)
        self.assertIn("ag-scope-bar", agy_js)
        self.assertIn("const notifyOnly = (enforcement.backend || policy.enforcementBackend) === 'notify_only';", agy_js)
        # Scope bar omits SA badge on legacy Caps API (absent serviceAccountCaps) and lists only active services
        self.assertIn("const saPolicyMode = policy.serviceAccountCaps === 'inherit' || policy.serviceAccountCaps === 'explicit_only'", agy_js)
        self.assertIn("const activeServices = ['gemini_platform', 'antigravity', 'gemini_enterprise']", agy_js)
        self.assertIn("function projectCapServiceAccountChip", agy_js)
        self.assertIn("if (!p || !p.hasCap || p.action === 'notify' || !p.serviceAccounts) return null;", agy_js)
        self.assertIn("t('SA exempt')", agy_js)
        self.assertIn("t('SA also stopped')", agy_js)
        self.assertIn("projectCapServiceAccountChip(p)", agy_js)
        # Drilldown hero includes SA chip and live meteredServices, and + Set project cap tracks live currentCcy
        self.assertIn("projectCapStatusPill(p), projectCapActionChip(p), projectCapServiceAccountChip(p), rangePill", agy_js)
        self.assertIn("currentCcy = ccy;", agy_js)
        self.assertIn("openProjectCapModal(ctx, null, currentCcy", agy_js)
        self.assertIn("const meteredServices = Array.isArray(d.meteredServices)", agy_js)
        self.assertIn("(nextStatusFresh || ctx.refresh)", agy_js)
        self.assertIn("fetchProjects({ force: Boolean(ctx.refresh) })", agy_js)
        self.assertIn("fetchProjects({ force: true })", agy_js)
        # Every write callback inside projectCapsTabSection must force-refresh (never stale fetchProjects())
        pc_section = agy_js.split("export function projectCapsTabSection(", 1)[1].split("function openProjectCapModal(", 1)[0]
        self.assertNotIn("() => fetchProjects()", pc_section)
        self.assertIn("label: t('Users & SA caps')", agy_js)
        app_py = (ROOT / "src" / "controlplane" / "app.py").read_text(encoding="utf-8")
        pc_route = app_py.split('"/api/v1/governance/antigravity/project-caps", _CAPS', 1)[1][:220]
        self.assertIn("refreshable=True", pc_route)

    def test_project_caps_viewer_view_redacts_metered_services_and_project_ids(self):
        admin_payload = {
            "currency": "KRW",
            "hubProject": "hub-prod",
            "meteredServices": ["antigravity", "gemini_platform"],
            "projects": [{"projectId": "hub-prod"}],
            "trends": {"points": []},
            "summary": {"total": 1, "capped": 1},
            "range": {"start": "2026-12-01", "end": "2026-12-23"},
        }
        viewer = caps_control.project_caps_viewer_view(admin_payload)
        self.assertTrue(viewer["adminOnly"])
        self.assertEqual(viewer["projects"], [])
        self.assertNotIn("meteredServices", viewer)
        self.assertIsNone(viewer["hubProject"])

    def test_responsive_css_prevents_mobile_overflow_and_aligns_project_cards(self):
        css = CSS_PATH.read_text(encoding="utf-8")
        self.assertIn(".page { display: grid; grid-template-columns: minmax(0, 1fr); gap: 24px; min-width: 0; }", css)
        self.assertIn(".page-wrap { display: grid; grid-template-columns: minmax(0, 1fr); gap: 20px; min-width: 0; }", css)
        self.assertIn(".ag-pcard-title > .row { min-height: 22px; align-items: center; }", css)
        self.assertIn("radial-gradient(220px circle at 100% 0%", css)
        self.assertIn("radial-gradient(170px circle at 100% 0%", css)
        self.assertNotIn(".ag-axis-tile { overflow: visible;", css)
        self.assertIn("@media (max-width: 1240px)", css)
        self.assertIn("@media (max-height: 820px) and (min-width: 901px)", css)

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
