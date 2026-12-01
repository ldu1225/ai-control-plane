"""Contract test: every Caps API operation the control plane calls exists in the Caps OpenAPI document (v1.4.9, copied
to tests/unit/fixtures/caps_api_openapi.yaml), and every query parameter it sends is declared for that operation."""

import os
import re
import unittest

import yaml

import support
from fake_caps_api import API_KEY, FakeCapsState, fact, start_fake_caps

from controlplane import timeutil
from controlplane.caps_client import CapsClient
from controlplane.services import caps_usage

SPEC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "caps_api_openapi.yaml")
# Writes exercised by the client tests (test_caps_client.py); S4 will add the real write call sites here.
CLIENT_WRITES = (("PUT", "/v1/caps/policy"), ("POST", "/v1/users/{email}/block"))


def load_spec():
    with open(SPEC_PATH, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def operations(spec):
    """{(METHOD, template): {query parameter names}} with $ref parameters resolved."""
    shared = (spec.get("components") or {}).get("parameters") or {}
    out = {}
    for template, item in (spec.get("paths") or {}).items():
        for method, op in (item or {}).items():
            if method.lower() not in ("get", "put", "post", "delete", "patch") or not isinstance(op, dict):
                continue
            names = set()
            for param in (item.get("parameters") or []) + (op.get("parameters") or []):
                if isinstance(param, dict) and "$ref" in param:
                    param = shared.get(param["$ref"].rsplit("/", 1)[-1]) or {}
                if isinstance(param, dict) and param.get("in") == "query":
                    names.add(param.get("name"))
            out[(method.upper(), template)] = names
    return out


def match(ops, method, path):
    """The (METHOD, template) a concrete path matches, or None."""
    for (m, template), _ in ops.items():
        if m != method:
            continue
        rx = "^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(template)) + "$"
        if re.match(rx, path):
            return (m, template)
    return None


class CapsContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = load_spec()
        cls.ops = operations(cls.spec)

    def test_fixture_is_the_v1_4_9_contract(self):
        self.assertEqual(self.spec["info"]["version"], "1.4.9")

    def test_declared_endpoints_exist(self):
        for method, template in tuple(caps_usage.ENDPOINTS) + CLIENT_WRITES:
            self.assertIn((method, template), self.ops, "%s %s is not in the Caps OpenAPI document" % (method,
                                                                                                     template))

    def test_every_call_made_by_the_adapters_is_in_the_contract(self):
        server, state, base = start_fake_caps(FakeCapsState())
        try:
            state.atoms.append(fact("alice@example.com", "antigravity", "gemini-3.8-flash", "2026-11-03T05:00:00Z",
                                    requests=1, input_tokens=10, output_tokens=5, client="antigravity_cli"))
            ctx = support.FakeCtx(params={"project": support.PROJECT})
            ctx.app.caps_client = CapsClient(base, API_KEY, environ={})
            rng = timeutil.parse_range({"start": "2026-11-01", "end": "2026-11-07"}, "UTC", 14)
            long_rng = timeutil.parse_range({"start": "2026-01-01", "end": "2026-10-31"}, "UTC", 14)
            ctx.range = rng
            caps_usage.user_rows(ctx, rng)
            caps_usage.user_rows(ctx, rng, email="alice@example.com")
            caps_usage.usage_object(ctx, rng)
            caps_usage.client_facts(ctx, rng, "alice@example.com")
            caps_usage.model_facts(ctx, rng)
            caps_usage.facts(ctx, long_rng, "model")
            caps_usage.price_rows(ctx, 1.0)
            ctx.app.caps_client.write("PUT", "/v1/caps/policy", {"cost_cap": 1})
            ctx.app.caps_client.write("POST", "/v1/users/%s/block" % CapsClient.quote("alice@example.com"), {})
        finally:
            server.shutdown()
            server.server_close()
        self.assertTrue(state.calls)
        seen = set()
        for method, path, query in state.calls:
            hit = match(self.ops, method, path)
            self.assertIsNotNone(hit, "%s %s is not in the Caps OpenAPI document" % (method, path))
            undeclared = set(query) - self.ops[hit]
            self.assertEqual(undeclared, set(), "%s %s sends undeclared query parameters" % hit)
            seen.add(hit)
        for endpoint in caps_usage.ENDPOINTS:
            self.assertIn(endpoint, seen, "declared endpoint never exercised: %s %s" % endpoint)


if __name__ == "__main__":
    unittest.main()
