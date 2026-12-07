"""Durable route snapshots: cold instances answer slow governance routes from the last good result."""
import time
import types
import unittest
from unittest import mock

from controlplane.cache import TTLCache
from controlplane.services import route_snapshots as rs
from controlplane.settings_store import AuxDocStore, MemoryStore

KEY = ("route", "/api/v1/governance/antigravity/status", None, (), 7)
RESULT = {"data": {"policy": {"currency": "USD"}}, "warnings": [], "sources": ["caps_api:/v1/caps/policy"],
          "generatedAt": "2026-12-07T00:00:00Z"}


def _app():
    return types.SimpleNamespace(aux_docs=AuxDocStore(MemoryStore()), cache=TTLCache())


class RouteSnapshotTest(unittest.TestCase):
    def test_key_computed_in_this_process_never_uses_a_snapshot(self):
        app = _app()
        rs._save(app, KEY, RESULT, rs.generation())
        self.assertIsNotNone(rs.load(app, KEY))
        rs.mark_seen(KEY)
        self.assertIsNone(rs.load(app, KEY))

    def setUp(self):
        rs._STATE["saved"].clear()
        rs._STATE["seen"].clear()

    def test_save_then_load_round_trip(self):
        app = _app()
        self.assertIsNone(rs.load(app, KEY))
        self.assertTrue(rs._save(app, KEY, RESULT, rs.generation()))
        self.assertEqual(rs.load(app, KEY)["data"], RESULT["data"])
        self.assertIsNone(rs.load(app, KEY[:-1] + (8,)))  # another settings version never matches

    def test_purge_from_another_instance_invalidates(self):
        app = _app()
        rs._save(app, KEY, RESULT, rs.generation())
        other = types.SimpleNamespace(aux_docs=app.aux_docs, cache=TTLCache())  # same bucket, other process state
        rs.purge(other)
        self.assertIsNone(rs.load(app, KEY))

    def test_purge_drops_snapshots_and_blocks_in_flight_saves(self):
        app = _app()
        gen = rs.generation()
        rs._save(app, KEY, RESULT, gen)
        rs.purge(app)
        self.assertIsNone(rs.load(app, KEY))
        self.assertFalse(rs._save(app, KEY, RESULT, gen))  # computed before the write: never saved

    def test_expired_snapshot_is_ignored(self):
        app = _app()
        rs._save(app, KEY, RESULT, rs.generation())
        with mock.patch.object(rs.time, "time", return_value=time.time() + rs.MAX_AGE_SECONDS + 5):
            self.assertIsNone(rs.load(app, KEY))

    def test_refresh_async_fills_memory_cache(self):
        app = _app()
        calls = []

        def compute():
            calls.append(1)
            return dict(RESULT, generatedAt="2026-12-07T01:00:00Z")

        rs.refresh_async(app, KEY, 60, compute, lambda r: True)
        for _ in range(100):
            if app.cache.has_any(KEY):
                break
            time.sleep(0.02)
        self.assertTrue(app.cache.has_any(KEY))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
