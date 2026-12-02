"""Priority-based group governance and bulk user controls over the Caps API (with local fallback).

Primary mode (`caps_api`, Caps API v1.4.9+):
- Groups are first-class subjects in the Caps API (`/v1/groups`, `/v1/caps/groups`, `/v1/groups/{id}/block|unblock|sync`).
- Policy resolution order:
    1. User exception rule (`user`)
    2. Group cap rule (`group:<id>` — lowest integer `priority` wins, tie-breaker `id`)
    3. Global default policy (`policy`)
- Groups can raise OR lower caps relative to the global default policy (`pool: per_member` or `shared`), link an optional
  Google Group (`google_group`, Cloud Identity transitive sync) while always supporting manual member lists and explicit
  exclusions (`excluded`).

Fallback mode (`local_fanout`):
- If a connected Caps API does not expose `/v1/groups` (HTTP 404), groups are stored durably in the control plane's
  `AuxDocStore` (`antigravity_groups`) and reconciled onto per-user Caps rules (`PUT /v1/caps/users/{email}`,
  `POST /v1/users/{email}/block|unblock`) while preserving explicit user-level rules.
"""

from __future__ import annotations

import logging
import re

from .. import config, identity
from ..caps_client import CapsApiError, CapsClient
from ..httpkit import ApiError
from ..security import is_admin_email, uid_for
from ..settings_store import StoreError, aux_docs
from . import caps_governance, governance
from .base import iso, to_int

LOG = logging.getLogger("controlplane.caps_groups")

GROUPS_PATH = "/v1/groups"
GROUP_PATH = "/v1/groups/{group_id}"
GROUP_MEMBERS_PATH = "/v1/groups/{group_id}/members"
GROUP_EXCLUSIONS_PATH = "/v1/groups/{group_id}/exclusions"
GROUP_SYNC_PATH = "/v1/groups/{group_id}/sync"
GROUP_BLOCK_PATH = "/v1/groups/{group_id}/block"
GROUP_UNBLOCK_PATH = "/v1/groups/{group_id}/unblock"
CAPS_GROUPS_PATH = "/v1/caps/groups"
CAPS_GROUP_PATH = "/v1/caps/groups/{group_id}"

# Every Caps API operation this module calls (verified against caps_api_openapi.yaml by test_caps_contract.py).
ENDPOINTS = (
    ("GET", GROUPS_PATH),
    ("POST", GROUPS_PATH),
    ("GET", GROUP_PATH),
    ("PATCH", GROUP_PATH),
    ("DELETE", GROUP_PATH),
    ("POST", GROUP_MEMBERS_PATH),
    ("POST", GROUP_EXCLUSIONS_PATH),
    ("POST", GROUP_SYNC_PATH),
    ("POST", GROUP_BLOCK_PATH),
    ("POST", GROUP_UNBLOCK_PATH),
    ("GET", CAPS_GROUPS_PATH),
    ("PUT", CAPS_GROUP_PATH),
    ("DELETE", CAPS_GROUP_PATH),
)

DOC = "antigravity_groups"
GROUP_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
VALID_SERVICES = frozenset(("antigravity", "gemini_platform", "gemini_enterprise"))
VALID_RULE_TYPES = frozenset(("limit", "allow", "block"))
VALID_POOLS = frozenset(("per_member", "shared"))
VALID_SCOPES = frozenset(("total", "per_project"))
MAX_GROUPS = 200
MAX_GROUP_MEMBERS = 500
MAX_BULK_TARGETS = 100
GROUPS_PAGE = 500
GROUPS_MAX_PAGES = 5


# ---------------------------------------------------------------------------------------------------------------
# Input validation & normalization
# ---------------------------------------------------------------------------------------------------------------

def _clean_text(raw, field_name, max_len, required=False):
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise ApiError("bad_request", "Field '%s' must be text." % field_name)
    text = config.CONTROL_RE.sub("", raw).strip()
    if required and not text:
        raise ApiError("bad_request", "Field '%s' is required." % field_name)
    if len(text) > max_len:
        raise ApiError("bad_request", "Field '%s' must be at most %d characters." % (field_name, max_len))
    return text


def _clean_group_id(raw, name_fallback=""):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        slug = re.sub(r"[^a-z0-9]+", "-", str(name_fallback or "").strip().lower()).strip("-")
        if slug and not slug[0].isalpha():
            slug = "g-" + slug
        if len(slug) == 1:
            slug = slug + "-grp"
        raw = slug[:63].rstrip("-")
    if not isinstance(raw, str):
        raise ApiError("bad_request", "Field 'id' must be a string.")
    gid = raw.strip().lower()
    if not GROUP_ID_RE.match(gid):
        raise ApiError(
            "bad_request",
            "Group id must be 2–63 lowercase characters starting with a letter (letters, digits and hyphens only).",
        )
    return gid


def _clean_priority(raw, default=100):
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        try:
            raw = int(str(raw).strip())
        except (ValueError, TypeError):
            raise ApiError("bad_request", "Field 'priority' must be an integer between 0 and 100000.")
    if isinstance(raw, float) and not raw.is_integer():
        raise ApiError("bad_request", "Field 'priority' must be an integer between 0 and 100000.")
    val = int(raw)
    if val < 0 or val > 100000:
        raise ApiError("bad_request", "Field 'priority' must be between 0 and 100000.")
    return val


def _clean_people(raw, field_name, max_items=MAX_GROUP_MEMBERS):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError("bad_request", "Field '%s' must be a list of email addresses." % field_name)
    if len(raw) > max_items:
        raise ApiError("bad_request", "Field '%s' may contain at most %d people." % (field_name, max_items))
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise ApiError("bad_request", "Every entry in '%s' must be an email address." % field_name)
        addr = item.strip().lower()
        if not addr:
            continue
        if not identity.is_person_key(addr) and not config.EMAIL_RE.match(addr):
            raise ApiError("bad_request", "Invalid email or principal in '%s': %s" % (field_name, addr[:80]))
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return sorted(out)


