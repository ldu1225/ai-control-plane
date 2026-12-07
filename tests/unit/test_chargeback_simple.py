"""Simplified chargeback: the amount follows the Regular quota billing setting (no credit), and the click-based
organization editor (POST /api/v1/org/save, GET /api/v1/org/editor) with people, Caps groups and projects."""

import datetime as dt
import unittest
from unittest import mock

import support

from controlplane import caps_client
from controlplane.httpkit import ApiError
from controlplane.services import caps_governance
from controlplane.services import chargeback as cb
from controlplane.services import governance as gov
from controlplane.services import org_model

NOW = dt.datetime(2026, 11, 19, 3, 0, tzinfo=dt.timezone.utc)


def qb(included_list, overage_cost, included_tokens=100, overage_tokens=50):
    return {"hasIncluded": included_tokens > 0, "hasOverage": overage_tokens > 0,
            "includedListValue": included_list, "includedBilledCost": 0.0, "overageCost": overage_cost,
            "totalListValue": None if included_list is None or overage_cost is None else included_list + overage_cost,
            "overage": {"listValue": overage_cost}}


# alice: regular quota worth 6.00 at list price plus 4.00 of billed overage, over two projects.
ALICE = {"email": "alice@example.com", "requests": 4, "tokens": 400, "cost": 10.0, "chargeable": 7.5,
         "credit": 2.5, "quotaBreakdown": qb(6.0, 4.0),
         "byProject": [{"project": "proj-a", "requests": 3, "tokens": 300, "cost": 7.5},
                       {"project": "proj-rnd", "requests": 1, "tokens": 100, "cost": 2.5}]}
# bob: no regular quota traffic (older Caps API or overage only): both modes charge the cost.
BOB = {"email": "bob@example.com", "requests": 2, "tokens": 50, "cost": 3.0, "chargeable": 1.0, "credit": 2.0,
       "byProject": [{"project": "proj-b", "requests": 2, "tokens": 50, "cost": 3.0}]}
REPORT = {"month": "2026-10", "currency": "USD", "complete": True, "usageSource": "caps_api", "users": [ALICE, BOB]}


def make_ctx(body=None, params=None, role="admin", exclude=None):
    settings = support.make_settings()
    if exclude is not None:
        settings["governance"]["antigravity"]["exclude_included_quota"] = exclude
    return support.FakeCtx(settings=settings, body=body, params=params, role=role)


