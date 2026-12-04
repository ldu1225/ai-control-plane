"""Enterprise org-scale (100 / 300 / 500 projects) stress tests for all controlplane services.

Verifies with an offline counting REST + BigQuery + Caps API fake that:
- Scope discovery discovers 50-500 active projects cleanly via CRM pagination while keeping BigQuery org-wide queries
  unbounded and reusing CRM project metadata instead of firing 300-500 projects.get calls.
- Ctx.rest_fanout_projects prioritizes hub -> pinned -> recently active AI projects -> remaining projects.
- Non-AI spoke 403/404/SERVICE_DISABLED responses are negatively cached across calls and invalidated on writes/refresh.
- Every dashboard endpoint runs with ZERO exceptions and strictly bounded REST calls at 100 and 300 projects
  (never O(N * regions) or O(N * locations)).
- Explicit single-project selection (?project=spoke-250) scans spoke-250 in full with ZERO truncation.
- caps_onboarding_apply parallelizes per-project IAM updates via ctx.run.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import support  # noqa: F401  (puts src/ on sys.path)
from fake_caps_api import API_KEY, FakeCapsState, start_fake_caps

from controlplane import schema, settings_store, timeutil
from controlplane.caps_client import CapsClient
from controlplane.gcp import Gcp, GcpError, QueryResult
from controlplane.security import Identity
from controlplane.services import (
    activity_months,
    agent_activity,
    agent_gateway,
    agents,
    base,
    caps_control,
    caps_governance,
    caps_groups,
    chargeback,
    finops,
    gateway,
    ge_features,
    gemini_enterprise,
    governance,
    model_armor,
    models,
    monitoring,
    notebooklm,
    overview,
    scope,
    telemetry,
    users,
)

HUB = "org-hub-001"
PINNED = ["org-pin-a", "org-pin-b"]
DE_LOCATIONS = ["global", "us", "eu"]
AE_REGIONS = ["us-central1", "asia-northeast3", "europe-west1"]
ADMIN = Identity("admin@example.com", "admin", "google", "u:admin")


def _make_spokes(count):
    return ["spoke-%03d" % i for i in range(1, count + 1)]


def _schema_from(fields):
    return schema.TableSchema.from_dicts(fields)


AUDIT_SCHEMAS = {
    base.AUDIT_ACTIVITY: _schema_from([
        {"name": "timestamp", "type": "TIMESTAMP"},
        {"name": "insertId", "type": "STRING"},
        {"name": "logName", "type": "STRING"},
        {"name": "protopayload_auditlog", "type": "RECORD", "fields": [
            {"name": "serviceName", "type": "STRING"},
            {"name": "methodName", "type": "STRING"},
            {"name": "resourceName", "type": "STRING"},
            {"name": "authenticationInfo", "type": "RECORD", "fields": [
                {"name": "principalEmail", "type": "STRING"},
            ]},
            {"name": "status", "type": "RECORD", "fields": [
                {"name": "code", "type": "INT64"},
                {"name": "message", "type": "STRING"},
            ]},
            {"name": "requestMetadata", "type": "RECORD", "fields": [
                {"name": "callerIp", "type": "STRING"},
                {"name": "callerSuppliedUserAgent", "type": "STRING"},
            ]},
            {"name": "responseJson", "type": "STRING"},
        ]},
    ]),
    base.AUDIT_DATA_ACCESS: _schema_from([
        {"name": "timestamp", "type": "TIMESTAMP"},
        {"name": "insertId", "type": "STRING"},
        {"name": "logName", "type": "STRING"},
        {"name": "protopayload_auditlog", "type": "RECORD", "fields": [
            {"name": "serviceName", "type": "STRING"},
            {"name": "methodName", "type": "STRING"},
            {"name": "resourceName", "type": "STRING"},
            {"name": "authenticationInfo", "type": "RECORD", "fields": [
                {"name": "principalEmail", "type": "STRING"},
            ]},
            {"name": "status", "type": "RECORD", "fields": [
                {"name": "code", "type": "INT64"},
                {"name": "message", "type": "STRING"},
            ]},
            {"name": "requestMetadata", "type": "RECORD", "fields": [
                {"name": "callerIp", "type": "STRING"},
                {"name": "callerSuppliedUserAgent", "type": "STRING"},
            ]},
            {"name": "responseJson", "type": "STRING"},
        ]},
    ]),
    base.GE_MESSAGE: _schema_from([
        {"name": "timestamp", "type": "TIMESTAMP"},
        {"name": "insertId", "type": "STRING"},
        {"name": "logName", "type": "STRING"},
        {"name": "trace", "type": "STRING"},
        {"name": "jsonPayload", "type": "RECORD", "fields": [
            {"name": "user", "type": "STRING"},
            {"name": "content", "type": "RECORD", "fields": [
                {"name": "role", "type": "STRING"},
                {"name": "parts", "type": "RECORD", "mode": "REPEATED", "fields": [
                    {"name": "text", "type": "STRING"},
                ]},
            ]},
        ]},
    ]),
    base.GE_ACTIVITY: _schema_from([
        {"name": "timestamp", "type": "TIMESTAMP"},
        {"name": "insertId", "type": "STRING"},
        {"name": "logName", "type": "STRING"},
        {"name": "trace", "type": "STRING"},
        {"name": "jsonPayload", "type": "RECORD", "fields": [
            {"name": "userIamPrincipal", "type": "STRING"},
            {"name": "logMetadata", "type": "RECORD", "fields": [
                {"name": "methodName", "type": "STRING"},
            ]},
            {"name": "request", "type": "RECORD", "fields": [
                {"name": "query", "type": "RECORD", "fields": [
                    {"name": "text", "type": "STRING"},
                ]},
                {"name": "agentsSpec", "type": "RECORD", "fields": [
                    {"name": "agentSpecs", "type": "RECORD", "mode": "REPEATED", "fields": [
                        {"name": "agentId", "type": "STRING"},
                        {"name": "scheduleId", "type": "STRING"},
                    ]},
                ]},
            ]},
            {"name": "response", "type": "RECORD", "fields": [
                {"name": "assistToken", "type": "STRING"},
                {"name": "fileId", "type": "STRING"},
            ]},
        ]},
    ]),
    base.ARMOR_OPS: _schema_from([
        {"name": "timestamp", "type": "TIMESTAMP"},
        {"name": "insertId", "type": "STRING"},
        {"name": "logName", "type": "STRING"},
        {"name": "labels", "type": "RECORD", "fields": [
            {"name": "modelarmor_googleapis_com_client_correlation_id", "type": "STRING"},
            {"name": "modelarmor_googleapis_com_template_id", "type": "STRING"},
        ]},
        {"name": "jsonPayload", "type": "RECORD", "fields": [
            {"name": "operationType", "type": "STRING"},
            {"name": "sanitizationInput", "type": "RECORD", "fields": [
                {"name": "text", "type": "STRING"},
            ]},
            {"name": "sanitizationResult", "type": "RECORD", "fields": [
                {"name": "sanitizationVerdict", "type": "STRING"},
                {"name": "sanitizationVerdictReason", "type": "STRING"},
            ]},
        ]},
    ]),
}

BILLING_SCHEMA = _schema_from([
    {"name": "usage_start_time", "type": "TIMESTAMP"},
    {"name": "cost", "type": "FLOAT64"},
    {"name": "currency", "type": "STRING"},
    {"name": "billing_account_id", "type": "STRING"},
    {"name": "service", "type": "RECORD", "fields": [{"name": "description", "type": "STRING"}]},
    {"name": "sku", "type": "RECORD", "fields": [{"name": "description", "type": "STRING"}]},
    {"name": "project", "type": "RECORD", "fields": [{"name": "id", "type": "STRING"}]},
    {"name": "usage", "type": "RECORD", "fields": [
        {"name": "amount", "type": "FLOAT64"},
        {"name": "unit", "type": "STRING"},
        {"name": "amount_in_pricing_units", "type": "FLOAT64"},
        {"name": "pricing_unit", "type": "STRING"},
    ]},
    {"name": "credits", "type": "RECORD", "mode": "REPEATED", "fields": [
        {"name": "amount", "type": "FLOAT64"},
        {"name": "type", "type": "STRING"},
        {"name": "name", "type": "STRING"},
    ]},
])


class CountingRegistry:
    """Offline BigQuery SchemaRegistry backed by synthetic central audit and billing schemas."""

    def __init__(self, central_project=HUB, audit_dataset="ge_analytics", billing_dataset="billing_ds",
                 billing_table="gcp_billing_export_v1"):
        self.central_project = central_project
        self.audit_dataset = audit_dataset
        self.billing_dataset = billing_dataset
        self.billing_table = billing_table
        self.table_calls = 0

    def dataset_location(self, project, dataset, quota_project):  # pylint: disable=unused-argument
        return "US"

    def tables(self, project, dataset, quota_project, max_bytes):  # pylint: disable=unused-argument
        self.table_calls += 1
        if project == self.central_project and dataset == self.audit_dataset:
            return {name: {"kind": "plain", "latest": name} for name in AUDIT_SCHEMAS}
        return {}

    def schema(self, project, dataset, table, quota_project):  # pylint: disable=unused-argument
        sch = AUDIT_SCHEMAS.get(table)
        if sch is None:
            raise GcpError("not_found", status=404, message="table not found")
        return {"schema": sch, "rows": 10, "bytes": 4096, "modified": "2026-11-01T00:00:00Z"}

    def source(self, project, dataset, logical, quota_project, max_bytes):  # pylint: disable=unused-argument
        sch = AUDIT_SCHEMAS.get(logical)
        if sch is None or project != self.central_project or dataset != self.audit_dataset:
            return None
        return schema.Source(project, dataset, logical, "plain", logical, sch, location="US")

    def table_source(self, project, dataset, table, quota_project):  # pylint: disable=unused-argument
        if dataset == self.billing_dataset and table == self.billing_table:
            return schema.Source(project, dataset, table, "plain", table, BILLING_SCHEMA, location="US")
        raise GcpError("not_found", status=404, message="billing table not found")


class CountingOrgCloud:
    """In-memory Google Cloud REST + BigQuery fake for 100/300/500-project stress testing."""

    def __init__(self, spoke_projects, *, special_spokes=None, disabled_spokes=None, denied_spokes=None,
                 not_found_spokes=None):
        self.spokes = list(spoke_projects)
        self.all_crm = [HUB] + list(PINNED) + self.spokes
        self.special = dict(special_spokes or {})  # pid -> dict of seeded resources
        self.disabled = set(disabled_spokes or ())
        self.denied = set(denied_spokes or ())
        self.not_found = set(not_found_spokes or ())
        self.rest_calls = []
        self.bq_calls = []
        self.lock = threading.Lock()
        self.iam_policies = {}

    def reset_counts(self):
        with self.lock:
            self.rest_calls.clear()
            self.bq_calls.clear()

    def rest_count(self, exclude_crm_search=False):
        with self.lock:
            if not exclude_crm_search:
                return len(self.rest_calls)
            return sum(1 for _, url, _ in self.rest_calls if not url.endswith("/projects:search"))

    def projects_touched(self, *, exclude_crm_search=True):
        out = set()
        with self.lock:
            for _, url, _ in self.rest_calls:
                if exclude_crm_search and url.endswith("/projects:search"):
                    continue
                _, _, proj, _, _ = base._url_scope(url)  # pylint: disable=protected-access
                if proj:
                    out.add(proj)
        return out

    def query(self, sql, params=None, **kwargs):  # pylint: disable=unused-argument
        with self.lock:
            self.bq_calls.append((sql, dict(params or {})))
        return QueryResult([], [], 0, 0)

    def request(self, method, url, *, quota_project=None, params=None, json_body=None, **kwargs):  # pylint: disable=unused-argument
        with self.lock:
            self.rest_calls.append((method, url, dict(params or {}) if isinstance(params, dict) else params))
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""

        # Cloud Resource Manager projects:search (paginated)
        if host == "cloudresourcemanager.googleapis.com" and path == "/v3/projects:search":
            pdict = dict(params or {}) if isinstance(params, dict) else {}
            start = int(pdict.get("pageToken") or 0)
            psize = min(300, max(1, int(pdict.get("pageSize") or 100)))
            chunk = self.all_crm[start:start + psize]
            items = [{
                "projectId": pid,
                "name": "projects/%d" % (100000 + idx),
                "displayName": "Project %s" % pid,
                "state": "ACTIVE",
                "parent": "organizations/999000111",
                "labels": {"env": "prod", "team": "platform"},
            } for idx, pid in enumerate(chunk, start=start)]
            payload = {"projects": items}
            if start + psize < len(self.all_crm):
                payload["nextPageToken"] = str(start + psize)
            return payload, {}

        # CRM v3 organizations.get
        if host == "cloudresourcemanager.googleapis.com" and path.startswith("/v3/organizations/"):
            return {"name": path.lstrip("/v3/"), "directoryCustomerId": "C01234abc"}, {}

        # CRM v3 projects.get
        if host == "cloudresourcemanager.googleapis.com" and path.startswith("/v3/projects/") and ":" not in path:
            pid = path.rsplit("/", 1)[-1]
            return {"projectId": pid, "name": "projects/123456", "displayName": "Display %s" % pid,
                    "parent": "organizations/999000111", "labels": {"env": "prod"}}, {}

        # CRM IAM testIamPermissions / getIamPolicy / setIamPolicy
        if host == "cloudresourcemanager.googleapis.com" and path.endswith(":testIamPermissions"):
            perms = list((json_body or {}).get("permissions") or ())
            return {"permissions": perms}, {}
        if host == "cloudresourcemanager.googleapis.com" and path.endswith(":getIamPolicy"):
            res_key = path.split("/", 2)[-1].split(":", 1)[0]
            pol = self.iam_policies.get(res_key, {
                "version": 3,
                "etag": "etag-1",
                "bindings": [{"role": "roles/aiplatform.user", "members": ["group:eng@example.com"]}],
            })
            return dict(pol), {}
        if host == "cloudresourcemanager.googleapis.com" and path.endswith(":setIamPolicy"):
            res_key = path.split("/", 2)[-1].split(":", 1)[0]
            self.iam_policies[res_key] = dict((json_body or {}).get("policy") or {})
            return self.iam_policies[res_key], {}

        _, _, proj, loc, _ = base._url_scope(url)  # pylint: disable=protected-access
        if proj and proj != HUB:
            if proj in self.disabled:
                raise GcpError("denied", status=403,
                               message="API has not been used in project %s before or it is disabled. SERVICE_DISABLED"
                               % proj, reason="PERMISSION_DENIED")
            if proj in self.denied:
                raise GcpError("denied", status=403, message="Permission denied on %s" % proj,
                               reason="PERMISSION_DENIED")
            if proj in self.not_found:
                raise GcpError("not_found", status=404, message="Resource not found in %s" % proj,
                               reason="NOT_FOUND")

        spec = self.special.get(proj, {})

        # Discovery Engine: licenseConfigs / userLicenses / engines / devToolsConfig / widgetConfigs / assistants / agents
        if "discoveryengine.googleapis.com" in host:
            if path.endswith("/licenseConfigs"):
                cfgs = spec.get("licenseConfigs", [])
                if proj == HUB and loc == "global" and not cfgs:
                    cfgs = [{
                        "name": "projects/%s/locations/global/licenseConfigs/hub-cfg" % HUB,
                        "displayName": "Hub GE License",
                        "state": "ACTIVE",
                        "licenseCount": "50",
                        "subscriptionTier": "SUBSCRIPTION_TIER_ENTERPRISE",
                    }]
                return {"licenseConfigs": [c for c in cfgs if c.get("_loc", loc) == loc]}, {}
            if path.endswith("/userLicenses"):
                users_list = spec.get("userLicenses", [])
                if proj == HUB and loc == "global" and not users_list:
                    users_list = [{"userPrincipal": "alice@example.com", "licenseAssignmentState": "ASSIGNED",
                                   "licenseConfig": "projects/%s/locations/global/licenseConfigs/hub-cfg" % HUB}]
                return {"userLicenses": [u for u in users_list if u.get("_loc", loc) == loc]}, {}
            if path.endswith("/engines"):
                engs = spec.get("engines", [])
                return {"engines": [e for e in engs if e.get("_loc", loc) == loc]}, {}
            if path.endswith("/assistants"):
                return {"assistants": []}, {}
            if path.endswith("/agents"):
                return {"agents": []}, {}
            if path.endswith("/devToolsConfig"):
                cfg = spec.get("devToolsConfig")
                if cfg and cfg.get("_loc", loc) == loc:
                    return dict(cfg), {}
                return {"name": "projects/%s/locations/%s/devToolsConfig" % (proj, loc),
                        "devToolsEnabled": proj == HUB and loc == "global",
                        "loggingConfig": {"metadataLoggingEnabled": True}}, {}
            if "/widgetConfigs/" in path:
                raise GcpError("not_found", status=404, message="no widget config")
            return {}, {}

        # Vertex AI Reasoning Engines
        if "aiplatform.googleapis.com" in host and path.endswith("/reasoningEngines"):
            re_items = spec.get("reasoningEngines", [])
            return {"reasoningEngines": [e for e in re_items if e.get("_region", loc) == loc]}, {}

        # Network Services / Network Security (Agent Gateway)
        if host == "networkservices.googleapis.com":
            if path.endswith("/agentGateways"):
                return {"agentGateways": list(spec.get("agentGateways", []))}, {}
            if path.endswith("/authzExtensions"):
                return {"authzExtensions": []}, {}
            if path.endswith("/telemetryPolicies"):
                return {"telemetryPolicies": []}, {}
        if host == "networksecurity.googleapis.com" and path.endswith("/authzPolicies"):
            return {"authzPolicies": []}, {}

        # Cloud Monitoring
        if host == "monitoring.googleapis.com" and path.endswith("/timeSeries"):
            return {"timeSeries": list(spec.get("timeSeries", []))}, {}

        # Cloud Logging
        if host == "logging.googleapis.com":
            if path.endswith("/logs"):
                logs = spec.get("logs", ["projects/%s/logs/cloudaudit.googleapis.com%%2Factivity" % proj])
                return {"logNames": list(logs)}, {}
            if path.endswith("/entries:list"):
                return {"entries": []}, {}
            if path.endswith("/sinks"):
                return {"sinks": []}, {}
            if path.endswith("/monitoredResourceDescriptors"):
                return {"resourceDescriptors": []}, {}

        # BigQuery datasets.list
        if host == "bigquery.googleapis.com" and path.endswith("/datasets"):
            return {"datasets": [{"datasetReference": {"datasetId": "ge_analytics"}}]}, {}

        # Service Usage
        if host == "serviceusage.googleapis.com" and path.endswith("/services"):
            return {"services": []}, {}

        # Cloud Identity
        if host == "cloudidentity.googleapis.com":
            return {"groups": []}, {}

        return {}, {}


class OrgScaleStressTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.caps_state = FakeCapsState()
        cls.caps_state.hub_project = HUB
        cls.caps_state.scan_all_projects = True
        cls.caps_server, cls.caps_state, cls.caps_url = start_fake_caps(cls.caps_state)

    @classmethod
    def tearDownClass(cls):
        cls.caps_server.shutdown()
        cls.caps_server.server_close()

    def _build_env(self, num_spokes, *, with_caps=True, with_billing=True, scope_max=500,
                   selected_project="all", special_spokes=None, disabled_spokes=None,
                   denied_spokes=None, not_found_spokes=None, extra_params=None):
        spokes = _make_spokes(num_spokes)
        cloud = CountingOrgCloud(
            spokes,
            special_spokes=special_spokes,
            disabled_spokes=disabled_spokes,
            denied_spokes=denied_spokes,
            not_found_spokes=not_found_spokes,
        )
        gcp = Gcp()
        gcp.request = cloud.request
        gcp.query = cloud.query
        self.addCleanup(lambda: [p.shutdown(wait=False) for p in (gcp.pool, gcp.subpool, gcp.orchestrator)])

        ws = {
            "project_id": HUB,
            "projects": list(PINNED),
            "scan_all_projects": True,
            "scope_type": "projects",
            "scope_max_projects": scope_max,
            "audit_project": HUB,
            "audit_dataset": "ge_analytics",
            "discovery_engine_locations": list(DE_LOCATIONS),
            "agent_engine_regions": list(AE_REGIONS),
            "timezone": "UTC",
            "billing": {
                "project_id": HUB if with_billing else "",
                "dataset": "billing_ds" if with_billing else "",
                "table": "gcp_billing_export_v1" if with_billing else "",
                "account_id": "012345-6789AB-CDEF01" if with_billing else "",
            },
        }
        settings = support.make_settings(workspace=ws)
        app = support.FakeApp()
        app.gcp = gcp
        app.registry = CountingRegistry(central_project=HUB)
        app.settings = settings_store.SettingsManager(settings, settings_store.MemoryStore())
        if with_caps:
            self.caps_state.managed_projects = {HUB} | set(PINNED) | set(spokes)
            app.caps_client = CapsClient(self.caps_url, API_KEY, environ={})
        else:
            app.caps_client = None

        params = {"project": selected_project}
        if extra_params:
            params.update(extra_params)
        rng = timeutil.DateRange(dt.date(2026, 11, 1), dt.date(2026, 11, 7), "day", "UTC")
        ctx = base.Ctx(app, settings, 1, ADMIN, params=params, rng=rng)
        return cloud, app, settings, rng, ctx

    def _fresh_ctx(self, app, settings, rng, *, selected_project="all", extra_params=None, body=None):
        app.cache.clear()
        params = {"project": selected_project}
        if extra_params:
            params.update(extra_params)
        return base.Ctx(app, settings, 1, ADMIN, params=params, body=body or {}, rng=rng)

    # ------------------------------------------------------------------
    # 1. 500-project discovery, metadata reuse, unbounded BQ central sink
    # ------------------------------------------------------------------
    def test_scope_500_project_discovery_metadata_reuse_and_unbounded_bq(self):
        self.assertEqual(scope.DEFAULT_MAX_PROJECTS, 500)
        # 1 hub + 2 pinned + 497 spokes = 500 total active projects -> all 500 discovered cleanly, truncated=False!
        cloud, app, settings, rng, ctx = self._build_env(497, scope_max=None)
        ctx.ws["scope_max_projects"] = None
        all_p = ctx.all_projects
        self.assertEqual(len(all_p), 500)
        crm_search_calls = sum(1 for _, u, _ in cloud.rest_calls if u.endswith("/projects:search"))
        self.assertLessEqual(crm_search_calls, 3)

        # scope.scope_projects reuses CRM metadata instead of firing 500 projects.get calls!
        cloud.reset_counts()
        sp = scope.scope_projects(ctx)
        self.assertEqual(sp["counts"]["total"], 500)
        self.assertEqual(sp["maxProjects"], 500)
        self.assertFalse(sp["truncated"])
        proj_get_calls = sum(1 for _, u, _ in cloud.rest_calls if "/v3/projects/" in u and ":" not in u)
        self.assertEqual(proj_get_calls, 0)

        # Over 500 projects (505 spokes -> 508 total) cleanly reports truncated=True at the 500 ceiling.
        _, _, _, _, ctx_over = self._build_env(505, scope_max=None)
        ctx_over.ws["scope_max_projects"] = None
        sp_over = scope.scope_projects(ctx_over)
        self.assertEqual(sp_over["counts"]["total"], 500)
        self.assertTrue(sp_over["truncated"])

        # Central audit BQ source has NO project_filter allowlist on selected_project == "all" (100% org coverage!)
        src_all = ctx.audit_source(base.GE_ACTIVITY)
        self.assertIsNotNone(src_all)
        self.assertIsNone(src_all.project_filter)

        # Selecting spoke-450 filters BQ cleanly to spoke-450.
        ctx_450 = base.Ctx(app, settings, 1, ADMIN, params={"project": "spoke-450"}, rng=rng)
        src_450 = ctx_450.audit_source(base.GE_ACTIVITY)
        self.assertIsNotNone(src_450)
        self.assertEqual(src_450.project_filter, ("spoke-450",))

    # ------------------------------------------------------------------
    # 2. Ctx.rest_fanout_projects priority + single spoke override
    # ------------------------------------------------------------------
    def test_rest_fanout_projects_priority_and_single_spoke_override(self):
        _, app, settings, rng, ctx = self._build_env(300)
        # Seed recently active AI projects from BQ/Caps telemetry.
        base.note_active_projects(ctx, ["spoke-250", "spoke-180"])
        selected, total, truncated = ctx.rest_fanout_projects(limit=25)
        self.assertEqual(total, 303)
        self.assertTrue(truncated)
        self.assertEqual(len(selected), 25)
        # Exact priority: hub -> pinned -> active AI projects -> discovery order.
        self.assertEqual(selected[:5], [HUB, PINNED[0], PINNED[1], "spoke-250", "spoke-180"])

        # Explicit single-spoke selection NEVER truncates.
        ctx_single = base.Ctx(app, settings, 1, ADMIN, params={"project": "spoke-250"}, rng=rng)
        sel1, tot1, trunc1 = ctx_single.rest_fanout_projects(limit=25)
        self.assertEqual((sel1, tot1, trunc1), (["spoke-250"], 1, False))

    # ------------------------------------------------------------------
    # 3. Negative caching for non-AI spokes (403 / 404 / SERVICE_DISABLED)
    # ------------------------------------------------------------------
    def test_spoke_negative_caching_blocks_repeat_dead_api_calls(self):
        spokes = _make_spokes(12)
        cloud, app, settings, rng, ctx = self._build_env(
            12,
            disabled_spokes=spokes[:4],
            denied_spokes=spokes[4:8],
            not_found_spokes=spokes[8:12],
        )
        # Warm CRM discovery first, then clear REST counter.
        _ = ctx.all_projects
        cloud.reset_counts()

        # First call hits each dead spoke once and populates negative cache.
        ge_features.dev_tools_inventory(ctx)
        first_calls = cloud.rest_count(exclude_crm_search=True)
        self.assertGreater(first_calls, 0)

        # Second call on a fresh Ctx (same app, without app.cache.clear()) must skip ALL dead spokes!
        cloud.reset_counts()
        ctx2 = base.Ctx(app, settings, 1, ADMIN, params={"project": "all"}, rng=rng)
        ge_features.dev_tools_inventory(ctx2)
        second_calls = cloud.rest_count(exclude_crm_search=True)
        self.assertLess(second_calls, first_calls)
        touched_second = cloud.projects_touched(exclude_crm_search=True)
        self.assertFalse(touched_second & set(spokes), "Dead spokes were re-hit: %s" % sorted(touched_second))

        # ?refresh=1 bypasses negative cache so freshly enabled APIs are visible on manual refresh.
        cloud.reset_counts()
        ctx_refresh = base.Ctx(app, settings, 1, ADMIN, params={"project": "all", "refresh": "1"}, rng=rng)
        ge_features.dev_tools_inventory(ctx_refresh)
        self.assertGreater(cloud.rest_count(exclude_crm_search=True), second_calls)

    # ------------------------------------------------------------------
    # 4. 100-project and 300-project full dashboard stress tests
    # ------------------------------------------------------------------
    def _run_org_scale_matrix(self, num_spokes):
        cloud, app, settings, rng, ctx0 = self._build_env(num_spokes, with_caps=True, with_billing=True)
        _ = ctx0.all_projects  # verify discovery succeeds
        self.assertEqual(len(ctx0.all_projects), num_spokes + 1 + len(PINNED))

        # Every endpoint runs on cold app.cache (except CRM discovery cached right before measuring)
        # to guarantee TRUE cold-start REST counts stay strictly bounded.
        def run_endpoint(name, fn, max_rest, *, with_caps=True, with_billing=True, expect_trunc_warn=False):
            c_cloud, c_app, c_settings, c_rng, _ = self._build_env(
                num_spokes, with_caps=with_caps, with_billing=with_billing
            )
            c_ctx = base.Ctx(c_app, c_settings, 1, ADMIN, params={"project": "all"}, rng=c_rng)
            # Pre-populate CRM discovery so we measure the endpoint's own REST calls cleanly.
            _ = c_ctx.all_projects
            c_cloud.reset_counts()
            out = fn(c_ctx)
            rest_calls = c_cloud.rest_count(exclude_crm_search=True)
            self.assertFalse(
                any(w.get("code") == "internal_error" for w in c_ctx.warnings),
                "[%d projects] %s emitted internal_error: %s" % (num_spokes, name, c_ctx.warnings),
            )
            self.assertLessEqual(
                rest_calls, max_rest,
                "[%d projects] %s fired %d REST calls (limit %d)" % (num_spokes, name, rest_calls, max_rest),
            )
            if expect_trunc_warn:
                self.assertTrue(
                    any(w.get("code") == "truncated" for w in c_ctx.warnings),
                    "[%d projects] %s missing non-fatal truncated notice: %s" % (num_spokes, name, c_ctx.warnings),
                )
            return out, rest_calls, c_ctx

        # 1. Overview (with Caps + Billing)
        run_endpoint("overview.summary[caps+billing]", overview.summary, max_rest=80)
        # 2. Overview (worst-case fallback: no Caps, no Billing)
        run_endpoint("overview.summary[no-caps,no-billing]", overview.summary, max_rest=100,
                     with_caps=False, with_billing=False)
        # 3. Models (with Caps + without Caps)
        run_endpoint("models.usage[caps]", models.usage, max_rest=25)
        run_endpoint("models.usage[no-caps]", models.usage, max_rest=30, with_caps=False)
        # 4. Gemini Enterprise summary + licenses + features + dev-tools
        run_endpoint("gemini_enterprise.summary", gemini_enterprise.summary, max_rest=0)
        lic_out, _, _ = run_endpoint("gemini_enterprise.licenses", gemini_enterprise.licenses,
                                     max_rest=30, expect_trunc_warn=True)
        self.assertTrue(lic_out.get("truncated"))
        feat_out, _, _ = run_endpoint("ge_features.inventory", ge_features.inventory,
                                      max_rest=35, expect_trunc_warn=True)
        self.assertTrue(feat_out.get("truncated"))
        dt_out, _, _ = run_endpoint("ge_features.dev_tools_inventory", ge_features.dev_tools_inventory,
                                    max_rest=40, expect_trunc_warn=True)
        self.assertTrue(dt_out.get("truncated"))
        # 5. Agents registry + deployments
        run_endpoint("agents.registry", agents.registry, max_rest=55, expect_trunc_warn=True)
        run_endpoint("agents.deployments", agents.deployments, max_rest=40)
        # 6. Agent Gateway (v1 inventory) + Legacy Gateway (audit + monitoring)
        gw_out, _, _ = run_endpoint("agent_gateway.inventory", agent_gateway.inventory,
                                    max_rest=80, expect_trunc_warn=True)
        self.assertTrue(gw_out["scope"].get("truncated"))
        run_endpoint("gateway.summary", gateway.summary, max_rest=15)
        # 7. Model Armor summary + events (pure BQ)
        run_endpoint("model_armor.summary", model_armor.summary, max_rest=0)
        run_endpoint("model_armor.events", model_armor.events, max_rest=0)
        # 8. Telemetry discovery
        run_endpoint("telemetry.discover", telemetry.discover, max_rest=55, expect_trunc_warn=True)
        # 9. FinOps summary (billing export AND token_estimate fallback)
        run_endpoint("finops.summary[billing]", finops.summary, max_rest=0)
        run_endpoint("finops.summary[token-est]", finops.summary, max_rest=15, with_billing=False)
        # 10. Users
        run_endpoint("users.list_users", users.list_users, max_rest=60)
        # 11. Governance helpers
        gov_dt, _, _ = run_endpoint("governance.dev_tools_logging_status",
                                    governance.dev_tools_logging_status, max_rest=30)
        self.assertTrue(gov_dt.get("truncated"))
        run_endpoint("governance.license_credits", governance.license_credits, max_rest=30)
        # 12. Caps Governance: status, project_coverage, caps_onboarding_plan, enforcement_status
        run_endpoint("caps_governance.status", caps_governance.status, max_rest=75)
        cov_out, _, _ = run_endpoint("caps_governance.project_coverage",
                                     lambda c: caps_governance.project_coverage(c), max_rest=5)
        self.assertTrue(cov_out["truncated"])
        self.assertEqual(cov_out["totalProjects"], caps_governance.MAX_COVERAGE_PROJECTS)
        self.assertEqual(cov_out["workspaceTotalProjects"], num_spokes + 1 + len(PINNED))
        run_endpoint("caps_governance.caps_onboarding_plan", caps_governance.caps_onboarding_plan, max_rest=50)
        run_endpoint("caps_governance.enforcement_status", caps_governance.enforcement_status, max_rest=25)
        # 13. Caps Control (project spend caps / quotas BFF) & Caps Groups
        run_endpoint("caps_control.project_caps", caps_control.project_caps, max_rest=25)
        grp_out, _, _ = run_endpoint("caps_groups.discover_iam_groups", caps_groups.discover_iam_groups, max_rest=25)
        self.assertTrue(grp_out["truncated"])
        # 14. Chargeback, Scope, Activity Months, NotebookLM, Agent Activity
        run_endpoint("chargeback.summary", chargeback.summary, max_rest=35)
        run_endpoint("scope.scope_projects", scope.scope_projects, max_rest=10)
        run_endpoint("activity_months.discover", activity_months.discover, max_rest=15, with_billing=False)
        run_endpoint("notebooklm.summary", notebooklm.summary, max_rest=0)
        run_endpoint("agent_activity.summary", agent_activity.summary, max_rest=0)

    def test_100_project_org_every_endpoint_bounded_and_clean(self):
        self._run_org_scale_matrix(100)

    def test_300_project_org_every_endpoint_bounded_and_clean(self):
        self._run_org_scale_matrix(300)

    def test_500_project_org_every_endpoint_bounded_and_clean(self):
        # 1 hub + 2 pinned + 497 spokes = 500 projects (full org discovery ceiling).
        self._run_org_scale_matrix(497)

    def test_scope_ge_filter_bounded_at_300_projects(self):
        cloud, app, settings, rng, ctx = self._build_env(300)
        items = [{"id": p, "name": p} for p in ctx.all_projects]
        cloud.reset_counts()
        kept = scope._ge_filter(ctx, items)  # pylint: disable=protected-access
        rest_calls = cloud.rest_count(exclude_crm_search=True)
        # Bounded to <= 30 REST calls instead of 303 * 3 = 909 calls!
        self.assertLessEqual(rest_calls, 35)
        # Hub has a license config so it is classified ge=True; overflow spokes stay ge=None (unknown, not dropped).
        by_id = {it["id"]: it for it in kept}
        self.assertTrue(by_id[HUB]["ge"])
        self.assertIsNone(by_id["spoke-250"]["ge"])

    # ------------------------------------------------------------------
    # 5. Explicit single-spoke selection ?project=spoke-250 (no truncation!)
    # ------------------------------------------------------------------
    def test_single_spoke_250_scans_cleanly_without_truncation(self):
        target = "spoke-250"
        special = {
            target: {
                "licenseConfigs": [{
                    "_loc": "eu",
                    "name": "projects/%s/locations/eu/licenseConfigs/s250-lic" % target,
                    "displayName": "Spoke 250 EU Seats",
                    "state": "ACTIVE",
                    "licenseCount": "42",
                    "subscriptionTier": "SUBSCRIPTION_TIER_ENTERPRISE",
                }],
                "userLicenses": [{
                    "_loc": "eu",
                    "userPrincipal": "spoke250-user@example.com",
                    "licenseAssignmentState": "ASSIGNED",
                    "licenseConfig": "projects/%s/locations/eu/licenseConfigs/s250-lic" % target,
                }],
                "reasoningEngines": [{
                    "_region": "asia-northeast3",
                    "name": "projects/%s/locations/asia-northeast3/reasoningEngines/eng-250" % target,
                    "displayName": "Spoke 250 Reasoning Agent",
                    "createTime": "2026-06-01T00:00:00Z",
                    "spec": {"agentFramework": "google-adk"},
                }],
                "engines": [{
                    "_loc": "us",
                    "name": "projects/%s/locations/us/collections/default_collection/engines/ge-app-250" % target,
                    "displayName": "Spoke 250 GE App",
                    "appType": "APP_TYPE_INTRANET",
                    "features": {"agent-gallery": "FEATURE_STATE_ON"},
                }],
                "devToolsConfig": {
                    "_loc": "eu",
                    "name": "projects/%s/locations/eu/devToolsConfig" % target,
                    "devToolsEnabled": True,
                    "loggingConfig": {"metadataLoggingEnabled": True},
                    "modelConfig": {"allowedModels": ["gemini-2.5-pro"]},
                },
                "agentGateways": [{
                    "name": "projects/%s/locations/asia-northeast3/agentGateways/gw-250" % target,
                    "protocols": ["MCP"],
                    "googleManaged": {"governedAccessPath": "AGENT_TO_ANYWHERE"},
                    "registries": ["//agentregistry.googleapis.com/projects/%s/locations/asia-northeast3" % target],
                }],
                "timeSeries": [{
                    "resource": {"labels": {"model_user_id": "gemini-2.5-pro"}},
                    "metric": {"labels": {"type": "input"}},
                    "points": [{"interval": {"endTime": "2026-11-05T23:59:59Z"}, "value": {"int64Value": "12345"}}],
                }],
                "logs": ["projects/%s/logs/custom-spoke-250-log" % target],
            }
        }
        cloud, app, settings, rng, ctx = self._build_env(
            300, selected_project=target, special_spokes=special, with_caps=False, with_billing=False
        )
        # Warm CRM discovery (so spoke-250 is in all_projects), then verify ctx.projects == [target]
        self.assertEqual(ctx.projects, [target])
        cloud.reset_counts()

        # Licenses scans spoke-250 across all 3 DE locations with ZERO truncation.
        lic = gemini_enterprise.licenses(ctx)
        self.assertFalse(lic.get("truncated"))
        self.assertEqual(lic["purchased"], 42)
        self.assertEqual(lic["assigned"], 1)
        self.assertEqual(lic["users"][0]["email"], "spoke250-user@example.com")
        self.assertEqual(cloud.projects_touched(), {target})

        # Agents registry finds spoke-250 reasoning engine across all 3 regions with ZERO truncation.
        cloud.reset_counts()
        ctx_ag = self._fresh_ctx(app, settings, rng, selected_project=target)
        _ = ctx_ag.all_projects
        cloud.reset_counts()
        reg = agents.registry(ctx_ag)
        self.assertIn("Spoke 250 Reasoning Agent", [a["name"] for a in reg["agents"]])
        self.assertFalse(any(w["code"] == "truncated" for w in ctx_ag.warnings))
        self.assertEqual(cloud.projects_touched(), {target})

        # GE features inventory finds spoke-250 app with ZERO truncation.
        ctx_fe = self._fresh_ctx(app, settings, rng, selected_project=target)
        _ = ctx_fe.all_projects
        cloud.reset_counts()
        inv = ge_features.inventory(ctx_fe)
        self.assertFalse(inv["truncated"])
        self.assertEqual([a["engineId"] for a in inv["apps"]], ["ge-app-250"])
        self.assertEqual(cloud.projects_touched(), {target})

        # GE dev-tools inventory finds spoke-250 EU devToolsConfig with ZERO truncation.
        ctx_dt = self._fresh_ctx(app, settings, rng, selected_project=target)
        _ = ctx_dt.all_projects
        cloud.reset_counts()
        dt_inv = ge_features.dev_tools_inventory(ctx_dt)
        self.assertFalse(dt_inv["truncated"])
        self.assertTrue(any(c["project"] == target and c["location"] == "eu" and c["devToolsEnabled"]
                            for c in dt_inv["configs"]))
        self.assertEqual(cloud.projects_touched(), {target})

        # Agent Gateway inventory finds gw-250 with ZERO truncation.
        ctx_gw = self._fresh_ctx(app, settings, rng, selected_project=target)
        _ = ctx_gw.all_projects
        cloud.reset_counts()
        gw_inv = agent_gateway.inventory(ctx_gw)
        self.assertFalse(gw_inv["scope"].get("truncated"))
        self.assertEqual([g["name"] for g in gw_inv["gateways"]], ["gw-250"])
        self.assertEqual(cloud.projects_touched(), {target})

        # Monitoring token_counts reads spoke-250 with ZERO truncation.
        ctx_mon = self._fresh_ctx(app, settings, rng, selected_project=target)
        _ = ctx_mon.all_projects
        cloud.reset_counts()
        counts, _ = monitoring.token_counts(ctx_mon, rng.start_ts(), rng.end_ts())
        self.assertIn("gemini-2.5-pro", counts)
        self.assertEqual(sum(counts["gemini-2.5-pro"]["total"].values()), 12345)
        self.assertEqual(cloud.projects_touched(), {target})

        # Telemetry discovery lists custom-spoke-250-log with ZERO truncation.
        ctx_tel = self._fresh_ctx(app, settings, rng, selected_project=target)
        _ = ctx_tel.all_projects
        cloud.reset_counts()
        tel = telemetry.discover(ctx_tel)
        self.assertTrue(any(lg["shortName"] == "custom-spoke-250-log" for lg in tel["logs"] or ()))
        self.assertFalse(any(w["code"] == "truncated" for w in ctx_tel.warnings))

    # ------------------------------------------------------------------
    # 6. Parallel caps_onboarding_apply via ctx.run
    # ------------------------------------------------------------------
    def test_caps_onboarding_apply_runs_in_parallel_via_ctx_run(self):
        targets = ["spoke-%03d" % i for i in range(1, 13)]
        cloud, app, settings, rng, probe_ctx = self._build_env(20, with_caps=True)
        # Pre-seed spoke-002 with the exact service accounts reported by Caps API health so it is already_granted.
        hub_meta = caps_governance._caps_hub_metadata(probe_ctx)  # pylint: disable=protected-access
        all_api_roles = caps_governance.CAPS_API_MANAGED_ROLES
        all_enf_roles = caps_governance.CAPS_ENFORCER_MANAGED_ROLES
        api_member = "serviceAccount:%s" % hub_meta["runtimeServiceAccount"]
        enf_member = "serviceAccount:%s" % hub_meta["enforcerServiceAccount"]
        by_role = {}
        for r in all_api_roles:
            by_role.setdefault(r, set()).add(api_member)
        for r in all_enf_roles:
            by_role.setdefault(r, set()).add(enf_member)
        cloud.iam_policies["projects/spoke-002"] = {
            "version": 3,
            "etag": "e2",
            "bindings": [{"role": r, "members": sorted(ms)} for r, ms in by_role.items()],
        }

        in_flight = {"cur": 0, "peak": 0}
        in_flight_lock = threading.Lock()
        orig_req = cloud.request

        def concurrent_req(method, url, **kwargs):
            if url.endswith(":getIamPolicy"):
                if "/projects/spoke-003:" in url:
                    raise GcpError("denied", status=403, message="permission denied")
                with in_flight_lock:
                    in_flight["cur"] += 1
                    in_flight["peak"] = max(in_flight["peak"], in_flight["cur"])
                try:
                    time.sleep(0.05)
                    return orig_req(method, url, **kwargs)
                finally:
                    with in_flight_lock:
                        in_flight["cur"] -= 1
            return orig_req(method, url, **kwargs)

        app.gcp.request = concurrent_req
        ctx = base.Ctx(app, settings, 1, ADMIN, body={"scope": "projects", "projects": targets}, rng=rng)
        with mock.patch.object(governance, "write_audit", return_value=True):
            res = caps_governance.caps_onboarding_apply(ctx)

        # Must run concurrently across worker threads (peak > 1), preserve target order, and classify statuses cleanly.
        self.assertGreater(in_flight["peak"], 1, "caps_onboarding_apply ran sequentially instead of in parallel!")
        self.assertEqual([r["project"] for r in res["results"]], targets)
        self.assertEqual(res["appliedCount"], 10)
        self.assertEqual(res["alreadyGrantedCount"], 1)
        self.assertEqual(res["permissionDeniedCount"], 1)
        by_pid = {r["project"]: r for r in res["results"]}
        self.assertEqual(by_pid["spoke-002"]["status"], "already_granted")
        self.assertEqual(by_pid["spoke-003"]["status"], "permission_denied")
        self.assertEqual(by_pid["spoke-012"]["status"], "applied")


if __name__ == "__main__":
    unittest.main()