def _clean_google_group(raw):
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ApiError("bad_request", "Field 'googleGroup' must be a Google Group email address.")
    addr = raw.strip().lower()
    if not addr:
        return None
    if len(addr) > 320 or not config.EMAIL_RE.match(addr):
        raise ApiError("bad_request", "Field 'googleGroup' must be a valid email address.")
    return addr


def _clean_services(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ApiError("bad_request", "Field 'services' must be a list.")
    out = []
    for item in raw:
        s = str(item or "").strip().lower()
        if s not in VALID_SERVICES:
            raise ApiError("bad_request", "Invalid service '%s'." % s[:40])
        if s not in out:
            out.append(s)
    return out or None


def _clean_projects(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ApiError("bad_request", "Field 'projects' must be a list of project IDs.")
    out = []
    for item in raw:
        p = str(item or "").strip()
        if not p:
            continue
        if not config.valid_project(p):
            raise ApiError("bad_request", "Invalid project ID '%s'." % p[:64])
        if p not in out:
            out.append(p)
    return out or None


def _clean_cap_rule(raw):
    """Validates a UI capRule object and returns a Caps API OpenAPI GroupCapRule dict."""
    if not isinstance(raw, dict):
        raise ApiError("bad_request", "Field 'capRule' must be an object.")
    kind = str(raw.get("type") or "limit").strip().lower()
    if kind not in VALID_RULE_TYPES:
        raise ApiError("bad_request", "Group rule 'type' must be 'limit', 'allow' or 'block'.")
    pool = str(raw.get("pool") or "per_member").strip().lower()
    if pool not in VALID_POOLS:
        raise ApiError("bad_request", "Group rule 'pool' must be 'per_member' or 'shared'.")
    note = _clean_text(raw.get("note"), "note", 200)
    scope = raw.get("scope")
    if scope is not None and scope != "":
        scope = str(scope).strip().lower()
        if scope not in VALID_SCOPES:
            raise ApiError("bad_request", "Group rule 'scope' must be 'total' or 'per_project'.")
    else:
        scope = None
    services = _clean_services(raw.get("services"))
    projects = _clean_projects(raw.get("projects")) if kind == "block" else None
    until = raw.get("until")
    if until is not None and until != "":
        if not isinstance(until, str) or len(until) > 64:
            raise ApiError("bad_request", "Field 'until' must be an ISO-8601 timestamp.")
        until = until.strip()
    else:
        until = None

    body = {"type": kind, "pool": pool, "note": note}
    if scope is not None:
        body["scope"] = scope
    if services is not None:
        body["services"] = services
    if projects is not None:
        body["projects"] = projects
    if until is not None:
        body["until"] = until

    if kind == "limit":
        cost_cap = governance._optional_cap(raw, "costCap", False, 1e9)
        token_cap = governance._optional_cap(raw, "tokenCap", True, 10 ** 12)
        request_cap = governance._optional_cap(raw, "requestCap", True, 10 ** 9)
        if cost_cap is None and token_cap is None and request_cap is None:
            raise ApiError("bad_request", "Set at least one limit (cost cap, token cap or request cap) for the group.")
        if cost_cap is not None:
            body["cost_cap"] = cost_cap
        if token_cap is not None:
            body["token_cap"] = token_cap
        if request_cap is not None:
            body["request_cap"] = request_cap
    return body


# ---------------------------------------------------------------------------------------------------------------
# Comparison against global default policy & view formatting
# ---------------------------------------------------------------------------------------------------------------

def _dim_compare(group_val, policy_val):
    if group_val is None:
        return None
    g = float(group_val)
    p = float(policy_val or 0.0)
    if p <= 0:
        return {"direction": "set" if g > 0 else "equal", "group": group_val, "policy": policy_val, "deltaPct": None}
    if g <= 0:
        return {"direction": "unlimited", "group": 0, "policy": policy_val, "deltaPct": None}
    diff = g - p
    if abs(diff) < 1e-9:
        direction = "equal"
    elif diff > 0:
        direction = "higher"
    else:
        direction = "lower"
    pct = round(((g - p) / p) * 100.0, 1)
    return {"direction": direction, "group": group_val, "policy": policy_val, "deltaPct": pct}


def compare_rule_to_policy(cap_rule, policy):
    """Compares a group cap rule against the global default policy to show raised/lowered indicators."""
    if not isinstance(cap_rule, dict) or cap_rule.get("type") != "limit":
        return None
    p = policy or {}
    dims = {
        "cost": _dim_compare(cap_rule.get("cost_cap"), p.get("cost_cap")),
        "tokens": _dim_compare(cap_rule.get("token_cap"), p.get("token_cap")),
        "requests": _dim_compare(cap_rule.get("request_cap"), p.get("request_cap")),
    }
    active = [v for v in dims.values() if v is not None]
    if not active:
        return None
    dirs = {v["direction"] for v in active}
    if "higher" in dirs and "lower" in dirs:
        overall = "mixed"
    elif "higher" in dirs or "unlimited" in dirs:
        overall = "higher"
    elif "lower" in dirs or "set" in dirs:
        overall = "lower"
    else:
        overall = "equal"
    return {"overall": overall, **dims}


def _public_cap_rule(raw):
    if not isinstance(raw, dict):
        return None
    return {
        "type": raw.get("type") or "limit",
        "pool": raw.get("pool") or "per_member",
        "costCap": raw.get("cost_cap"),
        "tokenCap": raw.get("token_cap"),
        "requestCap": raw.get("request_cap"),
        "scope": raw.get("scope"),
        "services": list(raw.get("services") or []),
        "projects": list(raw.get("projects") or []) if raw.get("projects") is not None else None,
        "until": raw.get("until"),
        "note": raw.get("note") or "",
    }


def _public_group(g, gcap=None, policy=None, mode="caps_api"):
    gid = str(g.get("id") or "")
    members = sorted({str(m).strip().lower() for m in (g.get("members") or ()) if m})
    synced = sorted({str(m).strip().lower() for m in (g.get("synced_members") or ()) if m})
    excluded = sorted({str(m).strip().lower() for m in (g.get("excluded") or ()) if m})
    eff_raw = g.get("effective_members")
    if isinstance(eff_raw, list):
        effective = sorted({str(m).strip().lower() for m in eff_raw if m})
    else:
        effective = sorted((set(members) | set(synced)) - set(excluded))
    cap_rule_raw = g.get("cap_rule") if isinstance(g.get("cap_rule"), dict) else (
        (gcap or {}).get("rule") if isinstance((gcap or {}).get("rule"), dict) else None
    )
    block = g.get("block") if isinstance(g.get("block"), dict) else (
        (gcap or {}).get("block") if isinstance((gcap or {}).get("block"), dict) else None
    )
    usage = (gcap or {}).get("usage") if isinstance((gcap or {}).get("usage"), dict) else {}
    ms = (gcap or {}).get("member_status") if isinstance((gcap or {}).get("member_status"), dict) else {}
    return {
        "id": gid,
        "name": g.get("name") or gid,
        "description": g.get("description") or "",
        "priority": to_int(g.get("priority")) if g.get("priority") is not None else 100,
        "members": members,
        "syncedMembers": synced,
        "excluded": excluded,
        "effectiveMembers": effective,
        "memberCount": len(effective),
        "googleGroup": g.get("google_group") or None,
        "syncedAt": g.get("synced_at") or None,
        "syncError": g.get("sync_error") or None,
        "capRule": _public_cap_rule(cap_rule_raw),
        "comparison": compare_rule_to_policy(cap_rule_raw, policy),
        "blocked": bool(block) or bool(cap_rule_raw and cap_rule_raw.get("type") == "block"),
        "block": block,
        "pool": (cap_rule_raw or {}).get("pool") or (gcap or {}).get("pool"),
        "usage": {
            "requests": to_int(usage.get("requests")),
            "tokens": to_int(usage.get("total_tokens")),
            "estimatedCost": usage.get("estimated_cost"),
        } if usage else None,
        "utilizationPct": (gcap or {}).get("utilization_pct"),
        "overCap": (gcap or {}).get("over_cap"),
        "overProjects": list((gcap or {}).get("over_projects") or []),
        "memberStatus": {
            "active": to_int(ms.get("active")),
            "overCap": to_int(ms.get("over_cap")),
            "suspended": to_int(ms.get("suspended")),
            "blocked": to_int(ms.get("blocked")),
        } if ms else None,
        "updatedAt": g.get("updated_at") or None,
        "updatedBy": g.get("updated_by") or None,
        "source": mode,
    }


# ---------------------------------------------------------------------------------------------------------------
# Local fallback store (AuxDocStore) when a connected Caps API does not expose /v1/groups
# ---------------------------------------------------------------------------------------------------------------

def _local_load(ctx):
    try:
        doc, _ = aux_docs(getattr(ctx, "app", None)).load(DOC)
    except StoreError as err:
        LOG.warning("local groups doc load failed: %s", err)
        return {"version": 1, "groups": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("groups"), dict):
        return {"version": 1, "groups": {}}
    return doc


def _local_mutate(ctx, fn):
    try:
        return aux_docs(getattr(ctx, "app", None)).mutate(DOC, fn)
    except StoreError as err:
        raise ApiError("storage_error", "Could not save local group configuration: %s" % err)


def _local_effective_members(g):
    return sorted((set(g.get("members") or ()) | set(g.get("synced_members") or ())) - set(g.get("excluded") or ()))


def _local_winning_group(groups_map, email):
    """Returns (gid, group_dict) of the lowest-priority local group that governs `email` with a cap_rule or block."""
    ordered = sorted(
        groups_map.values(),
        key=lambda g: (to_int(g.get("priority")) if g.get("priority") is not None else 100, str(g.get("id") or "")),
    )
    for g in ordered:
        if email in _local_effective_members(g) and (g.get("block") or g.get("cap_rule")):
            return g.get("id"), g
    return None, None


def _reconcile_local_members(ctx, fw, affected_emails, groups_map, mirror, force_unblock=False):
    """Fans out local fallback group policies onto per-user Caps API rules without overwriting explicit user rules."""
    for email in sorted({e for e in affected_emails if e}):
        exc = mirror.get(email)
        if exc and not str(exc.get("note") or "").startswith("[group:"):
            continue   # explicit user-level exception rule always wins over any group
        gid, grp = _local_winning_group(groups_map, email)
        if grp is None:
            fw.call("DELETE", caps_governance.USER_RULE_PATH, email, ok_statuses=(404,))
            fw.call("POST", caps_governance.UNBLOCK_PATH, email,
                    {"reason": "Group rule removed (AI Control Plane)."}, ok_statuses=(404,))
            continue
        note_prefix = "[group:%s] " % gid
        block = grp.get("block")
        rule = grp.get("cap_rule")
        if block or (rule and rule.get("type") == "block"):
            note = (note_prefix + str((block or {}).get("reason") or (rule or {}).get("note") or "Blocked by group"))[:200]
            fw.call("PUT", caps_governance.USER_RULE_PATH, email, {"type": "block", "note": note})
            fw.call("POST", caps_governance.BLOCK_PATH, email, {"reason": note})
        elif rule and rule.get("type") == "allow":
            note = (note_prefix + str(rule.get("note") or "Allowed by group"))[:200]
            body = {"type": "allow", "note": note}
            if rule.get("until"):
                body["until"] = rule["until"]
            fw.call("PUT", caps_governance.USER_RULE_PATH, email, body)
            fw.call("POST", caps_governance.UNBLOCK_PATH, email, {"reason": note}, ok_statuses=(404,))
        elif rule and rule.get("type") == "limit":
            note = (note_prefix + str(rule.get("note") or "Group cap"))[:200]
            body = {"type": "limit", "note": note}
            for k in ("cost_cap", "token_cap", "request_cap", "until"):
                if rule.get(k) is not None:
                    body[k] = rule[k]
            fw.call("PUT", caps_governance.USER_RULE_PATH, email, body)
            if force_unblock:
                fw.call("POST", caps_governance.UNBLOCK_PATH, email,
                        {"reason": "Group block lifted (AI Control Plane)."}, ok_statuses=(404,))


# ---------------------------------------------------------------------------------------------------------------
# Snapshot & read paths
# ---------------------------------------------------------------------------------------------------------------

def groups_snapshot(ctx, client=None, fresh=False, policy=None):
    """Reads all groups + group caps for compute_status and list_groups.
    Returns {"mode", "groups", "byId", "memberGroups", "readable"} without failing the caller page."""
    client = client or caps_governance._require_client(ctx)
    mode = "caps_api"
    raw_groups = []
    caps_by_id = {}
    readable = True
    try:
        g_reply = client.get_all(GROUPS_PATH, {"limit": GROUPS_PAGE}, max_pages=GROUPS_MAX_PAGES, fresh=fresh)
        caps_governance._note(ctx, GROUPS_PATH, g_reply)
        raw_groups = [g for g in ((g_reply.data or {}).get("data") or ()) if isinstance(g, dict)]
    except CapsApiError as err:
        if err.status == 404:
            mode = "local_fanout"
            doc = _local_load(ctx)
            raw_groups = [g for g in (doc.get("groups") or {}).values() if isinstance(g, dict)]
        else:
            readable = False
            caps_governance._warn(ctx, GROUPS_PATH, err)
            return {"mode": mode, "groups": [], "byId": {}, "memberGroups": {}, "readable": False}

    if mode == "caps_api":
        try:
            c_reply = client.get_all(
                CAPS_GROUPS_PATH,
                {"limit": GROUPS_PAGE, "fresh": True if fresh else None},
                max_pages=GROUPS_MAX_PAGES,
                fresh=fresh,
            )
            caps_governance._note(ctx, CAPS_GROUPS_PATH, c_reply)
            for row in (c_reply.data or {}).get("data") or ():
                if isinstance(row, dict) and row.get("group"):
                    caps_by_id[str(row["group"])] = row
        except CapsApiError as err:
            if err.status != 404:
                caps_governance._warn(ctx, CAPS_GROUPS_PATH, err)

    public = [_public_group(g, caps_by_id.get(str(g.get("id") or "")), policy=policy, mode=mode) for g in raw_groups]
    public.sort(key=lambda g: (g["priority"], g["id"]))
    by_id = {g["id"]: g for g in public}
    member_groups = {}
    for g in public:
        for email in g["effectiveMembers"]:
            member_groups.setdefault(email, []).append({
                "id": g["id"],
                "name": g["name"],
                "priority": g["priority"],
                "hasRule": bool(g["capRule"]),
                "ruleType": (g["capRule"] or {}).get("type"),
                "pool": g["pool"],
                "blocked": g["blocked"],
            })
    return {
        "mode": mode,
        "groups": public,
        "byId": by_id,
        "memberGroups": member_groups,
        "readable": readable,
    }


def list_groups(ctx):
    """GET /api/v1/governance/antigravity/groups."""
    client = caps_governance._require_client(ctx)
    fresh = caps_governance._fresh(client)
    try:
        policy = caps_governance.caps_policy(ctx, client=client, fresh=fresh)
    except CapsApiError as err:
        caps_governance._warn(ctx, caps_governance.POLICY_PATH, err)
        policy = {}
    snap = groups_snapshot(ctx, client=client, fresh=fresh, policy=policy)
    cfg = governance.gov_config(ctx.settings)
    elig = caps_governance.eligible_users(ctx, cfg)
    groups = snap["groups"]
    covered = {m for g in groups for m in g["effectiveMembers"]}
    return {
        "mode": snap["mode"],
        "readable": snap["readable"],
        "groups": groups,
        "policy": {
            "costCap": float(policy.get("cost_cap") or 0.0),
            "tokenCap": to_int(policy.get("token_cap")),
            "requestCap": to_int(policy.get("request_cap")),
            "currency": str(policy.get("currency") or "USD").upper(),
            "capScope": policy.get("cap_scope") or "total",
            "enforcementMode": policy.get("enforcement_mode") or "manual",
        },
        "iamGroups": list(elig.get("iamGroups") or []),
        "summary": {
            "total": len(groups),
            "withCaps": sum(1 for g in groups if g.get("capRule")),
            "sharedPools": sum(1 for g in groups if g.get("pool") == "shared"),
            "blocked": sum(1 for g in groups if g.get("blocked")),
            "membersCovered": len(covered),
        },
    }


# ---------------------------------------------------------------------------------------------------------------
# Write paths: group CRUD, members/exclusions, sync, group caps, group block/unblock
# ---------------------------------------------------------------------------------------------------------------

def _fw_call(fw, method, template, group_id=None, body=None, ok_statuses=()):
    path = template.replace("{group_id}", CapsClient.quote(group_id)) if group_id is not None else template
    rec = {"method": method, "path": template, "target": group_id}
    try:
        data, request_id = fw.client.write_ex(method, path, body)
    except CapsApiError as err:
        rec.update(status=err.status, code=err.code, requestId=err.request_id)
        fw.calls.append(rec)
        if err.status in ok_statuses:
            return None
        raise
    if request_id is None and isinstance(data, dict) and isinstance(data.get("id"), str):
        request_id = data["id"][:80]
    rec.update(status=200, requestId=request_id)
    fw.calls.append(rec)
    return data if isinstance(data, dict) else {}


def _is_caps_groups_supported(ctx, client):
    try:
        client.get(GROUPS_PATH, {"limit": 1})
        return True
    except CapsApiError as err:
        if err.status == 404:
            return False
        raise


def save_group(ctx):
    """POST /api/v1/governance/antigravity/groups — create or update a group and optionally its cap rule."""
    body = ctx.body
    is_update = bool(body.get("update"))
    name = _clean_text(body.get("name"), "name", 120, required=not is_update)
    gid = _clean_group_id(body.get("id"), name_fallback=name)
    description = _clean_text(body.get("description"), "description", 500)
    priority = _clean_priority(body.get("priority"), default=100)
    members = _clean_people(body.get("members"), "members") if "members" in body else None
    excluded = _clean_people(body.get("excluded"), "excluded") if "excluded" in body else None
    has_gg = "googleGroup" in body
    google_group = _clean_google_group(body.get("googleGroup")) if has_gg else None
    has_rule = "capRule" in body
    cap_rule = _clean_cap_rule(body["capRule"]) if (has_rule and body.get("capRule") is not None) else None
    remove_rule = has_rule and body.get("capRule") is None

    client = caps_governance._require_client(ctx)
    native = _is_caps_groups_supported(ctx, client)
    fw = caps_governance.Forwarder(ctx)

    if not native:
        now_s = iso(governance.utcnow())
        affected = set()
        saved_doc = {}

        def apply(doc):
            groups_map = doc.setdefault("groups", {})
            existing = groups_map.get(gid)
            if not is_update and existing is not None:
                raise ApiError("conflict", "A group with id '%s' already exists." % gid)
            if is_update and existing is None:
                raise ApiError("not_found", "Group '%s' not found." % gid)
            if not is_update and len(groups_map) >= MAX_GROUPS:
                raise ApiError("bad_request", "At most %d groups are allowed." % MAX_GROUPS)
            prev_eff = set(_local_effective_members(existing)) if existing else set()
            rec = dict(existing or {"id": gid, "created_at": now_s, "members": [], "excluded": [],
                                    "synced_members": [], "cap_rule": None, "block": None})
            if name:
                rec["name"] = name
            if "description" in body or not is_update:
                rec["description"] = description
            if "priority" in body or not is_update:
                rec["priority"] = priority
            if members is not None:
                rec["members"] = members
            if excluded is not None:
                rec["excluded"] = excluded
            if has_gg:
                rec["google_group"] = google_group
            if cap_rule is not None:
                rec["cap_rule"] = cap_rule
            elif remove_rule:
                rec["cap_rule"] = None
            rec["updated_at"] = now_s
            rec["updated_by"] = ctx.identity.email
            groups_map[gid] = rec
            affected.update(prev_eff | set(_local_effective_members(rec)))
            saved_doc.update(groups_map)

        _local_mutate(ctx, apply)
        mirror = caps_governance._mirror(ctx, governance.utcnow())
        try:
            _reconcile_local_members(ctx, fw, affected, saved_doc, mirror)
        except CapsApiError as err:
            raise fw.fail("group_update" if is_update else "group_create", gid, err)
        caps_governance.after_write(ctx)
        run = caps_governance.request_enforcement(ctx) if caps_governance._auto_mode(ctx) else None
        action = "group_update" if is_update else "group_create"
        audited = fw.audit(action, {"result": "success", "target": gid, "mode": "local_fanout", "priority": priority,
                                    "members": len(saved_doc[gid]["members"]), "hasRule": bool(saved_doc[gid].get("cap_rule"))})
        return {"group": _public_group(saved_doc[gid], mode="local_fanout"), "mode": "local_fanout",
                "run": run, "auditLogged": audited}

    # Native Caps API mode
    action = "group_update" if is_update else "group_create"
    group_payload = {"name": name or gid, "description": description, "priority": priority}
    if not is_update:
        group_payload["id"] = gid
    if members is not None:
        group_payload["members"] = members
    elif not is_update:
        group_payload["members"] = []
    if excluded is not None:
        group_payload["excluded"] = excluded
    elif not is_update:
        group_payload["excluded"] = []
    if has_gg:
        group_payload["google_group"] = google_group

    try:
        if is_update:
            saved = _fw_call(fw, "PATCH", GROUP_PATH, gid, group_payload)
        else:
            saved = _fw_call(fw, "POST", GROUPS_PATH, body=group_payload)
        if cap_rule is not None:
            _fw_call(fw, "PUT", CAPS_GROUP_PATH, gid, cap_rule)
        elif remove_rule:
            _fw_call(fw, "DELETE", CAPS_GROUP_PATH, gid, ok_statuses=(404,))
        # Re-read the merged group view from Caps API so cap_rule + synced_members are exact.
        refreshed = client.get(GROUP_PATH.replace("{group_id}", CapsClient.quote(gid)), fresh=True).data
        if isinstance(refreshed, dict):
            saved = refreshed
    except CapsApiError as err:
        raise fw.fail(action, gid, err)

    caps_governance.after_write(ctx)
    run = caps_governance.request_enforcement(ctx) if (has_rule and caps_governance._auto_mode(ctx)) else None
    audited = fw.audit(action, {"result": "success", "target": gid, "mode": "caps_api", "priority": priority,
                                "hasRule": bool(cap_rule), "ruleRemoved": remove_rule,
                                "run": (run or {}).get("via")})
    try:
        pol = caps_governance.caps_policy(ctx, client=client)
    except CapsApiError:
        pol = {}
    return {"group": _public_group(saved, policy=pol, mode="caps_api"), "mode": "caps_api",
            "run": run, "auditLogged": audited}


def delete_group(ctx):
    """POST /api/v1/governance/antigravity/groups/delete {id}."""
    gid = _clean_group_id(ctx.body.get("id"))
    client = caps_governance._require_client(ctx)
    native = _is_caps_groups_supported(ctx, client)
    fw = caps_governance.Forwarder(ctx)

    if not native:
        affected = set()
        remaining = {}

        def apply(doc):
            groups_map = doc.setdefault("groups", {})
            existing = groups_map.pop(gid, None)
            if existing is None:
                raise ApiError("not_found", "Group '%s' not found." % gid)
            affected.update(_local_effective_members(existing))
            remaining.update(groups_map)

        _local_mutate(ctx, apply)
        mirror = caps_governance._mirror(ctx, governance.utcnow())
        try:
            _reconcile_local_members(ctx, fw, affected, remaining, mirror)
        except CapsApiError as err:
            raise fw.fail("group_delete", gid, err)
        caps_governance.after_write(ctx)
        audited = fw.audit("group_delete", {"result": "success", "target": gid, "mode": "local_fanout"})
        return {"id": gid, "deleted": True, "mode": "local_fanout", "auditLogged": audited}

    try:
        _fw_call(fw, "DELETE", GROUP_PATH, gid)
    except CapsApiError as err:
        raise fw.fail("group_delete", gid, err)
    caps_governance.after_write(ctx)
    run = caps_governance.request_enforcement(ctx) if caps_governance._auto_mode(ctx) else None
    audited = fw.audit("group_delete", {"result": "success", "target": gid, "mode": "caps_api",
                                        "run": (run or {}).get("via")})
    return {"id": gid, "deleted": True, "mode": "caps_api", "run": run, "auditLogged": audited}


def update_members(ctx):
    """POST /api/v1/governance/antigravity/groups/members {id, target?: members|exclusions, add?: [...], remove?: [...]}."""
    body = ctx.body
    gid = _clean_group_id(body.get("id"))
    target = str(body.get("target") or "members").strip().lower()
    if target not in ("members", "exclusions"):
        raise ApiError("bad_request", "Field 'target' must be 'members' or 'exclusions'.")
    add_list = _clean_people(body.get("add"), "add")
    remove_list = _clean_people(body.get("remove"), "remove")
    if not add_list and not remove_list:
        raise ApiError("bad_request", "Provide at least one person in 'add' or 'remove'.")

    client = caps_governance._require_client(ctx)
    native = _is_caps_groups_supported(ctx, client)
    fw = caps_governance.Forwarder(ctx)

    if not native:
        affected = set(add_list) | set(remove_list)
        saved_doc = {}

        def apply(doc):
            groups_map = doc.setdefault("groups", {})
            rec = groups_map.get(gid)
            if rec is None:
                raise ApiError("not_found", "Group '%s' not found." % gid)
            key = "members" if target == "members" else "excluded"
            cur = set(rec.get(key) or ())
            cur |= set(add_list)
            cur -= set(remove_list)
            if len(cur) > MAX_GROUP_MEMBERS:
                raise ApiError("bad_request", "Group may contain at most %d entries." % MAX_GROUP_MEMBERS)
            rec[key] = sorted(cur)
            rec["updated_at"] = iso(governance.utcnow())
            rec["updated_by"] = ctx.identity.email
            saved_doc.update(groups_map)

        _local_mutate(ctx, apply)
        mirror = caps_governance._mirror(ctx, governance.utcnow())
        try:
            _reconcile_local_members(ctx, fw, affected, saved_doc, mirror)
        except CapsApiError as err:
            raise fw.fail("group_members", gid, err)
        caps_governance.after_write(ctx)
        audited = fw.audit("group_members", {"result": "success", "target": gid, "kind": target,
                                             "added": len(add_list), "removed": len(remove_list), "mode": "local_fanout"})
        return {"group": _public_group(saved_doc[gid], mode="local_fanout"), "mode": "local_fanout",
                "auditLogged": audited}

    template = GROUP_MEMBERS_PATH if target == "members" else GROUP_EXCLUSIONS_PATH
    payload = {}
    if add_list:
        payload["add"] = add_list
    if remove_list:
        payload["remove"] = remove_list
    try:
        res = _fw_call(fw, "POST", template, gid, payload)
    except CapsApiError as err:
        raise fw.fail("group_members", gid, err, {"kind": target})
    caps_governance.after_write(ctx)
    run = caps_governance.request_enforcement(ctx) if caps_governance._auto_mode(ctx) else None
    audited = fw.audit("group_members", {"result": "success", "target": gid, "kind": target,
                                         "added": len(add_list), "removed": len(remove_list), "mode": "caps_api",
                                         "run": (run or {}).get("via")})
    return {"group": _public_group(res, mode="caps_api") if isinstance(res, dict) and res.get("id") else None,
            "result": res, "mode": "caps_api", "run": run, "auditLogged": audited}


def sync_group(ctx):
    """POST /api/v1/governance/antigravity/groups/sync {id}."""
    gid = _clean_group_id(ctx.body.get("id"))
    client = caps_governance._require_client(ctx)
    if not _is_caps_groups_supported(ctx, client):
        raise ApiError("conflict", "Google Group sync requires a Caps API deployment that supports /v1/groups.")
    fw = caps_governance.Forwarder(ctx)
    try:
        res = _fw_call(fw, "POST", GROUP_SYNC_PATH, gid, {})
    except CapsApiError as err:
        raise fw.fail("group_sync", gid, err)
    caps_governance.after_write(ctx)
    audited = fw.audit("group_sync", {"result": "success" if res.get("synced") else "partial", "target": gid,
                                      "members": to_int(res.get("members")), "error": res.get("error")})
    return {"id": gid, "synced": bool(res.get("synced")), "members": to_int(res.get("members")),
            "added": list(res.get("added") or []), "removed": list(res.get("removed") or []),
            "error": res.get("error"), "hint": res.get("hint"), "auditLogged": audited}


def save_group_cap(ctx):
    """POST /api/v1/governance/antigravity/groups/cap {id, remove?: bool, capRule?: {...}}."""
    body = ctx.body
    gid = _clean_group_id(body.get("id"))
    remove = bool(body.get("remove"))
    rule = None if remove else _clean_cap_rule(body.get("capRule") if isinstance(body.get("capRule"), dict) else body)
    client = caps_governance._require_client(ctx)
    native = _is_caps_groups_supported(ctx, client)
    fw = caps_governance.Forwarder(ctx)
    action = "group_cap_delete" if remove else "group_cap_save"

    if not native:
        affected = set()
        saved_doc = {}

        def apply(doc):
            groups_map = doc.setdefault("groups", {})
            rec = groups_map.get(gid)
            if rec is None:
                raise ApiError("not_found", "Group '%s' not found." % gid)
            rec["cap_rule"] = None if remove else rule
            rec["updated_at"] = iso(governance.utcnow())
            rec["updated_by"] = ctx.identity.email
            affected.update(_local_effective_members(rec))
            saved_doc.update(groups_map)

        _local_mutate(ctx, apply)
        mirror = caps_governance._mirror(ctx, governance.utcnow())
        try:
            _reconcile_local_members(ctx, fw, affected, saved_doc, mirror)
        except CapsApiError as err:
            raise fw.fail(action, gid, err)
        caps_governance.after_write(ctx)
        run = caps_governance.request_enforcement(ctx) if caps_governance._auto_mode(ctx) else None
        audited = fw.audit(action, {"result": "success", "target": gid, "mode": "local_fanout",
                                    "rule": rule, "run": (run or {}).get("via")})
        return {"id": gid, "capRule": _public_cap_rule(rule), "removed": remove, "mode": "local_fanout",
                "run": run, "auditLogged": audited}

    try:
        if remove:
            _fw_call(fw, "DELETE", CAPS_GROUP_PATH, gid, ok_statuses=(404,))
        else:
            _fw_call(fw, "PUT", CAPS_GROUP_PATH, gid, rule)
    except CapsApiError as err:
        raise fw.fail(action, gid, err)
    caps_governance.after_write(ctx)
    run = caps_governance.request_enforcement(ctx) if caps_governance._auto_mode(ctx) else None
    audited = fw.audit(action, {"result": "success", "target": gid, "mode": "caps_api",
                                "rule": rule, "run": (run or {}).get("via")})
    return {"id": gid, "capRule": _public_cap_rule(rule), "removed": remove, "mode": "caps_api",
            "run": run, "auditLogged": audited}


def group_action(ctx):
    """POST /api/v1/governance/antigravity/groups/action {id, action: block|unblock, reason?, until?, services?, projects?}."""
    body = ctx.body
    gid = _clean_group_id(body.get("id"))
    act = str(body.get("action") or "").strip().lower()
    if act not in ("block", "unblock"):
        raise ApiError("bad_request", "Field 'action' must be 'block' or 'unblock'.")
    reason = _clean_text(body.get("reason"), "reason", 200)
    until = body.get("until")
    if until is not None and until != "":
        if not isinstance(until, str) or len(until) > 64:
            raise ApiError("bad_request", "Field 'until' must be an ISO-8601 timestamp.")
        until = until.strip()
    else:
        until = None
    services = _clean_services(body.get("services"))
    projects = _clean_projects(body.get("projects"))

    client = caps_governance._require_client(ctx)
    native = _is_caps_groups_supported(ctx, client)
    fw = caps_governance.Forwarder(ctx)
    audit_action = "group_block" if act == "block" else "group_unblock"

    if not native:
        affected = set()
        saved_doc = {}

        def apply(doc):
            groups_map = doc.setdefault("groups", {})
            rec = groups_map.get(gid)
            if rec is None:
                raise ApiError("not_found", "Group '%s' not found." % gid)
            if act == "block":
                rec["block"] = {"reason": reason or "Blocked by an administrator.", "until": until,
                                "at": iso(governance.utcnow()), "by": ctx.identity.email}
            else:
                rec["block"] = None
                if isinstance(rec.get("cap_rule"), dict) and rec["cap_rule"].get("type") == "block":
                    rec["cap_rule"] = None
            rec["updated_at"] = iso(governance.utcnow())
            rec["updated_by"] = ctx.identity.email
            affected.update(_local_effective_members(rec))
            saved_doc.update(groups_map)

        _local_mutate(ctx, apply)
        mirror = caps_governance._mirror(ctx, governance.utcnow())
        try:
            _reconcile_local_members(ctx, fw, affected, saved_doc, mirror, force_unblock=(act == "unblock"))
        except CapsApiError as err:
            raise fw.fail(audit_action, gid, err)
        caps_governance.after_write(ctx)
        audited = fw.audit(audit_action, {"result": "success", "target": gid, "mode": "local_fanout",
                                          "affected": len(affected)})
        return {"id": gid, "action": act, "mode": "local_fanout", "affected": len(affected), "auditLogged": audited}

    try:
        if act == "block":
            payload = {"reason": reason or "Group blocked by an administrator."}
            if until is not None:
                payload["until"] = until
            if services is not None:
                payload["services"] = services
            if projects is not None:
                payload["projects"] = projects
            res = _fw_call(fw, "POST", GROUP_BLOCK_PATH, gid, payload)
        else:
            res = _fw_call(fw, "POST", GROUP_UNBLOCK_PATH, gid,
                           {"reason": reason or "Group unblocked by an administrator."})
    except CapsApiError as err:
        raise fw.fail(audit_action, gid, err)
    caps_governance.after_write(ctx)
    audited = fw.audit(audit_action, {"result": "success", "target": gid, "mode": "caps_api",
                                      "membersBlocked": len(res.get("members_blocked") or []) if isinstance(res, dict) else 0})
    return {"id": gid, "action": act, "mode": "caps_api", "result": res, "auditLogged": audited}


# ---------------------------------------------------------------------------------------------------------------
# Bulk user action from Users & model costs table
# ---------------------------------------------------------------------------------------------------------------

BULK_ACTIONS = frozenset(("add_to_group", "remove_from_group", "block", "allow", "limit", "clear_rule"))


def bulk_user_action(ctx):
    """POST /api/v1/governance/antigravity/bulk-action {action, emails, groupId?, costCap?, tokenCap?, requestCap?, scope?, note?}."""
    body = ctx.body
    act = str(body.get("action") or "").strip().lower()
    if act not in BULK_ACTIONS:
        raise ApiError("bad_request", "Field 'action' must be one of: %s." % ", ".join(sorted(BULK_ACTIONS)))
    emails = _clean_people(body.get("emails"), "emails", max_items=MAX_BULK_TARGETS)
    if not emails:
        raise ApiError("bad_request", "Select at least one user.")
    note = _clean_text(body.get("note"), "note", 200)

    if act in ("add_to_group", "remove_from_group"):
        gid = _clean_group_id(body.get("groupId"))
        sub_ctx = type(ctx).__new__(type(ctx))
        sub_ctx.__dict__.update(ctx.__dict__)
        sub_ctx.body = {
            "id": gid,
            "target": "members",
            "add": emails if act == "add_to_group" else [],
            "remove": emails if act == "remove_from_group" else [],
        }
        res = update_members(sub_ctx)
        return {
            "action": act,
            "groupId": gid,
            "results": [{"email": e, "uid": uid_for(e), "status": "applied", "message": "Updated group membership."}
                        for e in emails],
            "group": res.get("group"),
            "run": res.get("run"),
            "auditLogged": res.get("auditLogged"),
        }

    scope = str(body.get("scope") or "permanent").strip().lower()
    if scope not in ("period", "permanent"):
        raise ApiError("bad_request", "Field 'scope' must be 'period' or 'permanent'.")
    caps = {}
    if act == "limit":
        caps = {
            "tokenCap": governance._optional_cap(body, "tokenCap", True, 10 ** 12),
            "requestCap": governance._optional_cap(body, "requestCap", True, 10 ** 9),
            "costCap": governance._optional_cap(body, "costCap", False, 1e9),
        }
        if all(v is None for v in caps.values()):
            raise ApiError("bad_request", "Set at least one cap (cost, token or request).")

    payload, internal = caps_governance._require_status(ctx)
    until = caps_governance._until_text(caps_governance._period_end(ctx, internal)) if scope == "period" else None
    admins = (ctx.settings.get("security") or {}).get("admins") or []
    fw = caps_governance.Forwarder(ctx)
    results = []
    mirrored_put = []
    mirrored_del = []
    stopped = None

    for email in emails:
        uid = uid_for(email)
        if act == "block":
            if email == ctx.identity.email:
                results.append({"email": email, "uid": uid, "status": "skipped", "message": "Cannot block your own account."})
                continue
            if is_admin_email(email, admins):
                results.append({"email": email, "uid": uid, "status": "skipped", "message": "Cannot bulk-block a dashboard administrator."})
                continue
        if stopped is not None:
            results.append({"email": email, "uid": uid, "status": "failed", "message": stopped})
            continue
        try:
            if act == "block":
                reason = note or "Blocked in bulk by an administrator."
                fw.call("PUT", caps_governance.USER_RULE_PATH, email, caps_governance._rule_body("block", None, reason))
                fw.call("POST", caps_governance.BLOCK_PATH, email, {"reason": reason})
                mirrored_put.append(governance._exception_item(ctx, email, "block", None, reason))
                results.append({"email": email, "uid": uid, "status": "applied", "message": "Blocked."})
            elif act == "allow":
                reason = note or "Allowed in bulk by an administrator."
                fw.call("PUT", caps_governance.USER_RULE_PATH, email, caps_governance._rule_body("allow", until, reason))
                fw.call("POST", caps_governance.UNBLOCK_PATH, email, {"reason": reason}, ok_statuses=(404,))
                item = governance._exception_item(ctx, email, "allow", None, reason)
                item["until"] = until
                mirrored_put.append(item)
                results.append({"email": email, "uid": uid, "status": "applied", "message": "Allowed."})
            elif act == "limit":
                reason = note or "Bulk individual cap."
                fw.call("PUT", caps_governance.USER_RULE_PATH, email,
                        caps_governance._rule_body("limit", until, reason, caps))
                item = governance._exception_item(ctx, email, "limit", None, reason, caps)
                item["until"] = until
                mirrored_put.append(item)
                results.append({"email": email, "uid": uid, "status": "applied", "message": "Cap saved."})
            elif act == "clear_rule":
                fw.call("DELETE", caps_governance.USER_RULE_PATH, email, ok_statuses=(404,))
                row = (internal.get("capsRows") or {}).get(email) or {}
                if row.get("status") == "blocked" and row.get("block_source") in ("manual", "rule"):
                    fw.call("POST", caps_governance.UNBLOCK_PATH, email,
                            {"reason": note or "User rule cleared in bulk."}, ok_statuses=(404,))
                mirrored_del.append(email)
                results.append({"email": email, "uid": uid, "status": "applied", "message": "User rule removed."})
        except CapsApiError as err:
            if err.unavailable and not any(r["status"] == "applied" for r in results):
                raise fw.fail("bulk_user_action", "%d users" % len(emails), err, {"bulkAction": act})
            msg = "The Caps API refused the change: %s" % err.message
            if err.unavailable:
                stopped = "Not applied: the Caps API became unavailable."
                msg = stopped
            results.append({"email": email, "uid": uid, "status": "failed", "message": msg})

    for item in mirrored_put:
        caps_governance._mirror_put(ctx, item)
    for email in mirrored_del:
        caps_governance._mirror_remove(ctx, email)
    if fw.calls:
        caps_governance.after_write(ctx)
    done = [r for r in results if r["status"] == "applied"]
    run = None
    if done and act in ("limit", "clear_rule") and caps_governance._auto_mode(ctx, internal):
        run = caps_governance.request_enforcement(ctx)
    audited = fw.audit("bulk_user_action", {
        "result": "success" if len(done) == len(results) else ("partial" if done else "failed"),
        "target": "%d users" % len(results),
        "bulkAction": act,
        "applied": len(done),
        "run": (run or {}).get("via"),
        "changes": [{"email": r["email"], "status": r["status"]} for r in results],
    })
    return {"action": act, "results": results, "run": run, "auditLogged": audited}
