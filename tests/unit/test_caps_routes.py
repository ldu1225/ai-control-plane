"""Read-path cutover to the Caps API (S2): each switched route returns the same keys and value types the pages read
as its local path, using the offline fake Caps API. Also covers uid recomputation, field renames, surface ids,
time-zone re-bucketing, costBasis, degraded mode and Caps call fan-out."""

import datetime as dt
import unittest
from unittest import mock

import support
from fake_caps_api import API_KEY, FakeCapsState, fact, start_fake_caps

from controlplane import timeutil
from controlplane.caps_client import CapsClient
from controlplane.security import uid_for
from controlplane.services import caps_usage, governance, models, overview, pricing_sync, users

ALICE = "alice@example.com"
BOB = "bob@example.com"


def rng_for(tz="UTC", start="2026-11-01", end="2026-11-07"):
    return timeutil.parse_range({"start": start, "end": end}, tz, 14)


# ---------------------------------------------------------------------------------------------------------------
# Shape comparison: every key the local path returns must exist in the Caps path with a compatible value type
# (None is compatible with anything: both paths return null when a source is missing). Extra keys are allowed.
# ---------------------------------------------------------------------------------------------------------------

def _kind(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        return "dict"
    if isinstance(value, (list, tuple)):
        return "list"
    return type(value).__name__


def assert_same_shape(test, local, caps, path="$"):
    lk, ck = _kind(local), _kind(caps)
    if lk is None or ck is None:
        return
    test.assertEqual(lk, ck, "type differs at %s: local %s, caps %s" % (path, lk, ck))
    if lk == "dict":
        missing = sorted(set(local) - set(caps))
        test.assertEqual(missing, [], "keys missing in the Caps path at %s" % path)
        for key in local:
            assert_same_shape(test, local[key], caps[key], "%s.%s" % (path, key))
    elif lk == "list" and local and caps:
        for i, item in enumerate(caps):
            assert_same_shape(test, local[0], item, "%s[%d]" % (path, i))


class CapsRouteBase(unittest.TestCase):
    TZ = "UTC"

    def setUp(self):
        self.server, self.state, self.base = start_fake_caps(FakeCapsState())
        self.state.timezone = self.TZ
        self.client = CapsClient(self.base, API_KEY, environ={}, sleep=lambda s: None)
        self.seed()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def seed(self):
        a = self.state.atoms
        a.append(fact(ALICE, "antigravity", "gemini-3.8-flash", "2026-11-03T05:00:00Z", requests=3,
                      input_tokens=1000, output_tokens=200, cached_tokens=400, client="antigravity_cli"))
        a.append(fact(ALICE, "antigravity", "claude-sonnet-5-5", "2026-11-04T02:00:00Z", requests=1,
                      input_tokens=500, output_tokens=100, client="antigravity_ide"))
        a.append(fact(ALICE, "gemini_platform", "gemini-3.8-pro", "2026-11-05T09:00:00Z", requests=2,
                      input_tokens=300, output_tokens=60))
        a.append(fact(BOB, "antigravity", "gemini-3.8-flash", "2026-11-06T10:00:00Z", requests=5,
                      input_tokens=2000, output_tokens=500, client="antigravity_cli"))

    def settings(self, **modules):
        mods = {m: False for m in support.config.MODULE_IDS}
        mods.update({"users": True, "antigravity": True, "model_usage": True, "overview": True, "finops": True})
        mods.update(modules)
        settings = support.make_settings()
        settings["workspace"]["timezone"] = self.TZ
        settings["modules"].update(mods)
        return settings

    def ctx(self, caps=True, params=None, rng=None, **modules):
        ctx = support.FakeCtx(settings=self.settings(**modules), params=params or {})
        if caps:
            ctx.app.caps_client = self.client
        ctx.range = rng or rng_for(self.TZ)
        return ctx


def local_usage(email_filter=None, rng=None):
    """The local governance.antigravity_usage answer for the seeded data (what the sink would give)."""
    usage = governance.Usage("bigquery")
    usage.ok = True
    rows = [(ALICE, "gemini-3.8-flash", 3, 1200, 1000, 200, 400, "antigravity_cli", dt.date(2026, 11, 3)),
            (ALICE, "claude-sonnet-5-5", 1, 600, 500, 100, 0, "antigravity_ide", dt.date(2026, 11, 4)),
            (BOB, "gemini-3.8-flash", 5, 2500, 2000, 500, 0, "antigravity_cli", dt.date(2026, 11, 6))]
    for email, model, req, tok, prompt, cand, cached, client, day in rows:
        if email_filter and email != email_filter:
            continue
        rec = usage.user(email)
        rec["requests"] += req
        rec["tokens"] += tok
        rec["last"] = dt.datetime(2026, 11, 6, tzinfo=dt.timezone.utc)
        governance.Usage.add_model(rec, model, req, tok, prompt, cand, cached)
        agg = usage.by_model.setdefault(model, {"requests": 0, "tokens": 0, "promptTokens": 0, "candidateTokens": 0,
                                                "cachedTokens": 0})
        agg["requests"] += req
        agg["tokens"] += tok
        agg["promptTokens"] += prompt
        agg["candidateTokens"] += cand
        agg["cachedTokens"] += cached
        c = usage.by_client.setdefault(client, {"requests": 0, "tokens": 0})
        c["requests"] += req
        c["tokens"] += tok
        usage.daily[(email, day)] = (req, tok)
    return usage


PRICING = governance.Pricing(currency="USD", models=(("gemini-3.8-flash", 0.3, 2.5), ("claude-sonnet-5-5", 3.0, 15.0)),
                             source="manual")
AP_ROWS = [{"email": ALICE, "model": "gemini-3.8-pro", "requests": 2, "lastUsed": "2026-11-05T09:00:00Z"}]


def local_patches():
    return [mock.patch.object(governance, "antigravity_usage",
                              side_effect=lambda ctx, start, end, email=None, rng=None, fresh=False:
                              local_usage(email, rng)),
            mock.patch.object(users, "_agent_platform_models",
                              side_effect=lambda ctx, rng, email=None: [r for r in AP_ROWS
                                                                        if email in (None, r["email"])]),
            mock.patch.object(users, "_user_pricing", return_value=PRICING),
            mock.patch.object(users, "iam_context", return_value=(None, None))]


class _Patched:
    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def run_local(fn, ctx):
    with _Patched(local_patches()):
        return fn(ctx)


def run_caps(fn, ctx):
    # The local Antigravity reader must not be used on the Caps path.
    with _Patched([mock.patch.object(governance, "antigravity_usage", side_effect=AssertionError("local read")),
                   mock.patch.object(users, "_agent_platform_models", side_effect=AssertionError("local read")),
                   mock.patch.object(users, "_user_pricing", side_effect=AssertionError("local read")),
                   mock.patch.object(users, "iam_context", return_value=(None, None))]):
        return fn(ctx)


# ---------------------------------------------------------------------------------------------------------------
# /api/v1/users
# ---------------------------------------------------------------------------------------------------------------

class UsersListTest(CapsRouteBase):
    def test_not_configured_keeps_the_local_path(self):
        ctx = self.ctx(caps=False)
        out = run_local(users.list_users, ctx)
        self.assertEqual(self.state.calls, [])
        self.assertNotIn("costBasis", out["users"][0])
        self.assertEqual({u["email"] for u in out["users"]}, {ALICE, BOB})

    def test_shape_matches_the_local_path(self):
        local = run_local(users.list_users, self.ctx(caps=False))
        caps = run_caps(users.list_users, self.ctx())
        assert_same_shape(self, local, caps)
        for key in ("kpis", "currency", "iamAvailable", "users", "userModels"):
            self.assertIn(key, caps)
        row = next(u for u in caps["users"] if u["email"] == ALICE)
        for key in ("uid", "email", "surfaces", "models", "byModel", "estimatedCost", "costPartial", "currency",
                    "gePrompts", "agentCalls", "antigravityTokens", "agentPlatformCalls", "iam", "lastActive"):
            self.assertIn(key, row)
        for m in row["byModel"]:
            for key in ("email", "uid", "model", "surface", "requests", "promptTokens", "cachedTokens",
                        "outputTokens", "tokens", "cost", "costPartial", "currency", "costShare"):
                self.assertIn(key, m)

    def test_values_uid_renames_and_surface_ids(self):
        out = run_caps(users.list_users, self.ctx())
        alice = next(u for u in out["users"] if u["email"] == ALICE)
        self.assertEqual(alice["uid"], uid_for(ALICE))  # ACP salt, not the Caps uid
        self.assertEqual(alice["antigravityRequests"], 4)
        self.assertEqual(alice["antigravityTokens"], 1800)
        self.assertEqual(alice["agentPlatformCalls"], 2)
        self.assertEqual(sorted(alice["surfaces"]), ["agent_platform", "antigravity"])
        flash = next(m for m in alice["byModel"] if m["model"] == "gemini-3.8-flash")
        self.assertEqual((flash["promptTokens"], flash["outputTokens"], flash["cachedTokens"], flash["tokens"]),
                         (1000, 200, 400, 1200))
        self.assertEqual(flash["uid"], uid_for(ALICE))
        self.assertTrue(flash["credit"])
        pro = next(m for m in alice["byModel"] if m["model"] == "gemini-3.8-pro")
        self.assertEqual(pro["surface"], "agent_platform")
        self.assertIsNone(pro["credit"])
        self.assertAlmostEqual(sum(m["costShare"] for m in alice["byModel"]), 1.0, places=3)
        self.assertEqual(alice["costBasis"], "list_price")
        self.assertEqual(flash["costBasis"], "list_price")
        self.assertAlmostEqual(out["kpis"]["estimatedCost"],
                               round(sum(u["estimatedCost"] for u in out["users"]), 6), places=6)
        self.assertEqual(out["kpis"]["antigravityUsers"], 2)
        self.assertEqual(out["currency"], "USD")

    def test_one_caps_call_per_page_load(self):
        run_caps(users.list_users, self.ctx())
        self.assertEqual(self.state.count("GET", "/v1/usage/users"), 1)

    def test_caps_outage_keeps_the_page_and_nulls_the_caps_metrics(self):
        self.state.fail(503, times=10, path_prefix="/v1/usage/users")
        ctx = self.ctx()
        out = run_caps(users.list_users, ctx)
        codes = {(w["source"], w["code"]) for w in ctx.warnings}
        self.assertIn(("caps_api:/v1/usage/users", "caps_api_unavailable"), codes)
        self.assertIsNone(out["users"])  # no other source in this test workspace: unknown, never an empty list

    def test_degraded_mode_serves_the_last_answer_with_a_stale_warning(self):
        clock = [1000.0]
        self.client = CapsClient(self.base, API_KEY, environ={}, sleep=lambda s: None, clock=lambda: clock[0])
        run_caps(users.list_users, self.ctx())
        clock[0] += 300
        self.state.fail(503, times=10, path_prefix="/v1/usage/users")
        ctx = self.ctx()
        out = run_caps(users.list_users, ctx)
        self.assertIn("caps_api_stale", {w["code"] for w in ctx.warnings})
        self.assertEqual(next(u for u in out["users"] if u["email"] == ALICE)["antigravityTokens"], 1800)

    def test_timezone_mismatch_is_reported(self):
        self.state.timezone = "America/New_York"
        ctx = self.ctx()
        run_caps(users.list_users, ctx)
        self.assertIn("caps_api_timezone", {w["code"] for w in ctx.warnings})

    def test_antigravity_module_off_drops_antigravity_rows(self):
        out = run_caps(users.list_users, self.ctx(antigravity=False))
        alice = next(u for u in out["users"] if u["email"] == ALICE)
        self.assertIsNone(alice["antigravityTokens"])
        self.assertEqual({m["surface"] for m in alice["byModel"]}, {"agent_platform"})


# ---------------------------------------------------------------------------------------------------------------
# /api/v1/users/detail
# ---------------------------------------------------------------------------------------------------------------

class UserDetailTest(CapsRouteBase):
    def params(self, part=None):
        p = {"uid": uid_for(ALICE), "email": ALICE}
        if part:
            p["part"] = part
        return p

    def test_shape_matches_the_local_path_for_each_part(self):
        for part in (None, "core", "activity"):
            local = run_local(users.detail, self.ctx(caps=False, params=self.params(part)))
            caps = run_caps(users.detail, self.ctx(params=self.params(part)))
            assert_same_shape(self, local, caps)
            self.assertEqual(sorted(local), sorted(caps), part)

    def test_core_values_from_caps(self):
        out = run_caps(users.detail, self.ctx(params=self.params("core")))
        self.assertEqual(out["user"]["uid"], uid_for(ALICE))
        self.assertEqual(out["metrics"]["antigravityRequests"], 4)
        self.assertEqual(out["metrics"]["antigravityTokens"], 1800)
        self.assertEqual({m["surface"] for m in out["models"]}, {"antigravity", "agent_platform"})
        self.assertEqual({m["model"] for m in out["antigravity"]["byModel"]}, {"gemini-3.8-flash",
                                                                              "claude-sonnet-5-5"})
        for m in out["antigravity"]["byModel"]:
            for key in ("model", "tokens", "promptTokens", "candidateTokens", "outputTokens"):
                self.assertIn(key, m)
        self.assertEqual(out["antigravity"]["byClient"][0], {"client": "antigravity_cli", "requests": 3,
                                                             "tokens": 1200})
        self.assertEqual(out["modelTotals"]["currency"], "USD")
        self.assertEqual(out["modelTotals"]["costBasis"], "list_price")
        self.assertIsNotNone(out["modelTotals"]["cost"])

    def test_activity_series_is_bucketed_by_local_day(self):
        out = run_caps(users.detail, self.ctx(params=self.params("activity")))
        series = {s["key"]: s["values"] for s in out["activity"]["series"]}
        # Nov 3 (index 2): 3 requests; Nov 4 (index 3): 1 request.
        self.assertEqual(series["antigravityRequests"], [0, 0, 3, 1, 0, 0, 0])

    def test_unknown_person_is_still_not_found(self):
        from controlplane.httpkit import ApiError
        ctx = self.ctx(params={"uid": uid_for("nobody@example.com"), "email": "nobody@example.com"})
        with self.assertRaises(ApiError):
            run_caps(users.detail, ctx)


class TimezoneRebucketTest(CapsRouteBase):
    TZ = "Asia/Seoul"

    def seed(self):
        # 16:00 UTC on Nov 2 is 01:00 on Nov 3 in Seoul.
        self.state.atoms.append(fact(ALICE, "antigravity", "gemini-3.8-flash", "2026-11-02T16:00:00Z", requests=7,
                                     input_tokens=10, output_tokens=5, client="antigravity_cli"))
        # 14:00 UTC on Oct 31 is 23:00 on Oct 31 in Seoul: outside the range.
        self.state.atoms.append(fact(ALICE, "antigravity", "gemini-3.8-flash", "2026-10-31T14:00:00Z", requests=9,
                                     input_tokens=10, output_tokens=5, client="antigravity_cli"))

    def test_hourly_facts_cover_local_midnights_and_rebucket(self):
        ctx = self.ctx()
        got = caps_usage.client_facts(ctx, ctx.range, ALICE)
        self.assertEqual(got["series"], [0, 0, 7, 0, 0, 0, 0])
        facts_calls = [q for m, p, q in self.state.calls if p == "/v1/usage/facts"]
        self.assertEqual(facts_calls[0]["start_time"], "2026-10-31T15:00:00Z")
        self.assertEqual(facts_calls[0]["end_time"], "2026-11-07T15:00:00Z")
        self.assertEqual(facts_calls[0]["granularity"], "hour")

    def test_long_ranges_are_split_into_31_day_hourly_windows(self):
        rng = rng_for(self.TZ, "2026-08-01", "2026-10-31")  # 92 days
        windows = caps_usage.fact_windows(rng)
        self.assertEqual([w[2] for w in windows], ["hour", "hour", "hour"])
        self.assertTrue(all(w[1] - w[0] <= dt.timedelta(days=31) for w in windows))
        self.assertEqual(windows[0][0], rng.start_ts())
        self.assertEqual(windows[-1][1], rng.end_ts())
        ctx = self.ctx(rng=rng)
        caps_usage.facts(ctx, rng, "model")
        self.assertEqual(self.state.count("GET", "/v1/usage/facts"), 3)

    def test_very_long_ranges_fall_back_to_utc_days_with_a_warning(self):
        rng = rng_for(self.TZ, "2026-01-01", "2026-10-31")
        self.assertEqual([w[2] for w in caps_usage.fact_windows(rng)], ["day"])
        ctx = self.ctx(rng=rng)
        caps_usage.facts(ctx, rng, "model")
        self.assertIn("caps_api_utc_days", {w["code"] for w in ctx.warnings})


# ---------------------------------------------------------------------------------------------------------------
# /api/v1/overview/summary and /api/v1/models/usage
# ---------------------------------------------------------------------------------------------------------------

MON_COUNTS = ({"gemini-3.8-pro": {"input": {dt.date(2026, 11, 5): 300}, "output": {dt.date(2026, 11, 5): 60},
                                  "cached": {}, "other": {}, "total": {dt.date(2026, 11, 5): 360}}}, True)
MON_INV = {"gemini-3.8-pro": {"invocations": 2, "errors": 0, "daily": {dt.date(2026, 11, 5): 2}}}


class _Src:
    label = "bigquery:ge_analytics.businessaicode_googleapis_com_inference_response"


def agy_rows(ctx, rng):
    return ([{"bucket": dt.date(2026, 11, 3), "model": "gemini-3.8-flash", "tokens": 1200, "prompt_tokens": 1000,
              "candidate_tokens": 200},
             {"bucket": dt.date(2026, 11, 4), "model": "claude-sonnet-5-5", "tokens": 600, "prompt_tokens": 500,
              "candidate_tokens": 100},
             {"bucket": dt.date(2026, 11, 6), "model": "gemini-3.8-flash", "tokens": 2500, "prompt_tokens": 2000,
              "candidate_tokens": 500}], _Src())


def model_patches(local):
    patches = [mock.patch("controlplane.services.monitoring.token_counts", return_value=MON_COUNTS),
               mock.patch("controlplane.services.monitoring.invocation_counts", return_value=MON_INV),
               mock.patch.object(governance, "audit_entries", return_value=[])]
    if local:
        patches.append(mock.patch.object(models, "antigravity_rows", side_effect=agy_rows))
        patches.append(mock.patch.object(governance, "antigravity_usage",
                                         side_effect=lambda ctx, start, end, **kw: local_usage()))
    else:
        patches.append(mock.patch.object(models, "antigravity_rows", side_effect=AssertionError("local read")))
        patches.append(mock.patch.object(governance, "antigravity_usage", side_effect=AssertionError("local read")))
    return patches


class ModelsUsageTest(CapsRouteBase):
    def run_models(self, caps):
        ctx = self.ctx(caps=caps, finops=False)
        with _Patched(model_patches(local=not caps)):
            return models.usage(ctx), ctx

    def test_shape_matches_the_local_path(self):
        local, _ = self.run_models(caps=False)
        caps, _ = self.run_models(caps=True)
        assert_same_shape(self, local, caps)
        self.assertEqual(sorted(local), sorted(caps))

    def test_tokens_from_caps_and_invocations_from_monitoring(self):
        out, ctx = self.run_models(caps=True)
        by_key = {m["key"]: m for m in out["models"]}
        self.assertEqual(by_key["gemini-3.8-flash"]["tokens"]["total"], 3700)
        self.assertEqual(by_key["claude-sonnet-5.5"]["tokens"]["total"], 600)  # ACP model key
        pro = by_key["gemini-3.8-pro"]
        self.assertEqual(pro["tokens"]["total"], 360)        # from Caps inference logs, not Monitoring added on top
        self.assertEqual(pro["invocations"], 2)              # Monitoring stays the invocation source
        self.assertIn("logs", pro["sources"])
        self.assertEqual(out["tokenSource"], "logs")
        self.assertEqual(out["totals"]["tokens"]["total"], 4660)
        self.assertIn("caps_api:/v1/usage/facts", ctx.sources)
        series = {s["key"]: s["values"] for s in out["tokenTrend"]["series"]}
        self.assertEqual(series["gemini-3.8-flash"], [0, 0, 1200, 0, 0, 2500, 0])

    def test_monitoring_stays_the_platform_source_without_caps_inference_logs(self):
        self.state.token_sources["gemini_platform"] = "requests_only"
        out, _ = self.run_models(caps=True)
        pro = {m["key"]: m for m in out["models"]}["gemini-3.8-pro"]
        self.assertEqual(pro["tokens"]["total"], 360)
        self.assertIn("monitoring", pro["sources"])
        self.assertEqual(out["tokenSource"], "monitoring")

    def test_caps_outage_warns_and_keeps_monitoring(self):
        self.state.fail(503, times=10, path_prefix="/v1/usage/facts")
        out, ctx = self.run_models(caps=True)
        self.assertIn("caps_api_unavailable", {w["code"] for w in ctx.warnings})
        self.assertEqual({m["key"] for m in out["models"]}, {"gemini-3.8-pro"})


class OverviewTest(CapsRouteBase):
    def run_overview(self, caps):
        ctx = self.ctx(caps=caps, finops=False)
        with _Patched(model_patches(local=not caps)):
            return overview.summary(ctx), ctx

    def test_shape_matches_the_local_path(self):
        local, _ = self.run_overview(caps=False)
        caps, _ = self.run_overview(caps=True)
        assert_same_shape(self, local, caps)
        self.assertEqual(sorted(local["kpis"]), sorted(caps["kpis"]))

    def test_token_kpis_from_caps(self):
        out, _ = self.run_overview(caps=True)
        agy = out["kpis"]["antigravityTokens"]
        self.assertEqual((agy["value"], agy["users"], agy["disabled"]), (4300, 2, False))
        self.assertEqual(agy["previous"], 0)
        tokens = out["kpis"]["modelTokens"]
        self.assertEqual((tokens["value"], tokens["source"]), (4660, "logs"))
        self.assertIsNotNone(out["tokenTrend"])

    def test_spend_kpi_is_not_taken_from_caps(self):
        ctx = self.ctx(finops=True)
        spend = {"gross": 10.0, "credits": 0.0, "net": 10.0, "previousNet": 8.0, "currency": "USD",
                 "hasCredits": False, "costSource": "billing_export", "grossSeries": [0] * 7, "netSeries": [0] * 7}
        with _Patched(model_patches(local=False) + [mock.patch.object(overview.finops_service, "ai_spend",
                                                                      return_value=spend)]):
            out = overview.summary(ctx)
        self.assertEqual(out["kpis"]["aiSpend"]["net"], 10.0)
        self.assertEqual(out["kpis"]["aiSpend"]["costSource"], "billing_export")


# ---------------------------------------------------------------------------------------------------------------
# /api/v1/finops/pricing
# ---------------------------------------------------------------------------------------------------------------

class _PricingState:
    def __init__(self, state):
        self.state = state

    def pricing_state(self):
        return self.state


LOCAL_STATE = {"syncedAt": "2026-11-30T00:00:00Z", "trigger": "scheduled",
               "fx": {"base": "USD", "rates": {"KRW": {"rate": 1400.0, "source": "catalog", "asOf": "2026-11-30"}}},
               "models": {"gemini-3.8-flash": {"input": 0.3, "output": 2.5, "cached": 0.03,
                                               "source": "cloud_billing_catalog", "label": "Gemini 3.8 Flash"}},
               "alerts": [{"id": "a1", "kind": "price", "at": "2026-11-29T00:00:00Z"}],
               "sources": [{"id": "catalog", "status": "ok"}], "unitPrices": [], "storage": None}


class PricingTest(CapsRouteBase):
    def pricing_ctx(self, caps):
        ctx = self.ctx(caps=caps)
        ctx.settings["pricing"]["currency"] = "KRW"
        ctx.app.settings = _PricingState(LOCAL_STATE)
        return ctx

    def test_shape_matches_the_local_path(self):
        local = pricing_sync.get_pricing(self.pricing_ctx(caps=False))
        caps = pricing_sync.get_pricing(self.pricing_ctx(caps=True))
        assert_same_shape(self, local, caps)

    def test_price_list_from_caps_and_alerts_from_acp(self):
        out = pricing_sync.get_pricing(self.pricing_ctx(caps=True))
        self.assertEqual(out["priceListSource"], "caps_api")
        rows = {r["key"]: r for r in out["models"]}
        self.assertEqual(rows["gemini-3.8-flash"]["usdPerMillion"], {"input": 0.3, "output": 2.5, "cached": 0.03})
        self.assertEqual(rows["gemini-3.8-flash"]["localPerMillion"]["input"], 420.0)
        self.assertEqual(rows["claude-sonnet-5.5"]["source"], "override")  # ACP model key
        self.assertEqual(out["unacknowledgedCount"], 1)  # alerts stay on the control plane
        self.assertEqual(out["sources"], [{"id": "catalog", "status": "ok"}])

    def test_non_usd_caps_table_is_converted_to_usd(self):
        self.state.pricing = dict(self.state.pricing, currency="KRW",
                                  fx={"from": "USD", "to": "KRW", "rate": 1400.0, "as_of": "2026-11-30"})
        self.state.pricing["data"] = [dict(self.state.pricing["data"][0], input=420.0, output=3500.0, cached=42.0)]
        out = pricing_sync.get_pricing(self.pricing_ctx(caps=True))
        self.assertEqual(out["models"][0]["usdPerMillion"], {"input": 0.3, "output": 2.5, "cached": 0.03})

    def test_caps_outage_keeps_the_local_price_list_with_a_warning(self):
        self.state.fail(503, times=10, path_prefix="/v1/pricing")
        ctx = self.pricing_ctx(caps=True)
        out = pricing_sync.get_pricing(ctx)
        self.assertNotIn("priceListSource", out)
        self.assertEqual([r["key"] for r in out["models"]], ["gemini-3.8-flash"])
        self.assertIn("caps_api_unavailable", {w["code"] for w in ctx.warnings})


class TransientWarningTest(unittest.TestCase):
    def test_caps_outage_and_stale_answers_are_not_cached_as_good_answers(self):
        from controlplane.services import base
        self.assertIn("caps_api_unavailable", base.TRANSIENT_CODES)
        self.assertIn("caps_api_stale", base.TRANSIENT_CODES)


if __name__ == "__main__":
    unittest.main()
