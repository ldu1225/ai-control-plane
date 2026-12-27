"""Discovers calendar months (YYYY-MM) that actually have accumulated telemetry or billing data.

Uses metadata-only queries (BigQuery INFORMATION_SCHEMA.PARTITIONS and cached sharded table suffixes, plus
lightweight Caps API day-granularity surface facts and aggregated Monitoring series when needed) so period
dropdowns show only months with real records instead of empty placeholder months.
"""

from __future__ import annotations

import datetime as dt
import logging
import re

from .. import caps_client, config, timeutil
from . import base as _base
from . import caps_usage, monitoring

LOG = logging.getLogger("controlplane.activity_months")

YM_COMPACT_RE = re.compile(r"^(20\d{2})(0[1-9]|1[0-2])\Z")
YM_RE = re.compile(r"^(20\d{2})-(0[1-9]|1[0-2])\Z")
SHARD_DATE_RE = re.compile(r"^(20\d{2})(0[1-9]|1[0-2])\d{2}\Z")

USAGE_MONTHS_PATH = "/v1/usage/months"
SUCCESS_CACHE_TTL = 1800
ERROR_CACHE_TTL = 45          # short negative TTL prevents request storms during transient outages
FALLBACK_DAY_WINDOW = 365     # keep full 12 months at explicit day grain on legacy Caps APIs (<=1,095 rows)

_AGY_PREFIXES = ("businessaicode_",)
_MODEL_TABLE_PREFIXES = ("businessaicode_", "aiplatform_googleapis_com_inference")
_USER_TABLE_PREFIXES = (
    "businessaicode_", "cloudaudit_", "discoveryengine_", "modelarmor_",
    "gen_ai_", "notebooklm_", "aiplatform_",
)


def _norm_ym(raw):
    text = str(raw or "").strip()
    m = YM_COMPACT_RE.match(text)
    if m:
        return "%s-%s" % (m.group(1), m.group(2))
    m = YM_RE.match(text)
    if m:
        return "%s-%s" % (m.group(1), m.group(2))
    return None


def _classify_audit_table(name, ym, buckets):
    low = (name or "").lower()
    buckets["all"].add(ym)
    if low.startswith(_AGY_PREFIXES):
        buckets["antigravity"].add(ym)
    if low.startswith(_MODEL_TABLE_PREFIXES):
        buckets["models"].add(ym)
    if low.startswith(_USER_TABLE_PREFIXES):
        buckets["users"].add(ym)


def _partitions_ref(project, dataset):
    if not (config.valid_project(project) and config.valid_dataset(dataset)):
        raise ValueError("invalid dataset reference")
    return "`%s.%s.INFORMATION_SCHEMA.PARTITIONS`" % (project, dataset)


def _audit_months(ctx, errors=None):
    """Months discovered from audit dataset daily partitions and date-sharded tables (metadata only)."""
    buckets = {"all": set(), "models": set(), "users": set(), "antigravity": set()}
    if not config.workspace_configured(ctx.settings):
        return buckets
    project = getattr(ctx, "central_audit_project", "") or ctx.project
    dataset = ctx.audit_dataset
    if not (config.valid_project(project) and config.valid_dataset(dataset)):
        return buckets
    try:
        parts_ref = _partitions_ref(project, dataset)
        sql = (
            "SELECT REGEXP_REPLACE(table_name, r'_[0-9]{8}$', '') AS table_name, "
            "CASE "
            "  WHEN REGEXP_CONTAINS(partition_id, r'^[0-9]{8}$') THEN SUBSTR(partition_id, 1, 6) "
            "  WHEN REGEXP_CONTAINS(table_name, r'_20[0-9]{6}$') THEN SUBSTR(RIGHT(table_name, 8), 1, 6) "
            "  ELSE NULL "
            "END AS ym "
            "FROM %s "
            "WHERE total_rows > 0 "
            "  AND (REGEXP_CONTAINS(partition_id, r'^[0-9]{8}$') OR REGEXP_CONTAINS(table_name, r'_20[0-9]{6}$')) "
            "GROUP BY 1, 2"
            % parts_ref
        )
        rows = ctx.query(sql, {}, "system")
        for row in rows or ():
            ym = _norm_ym(row.get("ym"))
            if ym:
                _classify_audit_table(row.get("table_name") or "", ym, buckets)
    except Exception as err:  # pylint: disable=broad-except
        LOG.info("audit partition month discovery unavailable: %s", type(err).__name__)
        if errors is not None:
            errors.append("audit")
    return buckets


def _billing_months(ctx, errors=None):
    """Months discovered from the configured billing export table's partitions (metadata only)."""
    months = set()
    if not config.billing_configured(ctx.settings):
        return months
    b = ctx.settings["workspace"]["billing"]
    bproj = config.billing_project(ctx.settings)
    bds = b.get("dataset") or ""
    btbl = b.get("table") or ""
    if not (config.valid_project(bproj) and config.valid_dataset(bds) and config.valid_table(btbl)):
        return months
    try:
        parts_ref = _partitions_ref(bproj, bds)
        sql = (
            "SELECT SUBSTR(partition_id, 1, 6) AS ym "
            "FROM %s "
            "WHERE table_name = @table AND total_rows > 0 AND REGEXP_CONTAINS(partition_id, r'^[0-9]{8}$') "
            "GROUP BY ym"
            % parts_ref
        )
        rows = ctx.query(sql, {"table": btbl}, "system")
        for row in rows or ():
            ym = _norm_ym(row.get("ym"))
            if ym:
                months.add(ym)
    except Exception as err:  # pylint: disable=broad-except
        LOG.info("billing partition month discovery unavailable: %s", type(err).__name__)
        if errors is not None:
            errors.append("billing")
    return months


