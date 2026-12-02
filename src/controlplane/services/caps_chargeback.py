"""Chargeback figures from the Caps API (S7): GET /v1/billing/users (Caps API v1.4.9) as the monthly billing report of
chargeback.build.

Used only when the Caps API client is configured; chargeback.py keeps governance.billing_report otherwise. What
changes:

- Per-person cost, credit and chargeable amounts are the Caps figures: log tokens x list price (or contract price),
  in the Caps currency. The license credit is the Caps one (v1.4.9: it offsets Gemini model cost in Antigravity only,
  never Gemini Platform or Gemini Enterprise usage, and is 0 for a person whose seat-included quota traffic is in the
  logs). The control plane's own credit ledger is not applied on top.
- Scope: the control plane charges Antigravity only. When the Caps rows also hold other surfaces (the Caps policy
  meters more than Antigravity), their model cost is taken out of each person's cost (by_model surface) and a warning
  says so; the credit is Antigravity-only already.
- Pages of 500 rows (the Caps maximum) are read until has_more is false.
- Organization units, seats and licenses, the month close and the BigQuery copy stay in chargeback.py.
"""

from __future__ import annotations

import datetime as dt
import logging

from .. import caps_client, identity, timeutil
from ..caps_client import CapsApiError
from ..security import uid_for
from . import caps_governance, caps_usage, credit_ledger, governance
from .base import iso, to_int

LOG = logging.getLogger("controlplane.caps_chargeback")

BILLING_PATH = "/v1/billing/users"
ENDPOINTS = (("GET", BILLING_PATH),)
PAGE = 500
MAX_PAGES = 40          # 20,000 people
SURFACE = "antigravity"


def _num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def billing_report(ctx, month, project=None):
    """The billing report of `month` ({"month", "currency", "complete", "usageSource", "users": [...], "totals"}) in
    the shape chargeback.build reads, from GET /v1/billing/users. Raises ApiError when the Caps API cannot be read
    (chargeback has no other source in Caps mode)."""
    client = caps_client.client_for(ctx)
    try:
        reply = client.get_all(BILLING_PATH, {"month": month, "limit": PAGE, "project": project},
                               max_pages=MAX_PAGES)
    except CapsApiError as err:
        caps_governance._warn(ctx, BILLING_PATH, err)  # pylint: disable=protected-access
        raise caps_client.api_error_for(err)
    caps_governance._note(ctx, BILLING_PATH, reply)  # pylint: disable=protected-access
    data = reply.data if isinstance(reply.data, dict) else {}
    currency = str(data.get("currency") or "USD").upper()
    rows, other_people, charged_elsewhere = [], 0, 0
    totals = {"requests": 0, "tokens": 0, "promptTokens": 0, "cachedTokens": 0, "outputTokens": 0, "cost": 0.0,
              "chargeable": 0.0}
    cost_known = charge_known = True
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        email = str(item.get("email") or "").strip().lower()
        if not identity.is_person_key(email):
            continue
        models = [m for m in item.get("by_model") or [] if isinstance(m, dict)]
        agy = [m for m in models if str(m.get("surface") or SURFACE) == SURFACE]
        other_models = [m for m in models if str(m.get("surface") or SURFACE) != SURFACE]
        other_cost = sum(_num(m.get("estimated_cost")) or 0.0 for m in other_models)
        if not agy and (other_models or to_int(item.get("total_tokens")) == 0):
            other_people += 1
            if other_cost > 0:
                charged_elsewhere += 1
            continue
        cost = _num(item.get("cost"))
        credit = _num(item.get("credit_applied"))
        chargeable = _num(item.get("chargeable"))
        if other_models:
            other_people += 1
            if other_cost > 0:
                charged_elsewhere += 1
            if other_cost > 0 and cost is not None:
                cost = round(max(0.0, cost - other_cost), 2)
                chargeable = round(max(0.0, cost - (credit or 0.0)), 2) if chargeable is not None else None
        requests = sum(to_int(m.get("requests")) for m in agy) if models else to_int(item.get("requests"))
        tokens = sum(to_int(m.get("total_tokens")) for m in agy) if models else to_int(item.get("total_tokens"))
        prompt = sum(to_int(m.get("input_tokens")) for m in agy) if models else to_int(item.get("input_tokens"))
        cached = sum(to_int(m.get("cached_tokens")) for m in agy) if models else to_int(item.get("cached_tokens"))
        output = sum(to_int(m.get("output_tokens")) for m in agy) if models else to_int(item.get("output_tokens"))
        by_project = []
        for part in item.get("projects") or []:
            if not isinstance(part, dict):
                continue
            by_project.append({"project": str(part.get("project") or "unknown"),
                               "requests": to_int(part.get("requests")), "tokens": to_int(part.get("total_tokens")),
                               "cost": _num(part.get("cost")), "chargeable": _num(part.get("chargeable")),
                               "credit": _num(part.get("credit"))})
        by_model = [{"model": str(m.get("model") or ""), "requests": to_int(m.get("requests")),
                     "tokens": to_int(m.get("total_tokens")), "promptTokens": to_int(m.get("input_tokens")),
                     "cachedTokens": to_int(m.get("cached_tokens")), "outputTokens": to_int(m.get("output_tokens")),
                     "cost": _num(m.get("estimated_cost")), "costPartial": bool(m.get("cost_partial")),
                     "costBasis": caps_usage.cost_basis(m.get("cost_basis"))} for m in agy]
        rows.append({"uid": uid_for(email), "email": email, "requests": requests, "tokens": tokens,
                     "promptTokens": prompt, "cachedTokens": cached, "outputTokens": output,
                     "cost": cost, "costPartial": bool(item.get("cost_partial")), "credit": credit,
                     "chargeable": chargeable, "byModel": by_model, "byProject": by_project, "last": None,
                     "creditSource": "caps_api", "tier": None, "costBasis": "list_price"})
        for key, value in (("requests", requests), ("tokens", tokens), ("promptTokens", prompt),
                           ("cachedTokens", cached), ("outputTokens", output)):
            totals[key] += value
        if cost is None:
            cost_known = False
        else:
            totals["cost"] += cost
        if chargeable is None:
            charge_known = False
        else:
            totals["chargeable"] += chargeable
    totals["cost"] = round(totals["cost"], 6) if cost_known else None
    totals["chargeable"] = round(totals["chargeable"], 6) if charge_known else None
    if charged_elsewhere:
        # Only priced usage on other surfaces makes the Caps credit / chargeable differ from this Antigravity view.
        ctx.warn(caps_usage.source_label(BILLING_PATH), "scope_filtered",
                 "Chargeback covers Antigravity only. The Caps API also prices Gemini Platform or Gemini Enterprise "
                 "usage of %d person(s); that cost is left out here. To make the Caps credit cover Antigravity only, "
                 "set the Caps policy metered_surfaces to antigravity." % charged_elsewhere)
    elif other_people:
        ctx.warn(caps_usage.source_label(BILLING_PATH), "scope_filtered",
                 "Chargeback covers Antigravity only; Gemini Platform or Gemini Enterprise usage of %d person(s) is "
                 "not included." % other_people)
    return {"month": data.get("month") or month, "complete": bool(data.get("complete")), "currency": currency,
            "usageSource": caps_governance.SOURCE, "allocationMode": data.get("allocation_mode"),
            "costBasis": "list_price", "users": rows, "totals": totals}