class QuotaAmountTest(unittest.TestCase):
    def test_regular_quota_included_charges_the_list_value_of_all_usage(self):
        self.assertEqual(cb.quota_amount(ALICE, cb.BILL_ALL), 10.0)

    def test_overage_only_charges_the_billed_overage(self):
        self.assertEqual(cb.quota_amount(ALICE, cb.OVERAGE_ONLY), 4.0)

    def test_rows_without_regular_quota_charge_the_cost_in_both_modes(self):
        self.assertEqual(cb.quota_amount(BOB, cb.BILL_ALL), 3.0)
        self.assertEqual(cb.quota_amount(BOB, cb.OVERAGE_ONLY), 3.0)

    def test_overage_cost_missing_falls_back_to_cost_minus_billed_regular_quota(self):
        row = dict(ALICE, quotaBreakdown=dict(qb(6.0, None), overage={"listValue": None}, includedBilledCost=1.0))
        self.assertEqual(cb.quota_amount(row, cb.OVERAGE_ONLY), 9.0)

    def test_facts_have_no_credit_and_split_over_projects_to_the_cent(self):
        for mode, total in ((cb.BILL_ALL, 1000), (cb.OVERAGE_ONLY, 400)):
            facts = cb.usage_facts(ALICE, mode)
            self.assertEqual(sum(f["chargeable"] for f in facts), total)
            self.assertTrue(all(f["credit"] == 0 and f["cost"] == f["chargeable"] for f in facts))
            self.assertEqual([f["project"] for f in facts], ["proj-a", "proj-rnd"])
            self.assertEqual(facts[0]["chargeable"], total * 3 // 4)

    def test_unknown_cost_keeps_usage_without_money(self):
        facts = cb.usage_facts({"email": "x@example.com", "cost": None, "byProject": [
            {"project": "p-1", "requests": 1, "tokens": 2, "cost": None}]}, cb.OVERAGE_ONLY)
        self.assertEqual((facts[0]["requests"], facts[0]["chargeable"], facts[0]["credit"]), (1, None, None))


class QuotaBasisTest(unittest.TestCase):
    def test_settings_toggle_decides_without_caps_api(self):
        self.assertEqual(cb.quota_basis(make_ctx()), {"mode": "bill_all", "source": "settings"})
        self.assertEqual(cb.quota_basis(make_ctx(exclude=True)), {"mode": "overage_only", "source": "settings"})

    def test_caps_policy_wins_when_it_has_the_toggle(self):
        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(caps_governance, "caps_policy", return_value={"exclude_included_quota": True}):
            self.assertEqual(cb.quota_basis(make_ctx(exclude=False)), {"mode": "overage_only", "source": "caps_policy"})
        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(caps_governance, "caps_policy", side_effect=RuntimeError("down")):
            self.assertEqual(cb.quota_basis(make_ctx(exclude=True)), {"mode": "overage_only", "source": "settings"})
        with mock.patch.object(caps_client, "client_for", return_value=object()), \
                mock.patch.object(caps_governance, "caps_policy", return_value={}):  # Caps API before v1.5
            self.assertEqual(cb.quota_basis(make_ctx()), {"mode": "bill_all", "source": "settings"})

    def test_build_follows_the_setting(self):
        for exclude, total, mode in ((False, 13.0, "bill_all"), (True, 7.0, "overage_only")):
            with mock.patch.object(cb, "_billing_report", side_effect=lambda c, m: REPORT), \
                    mock.patch.object(gov, "utcnow", return_value=NOW):
                model = cb.build(make_ctx(exclude=exclude), "2026-10")
            s = model["summary"]
            self.assertEqual((s["quotaBasis"]["mode"], s["allocationMode"]), (mode, mode))
            self.assertEqual((s["totals"]["total"], s["totals"]["credit"]), (total, 0.0))
            self.assertEqual(round(sum(p["total"] for p in s["projects"]), 2), total)


def save(ctx):
    with mock.patch.object(gov, "write_audit", return_value=True):
        return org_model.save_model(ctx)


GROUPS = {"eng-team": {"name": "Engineering", "members": ["bob@example.com", "carol@example.com"]}}


class OrgSaveTest(unittest.TestCase):
    def body(self, **extra):
        body = {"units": [{"key": "t1", "name": "Company", "parent": None, "costCenter": ""},
                          {"key": "t2", "name": "Sales", "parent": "t1", "costCenter": "CC-1"},
                          {"key": "t3", "name": "R&D", "parent": "t1", "costCenter": "CC-2"}],
                "members": {"Alice@Example.com": "t2"}, "groups": {"eng-team": "t3"},
                "projects": {"proj-rnd": "t3"}, "expectVersion": 0}
        body.update(extra)
        return body

    def test_save_builds_the_model_without_csv(self):
        ctx = make_ctx(body=self.body())
        with mock.patch.object(org_model, "group_directory", return_value=GROUPS):
            out = save(ctx)
        self.assertEqual((out["version"], out["units"], out["members"], out["groups"], out["projects"]),
                         (1, 3, 1, 1, 1))
        model = org_model.load(ctx)
        self.assertEqual(model.source["kind"], "manual")
        sales = org_model.unit_id("Company/Sales")
        self.assertEqual(model.members, {"alice@example.com": sales})
        self.assertEqual(model.units[sales]["costCenter"], "CC-1")
        self.assertEqual(model.groups, {"eng-team": org_model.unit_id("Company/R&D")})
        self.assertEqual(model.group_members["eng-team"], ("bob@example.com", "carol@example.com"))
        tree = org_model.tree(ctx)
        self.assertEqual(tree["counts"], {"units": 3, "members": 1, "projects": 1, "groups": 1})
        self.assertNotIn("alice@", str(tree))

    def test_existing_units_keep_their_id_when_renamed_and_versions_are_checked(self):
        ctx = make_ctx(body=self.body())
        with mock.patch.object(org_model, "group_directory", return_value=None):
            save(ctx)
        sales = org_model.unit_id("Company/Sales")
        company = org_model.unit_id("Company")
        renamed = make_ctx(body={"units": [{"key": company, "name": "Company"},
                                           {"key": sales, "name": "Global Sales", "parent": company}],
                                 "members": {"alice@example.com": sales}, "expectVersion": 1})
        renamed.app = ctx.app
        with mock.patch.object(org_model, "group_directory", return_value=None):
            out = save(renamed)
        model = org_model.load(renamed)
        self.assertEqual(out["version"], 2)
        self.assertEqual(model.units[sales]["path"], "Company/Global Sales")
        self.assertEqual(model.groups, {})
        stale = make_ctx(body=dict(renamed.body, expectVersion=1))
        stale.app = ctx.app
        with self.assertRaises(ApiError) as err:
            save(stale)
        self.assertEqual(err.exception.code, "conflict")

    def test_validation(self):
        bad = [
            {"members": {"robot@demo-project.iam.gserviceaccount.com": "t2"}},
            {"members": {"not-an-email": "t2"}},
            {"members": {"alice@example.com": "nope"}},
            {"projects": {"Bad Project!": "t2"}},
            {"groups": {"bad group id": "t2"}},
            {"units": [{"key": "a", "name": "A", "parent": "b"}, {"key": "b", "name": "B", "parent": "a"}],
             "members": {}, "groups": {}, "projects": {}},
            {"units": [{"key": "a", "name": "A"}, {"key": "b", "name": "a"}], "members": {}, "groups": {},
             "projects": {}},
            {"units": [{"key": "a", "name": "A/B"}], "members": {}, "groups": {}, "projects": {}},
            {"units": [{"key": "a", "name": "A", "costCenter": "C C"}], "members": {}, "groups": {}, "projects": {}},
            {"units": [{"key": "a", "name": "A", "parent": "zz"}], "members": {}, "groups": {}, "projects": {}},
            {"units": "x"},
            {"expectVersion": "1"},
        ]
        for extra in bad:
            with mock.patch.object(org_model, "group_directory", return_value=None), \
                    self.assertRaises(ApiError, msg=repr(extra)) as err:
                save(make_ctx(body=self.body(**extra)))
            self.assertEqual(err.exception.code, "bad_request", repr(extra))

    def test_only_administrators_save_or_read_the_editor(self):
        with self.assertRaises(ApiError) as err:
            save(make_ctx(body=self.body(), role="viewer"))
        self.assertEqual(err.exception.code, "forbidden")
        with self.assertRaises(ApiError):
            org_model.editor(make_ctx(role="viewer"))

    def test_editor_lists_known_people_groups_and_projects(self):
        ctx = make_ctx(body=self.body())
        with mock.patch.object(org_model, "group_directory", return_value=GROUPS):
            save(ctx)
            with mock.patch.object(caps_client, "client_for", return_value=object()), \
                    mock.patch.object(caps_governance, "caps_rows",
                                   return_value={"dave@example.com": {}, "x@demo-project.iam.gserviceaccount.com": {}}):
                view = make_ctx()
                view.app = ctx.app
                out = org_model.editor(view)
        self.assertEqual(out["candidates"]["users"],
                         ["alice@example.com", "bob@example.com", "carol@example.com", "dave@example.com"])
        self.assertEqual(out["candidates"]["groups"], [{"id": "eng-team", "name": "Engineering", "members": 2}])
        self.assertIn("demo-project", [p["id"] for p in out["candidates"]["projects"]])
        self.assertEqual(out["members"], {"alice@example.com": org_model.unit_id("Company/Sales")})
        self.assertTrue(out["groupsAvailable"])

    def test_groups_attribute_people_after_members_and_before_projects(self):
        ctx = make_ctx(body=self.body())
        with mock.patch.object(org_model, "group_directory", return_value=GROUPS):
            save(ctx)
        report = dict(REPORT, users=[ALICE, dict(BOB, byProject=[{"project": "proj-rnd", "requests": 2, "tokens": 50,
                                                                  "cost": 3.0}])])
        view = make_ctx(exclude=True)
        view.app = ctx.app
        # Live Caps members unavailable: the snapshot saved with the model decides.
        with mock.patch.object(cb, "_billing_report", side_effect=lambda c, m: report), \
                mock.patch.object(gov, "utcnow", return_value=NOW), \
                mock.patch.object(org_model, "group_directory", return_value=None):
            model = cb.build(view, "2026-10")
        users = {u["person"]: u for u in model["users"]}
        self.assertEqual(users["alice@example.com"]["via"], "member")
        self.assertEqual((users["bob@example.com"]["via"], users["bob@example.com"]["unitPath"]),
                         ("group", "Company/R&D"))
        self.assertEqual(model["summary"]["orgModel"]["groups"], 1)
        # Live members win over the snapshot: bob left the group, so his project maps him.
        with mock.patch.object(cb, "_billing_report", side_effect=lambda c, m: report), \
                mock.patch.object(gov, "utcnow", return_value=NOW), \
                mock.patch.object(org_model, "group_directory",
                                  return_value={"eng-team": {"name": "Engineering", "members": []}}):
            model = cb.build(view, "2026-10")
        users = {u["person"]: u for u in model["users"]}
        self.assertEqual(users["bob@example.com"]["via"], "project")

    def test_a_csv_model_still_loads_and_can_be_edited(self):
        csv_text = "principal,unit_path,cost_center\nalice@example.com,Company/Sales,CC-1\n"
        ctx = make_ctx(body={"csv": csv_text, "dryRun": False})
        with mock.patch.object(gov, "write_audit", return_value=True):
            org_model.import_csv(ctx)
        view = make_ctx()
        view.app = ctx.app
        with mock.patch.object(org_model, "group_directory", return_value=None), \
                mock.patch.object(caps_governance, "caps_rows", return_value={}):
            out = org_model.editor(view)
        self.assertEqual([u["path"] for u in out["units"]], ["Company", "Company/Sales"])
        self.assertEqual(out["source"]["kind"], "csv")
        self.assertFalse(out["groupsAvailable"])


if __name__ == "__main__":
    unittest.main()
