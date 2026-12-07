"""The org editor offers every group shown on the Groups tab, including inherited Google / Cloud Identity groups."""
import types
import unittest
from unittest import mock

from controlplane.services import org_model


class GroupDirectoryTest(unittest.TestCase):
    def test_inherited_groups_are_candidates(self):
        snap = {"readable": True, "groups": [
            {"id": "lgtvorg", "name": "LGTV_ORG", "managed": False, "effectiveMembers": ["a@example.com"]},
            {"id": "eng", "name": "Engineering", "effectiveMembers": ["b@example.com", "c@example.com"]},
            {"id": "bad id!", "name": "x", "effectiveMembers": []},
        ]}
        with mock.patch("controlplane.caps_client.client_for", return_value=object()), \
                mock.patch("controlplane.services.caps_groups.groups_snapshot", return_value=snap):
            out = org_model.group_directory(types.SimpleNamespace())
        self.assertEqual(sorted(out), ["eng", "lgtvorg"])
        self.assertEqual(out["lgtvorg"]["name"], "LGTV_ORG")
        self.assertEqual(len(out["lgtvorg"]["members"]), 1)
        self.assertEqual(len(out["eng"]["members"]), 2)

    def test_unreadable_groups_return_none(self):
        with mock.patch("controlplane.caps_client.client_for", return_value=object()), \
                mock.patch("controlplane.services.caps_groups.groups_snapshot",
                           return_value={"readable": False, "groups": []}):
            self.assertIsNone(org_model.group_directory(types.SimpleNamespace()))


if __name__ == "__main__":
    unittest.main()
