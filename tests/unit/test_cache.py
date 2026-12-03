"""Unit tests for TTLCache Stale-While-Revalidate (SWR), Gcp negative/disabled API cache,
and maintenance non-blocking hot-cache warm-up."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ on sys.path)

from controlplane import cache as cache_mod
from controlplane import gcp as gcp_mod
from controlplane import settings_store, timeutil
from controlplane.cache import TTLCache, is_revalidating
from controlplane.gcp import Gcp, GcpError
from controlplane.services import activity_months, maintenance, overview


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now


class TTLCacheSwrTest(unittest.TestCase):
    def test_swr_serves_stale_immediately_and_refreshes_single_flight(self):
        clock = FakeClock()
        c = TTLCache(32, clock=clock)
        started = threading.Event()
        release = threading.Event()
        calls = []
        saw_revalidating = []

        def compute():
            calls.append(1)
            saw_revalidating.append(is_revalidating())
            if len(calls) == 1:
                return "v1"
            started.set()
            release.wait(5)
            return "v2"

        # Cold compute
        val, cached = c.get_or_compute("k", 60, compute)
        self.assertEqual((val, cached), ("v1", False))
        self.assertEqual(saw_revalidating, [False])

        # Fresh hit within TTL
        clock.now += 30
        val, cached = c.get_or_compute("k", 60, compute)
        self.assertEqual((val, cached), ("v1", True))
        self.assertEqual(len(calls), 1)

        # Past TTL (60s) but within stale_ttl (max(60*5, 600)=600s):
        # Multiple callers get v1 IMMEDIATELY (<100ms) while ONLY ONE background thread refreshes.
        clock.now += 60  # age = 90s
        t0 = time.monotonic()
        v_a, hit_a = c.get_or_compute("k", 60, compute)
        v_b, hit_b = c.get_or_compute("k", 60, compute)
        v_c, hit_c = c.get_or_compute("k", 60, compute)
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual([(v_a, hit_a), (v_b, hit_b), (v_c, hit_c)],
                         [("v1", True), ("v1", True), ("v1", True)])
        self.assertTrue(started.wait(3))
        self.assertEqual(len(calls), 2)  # strictly single-flight

        # Release background refresh and wait for updated value to land.
        release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            val, cached = c.get_or_compute("k", 60, compute)
            if val == "v2":
                break
            time.sleep(0.01)
        self.assertEqual((val, cached), ("v2", True))
        self.assertEqual(saw_revalidating, [False, True])
        self.assertFalse(is_revalidating())

    def test_invalidation_bypasses_stale_and_discards_inflight_swr(self):
        clock = FakeClock()
        c = TTLCache(32, clock=clock)
        started = threading.Event()
        release = threading.Event()

        c.get_or_compute("k", 60, lambda: "v1")
        clock.now += 120  # stale (within 600s)

        def slow_stale_refresh():
            started.set()
            release.wait(5)
            return "stale-bg-result"

        # Trigger SWR background refresh
        val, cached = c.get_or_compute("k", 60, slow_stale_refresh)
        self.assertEqual((val, cached), ("v1", True))
        self.assertTrue(started.wait(3))

        # Write / invalidation happens while background refresh is in flight!
        c.clear()

        # Immediate read after clear MUST miss and compute synchronously (never serve stale v1).
        val2, cached2 = c.get_or_compute("k", 60, lambda: "post-write-v2")
        self.assertEqual((val2, cached2), ("post-write-v2", False))

        # Let pre-invalidation background refresh finish; it MUST NOT clobber post-write-v2.
        release.set()
        time.sleep(0.05)
        val3, cached3 = c.get_or_compute("k", 60, lambda: "unexpected")
        self.assertEqual((val3, cached3), ("post-write-v2", True))

    def test_delete_prefix_clear_and_fresh_bypass_stale(self):
        clock = FakeClock()
        c = TTLCache(32, clock=clock)
        c.get_or_compute(("route", "/a"), 60, lambda: "a1")
        c.get_or_compute(("route", "/b"), 60, lambda: "b1")
        c.get_or_compute(("other", "/c"), 60, lambda: "c1")
        clock.now += 120

        # delete() removes stale entry completely
        c.delete(("route", "/a"))
        self.assertEqual(c.get_or_compute(("route", "/a"), 60, lambda: "a2"), ("a2", False))

        # clear(prefix) removes stale entries with that prefix only
        c.clear("route")
        self.assertEqual(c.get_or_compute(("route", "/b"), 60, lambda: "b2"), ("b2", False))
        # ("other", "/c") is still within stale window and served via SWR
        self.assertEqual(c.get_or_compute(("other", "/c"), 60, lambda: "c2"), ("c1", True))

        # fresh=True always bypasses both fresh and stale cache
        self.assertEqual(c.get_or_compute(("route", "/b"), 60, lambda: "b3", fresh=True), ("b3", False))

        # clear_matching removes matching stale entries
        clock.now += 120
        c.clear_matching(lambda k: isinstance(k, tuple) and k[0] == "route")
        self.assertEqual(c.get_or_compute(("route", "/b"), 60, lambda: "b4"), ("b4", False))

    def test_uncacheable_background_result_preserves_last_good_entry(self):
        clock = FakeClock()
        c = TTLCache(32, clock=clock)
        done = threading.Event()

        c.get_or_compute("k", 60, lambda: {"ok": True}, cacheable=lambda v: v["ok"])
        clock.now += 120

        def transient_fail():
            try:
                return {"ok": False}
            finally:
                done.set()

        val, cached = c.get_or_compute("k", 60, transient_fail, cacheable=lambda v: v["ok"])
        self.assertEqual((val, cached), ({"ok": True}, True))
        self.assertTrue(done.wait(3))
        time.sleep(0.02)
        # Good value is still served (not overwritten by uncacheable transient error)
        val2, cached2 = c.get_or_compute("k", 60, lambda: {"ok": True}, cacheable=lambda v: v["ok"])
        self.assertEqual((val2, cached2), ({"ok": True}, True))

    def test_expired_past_stale_ttl_and_zero_stale_ttl_recompute_sync(self):
        clock = FakeClock()
        c = TTLCache(32, clock=clock)
        c.get_or_compute("k1", 60, lambda: "v1")
        clock.now += 601  # past stale_until (600s)
        self.assertEqual(c.get_or_compute("k1", 60, lambda: "v2"), ("v2", False))

        c.get_or_compute("k2", 60, lambda: "s1", stale_ttl=0)
        clock.now += 61
        self.assertEqual(c.get_or_compute("k2", 60, lambda: "s2", stale_ttl=0), ("s2", False))


class GcpNegativeCacheTest(unittest.TestCase):
    def _make_gcp(self, clock, fake_resp_fn):
        gcp = Gcp(max_workers=2, clock=clock, negative_ttl=600)
        self.addCleanup(lambda: [p.shutdown(wait=False) for p in (gcp.pool, gcp.subpool, gcp.orchestrator)])
        gcp.auth_headers = lambda quota_project: {"Authorization": "Bearer test"}

        class FakeSession:
            def request(self, method, url, **kwargs):
                return fake_resp_fn(method, url, **kwargs)

        gcp._session = lambda: FakeSession()
        return gcp

    def _resp(self, status, payload):
        class Resp:
            def __init__(self):
                self.status_code = status
                self.content = b"{}"
                self.headers = {}

            def json(self):
                return payload
        return Resp()

    def test_discovery_engine_400_failed_precondition_cached_for_10_minutes(self):
        clock = FakeClock()
        calls = []

        def fake_http(method, url, **kwargs):
            calls.append((method, url))
            return self._resp(400, {"error": {"code": 400, "status": "FAILED_PRECONDITION",
                                              "message": "Discovery Engine not activated"}})

        gcp = self._make_gcp(clock, fake_http)
        url1 = "https://discoveryengine.googleapis.com/v1/projects/proj-a/locations/global/collections/default_collection/engines"
        url2 = "https://discoveryengine.googleapis.com/v1alpha/projects/proj-a/locations/global/devToolsConfig"
        url_other = "https://us-discoveryengine.googleapis.com/v1alpha/projects/proj-a/locations/us/devToolsConfig"

        with self.assertRaises(GcpError) as cm1:
            gcp.request("GET", url1, quota_project="proj-a")
        self.assertEqual((cm1.exception.status, cm1.exception.reason), (400, "FAILED_PRECONDITION"))
        self.assertEqual(len(calls), 1)

        # Second call to a different Discovery Engine path in the same (host, project, location) hits negative cache!
        with self.assertRaises(GcpError) as cm2:
            gcp.request("GET", url2, quota_project="proj-a")
        self.assertEqual((cm2.exception.status, cm2.exception.reason), (400, "FAILED_PRECONDITION"))
        self.assertEqual(len(calls), 1)

        # Different location/host is probed independently.
        with self.assertRaises(GcpError):
            gcp.request("GET", url_other, quota_project="proj-a")
        self.assertEqual(len(calls), 2)

        # Non-GET requests never use negative cache.
        with self.assertRaises(GcpError):
            gcp.request("POST", url1, quota_project="proj-a")
        self.assertEqual(len(calls), 3)

        # After 10 minutes (600s), negative cache expires and re-probes.
        clock.now += 601
        with self.assertRaises(GcpError):
            gcp.request("GET", url1, quota_project="proj-a")
        self.assertEqual(len(calls), 4)

        # clear_negative_cache forces immediate re-probe.
        gcp.clear_negative_cache("proj-a")
        with self.assertRaises(GcpError):
            gcp.request("GET", url1, quota_project="proj-a")
        self.assertEqual(len(calls), 5)

    def test_service_disabled_403_cached_across_locations(self):
        clock = FakeClock()
        calls = []

        def fake_http(method, url, **kwargs):
            calls.append((method, url))
            return self._resp(403, {"error": {"code": 403, "status": "PERMISSION_DENIED",
                                              "message": "Discovery Engine API has not been used in project proj-x or it is disabled"}})

        gcp = self._make_gcp(clock, fake_http)
        with self.assertRaises(GcpError):
            gcp.request("GET", "https://discoveryengine.googleapis.com/v1/projects/proj-x/locations/global/engines",
                        quota_project="proj-x")
        with self.assertRaises(GcpError):
            gcp.request("GET", "https://us-discoveryengine.googleapis.com/v1alpha/projects/proj-x/locations/us/devToolsConfig",
                        quota_project="proj-x")
        self.assertEqual(len(calls), 1)


class MaintenanceWarmupTest(unittest.TestCase):
    def test_warmup_populates_hot_route_caches_without_blocking(self):
        base = support.make_settings()
        app = support.FakeApp()
        app.settings = settings_store.SettingsManager(base, settings_store.MemoryStore())
        app.registry = object()
        app.gcp = mock.Mock()
        app.gcp.run_parallel = lambda tasks, pool=None: {k: (True, fn()) for k, fn in tasks.items()}

        settings, version = app.settings.snapshot()
        with mock.patch.object(activity_months, "discover", return_value={"all": ["2026-12"], "today": "2026-12-03"}) as m_disc, \
                mock.patch.object(overview, "summary", return_value={"kpis": {"activeUsers": {"value": 5}}}) as m_ov:
            maintenance._warm_hot_caches(app, settings, version, "system:maintenance")
            self.assertEqual(m_disc.call_count, 1)
            self.assertEqual(m_ov.call_count, 1)

        m_hit, m_val = app.cache.get(("route", "/api/v1/system/available-months", None, (), version))
        self.assertTrue(m_hit)
        self.assertEqual(m_val["data"]["all"], ["2026-12"])

        ws = settings["workspace"]
        rng = timeutil.parse_range({}, ws["timezone"], ws["default_range_days"])
        window = (rng.start.isoformat(), rng.end.isoformat(), rng.granularity, rng.tz_name)
        o_hit, o_val = app.cache.get(("route", "/api/v1/overview/summary", window, (), version))
        self.assertTrue(o_hit)
        self.assertEqual(o_val["data"]["kpis"]["activeUsers"]["value"], 5)

    def test_trigger_warmup_is_non_blocking_and_safe_on_errors(self):
        base = support.make_settings()
        app = support.FakeApp()
        app.settings = settings_store.SettingsManager(base, settings_store.MemoryStore())
        app.registry = object()
        app.gcp = mock.Mock()
        app.gcp.run_parallel = lambda tasks, pool=None: {}
        started = threading.Event()
        release = threading.Event()

        def slow_warm(*_args):
            started.set()
            release.wait(3)
            raise RuntimeError("boom")

        settings, version = app.settings.snapshot()
        with mock.patch.object(maintenance, "_warm_hot_caches", side_effect=slow_warm):
            t0 = time.monotonic()
            launched = maintenance._trigger_cache_warmup(app, settings, version, "system:maintenance")
            elapsed = time.monotonic() - t0
            self.assertTrue(launched)
            self.assertLess(elapsed, 0.2)
            # Second concurrent trigger is skipped (single-flight)
            self.assertFalse(maintenance._trigger_cache_warmup(app, settings, version, "system:maintenance"))
            self.assertTrue(started.wait(3))
            release.set()
            time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