def _add_surface_month(buckets, ym, surface):
    ym = _norm_ym(ym)
    if not ym:
        return
    surf = str(surface or "").strip().lower()
    buckets["all"].add(ym)
    buckets["users"].add(ym)
    if surf != "gemini_enterprise":
        buckets["models"].add(ym)
    if surf == "antigravity":
        buckets["antigravity"].add(ym)


def _caps_months(ctx, today, errors=None):
    """Months with Antigravity or Gemini Platform activity reported by the Caps API.

    Uses the lightweight GET /v1/usage/months endpoint first (distinct YYYY-MM aggregation in BigQuery),
    falling back to GET /v1/usage/facts?granularity=month, and only on legacy Caps APIs without either
    to a bounded 90-day day-granularity query (eliminating the 365-day minute/hour OOM bomb)."""
    buckets = {"all": set(), "models": set(), "users": set(), "antigravity": set()}
    client = caps_client.client_for(ctx)
    if client is None:
        return buckets
    selected_proj = getattr(ctx, "selected_project", "all")
    params = {"days": 365}
    if selected_proj and selected_proj != "all":
        params["project"] = selected_proj

    # 1. Preferred: dedicated lightweight GET /v1/usage/months endpoint.
    try:
        reply = client.get(USAGE_MONTHS_PATH, params)
        data = reply.data if isinstance(reply.data, dict) else {}
        telemetry = data.get("telemetry") if isinstance(data.get("telemetry"), dict) else {}
        if telemetry.get("telemetry_ok") is False or telemetry.get("degraded_sources"):
            if errors is not None:
                errors.append("caps")
        by_surface = data.get("by_surface") if isinstance(data.get("by_surface"), dict) else {}
        populated = False
        for surf, mlist in by_surface.items():
            if not isinstance(mlist, list):
                continue
            for raw_ym in mlist:
                _add_surface_month(buckets, raw_ym, surf)
                populated = True
        for entry in data.get("data") or ():
            if not isinstance(entry, dict):
                continue
            raw_ym = entry.get("month")
            surfs = entry.get("surfaces") if isinstance(entry.get("surfaces"), list) else ()
            if surfs:
                for surf in surfs:
                    _add_surface_month(buckets, raw_ym, surf)
                    populated = True
            elif raw_ym:
                _add_surface_month(buckets, raw_ym, "")
                populated = True
        if not populated:
            for raw_ym in data.get("months") or ():
                _add_surface_month(buckets, raw_ym, "")
        return buckets
    except caps_client.CapsApiError as err:
        if err.status not in (404, 405):
            LOG.info("caps /v1/usage/months unavailable: %s", err.code)
            if errors is not None:
                errors.append("caps")
            return buckets
    except Exception as err:  # pylint: disable=broad-except
        LOG.info("caps /v1/usage/months unavailable: %s", type(err).__name__)
        if errors is not None:
            errors.append("caps")
        return buckets

    # 2. Fallback 1: GET /v1/usage/facts?granularity=month&group_by=surface (365 days in <=13 rows).
    start = today - dt.timedelta(days=364)
    start_iso, end_iso = caps_usage.utc_day_window(start, today)
    month_params = {
        "start_time": start_iso,
        "end_time": end_iso,
        "granularity": "month",
        "group_by": "surface",
        "include": "none",
        "limit": 1000,
    }
    if selected_proj and selected_proj != "all":
        month_params["project"] = selected_proj
    try:
        reply = client.get(caps_usage.FACTS_PATH, month_params)
        data = reply.data if isinstance(reply.data, dict) else {}
        for item in data.get("data") or ():
            if not isinstance(item, dict):
                continue
            if not (item.get("requests") or item.get("total_tokens")):
                continue
            bstart = str(item.get("bucket_start") or "")
            _add_surface_month(buckets, bstart[:7], item.get("surface") or "")
        return buckets
    except caps_client.CapsApiError as err:
        if err.status not in (400, 404):
            LOG.info("caps month-grain facts unavailable: %s", err.code)
            if errors is not None:
                errors.append("caps")
            return buckets
    except Exception as err:  # pylint: disable=broad-except
        LOG.info("caps month-grain facts unavailable: %s", type(err).__name__)
        if errors is not None:
            errors.append("caps")
        return buckets

    # 3. Fallback 2 (legacy Caps API v1.11.1 without /v1/usage/months or granularity=month):
    # Query the full 365 days at EXPLICIT day grain (<= 1,095 rows across 3 surfaces, 1-2 pages, never hour/minute
    # grain), preserving all 12 months without silent shortening.
    fb_start = today - dt.timedelta(days=FALLBACK_DAY_WINDOW - 1)
    fb_start_iso, fb_end_iso = caps_usage.utc_day_window(fb_start, today)
    day_params = {
        "start_time": fb_start_iso,
        "end_time": fb_end_iso,
        "granularity": "day",
        "group_by": "surface",
        "include": "none",
        "limit": 1000,
    }
    if selected_proj and selected_proj != "all":
        day_params["project"] = selected_proj
    try:
        if hasattr(client, "get_all"):
            reply = client.get_all(caps_usage.FACTS_PATH, day_params, max_pages=3)
        else:
            reply = client.get(caps_usage.FACTS_PATH, day_params)
    except Exception as err:  # pylint: disable=broad-except
        LOG.info("caps day-grain month discovery unavailable: %s", type(err).__name__)
        if errors is not None:
            errors.append("caps")
        return buckets
    data = reply.data if isinstance(getattr(reply, "data", None), dict) else {}
    telemetry = data.get("telemetry") if isinstance(data.get("telemetry"), dict) else {}
    if telemetry.get("telemetry_ok") is False or telemetry.get("degraded_sources"):
        if errors is not None:
            errors.append("caps")
    for item in data.get("data") or ():
        if not isinstance(item, dict):
            continue
        if not (item.get("requests") or item.get("total_tokens")):
            continue
        bstart = str(item.get("bucket_start") or "")
        _add_surface_month(buckets, bstart[:7], item.get("surface") or "")
    return buckets


