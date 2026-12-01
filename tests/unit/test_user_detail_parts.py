"""User details drawer speed-ups: the address hint of the opened row."""

import unittest

import support  # noqa: F401  pylint: disable=unused-import  (puts src/ on sys.path)

from controlplane.security import uid_for
from controlplane.services import users


class _ParamsCtx:
    def __init__(self, params):
        self.params = params


class HintedEmailTest(unittest.TestCase):
    """detail() takes the address sent with the uid only when it is a valid address of exactly that uid."""

    def test_matching_address_is_used_normalised(self):
        uid = uid_for("alice@example.com")
        self.assertEqual(users._hinted_email(_ParamsCtx({"email": " Alice@Example.com "}), uid),  # pylint: disable=protected-access
                         "alice@example.com")

    def test_address_of_another_person_is_ignored(self):
        self.assertIsNone(users._hinted_email(  # pylint: disable=protected-access
            _ParamsCtx({"email": "bob@example.com"}), uid_for("alice@example.com")))

    def test_missing_malformed_or_oversized_address_is_ignored(self):
        uid = uid_for("alice@example.com")
        for params in ({}, {"email": ""}, {"email": "alice"}, {"email": ["alice@example.com"]}, {"email": None}):
            self.assertIsNone(users._hinted_email(_ParamsCtx(params), uid), params)  # pylint: disable=protected-access
        long_address = "a" * 320 + "@example.com"
        self.assertIsNone(users._hinted_email(  # pylint: disable=protected-access
            _ParamsCtx({"email": long_address}), uid_for(long_address)))


if __name__ == "__main__":
    unittest.main()
