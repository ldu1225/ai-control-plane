"""Request context, warnings and SQL helpers shared by all services."""

from __future__ import annotations

import copy
import datetime as dt
import decimal
import logging
import os
import threading

from .. import config
from ..gcp import GcpError
from ..httpkit import ApiError

LOG = logging.getLogger("controlplane.services")

AUDIT_ACTIVITY = "cloudaudit_googleapis_com_activity"
AUDIT_DATA_ACCESS = "cloudaudit_googleapis_com_data_access"
GE_MESSAGE = "discoveryengine_googleapis_com_gen_ai_user_message"
GE_INFERENCE = "discoveryengine_googleapis_com_gen_ai_client_inference_operation_details"
GE_ACTIVITY = "discoveryengine_googleapis_com_gemini_enterprise_user_activity"
ARMOR_OPS = "modelarmor_googleapis_com_sanitize_operations"
AGY_SINK = "businessaicode_googleapis_com_inference_response"
CORE_TABLES = (AUDIT_ACTIVITY, AUDIT_DATA_ACCESS, GE_MESSAGE, GE_ACTIVITY, ARMOR_OPS, AGY_SINK)
# Route ids of this product's built-in pages that read each core table (shown as links in Telemetry Extensions).
BUILTIN_PAGES = {
    AUDIT_ACTIVITY: ("registry", "deployments", "gateway"),
    AUDIT_DATA_ACCESS: ("overview", "gateway", "notebooklm", "users"),
    GE_ACTIVITY: ("gemini-enterprise", "model-armor", "users"),
    GE_MESSAGE: ("gemini-enterprise", "overview", "users"),
    ARMOR_OPS: ("model-armor", "overview", "users"),
    AGY_SINK: ("antigravity", "models", "users"),
}

TRANSIENT_CODES = {"timeout", "query_failed", "upstream_unavailable", "credentials_unavailable", "api_error",
                   # Caps API outage / degraded-mode copy (services/caps_usage.py): never cached as a good answer.
                   "caps_api_unavailable", "caps_api_stale"}


def discovery_host(location):
    """Discovery Engine endpoint for a Gemini Enterprise location (global, us, eu)."""
    return "https://discoveryengine.googleapis.com" if location == "global" else \
        "https://%s-discoveryengine.googleapis.com" % location


def discovery_locations(ctx):
    """Configured Gemini Enterprise locations that are well formed (default: global)."""
    locations = ctx.ws.get("discovery_engine_locations") or ["global"]
    return [loc for loc in locations if config.LOCATION_RE.match(loc or "")]


def num(value, default=0):
    if value is None:
        return default
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def to_int(value):
    value = num(value, 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def to_float(value):
    value = num(value, None)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def money(value):
    value = to_float(value)
    return None if value is None else round(value, 2)


def ratio(num_value, den_value, digits=4):
    if num_value is None or den_value in (None, 0):
        return None
    return round(float(num_value) / float(den_value), digits)


def iso(value):
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str):
        return value
    return str(value)


def parse_rfc3339(value):
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    if "." in text:
        head, _, tail = text.partition(".")
        frac = ""
        rest = ""
        for i, ch in enumerate(tail):
            if not ch.isdigit():
                rest = tail[i:]
                break
            frac += ch
        text = head + ("." + frac[:6] if frac else "") + rest
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


# ---------------------------------------------------------------------------
# SQL fragments (only fixed SQL text; values always go through parameters)
# ---------------------------------------------------------------------------

def human_sql(col):
    return ("(%s LIKE '%%@%%' AND NOT ENDS_WITH(%s, '.gserviceaccount.com') AND NOT STARTS_WITH(%s, 'principal://'))"
            % (col, col, col))


def bucket_sql(ts):
    return ("DATE_ADD(@start_date, INTERVAL DIV(DATE_DIFF(DATE(%s, @tz), @start_date, DAY), @bucket_days) "
            "* @bucket_days DAY)" % ts)


