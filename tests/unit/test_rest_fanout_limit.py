"""Small workspaces are scanned in full; large ones keep the bounded REST fan-out."""
import types
import unittest

from controlplane.services import base as _base


def _ctx(n):
    pids = ["hub"] + ["p%d" % i for i in range(1, n)]
    return types.SimpleNamespace(project="hub", projects=pids, ws={"projects": []}, cache=None)


class RestFanoutLimitTest(unittest.TestCase):
    def test_limit_math_unchanged(self):
        self.assertEqual(_base.rest_fanout_limit(20, 3), 6)
        self.assertEqual(_base.rest_fanout_limit(1000, 1), _base.DEFAULT_REST_FANOUT_LIMIT)
        self.assertEqual(_base.rest_fanout_limit(20, 0), 20)

    def test_small_workspace_with_three_locations_is_not_truncated(self):
        # 20 calls / 3 locations caps at 6 -> used to emit "scanned 6 of 8" on an 8-project workspace.
        sel, total, truncated = _base.rest_fanout_projects(_ctx(8), limit=_base.rest_fanout_limit(20, 3))
        self.assertEqual((len(sel), total, truncated), (8, 8, False))

    def test_large_workspace_still_bounded(self):
        n = _base.SMALL_WORKSPACE_FULL_SCAN + 1
        sel, total, truncated = _base.rest_fanout_projects(_ctx(n), limit=6)
        self.assertEqual((len(sel), total, truncated), (6, n, True))


if __name__ == "__main__":
    unittest.main()
