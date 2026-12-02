"""Caps API read adapters: per-user usage, usage facts and the price list, reshaped into the fields the control plane's
pages already read.

Used only when the Caps API client is configured (caps_client.client_for(ctx) is not None); every caller keeps its
local code path otherwise. What changes when it is used:

- Antigravity and Gemini Platform per-user requests, tokens, model rows and costs come from GET /v1/usage/users. The
  uid is recomputed with the control plane's own salt (security.uid_for), Caps field names are renamed
  (input_tokens -> promptTokens, output_tokens -> outputTokens, ...) and the surface id gemini_platform becomes
  agent_platform, the id the pages filter on. Per-user costs are Caps list-price (or contract-price) estimates, marked
  with costBasis.
- Daily series come from GET /v1/usage/facts at hour granularity over the workspace day boundaries (local midnight to
  local midnight) and are re-bucketed into the workspace time zone (Caps buckets are UTC). Facts allow 31 days per
  hourly call: up to 93 days are read in 31-day chunks, longer ranges at day granularity (UTC days, with a warning).
- Failures never fail a page: a warning per Caps path, and the value stays null. A degraded-mode copy (Caps
  unreachable, data at most 15 minutes old) is used with a caps_api_stale warning. There is no local fallback.
"""

from __future__ import annotations

import datetime as dt
import logging

from .. import caps_client
from ..caps_client import CapsApiError
from ..security import uid_for
from .base import parse_rfc3339, to_int

LOG = logging.getLogger("controlplane.caps_usage")

# Every Caps API operation this module (and services that call it) uses: checked against the Caps OpenAPI document by
# tests/unit/test_caps_contract.py.
ENDPOINTS = (("GET", "/v1/usage/users"), ("GET", "/v1/usage/facts"), ("GET", "/v1/pricing"))

USERS_PATH = "/v1/usage/users"
FACTS_PATH = "/v1/usage/facts"
PRICING_PATH = "/v1/pricing"
# Caps surface id -> the surface id of the control plane's pages (users.js filters on agent_platform).
SURFACES = {"antigravity": "antigravity", "gemini_platform": "agent_platform", "vertex_ai": "agent_platform"}
USERS_PAGE = 1000
USERS_MAX_PAGES = 3          # 3,000 people (the local path lists at most 2,000)
FACTS_PAGE = 1000
FACTS_MAX_PAGES = 20
HOURLY_DAYS = 31             # Caps limit for granularity=hour
HOURLY_MAX_CHUNKS = 3        # up to 93 days in local-time buckets
UTC = dt.timezone.utc


NOT_CONFIGURED_SOURCE = "caps_api"
NOT_CONFIGURED_WARNING = ("Antigravity usage comes from the Caps API, which is not configured: set CAPS_API_BASE_URL "
                          "and the API key secret (CAPS_API_KEY). The other figures on this page are unaffected.")


def source_label(path):
    return "caps_api:%s" % path


def note_timezone(client, caps_tz):
    """Remembers the time zone the Caps API counts usage days in (its /v1/usage answers name it). The Caps API takes
    dates only (no exact instants), so a different workspace time zone shifts day boundaries a little; that is reported
    once, by the health check and the bootstrap (caps_governance.caps_api_status), not as a warning on every page."""
    text = str(caps_tz or "").strip()[:64]
    if text and client is not None:
        try:
            client.caps_timezone = text
        except AttributeError:   # pragma: no cover - a client without instance attributes
            pass


def warn_not_configured(ctx):
    """One caps_api_not_configured warning on a mixed page (Users, Overview, Models) whose Antigravity part needs the
    Caps API; the rest of the page still answers."""
    ctx.warn(NOT_CONFIGURED_SOURCE, "caps_api_not_configured", NOT_CONFIGURED_WARNING)


def _note(ctx, path, reply):
    ctx.add_source(source_label(path))
    if reply.stale:
        minutes = max(1, int(round(reply.age_seconds / 60.0)))
        ctx.warn(source_label(path), "caps_api_stale",
                 "The Caps API is unavailable; showing its last answer from %d minutes ago." % minutes)
    data = reply.data if isinstance(reply.data, dict) else {}
    if data.get("truncated"):
        ctx.warn(source_label(path), "truncated", "The Caps API returned more rows than are read; the list is cut.")
    telemetry = data.get("telemetry") or {}
    degraded = [str(s)[:80] for s in (telemetry.get("degraded_sources") or [])][:5]
    if degraded:
        ctx.warn(source_label(path), "partial_data",
                 "The Caps API could not read some of its log sources: %s." % ", ".join(degraded))
    if telemetry.get("truncated"):
        ctx.warn(source_label(path), "truncated", "The Caps API cut its log read for this window.")