def period_sql(ts):
    return "IF(%s >= @start_ts, 'cur', 'prev')" % ts


def bucket_or_sentinel(ts):
    return "IF(%s >= @start_ts, %s, DATE '1970-01-01')" % (ts, bucket_sql(ts))


def range_params(rng, with_prev=True):
    prev = rng.previous()
    first = prev.start if with_prev else rng.start
    lo = (first - dt.timedelta(days=1)).strftime("%Y%m%d")
    hi = (rng.end + dt.timedelta(days=1)).strftime("%Y%m%d")
    return {"start_ts": rng.start_ts(), "end_ts": rng.end_ts(),
            "prev_start_ts": prev.start_ts() if with_prev else rng.start_ts(),
            "tz": rng.tz_name, "start_date": rng.start, "bucket_days": rng.bucket_days,
            "sfx_start": lo, "sfx_end": hi}


def split_rollup(rows):
    """Splits ROLLUP(period, bucket) rows into ({period: totals_row}, {bucket_date: row})."""
    totals = {}
    buckets = {}
    for row in rows:
        period = row.get("period")
        bucket = row.get("bucket")
        if period is None:
            continue
        if bucket is None:
            totals[period] = row
        elif period == "cur":
            if isinstance(bucket, dt.datetime):
                bucket = bucket.date()
            buckets[bucket] = row
    return totals, buckets


def bucket_values(rng, buckets, key, cast=int):
    out = []
    for day in rng.buckets():
        row = buckets.get(day)
        value = num(row.get(key), 0) if row else 0
        out.append(cast(value) if cast is int else round(float(value), 6))
    return out


