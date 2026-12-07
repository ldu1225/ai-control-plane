"""HTTP pipeline of the organization CSV import: the only route with a body above 64 KB."""

import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ on sys.path)

from controlplane import app as app_module


class ImportRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = os.path.join(cls.tmp.name, "config.yaml")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("workspace:\n  project_id: demo-project\nstorage:\n  backend: memory\nsecurity:\n"
                     "  auth_mode: local\n")
        with mock.patch.dict(os.environ, {"CONFIG_PATH": cfg}):
            cls.app = app_module.App(environ={"CONFIG_PATH": cfg})
        cls.server = app_module.make_server(cls.app, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, json.loads(resp.read() or b"{}")
        finally:
            conn.close()

    def announce(self, path, length, headers):
        """Sends only the request head with a Content-Length, never the body."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            conn.putrequest("POST", path)
            for key, value in dict(headers, **{"Content-Length": str(length)}).items():
                conn.putheader(key, value)
            conn.endheaders()
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read() or b"{}")
        finally:
            conn.close()

    def session(self):
        status, headers, payload = self.call("GET", "/api/v1/bootstrap")
        self.assertEqual(status, 200)
        return {"Content-Type": "application/json", "Cookie": headers["set-cookie"].split(";")[0],
                "X-CSRF-Token": payload["data"]["session"]["csrfToken"]}

    def test_a_large_csv_goes_through_after_the_checks(self):
        rows = ["principal,unit_path,cost_center"] + [
            "user%d@example.com,Company/Team%d,CC-%d" % (i, i % 50, i % 50) for i in range(3000)]
        body = json.dumps({"csv": "\n".join(rows), "dryRun": True}).encode("utf-8")
        self.assertGreater(len(body), 64 * 1024)
        status, headers, payload = self.call("POST", "/api/v1/org/import", body=body, headers=self.session())
        self.assertEqual(status, 200, payload)
        self.assertEqual((payload["data"]["rows"], payload["data"]["valid"], payload["data"]["dryRun"]),
                         (3000, True, True))
        self.assertEqual(headers.get("connection"), "close")  # large-body routes never reuse the connection

    def test_checks_come_before_the_body(self):
        status, _, payload = self.call("POST", "/api/v1/org/import", body=b"",
                                       headers={"Content-Type": "application/json"})
        self.assertEqual((status, payload["error"]["code"]), (403, "csrf_failed"))
        # far above the drain bound: refused from the head alone (the body is never read)
        status, payload = self.announce("/api/v1/org/import", 40 * 1024 * 1024, self.session())
        self.assertEqual((status, payload["error"]["message"]), (400, "The CSV file is larger than 5 MB."))

    def test_oversize_csv_gets_a_friendly_400(self):
        # Live E2E 2026-12-03: an 8 MB+ upload got 502 from Cloud Run because the server answered without reading
        # the body. CSV text above the CSV limit inside the body limit: the CSV check answers.
        text = "principal,unit_path\n" + ("x" * (6 * 1024 * 1024))
        body = json.dumps({"csv": text, "dryRun": True}).encode("utf-8")
        status, _, payload = self.call("POST", "/api/v1/org/import", body=body, headers=self.session())
        self.assertEqual((status, payload["error"]["code"]), (400, "bad_request"))
        self.assertIn("larger than 5 MB", payload["error"]["message"])
        # above the body limit but within the drain bound: the body is read and dropped, then the friendly 400
        body = b'{"csv": "' + b"x" * (11 * 1024 * 1024) + b'"}'
        status, _, payload = self.call("POST", "/api/v1/org/import", body=body, headers=self.session())
        self.assertEqual((status, payload["error"]["message"]), (400, "The CSV file is larger than 5 MB."))

    def test_other_routes_keep_the_small_limit(self):
        status, payload = self.announce("/api/v1/chargeback/close", 100 * 1024, self.session())
        self.assertEqual((status, payload["error"]["message"]), (400, "Request body is too large."))

    def test_org_save_needs_csrf_and_saves_the_clicked_model(self):
        body = json.dumps({"units": [{"key": "t1", "name": "Company"}, {"key": "t2", "name": "Sales", "parent": "t1"}],
                           "members": {"alice@example.com": "t2"}, "projects": {"demo-project": "t1"}}).encode("utf-8")
        status, _, payload = self.call("POST", "/api/v1/org/save", body=body,
                                       headers={"Content-Type": "application/json"})
        self.assertEqual((status, payload["error"]["code"]), (403, "csrf_failed"))
        status, _, payload = self.call("POST", "/api/v1/org/save", body=body, headers=self.session())
        self.assertEqual(status, 200, payload)
        self.assertEqual((payload["data"]["units"], payload["data"]["members"], payload["data"]["saved"]), (2, 1, True))
        status, _, payload = self.call("GET", "/api/v1/org/editor", headers=self.session())
        self.assertEqual(status, 200, payload)
        self.assertEqual([u["path"] for u in payload["data"]["units"]], ["Company", "Company/Sales"])
        self.assertEqual(list(payload["data"]["members"]), ["alice@example.com"])
        status, _, payload = self.call("POST", "/api/v1/org/save", headers=self.session(),
                                       body=json.dumps({"units": [{"key": "t1", "name": "A/B"}]}).encode("utf-8"))
        self.assertEqual((status, payload["error"]["code"]), (400, "bad_request"))


if __name__ == "__main__":
    unittest.main()
