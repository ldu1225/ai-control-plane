"""Unit tests for Overview deduplication/parallelization, Agents deployments lean path,
and custom date range handling across overview, users, and agents."""

from __future__ import annotations

import datetime as dt
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ on sys.path)
from fake_caps_api import API_KEY, FakeCapsState, fact, start_fake_caps

from controlplane import timeutil
from controlplane.caps_client import CapsClient
from controlplane.services import agents, governance, overview, users

ALICE = "alice@example.com"
BOB = "bob@example.com"


class OverviewPerfAndCustomRangeTest(unittest.TestCase):
    def setUp(self):
        self.state = FakeCapsState()
        self.state.timezone = "UTC"
        # Current 90-day window: 2026-09-05 .. 2026-12-03
        # Previous 90-day window: 2026-06-07 .. 2026-09-04
        self.state.atoms.extend([
            fact(ALICE, "antigravity", "gemini-3.8-flash", "2026-11-10T05:00:00Z",
                 requests=3, input_tokens=1000, output_tokens=200, client="antigravity_cli"),
            fact(BOB, "gemini_platform", "gemini-3.8-pro", "2026-10-15T08:00:00Z",
                 requests=2, input_tokens=400, output_tokens=100),
            fact(ALICE, "antigravity", "gemini-3.8-flash", "2026-07-20T05:00:00Z",
                 requests=4, input_tokens=700, output_tokens=300, client="antigravity_cli"),
            fact(BOB, "gemini_platform", "gemini-3.8-pro", "2026-08-10T08:00:00Z",
                 requests=1, input_tokens=200, output_tokens=50),
        ])
        self.server, self.state, self.base = start_fake_caps(self.state)
        self.addCleanup(self._stop)
        self.client = CapsClient(self.base, API_KEY, environ={}, sleep=lambda s: None)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()

    def _ctx(self, start="2026-09-05", end="2026-12-03", tz="UTC", **modules):
        mods = {m: False for m in support.config.MODULE_IDS}
        mods.update({"overview": True, "model_usage": True, "antigravity": True, "users": True,
                     "agent_registry": True, "agent_deployments": True})
        mods.update(modules)
        settings = support.make_settings()
        settings["workspace"]["timezone"] = tz
        settings["modules"].update(mods)
        ctx = support.FakeCtx(settings=settings)
        ctx.app.caps_client = self.client
        ctx.range = timeutil.parse_range({"start": start, "end": end}, tz, 14)
        return ctx

    def test_overview_90d_deduplicates_prev_facts_and_avoids_second_users_scan(self):
        ctx = self._ctx("2026-09-05", "2026-12-03", agent_registry=False)
        inv_calls = []

        def track_inv(_c, start, end):
            inv_calls.append((start, end))
            return {}

        with mock.patch("controlplane.services.monitoring.token_counts", return_value=({}, True)), \
                mock.patch("controlplane.services.monitoring.invocation_counts", side_effect=track_inv), \
                mock.patch.object(governance, "audit_entries", return_value=[]):
            out = overview.summary(ctx)

        # Previous period totals are accurately populated from the single deduplicated prev facts call!
        self.assertEqual(out["kpis"]["modelTokens"]["value"], 1700)       # 1200 agy + 500 platform
        self.assertEqual(out["kpis"]["modelTokens"]["previous"], 1250)    # 1000 agy + 250 platform
        self.assertEqual(out["kpis"]["antigravityTokens"]["value"], 1200)
        self.assertEqual(out["kpis"]["antigravityTokens"]["previous"], 1000)

        # Call counts:
        # - /v1/usage/users: ONLY 1 (current window; NO 2nd full-user scan for prev!)
        # - /v1/usage/facts: 3 current hourly + 1 prev day-granularity = 4 (was 6!)
        # - monitoring.invocation_counts: ONLY 1 (current window; skipped for prev!)
        self.assertEqual(self.state.count("GET", "/v1/usage/users"), 1)
        self.assertEqual(self.state.count("GET", "/v1/usage/facts"), 4)
        self.assertEqual(len(inv_calls), 1)
        facts_grans = [q.get("granularity") for _, p, q in self.state.calls if p == "/v1/usage/facts"]
        self.assertEqual(facts_grans.count("hour"), 3)
        self.assertEqual(facts_grans.count("day"), 1)

    def test_custom_date_ranges_accepted_without_90_day_clamp(self):
        # Verify arbitrary custom spans (3d, 45d, 120d > 90d) flow cleanly through overview, users, and agents.
        for start, end, expected_days in (
            ("2026-11-09", "2026-11-11", 3),
            ("2026-10-01", "2026-11-14", 45),
            ("2026-07-01", "2026-10-28", 120),
        ):
            self.state.calls.clear()
            self.client.invalidate()
            ctx = self._ctx(start, end, agent_registry=False)
            self.assertEqual(ctx.range.days, expected_days)

            with mock.patch("controlplane.services.monitoring.token_counts", return_value=({}, True)), \
                    mock.patch("controlplane.services.monitoring.invocation_counts", return_value={}), \
                    mock.patch.object(governance, "audit_entries", return_value=[]):
                ov = overview.summary(ctx)
            self.assertEqual(len(ov["tokenTrend"]["buckets"]), expected_days)
            self.assertEqual(ov["tokenTrend"]["buckets"][0], start)
            self.assertEqual(ov["tokenTrend"]["buckets"][-1], end)

            uctx = self._ctx(start, end)
            with mock.patch.object(users, "iam_context", return_value=(None, None)):
                uout = users.list_users(uctx)
            self.assertIsInstance(uout["users"], list)
            user_calls = [q for _, p, q in self.state.calls if p == "/v1/usage/users"]
            self.assertTrue(any(q.get("start") == start and q.get("end") == end for q in user_calls),
                            (start, end, user_calls))

            actx = self._ctx(start, end)
            with mock.patch.object(agents, "reasoning_engines", return_value=([], 1)), \
                    mock.patch.object(agents, "discovery_agents", return_value=([], 1)):
                reg = agents.registry(actx)
            self.assertEqual(reg["kpis"]["total"], 0)

    def test_agents_deployments_skips_discovery_engine_and_creation_events_when_cold(self):
        ctx = self._ctx("2026-11-01", "2026-11-14")
        engine = {"name": "projects/demo-project/locations/us-central1/reasoningEngines/eng1",
                  "displayName": "Agent One", "_project": "demo-project", "spec": {}}
        with mock.patch.object(agents, "reasoning_engines", return_value=([("us-central1", engine)], 1)) as m_eng, \
                mock.patch.object(agents, "discovery_agents", side_effect=AssertionError("must not call discovery_agents")), \
                mock.patch.object(agents, "creation_events", side_effect=AssertionError("must not call creation_events")), \
                mock.patch.object(agents, "activity_calls", side_effect=AssertionError("must not call activity_calls")), \
                mock.patch("controlplane.services.monitoring.token_counts", return_value=({}, True)), \
                mock.patch("controlplane.services.monitoring.invocation_counts", return_value={}):
            out = agents.deployments(ctx)

        self.assertEqual(m_eng.call_count, 1)
        self.assertEqual(out["kpis"]["deployments"], 1)
        self.assertEqual(out["deployments"][0]["name"], "Agent One")


if __name__ == "__main__":
    unittest.main()