# ---------------------------------------------------------------------------
# Request context
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, app, settings, version, identity, params=None, body=None, rng=None):
        self.app = app
        self.settings = settings
        self.version = version
        self.identity = identity
        self.params = params or {}
        self.body = body or {}
        self.range = rng
        self.warnings = []
        self.sources = set()
        self._lock = threading.Lock()
        self._dataset_failed = {}

    # -- shortcuts ----------------------------------------------------------------
    @property
    def gcp(self):
        return self.app.gcp

    @property
    def registry(self):
        return self.app.registry

    @property
    def ws(self):
        return self.settings["workspace"]

    @property
    def project(self):
        return self.ws["project_id"]

    @property
    def selected_project(self):
        raw = (self.params.get("project") or "all").strip().lower()
        if raw and raw != "all" and config.valid_project(raw):
            return raw
        return "all"

    def _crm_discovered(self, blocking=True):
        """Returns cached or freshly discovered [{id, name, displayName, parent}] from Cloud Resource Manager
        (paginated projects:search up to workspace.scope_max_projects, default 300; no 25-project cap)."""
        if not (self.project and config.valid_project(self.project)
                and self.project not in ("demo-project", "my-project")
                and (config.workspace_configured(self.settings) or os.environ.get("K_SERVICE"))
                and self.ws.get("scan_all_projects", True)
                and hasattr(self.app, "cache")):
            return []
        from . import scope
        limit = scope.max_projects(self)
        cache_key = ("crm_project_meta", self.project, limit)
        if not blocking:
            hit, cached = self.app.cache.get(cache_key)
            if not hit:
                return []
            if isinstance(cached, dict):
                self._crm_truncated = bool(cached.get("truncated"))
                return cached.get("projects") or []
            return cached or []
        if not (hasattr(self.app, "gcp") and type(self.gcp).__name__ == "Gcp"):
            return []

        def discover():
            try:
                max_pages = max(1, (limit + 99) // 100 + 1)
                raw_items, more = self.gcp.paginate(
                    "https://cloudresourcemanager.googleapis.com/v3/projects:search",
                    quota_project=self.quota_project,
                    items_key="projects",
                    page_size=100,
                    max_pages=max_pages,
                )
                found = []
                seen = set()
                truncated = bool(more)
                for item in raw_items or ():
                    if not isinstance(item, dict) or item.get("state") != "ACTIVE":
                        continue
                    pid = (item.get("projectId") or "").strip().lower()
                    if not config.valid_project(pid) or pid.startswith("ai-control-plane-auth-") or pid in seen:
                        continue
                    if len(found) >= limit:
                        truncated = True
                        break
                    seen.add(pid)
                    dname = str(item.get("displayName") or pid)[:120]
                    found.append({
                        "id": pid,
                        "name": dname,
                        "displayName": dname,
                        "parent": str(item.get("parent") or "")[:120] or None,
                    })
                return {"projects": found, "truncated": truncated}
            except Exception:  # pylint: disable=broad-except
                return {"projects": [], "truncated": False}

        discovered, _ = self.app.cache.get_or_compute(cache_key, 300, discover)
        if isinstance(discovered, dict):
            self._crm_truncated = bool(discovered.get("truncated"))
            return discovered.get("projects") or []
        return discovered or []

    def _scope_discovered(self, blocking=True):
        """Projects found under workspace.scope_ids ([{id, name, parent, ...}], see scope.discover) for a folder or
        organization scope, else None (projects scope: hub, pinned and projects:search discovery).

        [] when the scope could not be discovered (yet): outside a configured workspace with the real Google Cloud
        client (unit tests make no calls), and with blocking=False until a discovery is cached."""
        if self.ws.get("scope_type") not in ("folder", "organization"):
            return None
        from . import scope
        if scope.scope_spec(self) is None:
            return None
        found = scope.discover(self, blocking=blocking) or {}
        return [item for item in found.get("projects") or [] if isinstance(item, dict) and item.get("id")]

    @property
    def excluded_projects(self):
        """Normalized project IDs explicitly excluded from workspace scanning (the Hub project is never excluded)."""
        hub = (self.project or "").strip().lower()
        return frozenset(
            str(p).strip().lower()
            for p in (self.ws.get("excluded_projects") or ())
            if isinstance(p, str) and config.valid_project(p.strip().lower()) and p.strip().lower() != hub
        )

    def _scoped_project_ids(self, discovered):
        """Hub project first, then pinned workspace.projects, then up to scope_max_projects discovered projects,
        filtering out any explicitly excluded non-hub projects."""
        from . import scope
        excluded = self.excluded_projects
        out = []
        if self.project and config.valid_project(self.project):
            out.append(self.project)
        seen = set(out)
        for p in self.ws.get("projects") or []:
            if config.valid_project(p) and p not in seen and p.lower() not in excluded:
                seen.add(p)
                out.append(p)
        added, limit = 0, scope.max_projects(self)
        for item in discovered or ():
            pid = item.get("id") if isinstance(item, dict) else item
            if added >= limit:
                break
            if isinstance(pid, str) and config.valid_project(pid) and pid not in seen and pid.lower() not in excluded:
                seen.add(pid)
                out.append(pid)
                added += 1
        return out

    @property
    def known_projects(self):
        """Projects known without making a blocking network call (hub + pinned + cached discovery)."""
        scoped = self._scope_discovered(blocking=False)
        if scoped is not None:
            return self._scoped_project_ids(scoped) or ([self.project] if self.project else [])
        return self._scoped_project_ids(self._crm_discovered(blocking=False)) or ([self.project] if self.project else [])

    @property
    def all_projects(self):
        """Ordered list of all GCP project IDs in the workspace (hub + pinned + discovered up to scope_max_projects)."""
        scoped = self._scope_discovered(blocking=True)
        if scoped is not None:
            return self._scoped_project_ids(scoped) or [self.project]
        return self._scoped_project_ids(self._crm_discovered(blocking=True)) or [self.project]

    def _build_project_details(self, pids, meta_map, discovered_source):
        """Builds project_details entries with real GCP displayName & parent (fetching missing hub/pinned via CRM)."""
        from . import scope
        missing = [pid for pid in pids if pid not in meta_map]
        if missing and scope._live(self):
            fetched = scope.project_metadata(self, projects=missing)
            if fetched:
                meta_map = dict(meta_map)
                meta_map.update(fetched)
        primary_parent = (meta_map.get(self.project) or {}).get("parent")
        configured_set = {p for p in (self.ws.get("projects") or []) if config.valid_project(p)}
        details = []
        for pid in pids:
            meta = meta_map.get(pid) or {}
            parent = meta.get("parent")
            if pid == self.project:
                source = "hub"
            elif pid in configured_set:
                source = "pinned"
            else:
                source = discovered_source
            dname = meta.get("displayName") or meta.get("name") or pid
            details.append({
                "id": pid,
                "name": dname,
                "displayName": dname,
                "parent": parent,
                "sameOrg": (parent == primary_parent) if (parent and primary_parent) else None,
                "source": source,
            })
        return details

    @property
    def project_details(self):
        """Metadata explaining how each project in the workspace was linked and grouped."""
        scoped = self._scope_discovered(blocking=True)
        if scoped is not None:
            return self._scoped_project_details(scoped)
        crm_list = self._crm_discovered(blocking=True)
        crm_map = {item["id"]: item for item in crm_list if isinstance(item, dict) and item.get("id")}
        pids = self._scoped_project_ids(crm_list) or [self.project]
        return self._build_project_details(pids, crm_map, "discovered")

    def _scoped_project_details(self, discovered):
        """project_details of a folder / organization scope: discovered projects have source "scope"; sameOrg is None
        unless both parents are known (the hub project may lie outside the scope)."""
        scope_map = {item["id"]: item for item in discovered}
        pids = self._scoped_project_ids(discovered) or [self.project]
        return self._build_project_details(pids, scope_map, "scope")

    @property
    def projects(self):
        """Ordered list of GCP project IDs to scan for this request (filtered by ?project= when specified)."""
        all_p = self.all_projects
        sel = self.selected_project
        if sel != "all" and sel in all_p:
            return [sel]
        return all_p

    @property
    def active_project(self):
        """Single target project when filtered by ?project=<id>, otherwise the primary workspace project."""
        sel = self.selected_project
        if sel != "all" and sel in self.all_projects:
            return sel
        return self.project

    @property
    def quota_project(self):
        return config.quota_project(self.settings)

    @property
    def audit_dataset(self):
        return self.ws["audit_dataset"]

    @property
    def central_audit_project(self):
        """Project of the central audit dataset that an organization or folder aggregated log sink fills with every
        project's entries (workspace.audit_project, or auto-inherited from cached Caps API health when unset), or ""
        when each scanned project has its own audit dataset."""
        value = self.ws.get("audit_project") or ""
        if config.valid_project(value):
            return value
        client = getattr(getattr(self, "app", None), "caps_client", None)
        if client is not None and getattr(client, "configured", False):
            cache = getattr(self.app, "cache", None)
            if cache is not None and hasattr(cache, "get"):
                hit, got = cache.get(("caps_api_health",))
                if hit and isinstance(got, dict):
                    ap = got.get("auditProject") or got.get("audit_project") or ""
                    if config.valid_project(ap):
                        return ap
            ap = getattr(client, "audit_project", "") or ""
            if config.valid_project(ap):
                return ap
        return ""

    @property
    def max_bytes(self):
        return int(self.settings["bigquery"]["max_bytes_billed"])

    @property
    def tz_name(self):
        return self.ws.get("timezone") or "UTC"

    @property
    def excluded_patterns(self):
        return list(self.settings["model_catalog"]["excluded_sku_patterns"])

    def child(self, rng=None):
        return Ctx(self.app, self.settings, self.version, self.identity, dict(self.params), self.body,
                   rng if rng is not None else self.range)

    def absorb(self, other):
        for w in other.warnings:
            self.warn(w["source"], w["code"], w["message"])
        with self._lock:
            self.sources |= other.sources

    # -- warnings -----------------------------------------------------------------
    def warn(self, source, code, message):
        with self._lock:
            for w in self.warnings:
                if w["source"] == source and w["code"] == code:
                    return
            self.warnings.append({"source": source, "code": code, "message": message})

    def warn_error(self, source, err, what):
        if isinstance(err, GcpError):
            code, message = describe_error(err, what)
        elif isinstance(err, ApiError):
            raise err
        else:
            LOG.exception("unexpected service error source=%s", source)
            code, message = "internal_error", "%s could not be processed." % what
        self.warn(source, code, message)

    def add_source(self, label):
        with self._lock:
            self.sources.add(label)

    def has_transient_warning(self):
        return any(w["code"] in TRANSIENT_CODES for w in self.warnings)

    # -- data access --------------------------------------------------------------
    def query(self, sql, params, module, max_bytes=None, max_rows=None, timeout=60):
        return self.gcp.query(sql, params, quota_project=self.quota_project, module=module,
                              max_bytes=max_bytes or self.max_bytes, max_rows=max_rows, timeout=timeout).rows

    def rest(self, method, url, **kwargs):
        return self.gcp.request(method, url, quota_project=self.quota_project, **kwargs)[0]

    def _emit_dataset_failure(self, project, dataset, err):
        key = (project, dataset)
        if key in self._dataset_failed:
            return
        if isinstance(err, GcpError):
            if err.kind == "not_found":
                self.warn("bigquery:%s" % dataset, "dataset_not_found",
                          "Dataset %s was not found in project %s." % (dataset, project))
            else:
                self.warn_error("bigquery:%s" % dataset, err, "BigQuery dataset %s" % dataset)
        elif isinstance(err, ValueError):
            self.warn("bigquery:%s" % dataset, "not_configured", "Dataset %s is not a valid identifier." % dataset)
        self._dataset_failed[key] = True

    def dataset_source(self, project, dataset, logical, required_time=True, warn_missing_table=True):
        label = "bigquery:%s.%s" % (dataset, logical)
        key = (project, dataset)
        if key in self._dataset_failed:
            return None
        try:
            src = self.registry.source(project, dataset, logical, self.quota_project, self.max_bytes)
        except (GcpError, ValueError) as err:
            self._emit_dataset_failure(project, dataset, err)
            return None
        if src is None:
            if warn_missing_table:
                self.warn(label, "table_not_found", "Table not found in dataset %s" % dataset)
            return None
        if required_time and src.time_column() is None:
            self.warn(label, "unsupported_schema", "Table has no TIMESTAMP column to filter on.")
            return None
        return src

    def audit_dataset_ready(self):
        """True when at least one scanned project has a readable audit dataset (`ge_analytics`); with a central audit
        dataset (workspace.audit_project) only that project's dataset is checked.

        Cloud Logging sinks materialize BigQuery tables lazily on the first matching log entry, so an
        accessible dataset with missing tables means zero recorded events yet rather than an error."""
        dataset = self.audit_dataset
        central = self.central_audit_project
        projects = [central] if central else self.projects
        first_err = None
        for idx, proj in enumerate(projects):
            if (proj, dataset) in self._dataset_failed:
                continue
            try:
                self.registry.tables(proj, dataset, self.quota_project, self.max_bytes)
                return True
            except (GcpError, ValueError) as err:
                if idx == 0:
                    first_err = (proj, err)
        if first_err is not None:
            self._emit_dataset_failure(first_err[0], dataset, first_err[1])
        return False

    def _audit_target_location(self):
        """Selects one consistent BigQuery location when scanned projects span multiple regions.

        BigQuery cannot UNION or JOIN tables across different dataset locations (for example `ASIA-NORTHEAST3`
        and `US`) in a single SQL job. When multiple locations exist among `self.projects`, we pick the
        location with the richest audit table coverage (breaking ties in favor of the primary project).
        None with a central audit dataset: there is one dataset, hence one location."""
        if self.central_audit_project:
            return None
        if getattr(self, "_cached_audit_loc_ready", False):
            return self._cached_audit_loc
        dataset = self.audit_dataset
        projects = self.projects
        if len(projects) <= 1 or not hasattr(self.registry, "dataset_location"):
            self._cached_audit_loc = None
            self._cached_audit_loc_ready = True
            return None
        loc_scores = {}
        primary_loc = None
        for idx, proj in enumerate(projects):
            if (proj, dataset) in self._dataset_failed:
                continue
            try:
                loc = self.registry.dataset_location(proj, dataset, self.quota_project)
                groups = self.registry.tables(proj, dataset, self.quota_project, self.max_bytes)
            except (GcpError, ValueError):
                if idx > 0:
                    self._dataset_failed[(proj, dataset)] = True
                continue
            if not loc:
                continue
            if idx == 0:
                primary_loc = loc
            loc_scores[loc] = loc_scores.get(loc, 0) + max(len(groups), 1)
        if len(loc_scores) <= 1:
            chosen = next(iter(loc_scores), None)
        else:
            chosen = max(loc_scores.keys(), key=lambda l: (loc_scores[l], 1 if l == primary_loc else 0))
        self._cached_audit_loc = chosen
        self._cached_audit_loc_ready = True
        return chosen

    def audit_source(self, logical, optional=False):
        """Resolves `logical` across all scanned projects (single `Source` or multi-project `UnionSource`).

        When the audit dataset exists and is readable, missing sink tables do NOT emit `table_not_found`
        warnings because Log Router creates each table only after the first event arrives. With a central audit
        dataset (workspace.audit_project) the table is resolved there only (see _central_audit_source)."""
        from ..schema import UnionSource
        central = self.central_audit_project
        if central:
            return self._central_audit_source(central, logical, optional)
        dataset = self.audit_dataset
        label = "bigquery:%s.%s" % (dataset, logical)
        projects = self.projects
        target_loc = self._audit_target_location()
        matched = []
        any_dataset_ok = False
        first_err = None
        bad_schema = False
        for idx, proj in enumerate(projects):
            if (proj, dataset) in self._dataset_failed:
                continue
            try:
                proj_loc = (self.registry.dataset_location(proj, dataset, self.quota_project)
                            if hasattr(self.registry, "dataset_location") else None)
                groups = self.registry.tables(proj, dataset, self.quota_project, self.max_bytes)
                any_dataset_ok = True
            except (GcpError, ValueError) as err:
                if idx == 0:
                    first_err = (proj, err)
                else:
                    self._dataset_failed[(proj, dataset)] = True
                continue
            if target_loc and proj_loc and proj_loc != target_loc:
                continue
            if logical not in groups:
                continue
            try:
                src = self.registry.source(proj, dataset, logical, self.quota_project, self.max_bytes)
            except (GcpError, ValueError) as err:
                if idx == 0 and not optional:
                    self.warn_error(label, err, "Table %s" % logical)
                continue
            if src is None:
                continue
            if src.time_column() is None:
                bad_schema = True
                continue
            matched.append(src)
        if any_dataset_ok and first_err is not None:
            self._dataset_failed[(first_err[0], dataset)] = True
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            return UnionSource(matched)
        if bad_schema and not optional:
            self.warn(label, "unsupported_schema", "Table has no TIMESTAMP column to filter on.")
        elif not any_dataset_ok and first_err is not None and not optional:
            self._emit_dataset_failure(first_err[0], dataset, first_err[1])
        return None

    def _central_audit_source(self, central, logical, optional):
        """`logical` in the central audit dataset: a shallow copy of the registry `Source` whose project_filter keeps
        only the entries of the scanned projects (self.projects, which reflects ?project=). The registry object itself
        is never changed. Warnings follow audit_source for a single project."""
        dataset = self.audit_dataset
        label = "bigquery:%s.%s" % (dataset, logical)
        if (central, dataset) in self._dataset_failed:
            return None
        try:
            groups = self.registry.tables(central, dataset, self.quota_project, self.max_bytes)
        except (GcpError, ValueError) as err:
            if not optional:
                self._emit_dataset_failure(central, dataset, err)
            return None
        if logical not in groups:
            return None
        try:
            src = self.registry.source(central, dataset, logical, self.quota_project, self.max_bytes)
        except (GcpError, ValueError) as err:
            if not optional:
                self.warn_error(label, err, "Table %s" % logical)
            return None
        if src is None:
            return None
        if src.time_column() is None:
            if not optional:
                self.warn(label, "unsupported_schema", "Table has no TIMESTAMP column to filter on.")
            return None
        scoped = copy.copy(src)
        scope_type = self.ws.get("scope_type") or "projects"
        org_wide = (scope_type == "organization"
                    or (scope_type == "projects" and bool(self.ws.get("scan_all_projects", True))))
        if self.selected_project == "all" and org_wide:
            scoped.project_filter = None
            excluded = tuple(sorted(self.excluded_projects))
            scoped.exclude_projects = excluded or None
        else:
            scoped.project_filter = tuple(self.projects)
            scoped.exclude_projects = None
        return scoped

    def billing_source(self, warn_unconfigured=False):
        b = self.ws["billing"]
        label = "bigquery:%s.%s" % (b.get("dataset") or "billing", b.get("table") or "export")
        if not config.billing_configured(self.settings):
            if warn_unconfigured:
                self.warn(label, "not_configured", "The billing export table is not configured.")
            return None
        project = config.billing_project(self.settings)
        try:
            src = self.registry.table_source(project, b["dataset"], b["table"], self.quota_project)
        except GcpError as err:
            if err.kind == "not_found":
                self.warn(label, "table_not_found", "Billing export table not found in dataset %s" % b["dataset"])
            else:
                self.warn_error(label, err, "The billing export table")
            return None
        except ValueError:
            self.warn(label, "not_configured", "The billing export table identifier is invalid.")
            return None
        if src.schema.node("usage_start_time") is None or src.schema.node("cost") is None:
            self.warn(label, "unsupported_schema", "The billing table does not look like a billing export.")
            return None
        return src

    def run(self, tasks):
        return self.gcp.run_parallel(tasks)

    def run_composite(self, tasks):
        """Runs composite tasks (that themselves run queries) on the orchestrator pool."""
        return self.gcp.run_parallel(tasks, pool=self.gcp.orchestrator)

    def memo(self, name, key, fn, ttl=None):
        """Caches fn(child_ctx) per settings version and replays its warnings and sources."""
        def compute():
            child = self.child()
            value = fn(child)
            return value, list(child.warnings), set(child.sources)

        ttl = ttl if ttl is not None else int(self.settings["server"].get("cache_ttl_seconds") or 0)
        cache_key = ("memo", name, self.version, self.selected_project, key)
        (value, warnings, sources), _ = self.app.cache.get_or_compute(
            cache_key, ttl, compute, cacheable=lambda v: not any(w["code"] in TRANSIENT_CODES for w in v[1]))
        for w in warnings:
            self.warn(w["source"], w["code"], w["message"])
        with self._lock:
            self.sources |= sources
        return value


def describe_error(err, what):
    kind = getattr(err, "kind", "http")
    inner = what[0].lower() + what[1:] if what.startswith("The ") else what
    if kind == "not_found":
        return "not_found", "%s was not found." % what
    if kind == "denied":
        return "access_denied", "Access to %s was denied for the service identity." % inner
    if kind == "credentials":
        return "credentials_unavailable", "Google Cloud credentials are unavailable."
    if kind == "timeout":
        return "timeout", "%s timed out." % what
    if kind == "cost_limit":
        return "cost_limit", "%s exceeded the configured bytes-billed limit." % what
    if kind == "invalid":
        return "query_failed", "%s could not be queried." % what
    if kind in ("conflict", "precondition"):
        return "api_error", "%s rejected the request." % what
    return "upstream_unavailable", "%s is temporarily unavailable." % what


def require_identity_admin(ctx):
    if not ctx.identity.can_write:
        raise ApiError("forbidden", "Administrator privileges are required.")
