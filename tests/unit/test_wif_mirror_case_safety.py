#!/usr/bin/env python3
"""Gate-3 case-safety, rollback, legacy-upgrade, and state-machine fuzz tests for
single-store (`settings.json`) Workforce Identity Federation exception rules and
frontend WIF input hardening."""
from __future__ import annotations

import datetime as dt
import pathlib
import random
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ and tests/unit/ on sys.path)

from controlplane import identity, settings_store
from controlplane.caps_client import CapsApiError, CapsReply
from controlplane.services import caps_governance, caps_groups, caps_usage, governance

POOL = "cmz-entra-pool"
ALICE_UP = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/Alice.Kim@Example.Com"
ALICE_LO = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/alice.kim@example.com"
ALICE_ALL = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/ALICE.KIM@EXAMPLE.COM"
ALICE_LEGACY = f"principal://iam.googleapis.com/locations/global/workforcepools/{POOL}/subject/alice.kim@example.com"
BOB_EMAIL = "bob@example.com"
NOW = dt.datetime(2026, 12, 28, 6, 0, tzinfo=dt.timezone.utc)


def _make_app(credit_mode=True):
    base = support.make_settings()
    if credit_mode:
        base["governance"]["antigravity"]["cap_model"] = governance.CREDIT_MODEL
        base["governance"]["antigravity"]["credit_per_user_month"] = 10.0
        base["governance"]["antigravity"]["paid_budget_month"] = 25.0
    mgr = settings_store.SettingsManager(base, settings_store.MemoryStore())
    app = support.FakeCtx(settings=mgr.snapshot()[0]).app
    app.settings = mgr
    return app, mgr


def _ctx(app, body=None):
    ctx = support.FakeCtx(settings=app.settings.snapshot()[0], body=body or {}, role="admin")
    ctx.app = app
    return ctx


class _StubCapsClient:
    configured = True
    base_url = "https://caps.example.invalid"

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.writes = []

    def invalidate(self, _p=None):
        pass

    def run_parallel(self, tasks):
        out = {}
        for k, fn in tasks.items():
            try:
                out[k] = (True, fn())
            except Exception as exc:  # pylint: disable=broad-except
                out[k] = (False, exc)
        return out

    def get(self, path, params=None, fresh=False):
        if path == caps_governance.POLICY_PATH:
            return CapsReply({
                "period": "monthly", "enforcement_mode": "manual",
                "enforcement_backend": "iam_deny", "currency": "USD",
                "metered_surfaces": ["antigravity"],
            }, False, 0)
        if path == caps_governance.HEALTH_PATH:
            return CapsReply({"status": "ok", "version": "1.12.1", "capabilities": ["user_cap_batch"]}, False, 0)
        if path == caps_usage.PRICING_PATH:
            return CapsReply({"currency": "USD", "models": []}, False, 0)
        if path.startswith("/v1/caps/users/"):
            import urllib.parse as _up
            subj = (params or {}).get("subject") or _up.unquote(path.split("/v1/caps/users/", 1)[1].split("?", 1)[0])
            target = identity.case_safe_key(subj)
            for r in self.rows:
                if identity.case_safe_key(r.get("raw_principal") or r.get("email") or "") == target:
                    return CapsReply(dict(r), False, 0)
            raise CapsApiError(404, "not_found", "not found")
        if path == caps_governance.AUDIT_PATH:
            return CapsReply({"data": [], "has_more": False}, False, 0)
        raise CapsApiError(404, "not_found", f"unexpected path {path}")

    def get_all(self, path, params=None, **kw):
        if path == caps_governance.USERS_PATH:
            return CapsReply({
                "data": list(self.rows), "total": len(self.rows), "has_more": False,
                "window": {
                    "start": "2026-12-01T00:00:00Z", "end": "2027-01-01T00:00:00Z",
                    "next_reset": "2027-01-01T00:00:00Z",
                },
            }, False, 0)
        return CapsReply({"data": [], "has_more": False}, False, 0)

    def write_ex(self, method, path, body=None, **kw):
        self.writes.append((method, path, body))
        if path == caps_governance.USERS_BATCH_PATH:
            items = (body or {}).get("items") or []
            return {
                "object": "user_cap_batch",
                "results": [
                    {"index": i, "email": it["email"], "action": it["action"], "status": "applied", "message": "OK"}
                    for i, it in enumerate(items)
                ],
            }, "req-batch"
        return {"ok": True}, "req-ok"


