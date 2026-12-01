"""scripts/migrate_acp_to_caps.py (S5) and scripts/acp_freeze_enforcement.sh (S3) against fakes: the offline fake
Caps API and a fake gcloud on PATH. Nothing here talks to Google Cloud."""

import datetime as dt
import importlib.util
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr

import support  # noqa: F401  (puts src/ on sys.path)
from fake_caps_api import API_KEY, FakeCapsState, start_fake_caps

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
MIGRATE = os.path.join(ROOT, "scripts", "migrate_acp_to_caps.py")
FREEZE = os.path.join(ROOT, "scripts", "acp_freeze_enforcement.sh")
NOW = dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_migrate():
    spec = importlib.util.spec_from_file_location("migrate_acp_to_caps", MIGRATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def settings_doc(currency="", mode="auto"):
    later = iso(NOW + dt.timedelta(days=5))
    earlier = iso(NOW - dt.timedelta(days=1))
    return {
        "overrides": {"governance": {"antigravity": {"cap_model": "period", "token_cap": 1000, "cost_cap": 5,
                                                     "currency": currency, "period": "monthly",
                                                     "reset_timezone": "UTC", "enforcement_mode": mode,
                                                     "enforcement_backend": "iam_deny"}}},
        "governance": {
            "exceptions": [
                {"email": "allow@example.com", "type": "allow", "until": later, "note": "launch"},
                {"email": "limit@example.com", "type": "limit", "tokenCap": 500, "costCap": 2800.0,
                 "paidBudget": 20, "until": None, "note": ""},
                {"email": "credit@example.com", "type": "limit", "paidBudget": 30, "creditMonth": 10},
                {"email": "block@example.com", "type": "block", "until": None, "note": "left"},
                {"email": "old@example.com", "type": "allow", "until": earlier},
            ],
            "suspensions": [
                {"email": "susp@example.com", "since": earlier, "until": later, "trigger": "auto"},
                {"email": "approved@example.com", "since": earlier, "until": later, "trigger": "review",
                 "approved": True},
                {"email": "ended@example.com", "since": earlier, "until": earlier, "trigger": "auto"},
            ],
            "deny": {"policyId": "ai-control-plane-caps",
                     "attachments": ["cloudresourcemanager.googleapis.com/projects/demo-project"]},
        },
    }


BUDGETS = {"nodes": [
    {"id": "b_1", "scope": "project", "project": "demo-project", "monthlyPaidUsd": 25, "action": "hard_cap",
     "thresholds": [100]},
    {"id": "b_2", "scope": "unit", "unitId": "u_00000000aa", "monthlyPaidUsd": 10, "action": "suspend",
     "thresholds": [100]},
]}


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_migrate()
        self.server, self.state, self.base = start_fake_caps(FakeCapsState())
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "aux"))
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        self.write(settings_doc())
        with open(os.path.join(self.tmp.name, "aux", "budgets.json"), "w", encoding="utf-8") as fh:
            json.dump(BUDGETS, fh)
        self.env = {"CAPS_API_BASE_URL": self.base, "CAPS_API_KEY": API_KEY}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def write(self, doc):
        with open(self.settings_path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = self.mod.main(["--settings", self.settings_path] + list(args), environ=self.env, out=out)
        text = out.getvalue() + err.getvalue()
        self.assertNotIn(API_KEY, text)          # the key is never printed
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_prints_the_plan_and_sends_nothing(self):
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.state.writes, [])
        self.assertIn("dry run: nothing was sent", out)
        self.assertIn("PUT    /v1/caps/users/allow%40example.com", out)
        self.assertIn("POST   /v1/users/susp%40example.com/block", out)
        self.assertIn("pass --apply-policy", out)
        self.assertIn("unit budget u_00000000aa stays in the control plane", out)
        self.assertIn("acp_freeze_enforcement.sh --delete", out)

    def test_plan_contents(self):
        doc = settings_doc()
        plan = self.mod.build_plan(doc, BUDGETS, {"currency": "USD"}, {}, {})
        by = {(s["method"], s["path"]): s for s in plan["steps"]}
        allow = by[("PUT", "/v1/caps/users/allow%40example.com")]["body"]
        self.assertEqual(allow["type"], "allow")
        self.assertIn("until", allow)
        limit = by[("PUT", "/v1/caps/users/limit%40example.com")]["body"]
        self.assertEqual((limit["token_cap"], limit["cost_cap"]), (500, 2800.0))   # same currency (empty = Caps)
        self.assertEqual(by[("PUT", "/v1/caps/users/block%40example.com")]["body"]["type"], "block")
        self.assertIn(("POST", "/v1/users/block%40example.com/block"), by)
        susp = by[("POST", "/v1/users/susp%40example.com/block")]["body"]
        self.assertEqual(susp["until"], doc["governance"]["suspensions"][0]["until"])
        self.assertIn(("POST", "/v1/users/approved%40example.com/block"), by)
        self.assertNotIn(("POST", "/v1/users/ended%40example.com/block"), by)
        self.assertNotIn(("PUT", "/v1/caps/users/old%40example.com"), by)          # expired rule
        self.assertNotIn(("PUT", "/v1/caps/users/credit%40example.com"), by)       # credit terms only
        project = by[("PUT", "/v1/caps/projects/demo-project")]["body"]
        self.assertEqual(project, {"monthly_usd": 25.0, "action": "hard_cap", "apply": False, "dryRun": False})
        self.assertFalse(any(s["path"] == "/v1/caps/policy" for s in plan["steps"]))

    def test_cost_caps_in_another_currency(self):
        doc = settings_doc(currency="KRW")
        plan = self.mod.build_plan(doc, {}, {"currency": "USD"}, {}, {})
        limit = next(s for s in plan["steps"] if s["target"] == "limit@example.com")
        self.assertNotIn("cost_cap", limit["body"])
        self.assertIn("--cost-fx", limit["warning"])
        plan = self.mod.build_plan(doc, {}, {"currency": "USD"}, {}, {}, cost_fx=1400.0)
        limit = next(s for s in plan["steps"] if s["target"] == "limit@example.com")
        self.assertEqual(limit["body"]["cost_cap"], 2.0)

    def test_apply_then_rerun_is_idempotent(self):
        code, out, _ = self.run_main("--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("allow@example.com", self.state.rules)
        self.assertEqual(self.state.rules["block@example.com"]["type"], "block")
        self.assertIn("susp@example.com", self.state.blocks)
        self.assertIsNotNone(self.state.blocks["susp@example.com"]["until"])
        self.assertIn("demo-project", self.state.project_caps)
        self.assertRegex(out, r"applied \d+/\d+ PUT /v1/caps/users/allow%40example.com \(request req_\d{4}\)")
        policy_writes = [w for w in self.state.writes if w[1] == "/v1/caps/policy"]
        self.assertEqual(policy_writes, [])                  # never without --apply-policy
        before = len(self.state.writes)
        code, out, _ = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertIn("0 call(s)", out)
        self.assertEqual(len(self.state.writes), before)

    def test_apply_policy_overwrites_only_when_asked(self):
        code, _, _ = self.run_main("--apply", "--apply-policy")
        self.assertEqual(code, 0)
        put = [w for w in self.state.writes if w[1] == "/v1/caps/policy"]
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0][2]["token_cap"], 1000)
        self.assertEqual(put[0][2]["metered_surfaces"], ["antigravity"])
        self.assertEqual(put[0][2]["enforcement_mode"], "auto")

    def test_a_failed_call_stops_with_exit_1(self):
        self.state.fail(503, times=1, path_prefix="/v1/caps/users/")
        code, out, _ = self.run_main("--apply")
        self.assertEqual(code, 1)
        self.assertIn("FAILED 1/", out)

    def test_input_errors(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.mod.main(["--settings", "/nope/settings.json"], environ=self.env, out=out), 2)
            self.assertEqual(self.mod.main(["--settings", self.settings_path], environ={}, out=out), 2)
        self.assertIn("CAPS_API_KEY", err.getvalue())

    def test_gcs_locations(self):
        seen = []

        def reader(bucket, obj):
            seen.append((bucket, obj))
            if obj.endswith("settings.json"):
                return json.dumps(settings_doc()).encode("utf-8")
            return None
        self.assertEqual(self.mod.default_budgets_location("gs://b/control-plane/settings.json"),
                         "gs://b/control-plane/aux/budgets.json")
        out = io.StringIO()
        code = self.mod.main(["--settings", "gs://b/control-plane/settings.json"], environ=self.env,
                             gcs_reader=reader, out=out)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [("b", "control-plane/settings.json"), ("b", "control-plane/aux/budgets.json")])

    def test_json_output(self):
        code, out, _ = self.run_main("--json")
        self.assertEqual(code, 0)
        plan = json.loads(out.split("dry run:")[0])
        self.assertIn("steps", plan)


class FreezeScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "gcloud.log")
        self.gcloud = os.path.join(self.tmp.name, "gcloud")
        with open(self.gcloud, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env bash\necho \"$*\" >> \"%s\"\n" % self.log)
        os.chmod(self.gcloud, os.stat(self.gcloud).st_mode | stat.S_IEXEC)
        self.settings = os.path.join(self.tmp.name, "settings.json")
        with open(self.settings, "w", encoding="utf-8") as fh:
            json.dump(settings_doc(mode="auto"), fh)

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args):
        env = dict(os.environ, GCLOUD=self.gcloud)
        return subprocess.run(["bash", FREEZE, "--project", "demo-project", "--settings", self.settings] + list(args),
                              capture_output=True, text=True, env=env, timeout=60, check=False)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            return [line.strip() for line in fh if line.strip()]

    def mode(self):
        with open(self.settings, encoding="utf-8") as fh:
            return json.load(fh)["overrides"]["governance"]["antigravity"]["enforcement_mode"]

    def test_dry_run_prints_and_runs_nothing(self):
        res = self.run_script()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.mode(), "auto")
        out = res.stdout
        self.assertIn("(dry run)", out)
        self.assertIn("scheduler jobs pause ai-control-plane-enforcer --location=us-central1", out)
        self.assertIn("pubsub subscriptions modify-push-config ai-control-plane-agy-usage-push --push-endpoint=",
                      out)
        self.assertNotIn("delete", "\n".join(line for line in out.splitlines() if line.startswith("+")))
        self.assertIn("pass --delete", out)

    def test_dry_run_with_delete_lists_the_deletions(self):
        res = self.run_script("--delete", "--sink-projects", "linked-project1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.calls(), [])
        out = res.stdout
        self.assertIn("scheduler jobs delete ai-control-plane-enforcer", out)
        self.assertIn("pubsub subscriptions delete ai-control-plane-agy-usage-push", out)
        self.assertIn("logging sinks delete ai-control-plane-agy-usage --project=linked-project1", out)
        self.assertIn("iam policies delete ai-control-plane-caps "
                      "--attachment-point=cloudresourcemanager.googleapis.com%2Fprojects%2Fdemo-project", out)

    def test_apply_runs_only_the_reversible_steps(self):
        res = self.run_script("--apply")
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.calls()
        self.assertEqual(self.mode(), "manual")
        self.assertTrue(any(c.startswith("scheduler jobs pause ai-control-plane-enforcer") for c in calls))
        self.assertTrue(any(c.startswith("pubsub subscriptions modify-push-config") for c in calls))
        self.assertFalse(any(" delete " in " %s " % c for c in calls))

    def test_invalid_arguments(self):
        env = dict(os.environ, GCLOUD=self.gcloud)
        res = subprocess.run(["bash", FREEZE], capture_output=True, text=True, env=env, timeout=60, check=False)
        self.assertEqual(res.returncode, 2)
        res = self.run_script("--service", "Bad Name")
        self.assertEqual(res.returncode, 2)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