def _failed(ctx, path, err):
    if isinstance(err, CapsApiError):
        code = "caps_api_unavailable" if err.unavailable else "caps_api_error"
        message = "The Caps API (%s) could not be read: %s" % (path, err.message)
    else:  # pragma: no cover - programming errors are logged, never shown in detail
        LOG.exception("caps adapter error path=%s", path)
        code, message = "internal_error", "The Caps API answer (%s) could not be processed." % path
    ctx.warn(source_label(path), code, message)


def _iso_z(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------------------------------------------
# Per-user usage (GET /v1/usage/users)
# ---------------------------------------------------------------------------------------------------------------

def user_rows(ctx, rng, email=None):
    """{"rows": {email: Caps UserUsage row}, "currency": str|None, "timezone": str|None} for the range (dates in the
    workspace time zone), or None after a warning when the Caps API cannot be read."""
    client = caps_client.client_for(ctx)
    if client is None:
        return None
    params = {"start": rng.start.isoformat(), "end": rng.end.isoformat(), "limit": USERS_PAGE}
    if ctx.selected_project != "all":
        params["project"] = ctx.selected_project
    if email:
        params["email"] = email
    try:
        reply = client.get_all(USERS_PATH, params, max_pages=USERS_MAX_PAGES)
    except CapsApiError as err:
        _failed(ctx, USERS_PATH, err)
        return None
    _note(ctx, USERS_PATH, reply)
    data = reply.data
    caps_tz = ((data.get("range") or {}).get("timezone") or "").strip()
    note_timezone(client, caps_tz)
    rows = {}
    for row in data.get("data") or []:
        if not isinstance(row, dict):
            continue
        mail = str(row.get("email") or "").strip().lower()
        if mail and (email is None or mail == email):
            rows[mail] = row
    return {"rows": rows, "currency": data.get("currency"), "timezone": caps_tz or None}


def surface_counts(row, surface):
    """{"requests", "tokens", "promptTokens", "outputTokens", "cachedTokens"} of one Caps surface in a user row."""
    by_surface = (row or {}).get("by_surface") or {}
    rec = by_surface.get(surface) or {}
    if surface == "gemini_platform" and not rec:
        rec = by_surface.get("vertex_ai") or {}
    return {"requests": to_int(rec.get("requests")), "tokens": to_int(rec.get("total_tokens")),
            "promptTokens": to_int(rec.get("input_tokens")), "outputTokens": to_int(rec.get("output_tokens")),
            "cachedTokens": to_int(rec.get("cached_tokens"))}


def last_active(row):
    return parse_rfc3339((row or {}).get("last_active"))


def cost_basis(caps_basis):
    """costBasis shown next to a per-user cost: Caps prices log tokens at list price unless a contract price
    (override) or the seat-included quota applies; it never reads the billing export."""
    if caps_basis == "override":
        return "contract_price"
    if caps_basis == "included_quota":
        return "included_quota"
    if caps_basis == "mixed":
        return "mixed"
    if caps_basis in ("unpriced", "not_token_priced", "no_tokens"):
        return "unpriced"
    return "list_price"


def _num_or_none(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def price_index(pricing_payload):
    """Normalized model price map {key: {input, output, cached, cache_write, source}} from a Caps GET /v1/pricing
    payload (unit prices per 1M tokens in the Caps currency). Used to estimate the list-price equivalent value saved by
    seat-included quota calls (REGULAR_QUOTA) without fabricating prices for models missing from the catalog."""
    if not isinstance(pricing_payload, dict):
        return {}
    from . import models as models_service
    index = {}
    for item in pricing_payload.get("data") or ():
        if not isinstance(item, dict):
            continue
        inp = _num_or_none(item.get("input"))
        out = _num_or_none(item.get("output"))
        if inp is None or out is None:
            continue
        entry = {
            "input": inp,
            "output": out,
            "cached": _num_or_none(item.get("cached")),
            "cache_write": _num_or_none(item.get("cache_write")),
            "source": item.get("source") or "official_sku",
        }
        names = [item.get("model"), item.get("model_key")] + list(item.get("model_ids") or ())
        for raw in names:
            text = str(raw or "").strip().lower()
            if not text:
                continue
            index.setdefault(text, entry)
            norm = models_service.normalize_model_id(text)
            if norm:
                index.setdefault(norm, entry)
    return index


def estimate_traffic_value(model, bucket, price_map):
    """List-price equivalent value (in Caps currency) of a TrafficUsage bucket using the Caps price index, or None when
    no unit price exists for `model`."""
    if not price_map or not isinstance(bucket, dict):
        return None
    from . import models as models_service
    raw = str(model or "").strip().lower()
    price = price_map.get(raw) or price_map.get(models_service.normalize_model_id(raw))
    if not price:
        return None
    inp = to_int(bucket.get("input_tokens"))
    out = to_int(bucket.get("output_tokens"))
    cached = to_int(bucket.get("cached_tokens"))
    cwrite = to_int(bucket.get("cache_write_tokens"))
    uncached = max(0, inp - cached - cwrite)
    cached_rate = price["cached"] if price.get("cached") is not None else price["input"]
    cwrite_rate = price["cache_write"] if price.get("cache_write") is not None else price["input"]
    total = (uncached * price["input"] + cached * cached_rate + cwrite * cwrite_rate + out * price["output"]) / 1e6
    return round(total, 6)


def _extract_quota_split(m, price_map):
    """Splits a Caps UserUsage.by_model row into seat-included quota (included_quota / REGULAR_QUOTA) vs billable
    overage / on-demand counters and estimates the list-price value offset by included quota."""
    by_traffic = m.get("by_traffic") if isinstance(m.get("by_traffic"), dict) else {}
    raw_basis = str(m.get("cost_basis") or "").strip().lower()
    total_reqs = to_int(m.get("requests"))
    total_toks = to_int(m.get("total_tokens"))
    inc_bucket = by_traffic.get("included_quota") if isinstance(by_traffic.get("included_quota"), dict) else None
    if inc_bucket is None and raw_basis == "included_quota":
        inc_bucket = {
            "requests": total_reqs,
            "input_tokens": to_int(m.get("input_tokens")),
            "output_tokens": to_int(m.get("output_tokens")),
            "cached_tokens": to_int(m.get("cached_tokens")),
            "cache_write_tokens": to_int(m.get("cache_write_tokens")),
            "total_tokens": total_toks,
        }
    inc_reqs = to_int((inc_bucket or {}).get("requests"))
    inc_toks = to_int((inc_bucket or {}).get("total_tokens"))
    if inc_bucket is not None and inc_toks == 0:
        inc_toks = to_int(inc_bucket.get("input_tokens")) + to_int(inc_bucket.get("output_tokens"))
    other_buckets = [v for k, v in by_traffic.items() if k != "included_quota" and isinstance(v, dict)]
    if other_buckets:
        ov_reqs = sum(to_int(b.get("requests")) for b in other_buckets)
        ov_toks = sum(to_int(b.get("total_tokens")) or (to_int(b.get("input_tokens")) + to_int(b.get("output_tokens")))
                      for b in other_buckets)
    elif inc_bucket is not None and (raw_basis == "included_quota" or total_toks <= inc_toks):
        # Only included_quota traffic exists; any remaining requests have 0 tokens (e.g. failed/cancelled calls).
        ov_reqs = 0
        ov_toks = max(0, total_toks - inc_toks)
    else:
        ov_reqs = max(0, total_reqs - inc_reqs)
        ov_toks = max(0, total_toks - inc_toks)
    inc_val = None
    if inc_toks > 0:
        inc_val = estimate_traffic_value(m.get("model"), inc_bucket, price_map) if price_map else None
    elif inc_reqs == 0:
        inc_val = 0.0
    return {
        "includedRequests": inc_reqs,
        "includedTokens": inc_toks,
        "includedListValue": inc_val,
        "overageRequests": ov_reqs,
        "overageTokens": ov_toks,
    }


def _model_sort_key(row):
    return (-(row["cost"] if row.get("cost") is not None else -1.0),
            -(row.get("tokens") or 0), -(row.get("requests") or 0),
            row.get("email") or "", row.get("model") or "")


def model_entries(row, prefixes, currency, email=None, price_map=None):
    """The Antigravity and Gemini Platform model rows of one Caps user row, in the users page row shape (the shape of
    users._agy_model_entries / _ap_model_entries), cost-sorted, with costShare, costBasis and included_quota vs overage
    breakdown."""
    from . import credit_ledger
    out = []
    for m in (row or {}).get("by_model") or []:
        if not isinstance(m, dict):
            continue
        surface = SURFACES.get(str(m.get("surface") or "antigravity"))
        model = str(m.get("model") or "").strip()
        if surface is None or not model:
            continue
        prompt = to_int(m.get("input_tokens"))
        output = to_int(m.get("output_tokens"))
        tokens = to_int(m.get("total_tokens"))
        cost = m.get("estimated_cost")
        cost = round(float(cost), 6) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
        qsplit = _extract_quota_split(m, price_map)
        if qsplit["includedTokens"] > 0 and qsplit["overageTokens"] > 0:
            basis = "mixed"
        elif qsplit["includedTokens"] > 0 and qsplit["overageTokens"] == 0:
            basis = "included_quota"
        elif cost is not None:
            basis = cost_basis(m.get("cost_basis"))
        else:
            basis = "unpriced" if tokens > 0 else None
        entry = {"model": model, "surface": surface, "requests": to_int(m.get("requests")),
                 "tokens": tokens, "promptTokens": prompt, "candidateTokens": output,
                 "cachedTokens": to_int(m.get("cached_tokens")), "outputTokens": output,
                 "cost": cost, "overageCost": cost, "costPartial": bool(m.get("cost_partial")),
                 "currency": currency if cost is not None else None,
                 "credit": credit_ledger.credit_eligible(model, prefixes) if surface == "antigravity" else None,
                 "lastUsed": None, "costBasis": basis,
                 "includedRequests": qsplit["includedRequests"],
                 "includedTokens": qsplit["includedTokens"],
                 "includedListValue": qsplit["includedListValue"],
                 "overageRequests": qsplit["overageRequests"],
                 "overageTokens": qsplit["overageTokens"]}
        if email is not None:
            entry["uid"] = uid_for(email)
            entry["email"] = email
        out.append(entry)
    total = sum(r["cost"] for r in out if r["cost"] is not None)
    for r in out:
        r["costShare"] = round(r["cost"] / total, 4) if (r["cost"] is not None and total > 0) else None
    out.sort(key=_model_sort_key)
    return out


def summarize_quota(model_rows, fallback_cost=None):
    """Aggregates regular (included_quota) vs billable overage metrics across model_entries rows."""
    rows = [r for r in (model_rows or ()) if isinstance(r, dict)]
    inc_reqs = sum(to_int(r.get("includedRequests")) for r in rows)
    inc_toks = sum(to_int(r.get("includedTokens")) for r in rows)
    ov_reqs = sum(to_int(r.get("overageRequests")) for r in rows)
    ov_toks = sum(to_int(r.get("overageTokens")) for r in rows)
    inc_vals = [r["includedListValue"] for r in rows if to_int(r.get("includedTokens")) > 0]
    inc_known = [v for v in inc_vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if inc_toks == 0:
        inc_list_value = 0.0
        inc_list_partial = False
    elif inc_known:
        inc_list_value = round(sum(inc_known), 6)
        inc_list_partial = len(inc_known) < len(inc_vals)
    else:
        inc_list_value = None
        inc_list_partial = True
    priced = [r["cost"] for r in rows if isinstance(r.get("cost"), (int, float)) and not isinstance(r.get("cost"), bool)]
    if priced:
        ov_cost = round(sum(priced), 6)
    elif isinstance(fallback_cost, (int, float)) and not isinstance(fallback_cost, bool):
        ov_cost = round(float(fallback_cost), 6)
    elif not rows:
        ov_cost = 0.0
    else:
        ov_cost = None
    has_inc = inc_toks > 0 or inc_reqs > 0
    has_ov = ov_toks > 0 or ov_reqs > 0 or (isinstance(ov_cost, (int, float)) and ov_cost > 0)
    bases = {r.get("costBasis") for r in rows if r.get("costBasis")}
    if has_inc and has_ov:
        basis = "mixed"
    elif has_inc:
        basis = "included_quota"
    elif len(bases) == 1:
        basis = next(iter(bases))
    elif bases:
        basis = "mixed"
    else:
        basis = "list_price"
    return {
        "includedRequests": inc_reqs,
        "includedTokens": inc_toks,
        "includedListValue": inc_list_value,
        "includedListPartial": inc_list_partial,
        "overageRequests": ov_reqs,
        "overageTokens": ov_toks,
        "overageCost": ov_cost,
        "hasIncluded": has_inc,
        "hasOverage": has_ov,
        "costBasis": basis,
    }


def usage_object(ctx, rng, surface="antigravity"):
    """A usage object (governance.Usage) built from Caps per-user rows of one surface (the object overview.summary reads: .ok,
    .users[email]["requests" / "tokens" / "last"]). ok=False after a warning when the Caps API cannot be read."""
    from .governance import Usage
    usage = Usage("caps_api")
    caps = user_rows(ctx, rng)
    if caps is None:
        return usage
    usage.ok = True
    for email, row in caps["rows"].items():
        if "@" not in email:
            continue
        counts = surface_counts(row, surface)
        if not counts["requests"] and not counts["tokens"]:
            continue
        rec = usage.user(email)
        rec["requests"] += counts["requests"]
        rec["tokens"] += counts["tokens"]
        rec["promptTokens"] += counts["promptTokens"]
        rec["candidateTokens"] += counts["outputTokens"]
        rec["cachedTokens"] += counts["cachedTokens"]
        rec["last"] = last_active(row)
        usage.records += counts["requests"]
    return usage


# ---------------------------------------------------------------------------------------------------------------
# Usage facts (GET /v1/usage/facts), re-bucketed into the workspace time zone
# ---------------------------------------------------------------------------------------------------------------

def fact_windows(rng):
    """[(start_utc, end_utc, granularity)] covering the range's local days: hour windows of at most 31 days (local
    midnight to local midnight) for up to 93 days, else one day-granularity window (UTC days)."""
    days = rng.days
    if days <= HOURLY_DAYS * HOURLY_MAX_CHUNKS:
        out = []
        cur = rng.start
        while cur <= rng.end:
            last = min(rng.end, cur + dt.timedelta(days=HOURLY_DAYS - 1))
            out.append((_local_midnight(cur, rng), _local_midnight(last + dt.timedelta(days=1), rng), "hour"))
            cur = last + dt.timedelta(days=1)
        return out
    return [(rng.start_ts(), rng.end_ts(), "day")]


def _local_midnight(day, rng):
    return dt.datetime.combine(day, dt.time.min, tzinfo=rng.tz).astimezone(UTC)


def facts(ctx, rng, group_by, email=None, surface=None):
    """{"rows": [(local date of the bucket, fact)], "tokenSources": {surface: logs|requests_only|unavailable}} for the
    range, or None after a warning when the Caps API cannot be read."""
    client = caps_client.client_for(ctx)
    if client is None:
        return None
    windows = fact_windows(rng)
    if windows[0][2] == "day":
        ctx.warn(source_label(FACTS_PATH), "caps_api_utc_days",
                 "Ranges longer than %d days are read from the Caps API by UTC day, so daily values follow UTC days."
                 % (HOURLY_DAYS * HOURLY_MAX_CHUNKS))

    def read(window):
        start, end, granularity = window
        params = {"start_time": _iso_z(start), "end_time": _iso_z(end), "granularity": granularity,
                  "group_by": group_by, "include": "none", "limit": FACTS_PAGE}
        if email:
            params["email"] = email
        if surface:
            params["surface"] = surface
        if ctx.selected_project != "all":
            params["project"] = ctx.selected_project
        return client.get_all(FACTS_PATH, params, max_pages=FACTS_MAX_PAGES)

    if len(windows) == 1:
        try:
            replies = [read(windows[0])]
        except CapsApiError as err:
            _failed(ctx, FACTS_PATH, err)
            return None
    else:
        res = client.run_parallel({i: (lambda w=w: read(w)) for i, w in enumerate(windows)})
        replies = []
        for i in range(len(windows)):
            ok, value = res[i]
            if not ok:
                if isinstance(value, CapsApiError):
                    _failed(ctx, FACTS_PATH, value)
                    return None
                raise value
            replies.append(value)
    rows = []
    token_sources = {}
    for reply in replies:
        _note(ctx, FACTS_PATH, reply)
        data = reply.data
        token_sources.update((data.get("telemetry") or {}).get("token_sources") or {})
        for item in data.get("data") or []:
            if not isinstance(item, dict):
                continue
            ts = parse_rfc3339(item.get("bucket_start"))
            if ts is None:
                continue
            day = ts.astimezone(rng.tz).date()
            if rng.contains(day):
                rows.append((day, item))
    return {"rows": rows, "tokenSources": token_sources}


def client_facts(ctx, rng, email):
    """Antigravity usage of one person by client: ({"byClient": [{client, requests, tokens}], "series": [requests per
    range bucket]}) or None after a warning."""
    got = facts(ctx, rng, "client", email=email, surface="antigravity")
    if got is None:
        return None
    by_client = {}
    series = [0] * len(rng.buckets())
    for day, item in got["rows"]:
        name = str(item.get("client") or "unknown")
        agg = by_client.setdefault(name, {"client": name, "requests": 0, "tokens": 0})
        agg["requests"] += to_int(item.get("requests"))
        agg["tokens"] += to_int(item.get("total_tokens"))
        idx = rng.bucket_index(day)
        if idx is not None:
            series[idx] += to_int(item.get("requests"))
    return {"byClient": sorted(by_client.values(), key=lambda x: (-x["tokens"], x["client"])), "series": series}


def model_facts(ctx, rng):
    """Per model and surface daily tokens: {"rows": [{model, surface, day, requests, input, output, cached, total,
    cost}], "platformTokens": True when Caps has Gemini Platform tokens from inference logs} or None."""
    got = facts(ctx, rng, "model,surface")
    if got is None:
        return None
    rows = []
    for day, item in got["rows"]:
        model = str(item.get("model") or "").strip()
        surface = str(item.get("surface") or "")
        if not model or surface not in ("antigravity", "gemini_platform", "vertex_ai"):
            continue
        rows.append({"model": model, "surface": "gemini_platform" if surface == "vertex_ai" else surface, "day": day,
                     "requests": to_int(item.get("requests")), "input": to_int(item.get("input_tokens")),
                     "output": to_int(item.get("output_tokens")), "cached": to_int(item.get("cached_tokens")),
                     "total": to_int(item.get("total_tokens")), "cost": item.get("list_cost")})
    sources = got["tokenSources"]
    platform = sources.get("gemini_platform") or sources.get("vertex_ai")
    return {"rows": rows, "platformTokens": platform == "logs"}


# ---------------------------------------------------------------------------------------------------------------
# Price list (GET /v1/pricing)
# ---------------------------------------------------------------------------------------------------------------

def price_rows(ctx, display_rate):
    """The /api/v1/finops/pricing models[] rows ({key, label, vendor, source, usdPerMillion, localPerMillion}) from
    the Caps price table, or None after a warning. Caps prices are in the Caps currency; USD values divide by the Caps
    exchange rate, and local values multiply USD by the control plane's display rate."""
    from . import models as models_service
    client = caps_client.client_for(ctx)
    if client is None:
        return None
    try:
        reply = client.get(PRICING_PATH)
    except CapsApiError as err:
        _failed(ctx, PRICING_PATH, err)
        return None
    _note(ctx, PRICING_PATH, reply)
    data = reply.data if isinstance(reply.data, dict) else {}
    currency = str(data.get("currency") or "USD").upper()
    fx = data.get("fx") if isinstance(data.get("fx"), dict) else {}
    rate = 1.0
    if currency != "USD":
        try:
            rate = float(fx.get("rate"))
        except (TypeError, ValueError):
            rate = 0.0
        if not rate > 0:
            ctx.warn(source_label(PRICING_PATH), "fx_unavailable",
                     "The Caps API price table is in %s without an exchange rate, so USD prices are not shown."
                     % currency[:3])
    out = []
    seen = set()
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        key = models_service.normalize_model_id(str(item.get("model_key") or item.get("model") or ""))
        if not key or key in seen:
            continue
        seen.add(key)
        usd = {}
        for slot in ("input", "output", "cached"):
            value = item.get(slot)
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and rate > 0
            usd[slot] = round(float(value) / rate, 6) if ok else None
        local = {k: (round(v * display_rate, 4) if (v is not None and display_rate) else None) for k, v in usd.items()}
        source = item.get("source")
        label = models_service.display_from_key(key)
        out.append({"key": key, "label": label, "vendor": models_service.vendor_for(label),
                    "source": "cloud_billing_catalog" if source in (None, "official_sku") else source,
                    "usdPerMillion": usd, "localPerMillion": local})
    out.sort(key=lambda r: r["key"])
    return out