def _monitoring_months(ctx, errors=None):
    """Months with Gemini Platform token metrics in Cloud Monitoring (fallback when Billing Export is off)."""
    try:
        return monitoring.active_months(ctx, days=180)
    except Exception as err:  # pylint: disable=broad-except
        LOG.info("monitoring month discovery unavailable: %s", type(err).__name__)
        if errors is not None:
            errors.append("monitoring")
        return set()


def _finalize(raw_set, cur_ym):
    valid = sorted({m for m in raw_set if m and YM_RE.match(m) and m <= cur_ym}, reverse=True)
    return valid or [cur_ym]


def discover(ctx):
    """Returns {"all", "models", "users", "antigravity", "today"} of accumulated YYYY-MM months (newest first)."""
    today = timeutil.today_in(ctx.tz_name)
    cur_ym = today.strftime("%Y-%m")

    def compute(c):
        errors = []
        tasks = {"audit": lambda: _audit_months(c, errors)}
        has_billing = config.billing_configured(c.settings)
        if has_billing:
            tasks["billing"] = lambda: _billing_months(c, errors)
        if caps_client.client_for(c) is not None:
            tasks["caps"] = lambda: _caps_months(c, today, errors)
        if not has_billing and config.workspace_configured(c.settings):
            tasks["monitoring"] = lambda: _monitoring_months(c, errors)

        runner = getattr(c, "run_composite", None) or c.run
        res = runner(tasks)
        merged = {"all": set(), "models": set(), "users": set(), "antigravity": set()}
        for name in ("audit", "caps"):
            if name not in tasks:
                continue
            ok, val = res.get(name, (False, None))
            if not ok:
                errors.append(name)
            elif isinstance(val, dict):
                for key in merged:
                    merged[key].update(val.get(key) or ())
        ok_b, b_months = res.get("billing", (True, None))
        if not ok_b:
            errors.append("billing")
        elif b_months:
            merged["models"].update(b_months)
            merged["all"].update(b_months)
        ok_m, m_months = res.get("monitoring", (True, None))
        if not ok_m:
            errors.append("monitoring")
        elif m_months:
            merged["models"].update(m_months)
            merged["all"].update(m_months)
        # Union models + users + antigravity into `all` so global picker covers every module's accumulated months.
        merged["all"].update(merged["models"], merged["users"], merged["antigravity"])
        result = {
            "all": _finalize(merged["all"], cur_ym),
            "models": _finalize(merged["models"], cur_ym),
            "users": _finalize(merged["users"], cur_ym),
            "antigravity": _finalize(merged["antigravity"], cur_ym),
            "today": today.isoformat(),
        }
        return result, bool(errors)

    cache = getattr(getattr(ctx, "app", None), "cache", None)
    if cache is not None and hasattr(cache, "get_or_compute"):
        cache_key = ("memo", "activity_months", getattr(ctx, "version", 0),
                     getattr(ctx, "selected_project", "all"), cur_ym)
        want_fresh = _base._is_refresh_requested(ctx)  # pylint: disable=protected-access
        kwargs = {"cacheable": lambda pair: not pair[1]}
        if want_fresh:
            kwargs["fresh"] = True
        pair, cached = cache.get_or_compute(cache_key, SUCCESS_CACHE_TTL, lambda: compute(ctx), **kwargs)
        result, had_error = pair
        if had_error and not cached and hasattr(cache, "set"):
            # Short negative TTL prevents transient Caps/BQ errors from causing request storms on every page load.
            cache.set(cache_key, (result, True), ERROR_CACHE_TTL)
        return result
    return compute(ctx)[0]