class TestWifMirrorCaseSafety(unittest.TestCase):
    def test_sanitize_governance_rejects_mismatched_and_oversized_raw_principal(self):
        long_wif = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/" + ("A" * 650)
        other_wif = f"principal://iam.googleapis.com/locations/global/workforcePools/{POOL}/subject/Other.User@Example.Com"
        san = settings_store.sanitize_governance({
            "exceptions": [
                {"email": ALICE_LEGACY, "rawPrincipal": other_wif, "type": "limit", "paidBudget": 100},
                {"email": ALICE_LEGACY, "rawPrincipal": long_wif, "type": "limit", "paidBudget": 200},
                {"email": ALICE_LEGACY, "rawPrincipal": ALICE_UP, "type": "limit", "paidBudget": 300},
                {"email": ALICE_LEGACY, "rawPrincipal": ALICE_LO, "type": "limit", "paidBudget": 50},
                {"email": BOB_EMAIL, "rawPrincipal": ALICE_UP, "type": "limit", "paidBudget": 75},
            ],
        })
        excs = san["exceptions"]
        # Mismatched rawPrincipal is dropped -> legacy ALICE_LEGACY; then tagged ALICE_LO replaces untagged legacy on same dedup key.
        by_raw = {(e.get("email"), e.get("rawPrincipal")): e for e in excs}
        self.assertEqual(len(excs), 3)
        self.assertEqual(by_raw[(ALICE_LEGACY, ALICE_UP)]["paidBudget"], 300.0)
        self.assertEqual(by_raw[(ALICE_LEGACY, ALICE_LO)]["paidBudget"], 50.0)
        self.assertNotIn("rawPrincipal", by_raw[(BOB_EMAIL, None)])
        self.assertEqual(by_raw[(BOB_EMAIL, None)]["paidBudget"], 75.0)

    def test_sanitize_governance_promotes_mixed_case_email_field_without_raw_principal(self):
        san = settings_store.sanitize_governance({
            "exceptions": [{"email": ALICE_UP, "type": "limit", "creditMonth": 42.0}],
        })
        self.assertEqual(len(san["exceptions"]), 1)
        e = san["exceptions"][0]
        self.assertEqual(e["email"], ALICE_LEGACY)
        self.assertEqual(e["rawPrincipal"], ALICE_UP)
        self.assertEqual(e["creditMonth"], 42.0)

    def test_legacy_untagged_entry_never_bleeds_into_colliding_twins(self):
        app, mgr = _make_app()
        mgr.mutate_governance(
            lambda st: st["exceptions"].append({"email": ALICE_LEGACY, "type": "limit", "paidBudget": 999.0}),
            "admin@example.com",
        )
        mirror = caps_governance._mirror(_ctx(app), NOW)
        # Non-colliding: matches legacy entry
        self.assertEqual(caps_governance.mirror_lookup(mirror, ALICE_UP, colliding=False)["paidBudget"], 999.0)
        # Colliding: MUST return None (never guess which twin owned the untagged v2.13.2 record)
        self.assertIsNone(caps_governance.mirror_lookup(mirror, ALICE_UP, colliding=True))
        self.assertIsNone(caps_governance.mirror_lookup(mirror, ALICE_LO, colliding=True))

    def test_legacy_untagged_upgrades_in_place_for_single_mixed_case_wif(self):
        app, mgr = _make_app()
        mgr.mutate_governance(
            lambda st: st["exceptions"].append({"email": ALICE_LEGACY, "type": "limit", "paidBudget": 50.0}),
            "admin@example.com",
        )
        item = governance._exception_item(_ctx(app), ALICE_LEGACY, "limit", None, "Upgraded",
                                          {"paidBudget": 120.0, "creditMonth": 30.0}, raw_principal=ALICE_UP)
        caps_governance._mirror_put(_ctx(app), item, required=True)
        excs = mgr.governance_state()["exceptions"]
        self.assertEqual(len(excs), 1)
        self.assertEqual(excs[0]["rawPrincipal"], ALICE_UP)
        self.assertEqual(excs[0]["paidBudget"], 120.0)

    def test_colliding_wif_credit_terms_isolated_end_to_end_and_zero_warning(self):
        app, mgr = _make_app(credit_mode=True)
        rows = [
            {"email": identity.case_safe_key(ALICE_UP), "raw_principal": ALICE_UP, "status": "active",
             "usage": {"requests": 2, "total_tokens": 100, "estimated_cost": 5.0}, "limit": {}, "rule": None},
            {"email": identity.case_safe_key(ALICE_LO), "raw_principal": ALICE_LO, "status": "active",
             "usage": {"requests": 2, "total_tokens": 100, "estimated_cost": 5.0}, "limit": {}, "rule": None},
        ]
        app.caps_client = _StubCapsClient(rows)
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "eligible_users",
                                  return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}), \
                mock.patch.object(caps_governance.governance, "license_credits", return_value={}):
            c_up = _ctx(app, {"email": ALICE_UP, "type": "limit", "scope": "permanent",
                              "paidBudget": 200.0, "creditMonth": 40.0, "note": "Upper"})
            caps_governance.exception_save(c_up)
            self.assertFalse([w for w in c_up.warnings if w.get("code") == "wif_case_collision_credit_terms"])

            c_lo = _ctx(app, {"email": ALICE_LO, "type": "limit", "scope": "permanent",
                              "paidBudget": 5.0, "creditMonth": 2.0, "note": "Lower"})
            caps_governance.exception_save(c_lo)
            self.assertFalse([w for w in c_lo.warnings if w.get("code") == "wif_case_collision_credit_terms"])

            # Single store holds BOTH distinct tagged entries in settings.json
            excs = mgr.governance_state()["exceptions"]
            self.assertEqual(len(excs), 2)
            self.assertEqual({e["rawPrincipal"] for e in excs}, {ALICE_UP, ALICE_LO})

            # compute_status emits two distinct exception rows with separate UIDs and credit terms
            payload, internal = caps_governance.compute_status(_ctx(app), fresh=True)
            exc_rows = payload["exceptions"]
            self.assertEqual(len(exc_rows), 2)
            by_em = {e["email"]: e for e in exc_rows}
            self.assertEqual(set(by_em), {ALICE_UP, ALICE_LO})
            self.assertNotEqual(by_em[ALICE_UP]["uid"], by_em[ALICE_LO]["uid"])
            self.assertEqual((by_em[ALICE_UP]["paidBudget"], by_em[ALICE_UP]["creditMonth"]), (200.0, 40.0))
            self.assertEqual((by_em[ALICE_LO]["paidBudget"], by_em[ALICE_LO]["creditMonth"]), (5.0, 2.0))

            # Users list carries isolated exception terms and distinct credit ledgers
            u_by_em = {u["email"]: u for u in payload["users"]}
            self.assertEqual(u_by_em[ALICE_UP]["exception"]["paidBudget"], 200.0)
            self.assertEqual(u_by_em[ALICE_LO]["exception"]["paidBudget"], 5.0)
            self.assertEqual(u_by_em[ALICE_UP]["credit"]["budget"], 200.0)
            self.assertEqual(u_by_em[ALICE_LO]["credit"]["budget"], 5.0)

            # Updating Alice.Kim by colliding UID preserves alice.kim untouched and returns matching UID!
            up_uid = u_by_em[ALICE_UP]["uid"]
            saved = caps_governance.exception_save(_ctx(app, {
                "uid": up_uid, "type": "limit", "scope": "permanent",
                "paidBudget": 350.0, "creditMonth": 60.0, "note": "Upper updated",
            }))
            self.assertEqual(saved["exception"]["uid"], up_uid)
            self.assertEqual(saved["exception"]["email"], ALICE_UP)

            # Delete Alice.Kim only -> alice.kim stays intact!
            caps_governance.exception_delete(_ctx(app, {"email": ALICE_UP}))
            excs_after = mgr.governance_state()["exceptions"]
            self.assertEqual(len(excs_after), 1)
            self.assertEqual(excs_after[0]["rawPrincipal"], ALICE_LO)
            self.assertEqual(excs_after[0]["paidBudget"], 5.0)

            # Alice.Kim MUST NOT inherit alice.kim's remaining rule in single_user_iam or mirror_lookup!
            m_after = caps_governance._mirror(_ctx(app), NOW)
            self.assertIsNone(caps_governance.mirror_lookup(m_after, ALICE_UP))
            self.assertEqual(caps_governance.mirror_lookup(m_after, ALICE_LO)["paidBudget"], 5.0)

    def test_mirror_only_colliding_credit_rules_with_zero_caps_rows(self):
        app, _ = _make_app(credit_mode=True)
        app.caps_client = _StubCapsClient([])
        caps_governance._mirror_put(_ctx(app), governance._exception_item(
            _ctx(app), ALICE_LEGACY, "limit", None, "U", {"paidBudget": 111.0}, raw_principal=ALICE_UP), required=True)
        caps_governance._mirror_put(_ctx(app), governance._exception_item(
            _ctx(app), ALICE_LEGACY, "limit", None, "L", {"paidBudget": 222.0}, raw_principal=ALICE_LO), required=True)
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW), \
                mock.patch.object(caps_governance, "eligible_users",
                                  return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}), \
                mock.patch.object(caps_governance.governance, "license_credits", return_value={}):
            payload, internal = caps_governance.compute_status(_ctx(app), fresh=True)
        self.assertIn(ALICE_LEGACY, internal["collidingWif"])
        by_em = {e["email"]: e for e in payload["exceptions"]}
        self.assertEqual(set(by_em), {ALICE_UP, ALICE_LO})
        self.assertEqual(by_em[ALICE_UP]["paidBudget"], 111.0)
        self.assertEqual(by_em[ALICE_LO]["paidBudget"], 222.0)

    def test_single_user_iam_canonical_uri_never_bleeds_across_case_twins(self):
        app, _ = _make_app(credit_mode=False)
        caps_governance._mirror_put(_ctx(app), governance._exception_item(
            _ctx(app), ALICE_LEGACY, "limit", None, "UpperOnly", {"paidBudget": 88.0}, raw_principal=ALICE_UP), required=True)
        app.caps_client = _StubCapsClient([
            {"email": identity.case_safe_key(ALICE_UP), "raw_principal": ALICE_UP, "status": "active", "usage": {}, "limit": {}, "rule": None},
            {"email": identity.case_safe_key(ALICE_LO), "raw_principal": ALICE_LO, "status": "active", "usage": {}, "limit": {}, "rule": None},
        ])
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW):
            res_lo = caps_governance.single_user_iam(_ctx(app), ALICE_LO, fresh=True)
            res_up = caps_governance.single_user_iam(_ctx(app), ALICE_UP, fresh=True)
        self.assertIsNone(res_lo["iamState"].get("exception"))
        self.assertEqual(res_up["iamState"]["exception"]["paidBudget"], 88.0)

    def test_exception_save_by_uid_uses_colliding_twin_stored_rule(self):
        app, _ = _make_app(credit_mode=False)
        rows = [
            {"email": identity.case_safe_key(ALICE_UP), "raw_principal": ALICE_UP, "status": "active",
             "usage": {}, "limit": {}, "rule": {"type": "limit", "token_cap": 111, "note": "Upper rule"}},
            {"email": identity.case_safe_key(ALICE_LO), "raw_principal": ALICE_LO, "status": "active",
             "usage": {}, "limit": {}, "rule": {"type": "limit", "token_cap": 222, "note": "Lower rule"}},
        ]
        client = _StubCapsClient(rows)
        app.caps_client = client
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "eligible_users",
                                  return_value={"people": {}, "iamGroups": [], "orgUnits": {}, "sourcesChecked": {}}), \
                mock.patch.object(caps_governance, "project_coverage", return_value=None), \
                mock.patch.object(caps_groups, "groups_snapshot",
                                  return_value={"mode": "caps_api", "groups": [], "byId": {}, "memberGroups": {},
                                                "rawPrincipals": {}, "readable": True}):
            payload, _ = caps_governance.compute_status(_ctx(app), fresh=True)
            lo_uid = next(u["uid"] for u in payload["users"] if u["email"] == ALICE_LO)
            caps_governance.exception_save(_ctx(app, {
                "uid": lo_uid, "type": "limit", "scope": "permanent", "costCap": 15.0,
            }))
        put_calls = [(p, b) for m, p, b in client.writes if m == "PUT" and "/v1/caps/users/" in p]
        self.assertEqual(len(put_calls), 1)
        # Carried over token_cap=222 from ALICE_LO, NOT 111 from ALICE_UP!
        self.assertEqual(put_calls[0][1]["token_cap"], 222)
        self.assertEqual(put_calls[0][1]["cost_cap"], 15.0)
        self.assertEqual(put_calls[0][1]["note"], "Lower rule")

    def test_explicit_canonical_wif_not_rewritten_by_legacy_caps_row(self):
        app, mgr = _make_app(credit_mode=True)
        # Legacy case-insensitive Caps API returns ALICE_UP even when queried for ALICE_LO.
        class _LegacyCaps(_StubCapsClient):
            def get(self, path, params=None, fresh=False):
                if path.startswith("/v1/caps/users/"):
                    return CapsReply({"email": ALICE_LEGACY, "raw_principal": ALICE_UP, "status": "active",
                                      "usage": {}, "limit": {}, "rule": None}, False, 0)
                return super().get(path, params, fresh=fresh)
        app.caps_client = _LegacyCaps()
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True):
            caps_governance.exception_save(_ctx(app, {
                "email": ALICE_LO, "type": "limit", "scope": "permanent", "paidBudget": 12.0,
            }))
        excs = mgr.governance_state()["exceptions"]
        self.assertEqual(len(excs), 1)
        self.assertEqual(excs[0]["rawPrincipal"], ALICE_LO)

    def test_state_machine_fuzz_500_steps_exact_isolation(self):
        rng = random.Random(20261228)
        app, mgr = _make_app()
        principals = [ALICE_UP, ALICE_LO, ALICE_ALL, BOB_EMAIL]
        model = {}  # exact canonical -> (type, paidBudget, creditMonth)
        kinds = ("limit", "block", "allow")
        for step in range(500):
            op = rng.choice(("put", "put", "remove", "remove_kind", "batch", "sanitize"))
            if op == "put":
                p = rng.choice(principals)
                k = rng.choice(kinds)
                pb = float(rng.randint(0, 500)) if k == "limit" else None
                cm = float(rng.randint(0, 100)) if k == "limit" else None
                item = governance._exception_item(
                    _ctx(app), caps_governance.principal_key(p), k, None, f"s{step}",
                    {"paidBudget": pb, "creditMonth": cm} if k == "limit" else None,
                    raw_principal=(p if identity.is_workforce_key(p) else None),
                )
                caps_governance._mirror_put(_ctx(app), item, required=True)
                model[p] = (k, pb, cm)
            elif op == "remove":
                p = rng.choice(principals)
                caps_governance._mirror_remove(_ctx(app), p)
                model.pop(p, None)
            elif op == "remove_kind":
                p = rng.choice(principals)
                k = rng.choice(kinds)
                caps_governance._mirror_remove(_ctx(app), p, k)
                if model.get(p, (None,))[0] == k:
                    model.pop(p, None)
            elif op == "batch":
                puts, removes = [], []
                for p in rng.sample(principals, k=rng.randint(1, 3)):
                    if rng.random() < 0.5:
                        k = rng.choice(kinds)
                        pb = float(rng.randint(1, 200)) if k == "limit" else None
                        cm = float(rng.randint(1, 50)) if k == "limit" else None
                        puts.append(governance._exception_item(
                            _ctx(app), caps_governance.principal_key(p), k, None, f"b{step}",
                            {"paidBudget": pb, "creditMonth": cm} if k == "limit" else None,
                            raw_principal=(p if identity.is_workforce_key(p) else None),
                        ))
                        model[p] = (k, pb, cm)
                    else:
                        removes.append((p, None))
                        model.pop(p, None)
                caps_governance._mirror_batch(_ctx(app), puts=puts, removes=removes, required=True)
            else:
                mgr.mutate_governance(lambda st: st.update(settings_store.sanitize_governance(st)), "admin@example.com")

            # Check invariants after every single step
            excs = mgr.governance_state()["exceptions"]
            self.assertEqual(len(excs), len(model), f"step={step} op={op} len mismatch: {excs} vs {model}")
            keys = [governance.exception_key(e) for e in excs]
            self.assertEqual(len(keys), len(set(keys)), f"step={step} duplicate keys: {keys}")
            mirror = caps_governance._mirror(_ctx(app), NOW)
            for p in principals:
                got = caps_governance.mirror_lookup(mirror, p, colliding=identity.is_workforce_key(p))
                want = model.get(p)
                if want is None:
                    self.assertIsNone(got, f"step={step} unexpected bleed for {p}: {got}")
                else:
                    self.assertIsNotNone(got, f"step={step} missing {p}")
                    self.assertEqual((got["type"], got.get("paidBudget"), got.get("creditMonth")), want)

    def test_frontend_wif_input_hardening(self):
        root = pathlib.Path(__file__).resolve().parents[2] / "src" / "web" / "assets" / "js" / "pages"
        cb = (root / "chargeback.js").read_text(encoding="utf-8")
        agy = (root / "antigravity.js").read_text(encoding="utf-8")
        wtu = (root / "wtu.js").read_text(encoding="utf-8")
        self.assertIn("maxlength: 2000", cb)
        self.assertNotIn("maxlength: 254", cb)
        self.assertIn("type: 'text', placeholder: 'name@example.com', attrs: { 'aria-label': t('Email'), autocomplete: 'off', spellcheck: 'false', autocapitalize: 'none', maxlength: 700 }", agy)
        self.assertIn("if (isAccountEmail(target))", agy)
        self.assertIn("existing || { email: target, exception: null, estimatedCost: null }", agy)
        self.assertIn("type: 'text', placeholder: 'name@example.com', attrs: { 'aria-label': t('Email'), autocomplete: 'off', spellcheck: 'false', autocapitalize: 'none', maxlength: 700 }", wtu)
        self.assertNotIn("type: 'email'", agy)
        self.assertNotIn("type: 'email'", wtu)
        self.assertIn("[normalizePrincipal(u && u.email) || u.email, u.unmeteredRequests]", agy)
        self.assertFalse(identity.is_workforce_key(ALICE_UP + "\n"))

    def test_gate2_regressions_exception_delete_save_single_user_and_stage2(self):
        app, mgr = _make_app(credit_mode=True)
        # P1-1: Legacy case-insensitive Caps API returns ALICE_UP (with token_cap=999, note="UpperSecret") when queried for ALICE_LO.
        class _LegacyWrongTwin(_StubCapsClient):
            def get(self, path, params=None, fresh=False):
                if path.startswith("/v1/caps/users/"):
                    return CapsReply({"email": ALICE_LEGACY, "raw_principal": ALICE_UP, "status": "active",
                                      "usage": {}, "limit": {}, "rule": {"type": "limit", "token_cap": 999, "note": "UpperSecret"}}, False, 0)
                return super().get(path, params, fresh=fresh)

        client = _LegacyWrongTwin()
        app.caps_client = client
        # Save ALICE_LO with costCap=10 -> must NOT carry over token_cap=999 or note="UpperSecret" from ALICE_UP!
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True):
            saved = caps_governance.exception_save(_ctx(app, {
                "email": ALICE_LO, "type": "limit", "scope": "permanent", "costCap": 10.0, "paidBudget": 20.0,
            }))
        put_body = next(b for m, p, b in client.writes if m == "PUT" and "/v1/caps/users/" in p)
        self.assertNotIn("token_cap", put_body)
        self.assertNotEqual(put_body.get("note"), "UpperSecret")
        # P1-4: Returned uid is the colliding UID (distinct from non-colliding uid_for)
        self.assertEqual(saved["exception"]["uid"], caps_governance.uid_for_principal(ALICE_LEGACY, ALICE_LO, colliding=True))

        # P2-2: single_user_iam with explicit canonical ALICE_LO against mismatched ALICE_UP returns None (falls back)
        app2, _ = _make_app(credit_mode=False)
        app2.caps_client = client
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW):
            self.assertIsNone(caps_governance.single_user_iam(_ctx(app2), ALICE_LO, fresh=True))

        # P1-1: exception_delete by colliding UID must NOT rewrite ALICE_LO -> ALICE_UP or delete ALICE_UP!
        # With costCap set and legacy Caps API returning mismatched ALICE_UP, exception_delete fails closed (404)
        # rather than touching ALICE_UP; with a credit-only rule on ALICE_LO, it removes ALICE_LO's rule only.
        lo_uid = caps_governance.uid_for_principal(ALICE_LEGACY, ALICE_LO, colliding=True)
        fake_payload = {"users": [{"uid": lo_uid, "email": ALICE_LO, "state": caps_governance.EA}]}
        fake_internal = {"rawPrincipals": {ALICE_LEGACY: None}, "collidingWif": {ALICE_LEGACY}}
        with mock.patch.object(caps_governance.governance, "utcnow", return_value=NOW), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "_require_status", return_value=(fake_payload, fake_internal)):
            with self.assertRaises(caps_governance.ApiError):
                caps_governance.exception_delete(_ctx(app, {"uid": lo_uid}))
            # Replace with credit-only limit on ALICE_LO and a separate rule on ALICE_UP
            caps_governance._mirror_put(_ctx(app), governance._exception_item(
                _ctx(app), ALICE_LEGACY, "limit", None, "lo-credit", {"paidBudget": 20.0}, raw_principal=ALICE_LO), required=True)
            caps_governance._mirror_put(_ctx(app), governance._exception_item(
                _ctx(app), ALICE_LEGACY, "limit", None, "up-credit", {"paidBudget": 99.0}, raw_principal=ALICE_UP), required=True)
            del_res = caps_governance.exception_delete(_ctx(app, {"uid": lo_uid}))
        self.assertEqual(del_res["email"], ALICE_LO)
        rem_up = mgr.governance_state()["exceptions"]
        self.assertEqual(len(rem_up), 1)
        self.assertEqual(rem_up[0]["rawPrincipal"], ALICE_UP)

        # P2-1: Removing tagged ALICE_UP must NOT delete a coexisting untagged legacy entry in stage 2
        app3, mgr3 = _make_app()
        mgr3.mutate_governance(lambda st: st["exceptions"].extend([
            {"email": ALICE_LEGACY, "rawPrincipal": ALICE_UP, "type": "limit", "paidBudget": 100.0},
            {"email": ALICE_LEGACY, "type": "limit", "paidBudget": 50.0},
        ]), "admin@example.com")
        caps_governance._mirror_remove(_ctx(app3), ALICE_UP)
        rem = mgr3.governance_state()["exceptions"]
        self.assertEqual(len(rem), 1)
        self.assertNotIn("rawPrincipal", rem[0])
        self.assertEqual(rem[0]["paidBudget"], 50.0)

    def test_gate2_p1_2_3_bulk_user_action_seeds_colliding_wif_and_uses_exact_rows(self):
        app, _ = _make_app(credit_mode=False)
        client = _StubCapsClient([])
        app.caps_client = client
        # Only ALICE_UP is passed in emails, while internal["collidingWif"] marks ALICE_LEGACY colliding!
        row_up = {"email": identity.case_safe_key(ALICE_UP), "raw_principal": ALICE_UP, "status": "blocked",
                  "block_source": "manual", "usage": {"requests": 5, "total_tokens": 500},
                  "rule": {"type": "block", "note": "manual"}}
        fake_internal = {
            "readable": True, "mode": "manual", "nextReset": None, "periodEnd": None,
            "rawPrincipals": {ALICE_LEGACY: None}, "collidingWif": {ALICE_LEGACY},
            "capsRows": {ALICE_UP: row_up}, "capsServiceRows": {},
        }
        # Only ALICE_UP is in blocked group; ALICE_LO is NOT.
        fake_snap = {
            "readable": True,
            "byId": {"g1": {"id": "g1", "block": {"reason": "blocked group"}, "capRule": None}},
            "memberGroups": {ALICE_UP: [{"id": "g1"}], ALICE_LO: []},
            "rawPrincipals": {ALICE_UP: ALICE_UP, ALICE_LO: ALICE_LO},
        }
        with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fake_internal)), \
                mock.patch.object(caps_groups, "groups_snapshot", return_value=fake_snap), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "after_write"):
            out = caps_groups.bulk_user_action(_ctx(app, {"action": "clear_rule", "emails": [ALICE_UP]}))
        self.assertEqual(out["results"][0]["status"], "applied")
        self.assertEqual(out["results"][0]["uid"], caps_governance.uid_for_principal(ALICE_LEGACY, ALICE_UP, colliding=True))
        batch_body = next(b for m, p, b in client.writes if p == caps_governance.USERS_BATCH_PATH)
        # Because row_up was found via colliding key and had block_source=manual, action MUST be clear_rule (not delete_cap)!
        self.assertEqual(batch_body["items"][0]["action"], "clear_rule")

        # Also verify _over_without_rule BULK_WOULD_SUSPEND branch for rule.type="allow":
        # ALICE_UP is in blocked group g1 -> skipped (BULK_WOULD_SUSPEND); ALICE_LO is NOT -> allowed to clear!
        allow_up = {"email": identity.case_safe_key(ALICE_UP), "raw_principal": ALICE_UP, "status": "active",
                    "usage": {"requests": 0, "total_tokens": 0}, "rule": {"type": "allow", "note": "exempt"}}
        allow_lo = {"email": identity.case_safe_key(ALICE_LO), "raw_principal": ALICE_LO, "status": "active",
                    "usage": {"requests": 0, "total_tokens": 0}, "rule": {"type": "allow", "note": "exempt"}}
        fi2 = dict(fake_internal, capsRows={ALICE_UP: allow_up, ALICE_LO: allow_lo})
        client2 = _StubCapsClient([])
        app.caps_client = client2
        with mock.patch.object(caps_governance, "_require_status", return_value=({"users": [], "exceptions": []}, fi2)), \
                mock.patch.object(caps_groups, "groups_snapshot", return_value=fake_snap), \
                mock.patch.object(caps_groups.caps_identity, "features",
                                  return_value={"known": True, "capabilities": {caps_groups.caps_identity.POLICY_PREVIEW}}), \
                mock.patch.object(caps_governance.governance, "write_audit", return_value=True), \
                mock.patch.object(caps_governance, "after_write"):
            out2 = caps_groups.bulk_user_action(_ctx(app, {"action": "clear_rule", "emails": [ALICE_UP, ALICE_LO]}))
        by_em2 = {r["email"]: r for r in out2["results"]}
        self.assertEqual(by_em2[ALICE_UP]["status"], "skipped")
        self.assertEqual(by_em2[ALICE_UP]["message"], caps_groups.BULK_WOULD_SUSPEND)
        self.assertEqual(by_em2[ALICE_LO]["status"], "applied")


if __name__ == "__main__":
    unittest.main()
