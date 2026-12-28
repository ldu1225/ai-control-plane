"""Regression tests for live Workforce Identity Federation (Entra ID / Okta) fixes (v2.13.2)."""

from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

from controlplane import caps_client, identity, timeutil
from controlplane.security import uid_for
from controlplane.services import (
    analyst,
    caps_governance,
    caps_usage,
    gateway,
    models,
    notebooklm,
    users,
)

POOL = "cmz-wif-test"
ALICE_MIX = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/Alice.Kim@Example.Com"
ALICE_LOW = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/alice.kim@example.com"
BOB_EXT = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/Bob_Partner.example.com#EXT#@Example.Org"
EVE_PIPE = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/auth0|64f1a2b3C4d5E6f7"


def _fake_src(cols: set[str]):
    class _Schema:
        def __init__(self, c):
            self._c = c

        def resolve(self, *names):
            for n in names:
                if n in self._c:
                    return n
            return None

        def has(self, name):
            return name in self._c

    return SimpleNamespace(
        label="bigquery:p.ds.da",
        schema=cols,
        time_column=lambda: "timestamp",
        cte=lambda name, **kw: f"{name} AS (SELECT * FROM `p.ds.da`)",
    )


class WifLiveFixesTests(unittest.TestCase):
    def test_sql_case_safe_person_key_preserves_wif_subject_and_lowercases_email(self):
        expr = identity.sql_case_safe_person_key("t.p")
        self.assertIn("REGEXP_CONTAINS", expr)
        self.assertIn("workforcepools", expr)
        self.assertIn("ELSE LOWER(", expr)
        # Legacy sql_person_key remains untouched
        self.assertEqual(
            identity.sql_person_key("t.labels.user_id"),
            "LOWER(REGEXP_REPLACE(TRIM(t.labels.user_id), r'(?i)^user:', ''))",
        )

    def test_audit_fields_includes_principal_subject_fallback(self):
        schema = {
            "protopayload_auditlog.serviceName",
            "protopayload_auditlog.methodName",
            "protopayload_auditlog.resourceName",
            "protopayload_auditlog.authenticationInfo.principalEmail",
            "protopayload_auditlog.authenticationInfo.principalSubject",
            "protopayload_auditlog.status.code",
        }
        src = _fake_src(schema)
        with mock.patch.object(notebooklm, "expr", side_effect=lambda alias, s, *names, **kw: next((f"{alias}.{n}" for n in names if n in s), None)):
            f = notebooklm.audit_fields(src)
        self.assertIn("COALESCE", f["principal"])
        self.assertIn("principalEmail", f["principal"])
        self.assertIn("principalSubject", f["principal"])
        self.assertIn("workforcepools/", f["principal"])

    def test_audit_fields_works_when_only_principal_subject_exists(self):
        schema = {
            "protopayload_auditlog.serviceName",
            "protopayload_auditlog.methodName",
            "protopayload_auditlog.authenticationInfo.principalSubject",
        }
        src = _fake_src(schema)
        with mock.patch.object(notebooklm, "expr", side_effect=lambda alias, s, *names, **kw: next((f"{alias}.{n}" for n in names if n in s), None)):
            f = notebooklm.audit_fields(src)
        self.assertNotIn("COALESCE", f["principal"])
        self.assertIn("principalSubject", f["principal"])

    def test_models_caps_users_keeps_colliding_wif_and_preserves_non_colliding_case(self):
        bob_low = identity.person_key(BOB_EXT)
        caps_rows = {
            "rows": {
                ALICE_MIX: {"by_model": [{"model": "gemini-helium", "surface": "gemini_platform", "requests": 8, "tokens": 800, "cost": 0.01}]},
                ALICE_LOW: {"by_model": [{"model": "gemini-helium", "surface": "gemini_platform", "requests": 20, "tokens": 2000, "cost": 0.02}]},
                bob_low: {"by_model": [{"model": "gemini-helium", "surface": "gemini_platform", "requests": 12, "tokens": 1200, "cost": 0.015}]},
            },
            "rawPrincipals": {
                ALICE_MIX: ALICE_MIX,
                ALICE_LOW: ALICE_LOW,
                bob_low: BOB_EXT,
            },
            "currency": "USD",
        }
        ctx = SimpleNamespace(settings={"modules": {"antigravity": True}, "governance": {}})
        rng = SimpleNamespace()
        with (
            mock.patch.object(caps_client, "client_for", return_value=object()),
            mock.patch.object(caps_usage, "user_rows", return_value=caps_rows),
            mock.patch.object(caps_usage, "price_map", return_value={}),
            mock.patch.object(caps_usage, "model_entries", side_effect=lambda row, *a, **kw: list(row["by_model"])),
        ):
            out = models._model_top_users(ctx, rng, "gemini-helium")
        emails = {r["email"] for r in out}
        self.assertEqual(emails, {ALICE_MIX, ALICE_LOW, BOB_EXT})
        uids = {r["email"]: r["uid"] for r in out}
        self.assertEqual(len(set(uids.values())), 3)
        self.assertEqual(uids[BOB_EXT], uid_for(bob_low))
        self.assertEqual(uids[ALICE_MIX], caps_governance.uid_for_principal(ALICE_MIX, ALICE_MIX, colliding=True))
        self.assertEqual(uids[ALICE_LOW], caps_governance.uid_for_principal(ALICE_LOW, ALICE_LOW, colliding=True))

    def test_caps_usage_404_fallback_uses_wire_for_colliding_wif(self):
        err = caps_client.CapsApiError(404, "not_found", "missing")
        fake_client = SimpleNamespace(get=mock.Mock(side_effect=err))
        ctx = SimpleNamespace(selected_project="all")
        rng = SimpleNamespace(start=dt.date(2026, 12, 27), end=dt.date(2026, 12, 28))
        fb_rows = {"rows": {ALICE_MIX: {"requests": 8, "email": ALICE_MIX}}}
        with (
            mock.patch.object(caps_client, "client_for", return_value=fake_client),
            mock.patch.object(caps_usage, "user_rows", return_value=fb_rows) as mock_ur,
        ):
            res = caps_usage.user_detail_row(ctx, rng, ALICE_MIX)
        mock_ur.assert_called_once()
        self.assertEqual(mock_ur.call_args.kwargs.get("email"), ALICE_MIX)
        self.assertEqual(res["row"]["requests"], 8)

    def test_users_find_email_returns_canonical_mixed_case_wif(self):
        bob_low = identity.person_key(BOB_EXT)
        bob_uid = uid_for(bob_low)
        ctx = SimpleNamespace(memo=lambda k, r, fn: {"users": {bob_low: {"agentPlatformCalls": 12}}})
        with (
            mock.patch.object(caps_client, "client_for", return_value=object()),
            mock.patch.object(caps_usage, "user_rows", return_value={"rawPrincipals": {bob_low: BOB_EXT}}),
        ):
            found = users.find_email(ctx, bob_uid, SimpleNamespace())
        self.assertEqual(found, BOB_EXT)

    def test_users_hinted_email_accepts_non_colliding_mixed_case_wif_uid(self):
        bob_low = identity.person_key(BOB_EXT)
        bob_uid = uid_for(bob_low)
        ctx = SimpleNamespace(identity=SimpleNamespace(can_write=True), params={"email": BOB_EXT})
        self.assertEqual(users._hinted_email(ctx, bob_uid), BOB_EXT)

    def test_non_colliding_mixed_case_wif_not_marked_colliding_in_note_wif(self):
        # Calls the real caps_governance._collect_wif_collisions helper directly.
        bob_low = identity.person_key(BOB_EXT)
        eve_low = identity.person_key(EVE_PIPE)
        alice_low_key = identity.person_key(ALICE_LOW)
        rows = {
            bob_low: {"raw_principal": BOB_EXT},
            eve_low: {"raw_principal": EVE_PIPE},
            ALICE_MIX: {"raw_principal": ALICE_MIX},
            ALICE_LOW: {"raw_principal": ALICE_LOW},
        }
        member_groups = {bob_low: [{"id": "g1"}]}
        groups_snap = {"rawPrincipals": {bob_low: BOB_EXT}}
        raw_principals = {}
        colliding = caps_governance._collect_wif_collisions(
            raw_principals,
            rows=rows,
            extra_maps=[{bob_low: {"raw_principal": BOB_EXT}}],
            member_groups=member_groups,
            groups_snap=groups_snap,
        )
        self.assertNotIn(bob_low, colliding)
        self.assertNotIn(eve_low, colliding)
        self.assertIn(alice_low_key, colliding)
        self.assertEqual(raw_principals[bob_low], BOB_EXT)
        self.assertEqual(raw_principals[eve_low], EVE_PIPE)
        self.assertIsNone(raw_principals[alice_low_key])

    def test_analyst_schema_mentions_principal_subject(self):
        blob = "\n".join(analyst.SEMANTIC_NOTES)
        self.assertIn("principalSubject", blob)
        self.assertIn("workforcePools/", blob)

    def test_sql_case_safe_person_key_anchors_end_without_whitespace(self):
        expr = identity.sql_case_safe_person_key("t.p")
        self.assertIn(r"/subject/[^\s]+$", expr)
        self.assertIn(r"/subject/([^\s]+)$", expr)

    def test_nb_ctes_uses_normalized_principal_for_human_sql(self):
        schema = {
            "protopayload_auditlog.serviceName",
            "protopayload_auditlog.methodName",
            "protopayload_auditlog.resourceName",
            "protopayload_auditlog.authenticationInfo.principalSubject",
            "protopayload_auditlog.status.code",
        }
        src = _fake_src(schema)
        with mock.patch.object(notebooklm, "expr", side_effect=lambda alias, s, *names, **kw: next((f"{alias}.{n}" for n in names if n in s), None)):
            f = notebooklm.audit_fields(src)
            ctes = notebooklm.nb_ctes(src)
        self.assertEqual(len(ctes), 3)
        self.assertTrue(ctes[1].startswith("nb_raw AS ("))
        self.assertIn(identity.sql_case_safe_person_key(f["principal"]), ctes[1])
        self.assertIn(notebooklm.human_sql("email"), ctes[2])
        self.assertLess(len("\n".join(ctes)), 8000)

    def test_user_table_unifies_bq_and_caps_wif_without_split_or_false_collision(self):
        bob_low = identity.person_key(BOB_EXT)
        bob_bq = caps_governance.case_safe_person_key(BOB_EXT)
        alice_mix_bq = caps_governance.case_safe_person_key(ALICE_MIX)
        alice_low_bq = caps_governance.case_safe_person_key(ALICE_LOW)
        alice_low_key = identity.person_key(ALICE_LOW)
        bq_rows = [
            {"email": bob_bq, "notebooklmPrompts": 3, "notebooklmActivity": 3, "last_active": "2026-12-28T01:00:00Z"},
            {"email": alice_mix_bq, "notebooklmPrompts": 1, "notebooklmActivity": 1, "last_active": "2026-12-28T01:00:00Z"},
            {"email": alice_low_bq, "notebooklmPrompts": 2, "notebooklmActivity": 2, "last_active": "2026-12-28T01:00:00Z"},
        ]
        caps_val = {
            "rows": {
                bob_low: {"raw_principal": BOB_EXT, "by_surface": {"gemini_platform": {"requests": 10, "total_tokens": 100}}},
                ALICE_MIX: {"raw_principal": ALICE_MIX, "by_surface": {"gemini_platform": {"requests": 5, "total_tokens": 50}}},
                ALICE_LOW: {"raw_principal": ALICE_LOW, "by_surface": {"gemini_platform": {"requests": 7, "total_tokens": 70}}},
            },
            "rawPrincipals": {bob_low: BOB_EXT, ALICE_MIX: ALICE_MIX, ALICE_LOW: ALICE_LOW},
            "truncated": False,
            "total_count": 3,
        }
        ctx = SimpleNamespace(
            settings={"modules": {"antigravity": True}},
            run=lambda tasks: {k: (True, fn()) for k, fn in tasks.items()},
            query=lambda *a, **kw: bq_rows,
            add_source=lambda *a, **kw: None,
            warn=lambda *a, **kw: None,
            audit_dataset="ds",
            audit_dataset_ready=lambda: True,
            has_transient_warning=lambda: False,
        )
        rng = SimpleNamespace()
        with (
            mock.patch.object(caps_client, "client_for", return_value=object()),
            mock.patch.object(users, "long_ctes", return_value=([], ["p"], ["lbl"], {"notebooklmPrompts", "notebooklmActivity"})),
            mock.patch.object(users, "pivot_sql", return_value="SELECT 1"),
            mock.patch.object(users, "range_params", return_value={}),
            mock.patch.object(caps_usage, "user_rows", return_value=caps_val),
        ):
            tbl = users.user_table(ctx, rng)
        # Exactly 3 merged users: bob_low (non-colliding), ALICE_MIX & ALICE_LOW (colliding).
        self.assertEqual(set(tbl["users"].keys()), {bob_low, ALICE_MIX, ALICE_LOW})
        self.assertEqual(tbl["users"][bob_low]["notebooklmPrompts"], 3)
        self.assertEqual(tbl["users"][bob_low]["agentPlatformCalls"], 10)
        self.assertEqual(tbl["users"][ALICE_MIX]["notebooklmPrompts"], 1)
        self.assertEqual(tbl["users"][ALICE_MIX]["agentPlatformCalls"], 5)
        self.assertEqual(tbl["users"][ALICE_LOW]["notebooklmPrompts"], 2)
        self.assertEqual(tbl["users"][ALICE_LOW]["agentPlatformCalls"], 7)
        self.assertEqual(tbl["rawPrincipals"][bob_low], BOB_EXT)
        self.assertIsNone(tbl["rawPrincipals"][alice_low_key])

    def test_hinted_and_find_email_match_canonical_casing_and_reject_bare_colliding_uid(self):
        bob_low = identity.person_key(BOB_EXT)
        bob_bq = caps_governance.case_safe_person_key(BOB_EXT)
        alice_low_key = identity.person_key(ALICE_LOW)
        # _hinted_email always returns canonical workforcePools/ for both mixed-case and all-lowercase WIF.
        admin_low = SimpleNamespace(identity=SimpleNamespace(can_write=True), params={"email": alice_low_key})
        self.assertEqual(users._hinted_email(admin_low, uid_for(alice_low_key)), ALICE_LOW)
        admin_mix = SimpleNamespace(identity=SimpleNamespace(can_write=True), params={"email": bob_bq})
        self.assertEqual(users._hinted_email(admin_mix, uid_for(bob_low)), BOB_EXT)
        # find_email returns canonical workforcePools/ even when Caps is disabled and row is BQ-only.
        ctx_bq = SimpleNamespace(
            memo=lambda k, r, fn: {"users": {bob_low: {}}, "rawPrincipals": {bob_low: BOB_EXT}},
            app=SimpleNamespace(settings=None),
            settings={"modules": {"antigravity": False}},
        )
        with mock.patch.object(caps_client, "client_for", return_value=None):
            self.assertEqual(users.find_email(ctx_bq, uid_for(bob_low), SimpleNamespace()), BOB_EXT)
        # find_email rejects bare uid_for(alice_low_key) when ALICE_MIX and ALICE_LOW collide,
        # and accepts each colliding UID accurately.
        ctx_col = SimpleNamespace(
            memo=lambda k, r, fn: {"users": {ALICE_MIX: {}, ALICE_LOW: {}}, "rawPrincipals": {alice_low_key: None}},
            app=SimpleNamespace(settings=None),
            settings={"modules": {"antigravity": False}},
        )
        with mock.patch.object(caps_client, "client_for", return_value=None):
            self.assertIsNone(users.find_email(ctx_col, uid_for(alice_low_key), SimpleNamespace()))
            mix_uid = caps_governance.uid_for_principal(ALICE_MIX, ALICE_MIX, colliding=True)
            low_uid = caps_governance.uid_for_principal(ALICE_LOW, ALICE_LOW, colliding=True)
            self.assertEqual(users.find_email(ctx_col, mix_uid, SimpleNamespace()), ALICE_MIX)
            self.assertEqual(users.find_email(ctx_col, low_uid, SimpleNamespace()), ALICE_LOW)

    def test_eligible_users_preserves_wif_case_and_separates_colliding_bindings(self):
        bob_low = identity.person_key(BOB_EXT)
        alice_low_key = identity.person_key(ALICE_LOW)
        policies = {
            "p1": {"bindings": [{"role": "roles/aiplatform.user", "members": [BOB_EXT, ALICE_MIX]}]},
            "p2": {"bindings": [{"role": "roles/aiplatform.user", "members": [ALICE_LOW]}]},
        }
        ctx = SimpleNamespace(
            settings={"governance": {"antigravity": {}}},
            all_projects=["p1", "p2"],
            projects=["p1", "p2"],
            project="p1",
            app=SimpleNamespace(cache=None),
        )
        cfg = SimpleNamespace(
            replaceable_roles=("roles/aiplatform.user",),
            all_extra_access_roles=(),
            access_role="roles/aiplatform.user",
        )
        with (
            mock.patch.object(caps_governance, "_gcp_eligible_ready", return_value=True),
            mock.patch.object(caps_governance._base, "rest_fanout_projects", return_value=(["p1", "p2"], 2, False)),
            mock.patch.object(caps_governance, "cached_project_iam_policy", side_effect=lambda c, p: policies[p]),
            mock.patch("controlplane.services.gemini_enterprise.license_index", return_value=SimpleNamespace(ok=False, people={})),
            mock.patch("controlplane.services.org_model.load", return_value=None),
        ):
            elig = caps_governance.eligible_users(ctx, cfg=cfg)
        self.assertEqual(set(elig["people"].keys()), {bob_low, ALICE_MIX, ALICE_LOW})
        self.assertEqual(elig["people"][ALICE_MIX]["projects"], ["p1"])
        self.assertEqual(elig["people"][ALICE_LOW]["projects"], ["p2"])
        self.assertEqual(elig["rawPrincipals"][bob_low], BOB_EXT)
        self.assertIsNone(elig["rawPrincipals"][alice_low_key])
        # principal_known distinguishes case variants accurately.
        with mock.patch.object(caps_governance, "eligible_users", return_value=elig):
            self.assertTrue(caps_governance.principal_known(ctx, BOB_EXT))
            self.assertFalse(caps_governance.principal_known(ctx, bob_low))
            self.assertTrue(caps_governance.principal_known(ctx, ALICE_MIX))
            self.assertTrue(caps_governance.principal_known(ctx, ALICE_LOW))

    def test_collect_wif_collisions_seeds_prepopulated_raw_and_normalizes_grp_raw(self):
        bob_low = identity.person_key(BOB_EXT)
        alice_low_key = identity.person_key(ALICE_LOW)
        # Pre-populated None stays colliding even with 1 row.
        rp1 = {alice_low_key: None}
        col1 = caps_governance._collect_wif_collisions(rp1, rows={alice_low_key: {"raw_principal": ALICE_MIX}})
        self.assertIn(alice_low_key, col1)
        self.assertIsNone(rp1[alice_low_key])
        # Pre-populated ALICE_MIX + 1 ALICE_LOW row detects collision and clears rp.
        rp2 = {alice_low_key: ALICE_MIX}
        col2 = caps_governance._collect_wif_collisions(rp2, rows={alice_low_key: {"raw_principal": ALICE_LOW}})
        self.assertIn(alice_low_key, col2)
        self.assertIsNone(rp2[alice_low_key])
        # Canonical-keyed grp_raw with lower-cased member_groups does NOT trigger false collision.
        rp3 = {}
        col3 = caps_governance._collect_wif_collisions(
            rp3,
            rows={},
            member_groups={bob_low: [{"id": "g1"}]},
            groups_snap={"rawPrincipals": {BOB_EXT: BOB_EXT}},
        )
        self.assertNotIn(bob_low, col3)
        self.assertEqual(rp3[bob_low], BOB_EXT)

    def test_user_action_colliding_wif_skips_fast_path_and_preserves_target_case(self):
        alice_low_key = identity.person_key(ALICE_LOW)
        low_uid = caps_governance.uid_for_principal(ALICE_LOW, ALICE_LOW, colliding=True)
        ctx = SimpleNamespace(
            body={"uid": low_uid, "action": "disallow", "email": ALICE_LOW},
            identity=SimpleNamespace(email="admin@example.com", can_write=True),
            settings={"security": {"admins": []}},
            app=SimpleNamespace(settings=None),
        )
        payload = {"users": [{"uid": low_uid, "email": ALICE_LOW, "state": caps_governance.EA}]}
        internal = {"backend": "caps_api", "rawPrincipals": {alice_low_key: None}, "collidingWif": {alice_low_key}}
        called_targets = []

        class _FakeFw:
            def __init__(self, *a, **kw):
                pass

            def call(self, method, path, target, *a, **kw):
                called_targets.append((method, path, target))

            def audit(self, *a, **kw):
                return True

        with (
            mock.patch.object(caps_governance, "_require_single_user_state") as mock_fast,
            mock.patch.object(caps_governance, "_require_status", return_value=(payload, internal)),
            mock.patch.object(caps_governance, "_period_end", return_value=dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc)),
            mock.patch.object(caps_governance, "Forwarder", _FakeFw),
            mock.patch.object(caps_governance, "_mirror_put") as mock_mp,
            mock.patch.object(caps_governance, "after_write"),
        ):
            res = caps_governance.user_action(ctx)
        mock_fast.assert_not_called()
        mock_mp.assert_called_once()
        mirrored_item = mock_mp.call_args[0][1]
        self.assertEqual(mirrored_item["email"], alice_low_key)
        self.assertEqual(mirrored_item["rawPrincipal"], ALICE_LOW)
        self.assertEqual(res["email"], ALICE_LOW)
        self.assertTrue(all(t == ALICE_LOW for _, _, t in called_targets))

    def test_caps_usage_404_fallback_rejects_wrong_single_variant_wif(self):
        err = caps_client.CapsApiError(404, "not_found", "missing")
        fake_client = SimpleNamespace(get=mock.Mock(side_effect=err))
        ctx = SimpleNamespace(selected_project="all")
        rng = SimpleNamespace(start=dt.date(2026, 12, 27), end=dt.date(2026, 12, 28))
        alice_low_key = identity.person_key(ALICE_LOW)
        # Legacy case-insensitive Caps API returns only ALICE_MIX when queried for ALICE_LOW.
        fb_rows = {
            "rows": {alice_low_key: {"requests": 99, "email": alice_low_key, "raw_principal": ALICE_MIX}},
            "rawPrincipals": {alice_low_key: ALICE_MIX},
        }
        with (
            mock.patch.object(caps_client, "client_for", return_value=fake_client),
            mock.patch.object(caps_usage, "user_rows", return_value=fb_rows),
        ):
            res = caps_usage.user_detail_row(ctx, rng, ALICE_LOW)
        self.assertEqual(res["row"], {})
        # When querying ALICE_MIX, exact match succeeds.
        with (
            mock.patch.object(caps_client, "client_for", return_value=fake_client),
            mock.patch.object(caps_usage, "user_rows", return_value=fb_rows),
        ):
            res_mix = caps_usage.user_detail_row(ctx, rng, ALICE_MIX)
        self.assertEqual(res_mix["row"]["requests"], 99)

    def test_gateway_uses_case_variants_beyond_top_15_and_normalizes_recent_failures(self):
        alice_mix_bq = caps_governance.case_safe_person_key(ALICE_MIX)
        alice_low_key = identity.person_key(ALICE_LOW)
        fake_da = SimpleNamespace(label="bigquery:p.ds.da", time_column=lambda: "timestamp")
        queries = {}

        def _fake_query(sql, params, tag):
            if "case_variants" in sql:
                queries["principals"] = sql
                return [{"principal": alice_mix_bq, "n": 10, "errors": 0, "last_seen": None, "case_variants": 2}]
            if "ORDER BY ts DESC LIMIT 50" in sql:
                return [{"ts": None, "principal": alice_mix_bq, "service": "aiplatform.googleapis.com",
                         "method": "GenerateContent", "code": 7, "outcome": "denied", "message": "denied", "ip": "1.2.3.4"}]
            return []

        rng = timeutil.DateRange(dt.date(2026, 12, 27), dt.date(2026, 12, 28), "day", "UTC")
        ctx = SimpleNamespace(
            range=rng,
            audit_dataset="ds",
            settings={"gateway": {"services": ["aiplatform.googleapis.com"]}},
            audit_source=lambda kind: fake_da if kind == gateway.AUDIT_DATA_ACCESS else None,
            run=lambda tasks: {k: (True, fn()) for k, fn in tasks.items()},
            query=_fake_query,
            add_source=lambda *a, **kw: None,
            warn_error=lambda *a, **kw: None,
        )
        with (
            mock.patch.object(gateway.monitoring, "invocation_counts", return_value={}),
            mock.patch.object(gateway, "gateway_ctes", return_value=(["cl AS (SELECT 1)"], ["lbl"])),
        ):
            res = gateway.summary(ctx)
        self.assertIn("COUNT(*) OVER (PARTITION BY LOWER(principal)) AS case_variants", queries["principals"])
        self.assertEqual(len(res["topPrincipals"]), 1)
        self.assertEqual(res["topPrincipals"][0]["principal"], ALICE_MIX)
        self.assertEqual(
            res["topPrincipals"][0]["uid"],
            caps_governance.uid_for_principal(alice_low_key, ALICE_MIX, colliding=True),
        )
        self.assertEqual(res["recentFailures"][0]["principal"], ALICE_MIX)

    def test_list_users_merges_bq_caps_matches_iam_and_sorts_user_models_after_mutation(self):
        bob_low = identity.person_key(BOB_EXT)
        alice_low_key = identity.person_key(ALICE_LOW)
        # Table has colliding ALICE_MIX & ALICE_LOW (from BQ + Caps) and non-colliding bob_low (rawPrincipals -> BOB_EXT).
        tbl = {
            "users": {
                bob_low: {k: 0 for k in users.METRICS + users.ACTIVITY_METRICS} | {"agentPlatformCalls": 10, "notebooklmPrompts": 2, "lastActive": "2026-12-28T01:00:00Z"},
                ALICE_MIX: {k: 0 for k in users.METRICS + users.ACTIVITY_METRICS} | {"agentPlatformCalls": 5, "lastActive": "2026-12-28T01:00:00Z"},
                ALICE_LOW: {k: 0 for k in users.METRICS + users.ACTIVITY_METRICS} | {"agentPlatformCalls": 7, "lastActive": "2026-12-28T01:00:00Z"},
            },
            "rawPrincipals": {bob_low: BOB_EXT, alice_low_key: None},
            "available": ["agentPlatformCalls", "notebooklmPrompts"],
            "sourced": True,
            "truncated": False,
            "total_count": 3,
        }
        # Caps usage only saw alice_low (under alice_low_key) and bob_low (rawPrincipals -> BOB_EXT).
        caps_rows = {
            "rows": {
                bob_low: {"raw_principal": BOB_EXT, "by_model": [{"model": "gemini-helium", "surface": "gemini_platform", "requests": 10, "tokens": 100, "cost": 0.01}]},
                alice_low_key: {"raw_principal": ALICE_LOW, "by_model": [{"model": "gemini-helium", "surface": "gemini_platform", "requests": 7, "tokens": 70, "cost": 0.01}]},
            },
            "rawPrincipals": {bob_low: BOB_EXT, alice_low_key: ALICE_LOW},
            "currency": "USD",
        }
        status_payload = {
            "users": [
                {"email": BOB_EXT, "uid": uid_for(bob_low), "state": "ENFORCEABLE_ALLOWED", "reason": None, "overCap": False},
                {"email": ALICE_MIX, "uid": caps_governance.uid_for_principal(ALICE_MIX, ALICE_MIX, colliding=True), "state": "BLOCKED_BY_ADMIN", "reason": "test", "overCap": False},
                {"email": ALICE_LOW, "uid": caps_governance.uid_for_principal(ALICE_LOW, ALICE_LOW, colliding=True), "state": "ENFORCEABLE_ALLOWED", "reason": None, "overCap": False},
            ],
            "serviceAccounts": [],
            "exceptions": [],
            "manualActions": [],
            "population": {"enforceableCoverage": 1.0},
            "usageSource": "caps_api",
        }
        internal = {"readable": True, "rawPrincipals": {bob_low: BOB_EXT, alice_low_key: None}, "collidingWif": {alice_low_key}}
        ctx = SimpleNamespace(
            range=SimpleNamespace(),
            settings={"modules": {"antigravity": True}, "governance": {}},
            params={},
            app=SimpleNamespace(settings=None),
            memo=lambda k, r, fn: tbl,
            run_composite=lambda tasks: {k: (True, fn()) for k, fn in tasks.items()},
        )
        with (
            mock.patch.object(caps_client, "client_for", return_value=object()),
            mock.patch.object(users, "iam_context", return_value=(status_payload, internal)),
            mock.patch.object(caps_usage, "user_rows", return_value=caps_rows),
            mock.patch.object(caps_usage, "price_map", return_value={}),
            mock.patch.object(caps_usage, "model_entries", side_effect=lambda row, *a, email=None, **kw: [dict(m, email=email, uid=uid_for(email)) for m in row["by_model"]]),
        ):
            out = users.list_users(ctx)
        by_email = {u["email"]: u for u in out["users"]}
        self.assertEqual(set(by_email.keys()), {BOB_EXT, ALICE_MIX, ALICE_LOW})
        self.assertEqual(by_email[BOB_EXT]["uid"], uid_for(bob_low))
        self.assertEqual(by_email[BOB_EXT]["iam"]["state"], "ENFORCEABLE_ALLOWED")
        self.assertEqual(by_email[ALICE_MIX]["iam"]["state"], "BLOCKED_BY_ADMIN")
        self.assertEqual(by_email[ALICE_MIX]["models"], [])  # ALICE_LOW's Caps row must NOT leak onto ALICE_MIX
        self.assertEqual(by_email[ALICE_LOW]["models"], ["gemini-helium"])
        self.assertEqual(by_email[ALICE_LOW]["uid"], caps_governance.uid_for_principal(ALICE_LOW, ALICE_LOW, colliding=True))
        # userModels sorted after mutating email/uid (0.01 cost, 100 tok Bob before 70 tok Alice_low)
        self.assertEqual([m["email"] for m in out["userModels"]], [BOB_EXT, ALICE_LOW])
        self.assertEqual(out["kpis"]["activeUsers"], 3)

    def test_detail_part_core_hinted_matches_both_mixed_bq_only_and_lowercase_wif(self):
        bob_low = identity.person_key(BOB_EXT)
        alice_low_key = identity.person_key(ALICE_LOW)
        rng = timeutil.DateRange(dt.date(2026, 12, 27), dt.date(2026, 12, 28), "day", "UTC")
        for hint, uid, expected_canon, table_users, table_raw in (
            (BOB_EXT, uid_for(bob_low), BOB_EXT, {bob_low: {}}, {bob_low: BOB_EXT}),
            (alice_low_key, uid_for(alice_low_key), ALICE_LOW, {alice_low_key: {}}, {alice_low_key: ALICE_LOW}),
        ):
            ctx = SimpleNamespace(
                range=rng,
                params={"uid": uid, "email": hint, "part": "core"},
                identity=SimpleNamespace(can_write=True),
                settings={"modules": {"antigravity": False}, "governance": {}},
                app=SimpleNamespace(settings=None),
                memo=lambda k, r, fn, tu=table_users, tr=table_raw: {"users": tu, "rawPrincipals": tr},
                run_composite=lambda tasks: {k: (True, fn()) for k, fn in tasks.items()},
                audit_source=lambda *a, **kw: None,
            )
            with (
                mock.patch.object(caps_client, "client_for", return_value=None),
                mock.patch.object(users, "_agent_platform_models", return_value=[]),
                mock.patch.object(users, "iam_context", return_value=(None, None)),
            ):
                res = users.detail(ctx)
            self.assertEqual(res["user"]["email"], expected_canon)

    def test_app_route_cache_bypasses_shared_uid_wif_hint(self):
        import tempfile
        import os
        from controlplane import app as app_module, security
        prev_secret = getattr(security, "_UID_SECRET", None)
        self.addCleanup(lambda: security.set_uid_secret(prev_secret))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("workspace:\n  project_id: demo-project\nsecurity:\n  auth_mode: local\nstorage:\n  backend: memory\n")
            a = app_module.App(environ={"CONFIG_PATH": cfg, "SESSION_SECRET": "s" * 48})
            calls = []
            shared_uid = security.uid_for(ALICE_LOW)

            def _fake_detail(ctx):
                calls.append(ctx.params.get("email"))
                return {"user": {"uid": shared_uid, "email": ctx.params.get("email")}}

            with (
                mock.patch.object(users, "detail", side_effect=_fake_detail),
                mock.patch.dict(a.router.routes, {("GET", "/api/v1/users/detail"): (_fake_detail, a.router.routes[("GET", "/api/v1/users/detail")][1])}),
            ):
                # Trigger two admin GET requests with same shared UID but distinct WIF case hints.
                import urllib.parse
                import http.client
                import threading
                handler_cls = type("_TestWifHandler", (app_module.ControlPlaneHandler,), {"app": a})
                srv = app_module._AppServer(("127.0.0.1", 0), handler_cls, a)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    port = srv.server_address[1]
                    admin_ident = security.Identity("admin@example.com", "admin", "local", "user:admin")
                    with mock.patch.object(app_module, "authenticate", return_value=admin_ident):
                        for hint in (ALICE_MIX, ALICE_LOW):
                            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                            qs = urllib.parse.urlencode({"uid": shared_uid, "email": hint, "part": "core"})
                            conn.request("GET", f"/api/v1/users/detail?{qs}")
                            resp = conn.getresponse()
                            body = resp.read().decode("utf-8")
                            conn.close()
                            self.assertEqual(resp.status, 200, body)
                            self.assertIn(hint, body)
                        # Whitespace-padded email hint must also bypass cache (no poisoning under shared UID).
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        qs = urllib.parse.urlencode({"uid": shared_uid, "email": f"  {ALICE_MIX}  ", "part": "core"})
                        conn.request("GET", f"/api/v1/users/detail?{qs}")
                        resp = conn.getresponse()
                        body = resp.read().decode("utf-8")
                        conn.close()
                        self.assertEqual(resp.status, 200, body)
                finally:
                    srv.shutdown()
                    srv.server_close()
            self.assertEqual(calls, [ALICE_MIX, ALICE_LOW, f"  {ALICE_MIX}  "])

    def test_eligible_users_merges_license_and_iam_for_wif_and_handles_lossy_license(self):
        from controlplane.services import gemini_enterprise
        bob_low = identity.person_key(BOB_EXT)
        alice_low_key = identity.person_key(ALICE_LOW)
        ctx = SimpleNamespace(
            settings={"governance": {"antigravity": {}}},
            all_projects=["p1"],
            projects=["p1"],
            project="p1",
            app=SimpleNamespace(cache=None),
        )
        cfg = SimpleNamespace(
            replaceable_roles=("roles/aiplatform.user",),
            all_extra_access_roles=(),
            access_role="roles/aiplatform.user",
        )
        # 1) Lossy license-only (no raw_principals) + IAM binding for BOB_EXT -> merged, no wipeout.
        lossy_lic = SimpleNamespace(ok=True, people={bob_low: [{"tier": "SUBSCRIPTION_TIER_ENTERPRISE", "project": "p-lic"}]})
        pol = {"bindings": [{"role": "roles/aiplatform.user", "members": [BOB_EXT]}]}
        with (
            mock.patch.object(caps_governance, "_gcp_eligible_ready", return_value=True),
            mock.patch.object(caps_governance._base, "rest_fanout_projects", return_value=(["p1"], 1, False)),
            mock.patch.object(caps_governance, "cached_project_iam_policy", return_value=pol),
            mock.patch.object(gemini_enterprise, "license_index", return_value=lossy_lic),
            mock.patch("controlplane.services.org_model.load", return_value=None),
        ):
            elig_merged = caps_governance.eligible_users(ctx, cfg=cfg)
        self.assertEqual(elig_merged["people"][bob_low]["licensed"], True)
        self.assertEqual(elig_merged["people"][bob_low]["tiers"], ["SUBSCRIPTION_TIER_ENTERPRISE"])
        self.assertEqual(elig_merged["people"][bob_low]["projects"], ["p-lic", "p1"])
        self.assertEqual(elig_merged["people"][bob_low]["sources"], ["iam", "license"])
        self.assertEqual(elig_merged["rawPrincipals"][bob_low], BOB_EXT)
        self.assertEqual(elig_merged["lossyPrincipals"], [])

        # 2) Lossy license-only (no IAM) -> no false collision with Caps BOB_EXT and principal_known=True.
        with (
            mock.patch.object(caps_governance, "_gcp_eligible_ready", return_value=True),
            mock.patch.object(caps_governance._base, "rest_fanout_projects", return_value=(["p1"], 1, False)),
            mock.patch.object(caps_governance, "cached_project_iam_policy", return_value={"bindings": []}),
            mock.patch.object(gemini_enterprise, "license_index", return_value=lossy_lic),
            mock.patch("controlplane.services.org_model.load", return_value=None),
        ):
            elig_lossy = caps_governance.eligible_users(ctx, cfg=cfg)
        self.assertNotIn(bob_low, elig_lossy["rawPrincipals"])
        self.assertEqual(elig_lossy["lossyPrincipals"], [bob_low])
        rp = {}
        col = caps_governance._collect_wif_collisions(
            rp,
            rows={bob_low: {"raw_principal": BOB_EXT}},
            eligible_people=elig_lossy["people"],
            eligible_raw=elig_lossy["rawPrincipals"],
            eligible_lossy=elig_lossy["lossyPrincipals"],
        )
        self.assertEqual(col, set())
        self.assertEqual(rp[bob_low], BOB_EXT)
        with mock.patch.object(caps_governance, "eligible_users", return_value=elig_lossy):
            self.assertTrue(caps_governance.principal_known(ctx, BOB_EXT))

        # 3) Real build_license_index preserves exact WIF casing and keeps colliding tiers separate.
        built = gemini_enterprise.build_license_index(
            {
                ("configs", "p1", "global"): (True, ([{"name": "projects/p1/locations/global/licenseConfigs/c1", "subscriptionTier": "ENTERPRISE"},
                                                     {"name": "projects/p1/locations/global/licenseConfigs/c2", "subscriptionTier": "STANDARD"}], False)),
                ("users", "p1", "global"): (True, ([
                    {"licenseAssignmentState": "ASSIGNED", "userPrincipal": BOB_EXT, "licenseConfig": "projects/p1/locations/global/licenseConfigs/c1"},
                    {"licenseAssignmentState": "ASSIGNED", "userPrincipal": ALICE_MIX, "licenseConfig": "projects/p1/locations/global/licenseConfigs/c1"},
                    {"licenseAssignmentState": "ASSIGNED", "userPrincipal": ALICE_LOW, "licenseConfig": "projects/p1/locations/global/licenseConfigs/c2"},
                ], False)),
            },
            ["p1"], ["global"],
        )
        self.assertEqual(built.raw_principals[bob_low], BOB_EXT)
        self.assertIsNone(built.raw_principals[alice_low_key])
        self.assertEqual([e["tier"] for e in built.wif_entries[ALICE_MIX]], ["ENTERPRISE"])
        self.assertEqual([e["tier"] for e in built.wif_entries[ALICE_LOW]], ["STANDARD"])

    def test_user_action_strips_wif_email_and_refuses_canonical_case_rewrite(self):
        from controlplane.httpkit import ApiError
        bob_low = identity.person_key(BOB_EXT)
        bob_uid = uid_for(bob_low)
        called = []

        class _FakeFw:
            def __init__(self, *a, **kw):
                pass
            def call(self, method, path, target, *a, **kw):
                called.append((method, target))
            def audit(self, *a, **kw):
                return True

        # Whitespace-padded mixed-case WIF keeps exact casing (not lowercased).
        ctx_pad = SimpleNamespace(
            body={"uid": bob_uid, "action": "disallow", "email": f"  {BOB_EXT}  "},
            identity=SimpleNamespace(email="admin@example.com", can_write=True),
            settings={"security": {"admins": []}},
            app=SimpleNamespace(settings=None),
        )
        single_ok = {"state": caps_governance.EA, "backend": "caps_api", "row": {}, "periodEnd": None}
        with (
            mock.patch.object(caps_governance, "_require_single_user_state", return_value=single_ok),
            mock.patch.object(caps_governance, "Forwarder", _FakeFw),
            mock.patch.object(caps_governance, "_mirror_put"),
            mock.patch.object(caps_governance, "after_write"),
        ):
            res = caps_governance.user_action(ctx_pad)
        self.assertEqual(res["email"], BOB_EXT)
        self.assertTrue(all(t == BOB_EXT for _, t in called))

        # Bare shared uid_for + canonical ALICE_LOW must NOT rewrite to ALICE_MIX on legacy row mismatch.
        alice_low_key = identity.person_key(ALICE_LOW)
        ctx_mismatch = SimpleNamespace(
            body={"uid": uid_for(alice_low_key), "action": "disallow", "email": ALICE_LOW},
            identity=SimpleNamespace(email="admin@example.com", can_write=True),
            settings={"security": {"admins": []}},
            app=SimpleNamespace(settings=None),
        )
        single_wrong = {"state": caps_governance.EA, "backend": "caps_api", "row": {"raw_principal": ALICE_MIX}, "periodEnd": None}
        payload = {"users": [
            {"uid": caps_governance.uid_for_principal(ALICE_MIX, ALICE_MIX, colliding=True), "email": ALICE_MIX, "state": caps_governance.EA},
            {"uid": caps_governance.uid_for_principal(ALICE_LOW, ALICE_LOW, colliding=True), "email": ALICE_LOW, "state": caps_governance.EA},
        ]}
        internal = {"backend": "caps_api", "rawPrincipals": {alice_low_key: None}, "collidingWif": {alice_low_key}}
        with (
            mock.patch.object(caps_governance, "_require_single_user_state", return_value=single_wrong),
            mock.patch.object(caps_governance, "_require_status", return_value=(payload, internal)) as mock_rs,
        ):
            with self.assertRaises(ApiError) as cm:
                caps_governance.user_action(ctx_mismatch)
        self.assertEqual(cm.exception.code, "not_found")
        self.assertGreaterEqual(mock_rs.call_count, 1)

    def test_frontend_js_preserves_wif_case_and_accepts_workforce_principals(self):
        import pathlib
        root = pathlib.Path(__file__).resolve().parents[2] / "src" / "web" / "assets" / "js" / "pages"
        accounts = (root / "_accounts.js").read_text(encoding="utf-8")
        self.assertIn("export function isWorkforcePrincipal(", accounts)
        self.assertIn("export function normalizePrincipal(", accounts)
        self.assertIn("export function isPrincipalIdentifier(", accounts)
        self.assertIn("principal://iam.googleapis.com/locations/global/workforcePools/", accounts)
        shared = (root / "_shared.js").read_text(encoding="utf-8")
        self.assertIn("isWorkforcePrincipal(rawEmail) || rawEmail.includes('@')", shared)
        self.assertIn("normalizePrincipal(rawEmail)", shared)
        self.assertNotIn("email.includes('@') ? email.trim().toLowerCase() : null", shared)
        users_js = (root / "users.js").read_text(encoding="utf-8")
        self.assertIn("const normEmail = (e) => normalizePrincipal(e);", users_js)
        gateway_js = (root / "gateway.js").read_text(encoding="utf-8")
        self.assertIn("r.type === 'user' || r.type === 'workforce'", gateway_js)
        agy_js = (root / "antigravity.js").read_text(encoding="utf-8")
        self.assertIn("normalizePrincipal(emailIn.value)", agy_js)
        self.assertIn("isPrincipalIdentifier(email)", agy_js)
        self.assertNotIn("u.email.toLowerCase()", agy_js)
        ov_js = (root / "overview.js").read_text(encoding="utf-8")
        self.assertIn("normalizePrincipal(u && u.email)", ov_js)
        cb_js = (root / "chargeback.js").read_text(encoding="utf-8")
        self.assertIn("normalizePrincipal(x)", cb_js)
        self.assertIn("!isWorkforcePrincipal(x)", cb_js)


if __name__ == "__main__":
    unittest.main()
