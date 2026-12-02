"""Tests for accumulated months discovery (activity_months.discover)."""

import datetime as dt
import unittest
from unittest import mock

import support

from controlplane import timeutil
from controlplane.services import activity_months


class ActivityMonthsTest(unittest.TestCase):
    def test_discovers_only_populated_months_per_scope(self):
        ctx = support.FakeCtx()
        ctx.settings["workspace"]["billing"] = {
            "project_id": "", "dataset": "billing_detailed_usage",
            "table": "gcp_billing_export_resource_v1_ABCDEF_ABCDEF_ABCDEF", "account_id": "",
        }
        ctx.registry = mock.Mock()
        ctx.registry.tables.return_value = {
            "cloudaudit_googleapis_com_data_access": {"suffixes": ["20261018", "20261102"]},
        }

        def fake_query(sql, params, module):
            if "ge_analytics.INFORMATION_SCHEMA.PARTITIONS" in sql:
                return [
                    {"table_name": "businessaicode_googleapis_com_inference_response", "ym": "202612"},
                    {"table_name": "businessaicode_googleapis_com_inference_response", "ym": "202611"},
                    {"table_name": "cloudaudit_googleapis_com_data_access", "ym": "202610"},
                    {"table_name": "discoveryengine_googleapis_com_gemini_enterprise_user_activity", "ym": "202609"},
                    {"table_name": "businessaicode_googleapis_com_inference_response", "ym": "202701"},  # future ignored
                ]
            if "billing_detailed_usage.INFORMATION_SCHEMA.PARTITIONS" in sql:
                self.assertEqual(params, {"table": "gcp_billing_export_resource_v1_ABCDEF_ABCDEF_ABCDEF"})
                return [{"ym": "202612"}, {"ym": "202611"}, {"ym": "202610"}, {"ym": "202609"}]
            return []

        ctx.query = fake_query
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 2)):
            out = activity_months.discover(ctx)

        self.assertEqual(out["antigravity"], ["2026-12", "2026-11"])
        self.assertEqual(out["models"], ["2026-12", "2026-11", "2026-10", "2026-09"])
        self.assertEqual(out["users"], ["2026-12", "2026-11", "2026-10", "2026-09"])
        self.assertEqual(out["all"], ["2026-12", "2026-11", "2026-10", "2026-09"])
        self.assertNotIn("2026-07", out["all"])
        self.assertNotIn("2027-01", out["antigravity"])

    def test_empty_sources_fall_back_to_current_month_only(self):
        ctx = support.FakeCtx()
        ctx.registry = mock.Mock()
        ctx.registry.tables.return_value = {}
        ctx.query = lambda sql, params, module: []
        with mock.patch.object(timeutil, "today_in", return_value=dt.date(2026, 12, 2)), \
                mock.patch.object(activity_months, "_monitoring_months", return_value=set()):
            out = activity_months.discover(ctx)
        self.assertEqual(out["all"], ["2026-12"])
        self.assertEqual(out["models"], ["2026-12"])
        self.assertEqual(out["users"], ["2026-12"])
        self.assertEqual(out["antigravity"], ["2026-12"])


if __name__ == "__main__":
    unittest.main()
