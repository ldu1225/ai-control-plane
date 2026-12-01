"""Per-user x per-model breakdown across Antigravity status, Users list/detail, and Chargeback."""

import unittest

import support

from controlplane.services import chargeback


class UserModelsBreakdownTest(unittest.TestCase):
    def test_chargeback_rollup_preserves_uid_and_by_model(self):
        from controlplane.services import org_model

        org = org_model.OrgModel({})
        report_row = {
            "uid": "1234567890abcdef",
            "email": "alice@example.com",
            "requests": 5,
            "tokens": 50000,
            "cost": 0.25,
            "chargeable": 0.10,
            "credit": 0.15,
            "tier": "SUBSCRIPTION_TIER_SEARCH_AND_ASSISTANT",
            "creditSource": "license",
            "byModel": [{"model": "gemini-4-neon", "requests": 5, "tokens": 50000, "cost": 0.25}],
            "byProject": [{"project": support.PROJECT, "requests": 5, "tokens": 50000,
                           "cost": 0.25, "credit": 0.15, "chargeable": 0.10}],
        }
        facts = chargeback.usage_facts(report_row, "credit_share")
        for f in facts:
            f["unit"], f["via"] = org_model.UNASSIGNED, "unassigned"
        built = chargeback._rollup(  # pylint: disable=protected-access
            "2026-11", {"complete": False, "usageSource": "bigquery"},
            org, facts, {"alice@example.com": report_row}, None,
            "credit_share", "USD", False, "", {},
        )
        self.assertEqual(len(built["users"]), 1)
        u = built["users"][0]
        self.assertEqual(u["uid"], "1234567890abcdef")
        self.assertEqual(len(u["byModel"]), 1)
        self.assertEqual(u["byModel"][0]["model"], "gemini-4-neon")


if __name__ == "__main__":
    unittest.main()