def governance_billing_report(ctx):
    """GET /api/v1/governance/antigravity/billing-report in Caps mode: the same Caps ledger as the chargeback pages
    (GET /v1/billing/users, Antigravity scope, Caps credit), in the local report's shape (the union of the period and
    credit report fields, so both page variants render). month= selects the month (default: the running month in the
    reset time zone); project= narrows the report to one project."""
    ag = ctx.settings["governance"]["antigravity"]
    # The month boundaries follow the Caps policy's reset time zone (the Caps API is the source of truth).
    anchor = governance.period_anchor(caps_governance.policy_settings(ctx))
    tz = timeutil.get_zone(anchor["tz"])
    now = governance.utcnow()
    start_local, end_local = governance._report_month(ctx, tz, now)  # pylint: disable=protected-access
    month = start_local.strftime("%Y-%m")
    project = getattr(ctx, "selected_project", "all")
    report = billing_report(ctx, month, project=None if project == "all" else project)
    prefixes = governance.credit_prefixes(ag)
    totals = dict(report["totals"], gemini=0.0, other=0.0, credit=0.0)
    known = True
    for row in report["users"]:
        gemini = sum(m["cost"] or 0.0 for m in row["byModel"] if credit_ledger.credit_eligible(m["model"], prefixes))
        cost = row.get("cost")
        row.update(gemini=round(gemini, 6) if cost is not None else None,
                   other=round(max(0.0, cost - gemini), 6) if cost is not None else None,
                   budget=None, creditWeek=None, weeks=None, creditMonth=None)
        total = sum(m["cost"] or 0.0 for m in row["byModel"])
        for m in row["byModel"]:
            m["credit"] = credit_ledger.credit_eligible(m["model"], prefixes)
            m["costShare"] = round(m["cost"] / total, 4) if (m["cost"] is not None and total > 0) else None
        if cost is None or row.get("credit") is None:
            known = False
            continue
        totals["gemini"] += row["gemini"]
        totals["other"] += row["other"]
        totals["credit"] += row["credit"]
    for key in ("gemini", "other", "credit"):
        totals[key] = round(totals[key], 6) if known else None
    credit_usd = float(ag.get("credit_per_user_month") or 0)
    return {"month": month, "start": iso(start_local.astimezone(dt.timezone.utc)),
            "end": iso(end_local.astimezone(dt.timezone.utc)), "complete": report["complete"],
            "timezone": anchor["tz"], "currency": report["currency"],
            "pricing": {"configured": True, "currency": report["currency"], "source": caps_governance.SOURCE,
                        "inputPerMillion": 0.0, "outputPerMillion": 0.0, "models": [], "fx": None, "counts": None,
                        "used": [], "costBasis": "list_price"},
            "capModel": governance.PERIOD_MODEL, "creditPerUserMonthUsd": credit_usd, "creditPerUser": None,
            "creditPerWeek": None, "paidBudgetMonth": None, "creditModels": list(prefixes),
            "usageSource": caps_governance.SOURCE, "costBasis": "list_price", "creditSource": "caps_api",
            "users": report["users"], "totals": totals}
