"""Workforce identities and license-tier credits in the governance helpers (the Caps API backend-for-frontend)."""

import unittest
from unittest import mock

import support

from controlplane import config
from controlplane.services import gemini_enterprise as ge
from controlplane.services import governance as gov

WF_RAW = "principal://iam.googleapis.com/locations/global/workforcePools/corp-pool/subject/Kim.Lee@example.com"
WF_KEY = "principal://iam.googleapis.com/locations/global/workforcepools/corp-pool/subject/kim.lee@example.com"


class WorkforceTest(unittest.TestCase):
    def test_workforce_users_are_not_enforceable(self):
        idx = gov.PolicyIndex({"bindings": []})
        cfg = gov.gov_config(support.make_settings())
        self.assertEqual(gov.classify(WF_KEY, True, idx, cfg), (gov.NE, "WORKFORCE_IDENTITY"))
        self.assertEqual(gov.classify(WF_KEY, True, gov.PolicyIndex(None, readable=False), cfg),
                         (gov.UNKNOWN, "POLICY_UNREADABLE"))


class LicenseCreditTest(unittest.TestCase):
    def index(self, people):
        idx = ge.LicenseIndex()
        idx.ok = True
        idx.people = people
        return idx

    def test_license_credits_pick_the_largest_tier(self):
        ctx = support.FakeCtx()
        idx = self.index({
            "alice@example.com": [{"tier": "SUBSCRIPTION_TIER_ENTERPRISE"},
                                  {"tier": "SUBSCRIPTION_TIER_SEARCH_AND_ASSISTANT"}],
            "bob@example.com": [{"tier": "SUBSCRIPTION_TIER_CONSUMPTION_ONLY"}],
            "carol@example.com": [{"tier": "SUBSCRIPTION_TIER_NOTEBOOK_LM"}]})
        with mock.patch.object(ge, "license_index", return_value=idx):
            tiers = gov.license_credits(ctx)
        self.assertEqual(tiers, {"alice@example.com": ("SUBSCRIPTION_TIER_SEARCH_AND_ASSISTANT", 15.0),
                                 "bob@example.com": ("SUBSCRIPTION_TIER_CONSUMPTION_ONLY", 0.0)})
        fixed = support.FakeCtx(support.make_settings(governance={"credit_source": "fixed"}))
        with mock.patch.object(ge, "license_index", return_value=idx) as lookup:
            self.assertEqual(gov.license_credits(fixed), {})
        lookup.assert_not_called()


class LicenseIndexTest(unittest.TestCase):
    def test_assignments_map_to_their_config_tier(self):
        results = {
            ("configs", "proj-a", "global"): (True, ([{"name": "projects/123/locations/global/licenseConfigs/std",
                                                      "subscriptionTier": "SUBSCRIPTION_TIER_ENTERPRISE"},
                                                     {"name": "projects/proj-a/locations/global/licenseConfigs/plus",
                                                      "subscriptionTier": "SUBSCRIPTION_TIER_SEARCH_AND_ASSISTANT"}],
                                                    2)),
            ("users", "proj-a", "global"): (True, ([
                {"userPrincipal": "Alice@Example.com", "licenseAssignmentState": "ASSIGNED",
                 "licenseConfig": "projects/proj-a/locations/global/licenseConfigs/plus"},
                {"userPrincipal": WF_RAW, "licenseAssignmentState": "ASSIGNED",
                 "licenseConfig": "projects/123/locations/global/licenseConfigs/std"},
                {"userPrincipal": "gone@example.com", "licenseAssignmentState": "UNASSIGNED",
                 "licenseConfig": "projects/123/locations/global/licenseConfigs/std"},
                {"userPrincipal": "bot@p.iam.gserviceaccount.com", "licenseAssignmentState": "ASSIGNED"}], False)),
            ("configs", "proj-b", "global"): (False, RuntimeError("denied")),
            ("users", "proj-b", "global"): (False, RuntimeError("denied")),
        }
        index = ge.build_license_index(results, ["proj-a", "proj-b"], ["global"])
        self.assertTrue(index.ok)
        self.assertEqual(index.tiers("alice@example.com"), ["SUBSCRIPTION_TIER_SEARCH_AND_ASSISTANT"])
        self.assertEqual(index.tiers(WF_KEY), ["SUBSCRIPTION_TIER_ENTERPRISE"])
        self.assertNotIn("gone@example.com", index.people)
        self.assertEqual(len(index.people), 2)

    def test_license_pages_follow_the_setting(self):
        ctx = support.FakeCtx(support.make_settings(workspace={"license_max_pages": 3}))
        self.assertEqual(ge.license_max_pages(ctx), 3)
        self.assertEqual(ge.license_max_pages(support.FakeCtx()), config.DEFAULTS["workspace"]["license_max_pages"])


if __name__ == "__main__":
    unittest.main()
