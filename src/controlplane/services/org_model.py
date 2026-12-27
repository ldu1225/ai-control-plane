"""Organization model for internal chargeback: units (divisions, departments, teams), the people in them and the
projects they own.

The model is the aux document "org_model" (settings_store.AuxDocStore). A CSV import replaces it as a whole; it is
never edited in place:

    {"version": 3, "updatedAt": "2026-11-19T03:00:00Z", "updatedBy": "admin@example.com",
     "source": {"kind": "csv", "sha256": "<hex>", "rows": 1200, "importedAt": "...", "importedBy": "..."},
     "units": {"u_1a2b3c4d5e": {"name": "Korea", "parent": "u_5e4d3c2b1a", "path": "Sales/Korea",
                                "costCenter": "KR-100"}},
     "members": {"alice@example.com": "u_1a2b3c4d5e"},
     "projects": {"sales-analytics": "u_1a2b3c4d5e"}}

- A unit id is "u_" + the first 10 hex digits of SHA-256(normalized path, lower-cased), so a unit keeps its id across
  imports. Normalizing a path splits it on "/", trims each segment, collapses inner whitespace to one space and drops
  empty segments. Ancestor units are created implicitly.
- Members are person keys (identity.person_key): Google accounts and workforce identities. Service accounts, groups
  and domains are not people; their usage is attributed through their project.
- The virtual unit UNASSIGNED collects usage that no rule attributes. It is never stored.
- The raw CSV is never stored, logged or audited: only the parsed model and the SHA-256 of the file.

CSV file (UTF-8, optional byte order mark, at most 5 MB and 200,000 rows), header principal,unit_path[,cost_center]:
- principal: an e-mail address, user:EMAIL, a workforce principal URI
  (principal://iam.googleapis.com/locations/global/workforcePools/POOL/subject/SUBJECT), project:PROJECT_ID, or
  empty (the row only describes a unit);
- unit_path: "Division/Department/Team", at most 10 levels of at most 120 characters each;
- cost_center: optional, for the unit at unit_path.
Rows are numbered by the line where the record starts (the header is normally row 1).

Attribution (OrgModel.unit_for): the person's unit > the unit of a group the person belongs to (chargeback.py, from
the Caps groups) > the project's unit > the unit whose cost center (or id) is the value of the project label
chargeback.project_unit_label > UNASSIGNED.

The model can also be built by clicking in the Chargeback page (no CSV): the editor saves the whole model as JSON
(source kind "manual"), picking people, Caps groups and workspace projects the control plane already knows. Groups are
stored as {"groups": {group id: unit id}} with a snapshot of their members at save time ("groupMembers"); chargeback
resolves the live members from the Caps API and falls back to the snapshot.

POST /api/v1/org/import {"csv", "dryRun" (default true), "expectSha256"}  check or apply a CSV file (administrators)
POST /api/v1/org/save   {"units": [...], "members", "groups", "projects", "expectVersion"}  save the editor model
GET  /api/v1/org/editor the editable model and the people, groups and projects to pick from (administrators)
GET  /api/v1/org/tree  the unit tree with member counts and project ids (never member e-mails)
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import threading
import weakref
from collections.abc import Mapping

from .. import config, identity
from ..httpkit import ApiError, now_iso
from ..security import redact_sa_and_agent_in_text
from ..settings_store import StoreConflict, StoreError, aux_docs

LOG = logging.getLogger("controlplane.org_model")

DOC = "org_model"
UNASSIGNED = "u_unassigned"
UNASSIGNED_NAME = "Unassigned"
MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_ROWS = 200000
MAX_UNITS = 20000
MAX_DEPTH = 10
MAX_SEGMENT = 120
MAX_COST_CENTER = 60
MAX_PRINCIPAL = 700         # longer cells are refused unparsed (a workforce URI with a 512-character subject fits)
MAX_EMAIL = 254
MAX_ISSUES = 200            # errors and warnings returned by one check; all of them are counted
MAX_VALUE = 200
HEADERS = (("principal", "unit_path"), ("principal", "unit_path", "cost_center"))
# Used with fullmatch.
COST_CENTER_RE = re.compile(r"[A-Za-z0-9_.\-]+")
UNIT_ID_RE = re.compile(r"u_[0-9a-f]{10}")
# Caps group ids (caps_groups.GROUP_ID_RE) and inherited Cloud Identity group ids (e-mail like); used with fullmatch.
GROUP_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@+\-]{0,199}")
MAX_GROUPS = 2000
MAX_GROUP_SNAPSHOT = 5000      # members kept per group in the save-time snapshot
MAX_MEMBERS = MAX_ROWS
SHA256_RE = re.compile(r"[0-9a-f]{64}")
# Control characters (C0, DEL, C1) and invisible formatting characters that make different names look the same
# (line and paragraph separators, bidirectional embeddings, overrides and isolates, the byte order mark).
HIDDEN_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff]")

_UNASSIGNED_UNIT = {"id": UNASSIGNED, "name": UNASSIGNED_NAME, "parent": None, "path": UNASSIGNED_NAME,
                    "costCenter": "", "depth": 0}


class _ReadOnly(dict):
    """A dict that refuses changes: a loaded model is cached and shared by concurrent requests. Copies made with
    dict(), copy.copy, copy.deepcopy or pickle are plain dicts; JSON encoding works as for any dict."""

    def _refuse(self, *args, **kwargs):
        raise TypeError("the organization model is read-only")

    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _refuse

    def __reduce__(self):
        return dict, (dict(self),)

    def copy(self):
        return dict(self)


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _text(value, limit):
    return value[:limit] if isinstance(value, str) and value else None


def _shown(value):
    """An offending value as returned to the administrator: clipped, with control characters replaced."""
    return HIDDEN_RE.sub("\ufffd", str(value)[:MAX_VALUE])


def _quoted(path):
    return "'%s'" % (path if len(path) <= 80 else path[:77] + "...")


def split_path(value):
    """Normalized segments of a unit path: " Sales // Korea  Team " -> ["Sales", "Korea Team"]."""
    if not isinstance(value, str):
        return []
    return [seg for seg in (" ".join(part.split()) for part in value.split("/")) if seg]


def _hash_id(lowered):
    return "u_" + hashlib.sha256(lowered.encode("utf-8")).hexdigest()[:10]


def unit_id(path):
    """Stable id of the unit at `path` (a path string or a list of segments); ValueError for an empty path."""
    segments = split_path(path if isinstance(path, str) else "/".join(path))
    if not segments:
        raise ValueError("empty unit path")
    return _hash_id("/".join(segments).lower())


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------

class _Issues:
    """Row errors or warnings: the first MAX_ISSUES are kept, all of them are counted."""

    def __init__(self):
        self.items = []
        self.count = 0

    def add(self, row, code, message, value):
        self.count += 1
        if len(self.items) < MAX_ISSUES:
            self.items.append({"row": row, "code": code, "message": message, "value": _shown(value)})


class _Parsed:
    """The model read from one CSV file, with its row errors and warnings."""

    def __init__(self):
        self.rows = 0
        self.units = {}         # unit id -> {"name", "parent", "path", "costCenter"} (document form)
        self.members = {}       # person key -> unit id
        self.projects = {}      # project id -> unit id
        self.errors = _Issues()
        self.warnings = _Issues()
        self._lowered = {}      # unit id -> lower-cased path (detects two paths with the same id)
        self._leaf = {}         # lower-cased path -> unit id (later rows of a unit skip the ancestor walk)
        self._first = {}        # ("person" | "project" | "cost_center", key) -> first row that set it

    def add(self, n, fields, width):
        if len(fields) > width:
            self.errors.add(n, "bad_row", "The row has %d columns but the header has %d." % (len(fields), width),
                            ",".join(fields[:width + 2]))
            return
        cells = list(fields) + [""] * (width - len(fields))
        principal, raw_path = cells[0].strip(), cells[1]
        target = self._principal(n, principal)
        segments = self._segments(n, raw_path)
        center = self._cost_center(n, cells[2].strip()) if width > 2 else ""
        uid = self._unit(n, segments, raw_path) if segments else None
        if uid is None:
            return
        if center:
            self._set_cost_center(n, uid, center)
        if target is not None and target[0]:
            self._map(n, target[0], target[1], uid, principal)

    def _principal(self, n, raw):
        """("person", key), ("project", project id), ("", None) for an empty cell, or None after an error."""
        if not raw:
            return "", None
        if raw[:8].lower() == "project:":
            project = raw[8:].strip().lower()
            if config.valid_project(project):
                return "project", project
            self.errors.add(n, "bad_project", "The value after 'project:' is not a valid project id.", raw)
            return None
        found = identity.parse(raw) if len(raw) <= MAX_PRINCIPAL else None
        if found is not None and found.is_person and \
                (found.kind != identity.GOOGLE_USER or len(found.key) <= MAX_EMAIL):
            return "person", _person_storage_key(raw)
        if found is not None and found.kind == identity.SERVICE_ACCOUNT:
            message = "Service accounts cannot be unit members. Map their project with project:PROJECT_ID instead."
        else:
            message = ("The principal must be an e-mail address, user:EMAIL, a workforce principal URI or "
                       "project:PROJECT_ID. Groups and domains are not supported.")
        self.errors.add(n, "bad_principal", message, raw)
        return None

    def _segments(self, n, raw):
        """Normalized segments of a unit path cell, or None after an error. Control characters are checked before
        whitespace is normalized, because normalizing would turn some of them into spaces."""
        if HIDDEN_RE.search(raw):
            self.errors.add(n, "bad_path", "The unit path contains control or invisible characters, for example a "
                                           "tab or a line break inside quotes.", raw)
            return None
        if "\ufffd" in raw:
            self.errors.add(n, "bad_path", "The unit path contains characters that could not be read. Save the "
                                           "file as CSV UTF-8.", raw)
            return None
        segments = split_path(raw)
        if not segments:
            self.errors.add(n, "bad_path", "The unit path is empty.", raw)
            return None
        if any(len(seg) > MAX_SEGMENT for seg in segments):
            self.errors.add(n, "segment_too_long", "Each unit name in the path can have at most %d characters."
                            % MAX_SEGMENT, raw)
            return None
        if len(segments) > MAX_DEPTH:
            self.errors.add(n, "path_too_deep", "The unit path has %d levels but at most %d are allowed."
                            % (len(segments), MAX_DEPTH), raw)
            return None
        return segments

    def _cost_center(self, n, raw):
        """The cost center cell ("" when empty), or None after an error."""
        if not raw or (len(raw) <= MAX_COST_CENTER and COST_CENTER_RE.fullmatch(raw)):
            return raw
        self.errors.add(n, "bad_cost_center", "The cost center can have at most %d letters, digits, '_', '.' or "
                                              "'-'." % MAX_COST_CENTER, raw)
        return None

    def _unit(self, n, segments, raw):
        """Id of the unit at `segments`, created with its ancestors when new; None after an error."""
        lowered = "/".join(segments).lower()
        found = self._leaf.get(lowered)
        if found is not None:
            return found
        parent = None
        for depth in range(1, len(segments) + 1):
            key = "/".join(segments[:depth]).lower()
            uid = _hash_id(key)
            known = self._lowered.get(uid)
            if known is None:
                if len(self.units) >= MAX_UNITS:
                    raise ApiError("bad_request", "The CSV file defines more than %d units." % MAX_UNITS)
                name = segments[depth - 1]
                path = name if parent is None else "%s/%s" % (self.units[parent]["path"], name)
                self.units[uid] = {"name": name, "parent": parent, "path": path, "costCenter": ""}
                self._lowered[uid] = key
            elif known != key:
                self.errors.add(n, "bad_path", "The unit path gets the same id as the unit %s. Rename one of them."
                                % _quoted(self.units[uid]["path"]), raw)
                return None
            parent = uid
        self._leaf[lowered] = parent
        return parent

    def _set_cost_center(self, n, uid, center):
        unit = self.units[uid]
        if not unit["costCenter"]:
            unit["costCenter"] = center
            self._first[("cost_center", uid)] = n
        elif unit["costCenter"].lower() != center.lower():
            self.errors.add(n, "cost_center_conflict", "The unit %s has cost center %s in row %d and %s in row %d."
                            % (_quoted(unit["path"]), unit["costCenter"], self._first[("cost_center", uid)], center,
                               n), center)

    def _map(self, n, kind, key, uid, raw):
        """Maps a person or a project to a unit; a second mapping is a warning (same unit) or an error."""
        table = self.members if kind == "person" else self.projects
        first = self._first.get((kind, key))
        if first is None:
            table[key] = uid
            self._first[(kind, key)] = n
        elif table[key] == uid:
            self.warnings.add(n, "duplicate", "Row %d already maps this %s to the same unit." % (first, kind), raw)
        else:
            self.errors.add(n, "principal_conflict" if kind == "person" else "project_conflict",
                            "This %s is mapped to %s in row %d and to %s in row %d."
                            % (kind, _quoted(self.units[table[key]]["path"]), first,
                               _quoted(self.units[uid]["path"]), n), raw)

    def summary(self, digest, current):
        return {"dryRun": True, "valid": not self.errors.count, "sha256": digest, "rows": self.rows,
                "units": len(self.units), "members": len(self.members), "projects": len(self.projects),
                "errors": self.errors.items, "errorCount": self.errors.count,
                "warnings": self.warnings.items, "warningCount": self.warnings.count,
                "diff": _diff(self, current)}


def _diff(parsed, current):
    """Counts of what applying `parsed` changes in the stored model `current` (an OrgModel)."""
    old_members, old_projects = current.members, current.projects
    return {
        "unitsAdded": sum(1 for uid in parsed.units if uid not in current.units),
        "unitsRemoved": sum(1 for uid in current.units if uid not in parsed.units),
        "membersAdded": sum(1 for key in parsed.members if key not in old_members),
        "membersRemoved": sum(1 for key in old_members if key not in parsed.members),
        "membersMoved": sum(1 for key, uid in parsed.members.items() if old_members.get(key, uid) != uid),
        "projectsChanged": sum(1 for pid, uid in parsed.projects.items() if old_projects.get(pid) != uid)
        + sum(1 for pid in old_projects if pid not in parsed.projects),
    }


def _csv_text(value):
    """(text without the byte order mark, SHA-256 hex of its UTF-8 bytes) of the uploaded file."""
    if value is None:
        raise ApiError("bad_request", "The CSV file is empty.")
    if not isinstance(value, str):
        raise ApiError("bad_request", "Field 'csv' must be the text of a CSV file.")
    too_large = ApiError("bad_request", "The CSV file is larger than %d MB." % (MAX_CSV_BYTES // (1024 * 1024)))
    if len(value) > MAX_CSV_BYTES:  # every character takes at least one byte
        raise too_large
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError("bad_request", "The CSV file must be UTF-8 text.")
    if len(data) > MAX_CSV_BYTES:
        raise too_large
    if value.startswith("\ufeff"):
        value, data = value[1:], data[3:]
    if not value.strip():
        raise ApiError("bad_request", "The CSV file is empty.")
    return value, hashlib.sha256(data).hexdigest()


def _parse(text):
    """Reads CSV text. File-level problems raise ApiError; row problems are collected as errors and warnings."""
    parsed = _Parsed()
    reader = csv.reader(io.StringIO(text, newline=""))
    width, line = 0, 0
    try:
        for fields in reader:
            # A record can span several lines (line breaks inside quotes): it is numbered by its first line.
            n, line = line + 1, reader.line_num
            if not any(cell.strip() for cell in fields):
                continue  # blank lines and rows of empty cells
            if not width:
                if tuple(cell.strip().lower() for cell in fields) not in HEADERS:
                    raise ApiError("bad_request", "The CSV header must be principal,unit_path,cost_center.")
                width = len(fields)
                continue
            parsed.rows += 1
            if parsed.rows > MAX_ROWS:
                raise ApiError("bad_request", "The CSV file has more than %d rows." % MAX_ROWS)
            parsed.add(n, fields, width)
    except csv.Error:
        raise ApiError("bad_request", "The CSV file could not be read at row %d. Check the quotes in that row."
                       % (line + 1))
    if not width:
        raise ApiError("bad_request", "The CSV file is empty.")
    return parsed


def _require_admin(ctx):
    """Defense in depth: the route is registered for administrators only."""
    if getattr(getattr(ctx, "identity", None), "role", None) != "admin":
        raise ApiError("forbidden", "Administrator privileges are required.")


def _serialize_members(members, legacy_keys=frozenset()):
    """Splits case-safe `members` into (legacy_members, exact_members) so v2.12.1 can still read the document on
    rollback while v2.12.2+ preserves exact workforce subject casing.

    - Google Accounts stay in `legacy_members` unchanged.
    - Unchanged legacy lower-cased WIF keys from a v2.12.1 document (`legacy_keys`) stay ONLY in `legacy_members`
      (when no other case-variant with the same lower-cased key is saved) so renaming/saving a unit in the editor
      does not promote them to exact-only entries and unassign real mixed-case users (G2B4-02).
    - Every other WIF member is recorded in `exact_members` with its exact subject casing; when all variants sharing
      a lower-cased `identity.person_key` map to the same unit, that lower-cased key is also mirrored into
      `legacy_members` for v2.12.1 rollback."""
    legacy, exact, wif_by_lk = {}, {}, {}
    for key, uid in (members or {}).items():
        if identity.is_workforce_key(key):
            lk = identity.person_key(key)
            if lk:
                wif_by_lk.setdefault(lk, []).append((key, uid))
        else:
            legacy[key] = uid
    for lk, entries in wif_by_lk.items():
        if len(entries) == 1 and entries[0][0] == lk and lk in legacy_keys:
            legacy[lk] = entries[0][1]
            continue
        for key, uid in entries:
            exact[key] = uid
        if len({uid for _, uid in entries}) == 1:
            legacy[lk] = entries[0][1]
    return legacy, exact


def _serialize_group_members(snapshot, legacy_by_group=None):
    """Splits group member snapshots into (legacy_group_members, exact_group_members) for v2.12.1 rollback safety,
    preserving unchanged legacy v2.12.1 group members as legacy when live directory was unavailable on save."""
    legacy, exact = {}, {}
    legacy_by_group = legacy_by_group or {}
    for gid, people in (snapshot or {}).items():
        legacy[gid] = sorted({lk for p in people for lk in (identity.person_key(p),) if lk})
        gid_leg = legacy_by_group.get(gid) or frozenset()
        by_lk = {}
        for p in people:
            if identity.is_workforce_key(p):
                lk = identity.person_key(p)
                if lk:
                    by_lk.setdefault(lk, set()).add(p)
        wifs = sorted(
            p for lk, variants in by_lk.items() for p in variants
            if not (len(variants) == 1 and p == lk and lk in gid_leg)
        )
        if wifs:
            exact[gid] = wifs
    return legacy, exact


def _save(ctx, parsed, digest):
    """Replaces the stored model with `parsed`; returns the new version."""
    now = now_iso()
    actor = str(getattr(ctx.identity, "email", "") or "")[:254]
    legacy_members, exact_members = _serialize_members(parsed.members)

    def apply(doc):
        version = _count(doc.get("version")) + 1
        doc.clear()
        payload = {"version": version, "updatedAt": now, "updatedBy": actor,
                   "source": {"kind": "csv", "sha256": digest, "rows": parsed.rows, "importedAt": now,
                              "importedBy": actor},
                   "units": parsed.units, "members": legacy_members, "projects": parsed.projects}
        if exact_members:
            payload["exactMembers"] = exact_members
        doc.update(payload)
        return version
    store = aux_docs(getattr(ctx, "app", None))
    try:
        return store.mutate(DOC, apply)
    except StoreConflict:
        raise ApiError("conflict", "The organization model was changed at the same time. Run the check again.")
    except (StoreError, OSError) as err:
        LOG.error("organization model could not be saved: %s", type(err).__name__)
        raise ApiError("upstream_error", "The organization model could not be saved. Try again.")
    finally:
        _forget(store)


def _audit(ctx, payload):
    from . import governance  # imported here to avoid an import cycle
    try:
        return bool(governance.write_audit(ctx, "org_import", payload))
    except Exception as err:  # pylint: disable=broad-except
        LOG.warning("organization model audit entry failed: %s", type(err).__name__)
        return False


def import_csv(ctx):
    """POST /api/v1/org/import {"csv": text, "dryRun": true|false (default true), "expectSha256": hex (optional)}.

    A dry run returns the check: counts, row errors and warnings (the first MAX_ISSUES of each, with errorCount and
    warningCount) and the difference to the stored model; nothing changes. dryRun false applies a file without
    errors (and, with expectSha256, only the file that was checked): the whole model is replaced (version + 1), the
    governance audit log records the counts and the SHA-256 of the file, and cached responses are dropped."""
    _require_admin(ctx)
    body = ctx.body if isinstance(getattr(ctx, "body", None), dict) else {}
    dry_run = body.get("dryRun")
    if dry_run is None:
        dry_run = True
    if not isinstance(dry_run, bool):
        raise ApiError("bad_request", "Field 'dryRun' must be true or false.")
    expect = body.get("expectSha256")
    text, digest = _csv_text(body.get("csv"))
    parsed = _parse(text)
    result = parsed.summary(digest, load(ctx))
    if dry_run:
        return result
    if parsed.errors.count:
        raise ApiError("bad_request", "The CSV file has errors. Fix them and run the check again.")
    if expect not in (None, "") and (not isinstance(expect, str) or expect.strip().lower() != digest):
        raise ApiError("bad_request", "The file changed after the check. Run the check again.")
    version = _save(ctx, parsed, digest)
    counts = {key: result[key] for key in ("rows", "units", "members", "projects")}
    LOG.info("organization model imported version=%d rows=%d units=%d members=%d projects=%d", version,
             counts["rows"], counts["units"], counts["members"], counts["projects"])
    audit_logged = _audit(ctx, dict(counts, version=version, sha256=digest))
    invalidate = getattr(getattr(ctx, "app", None), "invalidate_governance", None)
    if callable(invalidate):
        invalidate()
    result.update({"dryRun": False, "applied": True, "version": version, "auditLogged": audit_logged})
    return result


# ---------------------------------------------------------------------------
# Read-only model
# ---------------------------------------------------------------------------

def _read_source(raw):
    if not isinstance(raw, dict):
        return _ReadOnly()
    digest = raw.get("sha256")
    return _ReadOnly(kind=_text(raw.get("kind"), 20),
                     sha256=digest if isinstance(digest, str) and SHA256_RE.fullmatch(digest) else None,
                     rows=_count(raw.get("rows")), importedAt=_text(raw.get("importedAt"), 40),
                     importedBy=_text(raw.get("importedBy"), 254), savedAt=_text(raw.get("savedAt"), 40),
                     savedBy=_text(raw.get("savedBy"), 254))


def valid_group_id(value):
    return isinstance(value, str) and bool(GROUP_ID_RE.fullmatch(value))


def _read_groups(raw, units):
    out = {}
    for gid, uid in (raw.items() if isinstance(raw, dict) else ()):
        if valid_group_id(gid) and isinstance(uid, str) and uid in units:
            out[gid] = uid
    return out


def _person_storage_key(raw):
    """Canonical case-safe key for org_model members/groups: lowercased email for Google Accounts,
    case-preserving WIF subject (`workforcepools/<pool_lower>/subject/<EXACT_SUBJECT>`) for WIF."""
    from . import caps_governance
    if not isinstance(raw, str) or len(raw) > MAX_PRINCIPAL:
        return None
    key = caps_governance.case_safe_person_key(raw)
    if not key or not caps_governance.is_person_identifier(key):
        return None
    return key


def _read_group_members(raw, groups, raw_exact=None):
    """Returns ({gid: tuple(person keys)}, {gid: frozenset(legacy lower-cased WIF keys)})."""
    out, legacy_by_group = {}, {}
    raw_exact = raw_exact if isinstance(raw_exact, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    for gid in groups:
        exact_list = raw_exact.get(gid)
        people = raw.get(gid)
        if not isinstance(people, (list, tuple)) and not isinstance(exact_list, (list, tuple)):
            continue
        exact_wifs = set()
        if isinstance(exact_list, (list, tuple)):
            for p in exact_list[:MAX_GROUP_SNAPSHOT]:
                ck = _person_storage_key(p)
                if ck and p == ck and identity.is_workforce_key(ck):
                    exact_wifs.add(ck)
        covered_lk = {lk for p in exact_wifs for lk in (identity.person_key(p),) if lk}
        cleaned = set(exact_wifs)
        legacy_wifs = set()
        if isinstance(people, (list, tuple)):
            for p in people[:MAX_GROUP_SNAPSHOT]:
                ck = _person_storage_key(p)
                if not (ck and p == ck):
                    continue
                if identity.is_workforce_key(ck):
                    lk = identity.person_key(ck)
                    if lk in covered_lk:
                        continue
                    cleaned.add(ck)
                    if lk and ck == lk:
                        legacy_wifs.add(lk)
                else:
                    cleaned.add(ck)
        out[gid] = tuple(sorted(cleaned))
        if legacy_wifs:
            legacy_by_group[gid] = frozenset(legacy_wifs)
    return out, legacy_by_group


def group_units(groups, members_by_group):
    """{person key: unit id} of the people in mapped groups; a person in several mapped groups gets the unit of the
    first group id in sorted order (deterministic)."""
    out = {}
    for gid in sorted(groups):
        for person in members_by_group.get(gid) or ():
            key = _person_storage_key(person)
            if key and key not in out:
                out[key] = groups[gid]
    return out


def _read_units(raw):
    """(units, roots, children, depth-first order) of the document's units. Units with an invalid id or name and
    units in parent cycles are left out; a unit whose parent is unknown becomes a top-level unit. Depths and paths
    are rebuilt from the names."""
    names, parents, centers = {}, {}, {}
    for uid, item in (raw.items() if isinstance(raw, dict) else ()):
        if not isinstance(uid, str) or not UNIT_ID_RE.fullmatch(uid) or not isinstance(item, dict):
            continue
        name = " ".join(item["name"].split()) if isinstance(item.get("name"), str) else ""
        if not name or len(name) > MAX_SEGMENT or "/" in name or HIDDEN_RE.search(name):
            continue
        center = item.get("costCenter")
        names[uid] = name
        parents[uid] = item.get("parent")
        centers[uid] = center if isinstance(center, str) and len(center) <= MAX_COST_CENTER and \
            COST_CENTER_RE.fullmatch(center) else ""

    def by_name(uid):
        return names[uid].casefold(), names[uid], uid

    children = {uid: [] for uid in names}
    roots = []
    for uid, parent in parents.items():
        if isinstance(parent, str) and parent in names and parent != uid:
            children[parent].append(uid)
        else:
            roots.append(uid)
    for kids in children.values():
        kids.sort(key=by_name)
    roots.sort(key=by_name)
    units, order = {}, []
    stack = [(uid, None) for uid in reversed(roots)]
    while stack:  # units in a parent cycle are never reached from a top-level unit
        uid, parent = stack.pop()
        above = units.get(parent)
        units[uid] = _ReadOnly(id=uid, name=names[uid], parent=parent, costCenter=centers[uid],
                               path=names[uid] if above is None else "%s/%s" % (above["path"], names[uid]),
                               depth=0 if above is None else above["depth"] + 1)
        order.append(uid)
        stack.extend((child, uid) for child in reversed(children[uid]))
    return units, tuple(roots), {uid: tuple(children[uid]) for uid in order}, tuple(order)


def _read_members(raw, units, raw_exact=None):
    """Returns ({person key: unit id}, frozenset(legacy lower-cased WIF keys from pre-case-exact documents))."""
    exact = {}
    for key, uid in (raw_exact.items() if isinstance(raw_exact, dict) else ()):
        if isinstance(uid, str) and uid in units and isinstance(key, str):
            ck = _person_storage_key(key)
            if ck and key == ck and identity.is_workforce_key(ck):
                exact[ck] = uid
    covered_lk = {lk for k in exact for lk in (identity.person_key(k),) if lk}
    out = dict(exact)
    legacy_wif = set()
    for key, uid in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(uid, str) and uid in units and isinstance(key, str):
            ck = _person_storage_key(key)
            if not (ck and key == ck):
                continue
            if identity.is_workforce_key(ck):
                lk = identity.person_key(ck)
                if lk in covered_lk:
                    continue
                out[ck] = uid
                if lk and ck == lk:
                    legacy_wif.add(lk)
            else:
                out[ck] = uid
    return out, frozenset(legacy_wif)


def _read_projects(raw, units):
    out = {}
    for pid, uid in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(uid, str) and uid in units and config.valid_project(pid) and not HIDDEN_RE.search(pid):
            out[pid] = uid
    return out


def _label_value(labels, key):
    """Lower-cased value of label `key` in a {key: value} mapping or a billing export list of {"key", "value"}."""
    value = None
    if isinstance(labels, Mapping):
        value = labels.get(key)
    elif isinstance(labels, (list, tuple)):
        value = next((item.get("value") for item in labels if isinstance(item, Mapping) and item.get("key") == key),
                     None)
    return value.strip().lower() if isinstance(value, str) else ""


class OrgModel:
    """Read-only index of one org_model document. Use load(ctx), which caches it per stored generation.

    version, updated_at, updated_by, source  document metadata (0, None, None, {} without a document)
    units     {unit id: {"id", "name", "parent", "path", "costCenter", "depth"}}, depth 0 for top-level units
    members   {person key: unit id}
    projects  {project id: unit id}
    empty     True when there are no units
    The mappings refuse changes (a cached model is shared by concurrent requests). A hand-edited or damaged document
    is read defensively: invalid entries, units in parent cycles and mappings to unknown units are left out."""

    def __init__(self, doc=None):
        doc = doc if isinstance(doc, dict) else {}
        self.version = _count(doc.get("version"))
        self.updated_at = _text(doc.get("updatedAt"), 40)
        self.updated_by = _text(doc.get("updatedBy"), 254)
        self.source = _read_source(doc.get("source"))
        units, self._roots, self._children, self._order = _read_units(doc.get("units"))
        self.units = _ReadOnly(units)
        members, self.legacy_wif_members = _read_members(doc.get("members"), units, doc.get("exactMembers"))
        self.members = _ReadOnly(members)
        self._exact_wif_by_lk = {}
        for mk in members:
            if identity.is_workforce_key(mk) and mk not in self.legacy_wif_members:
                lk = identity.person_key(mk)
                if lk:
                    self._exact_wif_by_lk.setdefault(lk, []).append(mk)
        self.projects = _ReadOnly(_read_projects(doc.get("projects"), units))
        self.groups = _ReadOnly(_read_groups(doc.get("groups"), units))
        group_members, self.legacy_wif_group_members = _read_group_members(
            doc.get("groupMembers"), self.groups, doc.get("exactGroupMembers")
        )
        self.group_members = _ReadOnly(group_members)
        self.empty = not units
        # Project label values name a cost center case-insensitively; several units with the same cost center
        # resolve to the highest one, then to the first path.
        self._by_cost_center = {}
        for unit in sorted((u for u in units.values() if u["costCenter"]),
                           key=lambda u: (u["depth"], u["path"].casefold(), u["path"], u["id"])):
            self._by_cost_center.setdefault(unit["costCenter"].lower(), unit["id"])

    def unit(self, unit_id):
        """The unit (a copy); the virtual Unassigned unit for UNASSIGNED and unknown ids."""
        found = self.units.get(unit_id) if isinstance(unit_id, str) else None
        return dict(found if found is not None else _UNASSIGNED_UNIT)

    def ancestors(self, unit_id):
        """[unit_id, parent, ..., top-level unit]; [UNASSIGNED] for UNASSIGNED and unknown ids."""
        if not isinstance(unit_id, str) or unit_id not in self.units:
            return [UNASSIGNED]
        out = []
        while unit_id is not None:
            out.append(unit_id)
            unit_id = self.units[unit_id]["parent"]
        return out

    def children(self):
        """{unit id: [child unit ids sorted by name]} for every unit (an empty list for units without children)."""
        return {uid: list(kids) for uid, kids in self._children.items()}

    def roots(self):
        """Top-level unit ids sorted by name."""
        return list(self._roots)

    def dfs_order(self):
        """Every unit id in depth-first order: top-level units by name, each followed by its children by name."""
        return list(self._order)

    def unit_for(self, person_key, project, labels=None, label_key="", *, ambiguous_wif=frozenset()):
        """(unit id, via) for usage by `person_key` in `project`, by precedence:
        "member"      the person's unit;
        "project"     the project's unit from the CSV file;
        "label"       the project label `label_key` (in `labels`, a mapping or a billing export list of
                      {"key", "value"}) names a unit's cost center, case-insensitively, or a unit id;
        "unassigned"  (UNASSIGNED, "unassigned") otherwise. An empty label_key skips the label step.

        For a legacy v2.12.1 document that stored a lower-cased workforce subject (`legacy_wif_members`), an
        unambiguous lookup still maps the real mixed-case user, while any lower-cased key listed in `ambiguous_wif`
        (matching 2+ case-distinct real users) is skipped for all variants so neither person is misattributed."""
        if isinstance(person_key, str) and person_key:
            lk = identity.person_key(person_key) if len(person_key) <= MAX_PRINCIPAL else None
            if lk and lk in self.legacy_wif_members and lk in ambiguous_wif:
                uid = None
            else:
                uid = self.members.get(person_key)
                if uid is None and len(person_key) <= MAX_PRINCIPAL:
                    ck = _person_storage_key(person_key)
                    if ck:
                        uid = self.members.get(ck)
                    if uid is None and lk and lk in self.legacy_wif_members:
                        uid = self.members.get(lk)
                    # Caps API v1.11.1 compatibility (G2B4-03): when usage arrives with a lower-cased WIF key
                    # (no raw_principal) and there is no case collision in the active set, match if exactly one
                    # exact-case WIF member shares that lower-cased key.
                    if uid is None and lk and ck == lk and lk not in ambiguous_wif:
                        exact_matches = self._exact_wif_by_lk.get(lk) or ()
                        if len(exact_matches) == 1:
                            uid = self.members.get(exact_matches[0])
            if uid is not None:
                return uid, "member"
        if isinstance(project, str) and project:
            uid = self.projects.get(project) or self.projects.get(project.strip().lower())
            if uid is not None:
                return uid, "project"
        if label_key:
            value = _label_value(labels, label_key)
            uid = (self._by_cost_center.get(value) or (value if value in self.units else None)) if value else None
            if uid is not None:
                return uid, "label"
        return UNASSIGNED, "unassigned"


_MODELS = weakref.WeakKeyDictionary()   # aux document store -> (generation, OrgModel)
_MODELS_LOCK = threading.Lock()


def _forget(store):
    try:
        with _MODELS_LOCK:
            _MODELS.pop(store, None)
    except TypeError:  # a store that cannot be weakly referenced is never cached
        pass


def load(ctx):
    """The stored model as an OrgModel. The index is rebuilt only when the document changed (cached per document
    store and generation). Raises ApiError(upstream_error) when the document cannot be read."""
    store = aux_docs(getattr(ctx, "app", None))
    try:
        doc, generation = store.load(DOC)
    except (StoreError, OSError) as err:
        LOG.warning("organization model could not be read: %s", type(err).__name__)
        raise ApiError("upstream_error", "The organization model could not be read. Try again.")
    try:
        with _MODELS_LOCK:
            hit = _MODELS.get(store)
    except TypeError:
        hit = None
    if hit is not None and hit[0] == generation:
        return hit[1]
    model = OrgModel(doc)
    try:
        with _MODELS_LOCK:
            _MODELS[store] = (generation, model)
    except TypeError:
        pass
    return model


def tree(ctx):
    """GET /api/v1/org/tree: the units in depth-first order with their direct member count, the member count
    including all sub-units and their project ids. Member e-mails are never included."""
    model = load(ctx)
    direct = {}
    for uid in model.members.values():
        direct[uid] = direct.get(uid, 0) + 1
    total = dict(direct)
    order = model.dfs_order()
    for uid in reversed(order):  # every unit comes after its parent in depth-first order
        parent = model.units[uid]["parent"]
        if parent is not None:
            total[parent] = total.get(parent, 0) + total.get(uid, 0)
    projects = {}
    for pid, uid in model.projects.items():
        projects.setdefault(uid, []).append(pid)
    groups = {}
    for gid, uid in model.groups.items():
        groups.setdefault(uid, []).append(gid)
    settings = getattr(ctx, "settings", None)
    chargeback = settings.get("chargeback") if isinstance(settings, dict) else None
    label_key = chargeback.get("project_unit_label") if isinstance(chargeback, dict) else ""
    units = []
    for uid in order:
        unit = model.units[uid]
        units.append({"id": uid, "name": unit["name"], "parent": unit["parent"], "path": unit["path"],
                      "costCenter": unit["costCenter"], "depth": unit["depth"], "members": direct.get(uid, 0),
                      "membersTotal": total.get(uid, 0), "projects": sorted(projects.get(uid, ())),
                      "groups": sorted(groups.get(uid, ()))})
    return {"version": model.version, "updatedAt": model.updated_at, "updatedBy": model.updated_by,
            "source": dict(model.source), "empty": model.empty,
            "labelKey": label_key if isinstance(label_key, str) else "",
            "counts": {"units": len(model.units), "members": len(model.members), "projects": len(model.projects),
                       "groups": len(model.groups)},
            "units": units}


def tree_viewer_view(data):
    """GET /api/v1/org/tree for viewers and guests: redacts any service-account actor fields while keeping
    chargeback org-unit parent IDs intact."""
    if not isinstance(data, dict):
        return data
    out = dict(data)
    if isinstance(out.get("updatedBy"), str):
        out["updatedBy"] = redact_sa_and_agent_in_text(out["updatedBy"])
    if isinstance(out.get("source"), dict):
        src = dict(out["source"])
        for field in ("importedBy", "savedBy"):
            if isinstance(src.get(field), str):
                src[field] = redact_sa_and_agent_in_text(src[field])
        out["source"] = src
    return out


# ---------------------------------------------------------------------------
# Click-based editor: GET /api/v1/org/editor, POST /api/v1/org/save
# ---------------------------------------------------------------------------

KEY_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")   # client unit keys (an existing unit id or a temporary key)
MAX_CANDIDATES = 5000


def _people_of(raw):
    """Case-safe person keys of a Caps group record (effective members, else members + synced - excluded)."""
    def keys(values):
        out = set()
        for value in values or ():
            if isinstance(value, str) and len(value) <= MAX_PRINCIPAL:
                key = _person_storage_key(value.strip())
                if key:
                    out.add(key)
        return out
    eff = raw.get("effective_members")
    if isinstance(eff, list):
        return sorted(keys(eff))
    return sorted((keys(raw.get("members")) | keys(raw.get("synced_members"))) - keys(raw.get("excluded")))


def group_directory(ctx):
    """{group id: {"name", "members": [person keys]}} of every group the control plane already shows on the
    Antigravity Groups tab: Caps API groups (GET /v1/groups, or the local group store when the Caps API has none) plus
    the inherited Google / Cloud Identity groups discovered from IAM. None when they cannot be read. Never raises."""
    from .. import caps_client
    from . import caps_groups
    client = caps_client.client_for(ctx)
    if client is None:
        return None
    try:
        snap = caps_groups.groups_snapshot(ctx, client=client, include_inherited=True)
    except Exception as err:  # pylint: disable=broad-except
        LOG.warning("groups unavailable for the organization model: %s", type(err).__name__)
        return None
    if not snap or not snap.get("readable", True):
        return None
    out = {}
    for g in snap.get("groups") or ():
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or "")
        if valid_group_id(gid):
            name = g.get("name") if isinstance(g.get("name"), str) and g.get("name").strip() else gid
            members = g.get("effectiveMembers")
            raw = {"effective_members": members} if isinstance(members, list) else g
            out[gid] = {"name": HIDDEN_RE.sub("", name)[:200], "members": _people_of(raw)}
    return out


def _resolve_group_units(ctx, model):
    """({person key: unit id}, frozenset(legacy lower-cased WIF keys from saved v2.12.1 group snapshots))."""
    groups = getattr(model, "groups", None) or {}
    if not groups:
        return {}, frozenset()
    directory = group_directory(ctx)
    snapshot = getattr(model, "group_members", None) or {}
    legacy_snap_map = getattr(model, "legacy_wif_group_members", None) or {}
    out = {}
    legacy_wifs = set()
    for gid in sorted(groups):
        live = (directory or {}).get(gid)
        if live is not None:
            people = live["members"]
            gid_legacy = frozenset()
        else:
            people = snapshot.get(gid, ())
            gid_legacy = legacy_snap_map.get(gid, frozenset())
        for person in people:
            key = _person_storage_key(person)
            if key and key not in out:
                out[key] = groups[gid]
                if key in gid_legacy:
                    legacy_wifs.add(key)
    return out, frozenset(legacy_wifs)


def live_group_units(ctx, model):
    """{person key: unit id} through the mapped groups: live Caps members, else the snapshot saved with the model."""
    return _resolve_group_units(ctx, model)[0]


def _known_people(ctx):
    from .. import caps_client
    if caps_client.client_for(ctx) is None:
        return []
    from . import caps_governance
    try:
        return [k for k in caps_governance.caps_rows(ctx) if isinstance(k, str)]
    except Exception as err:  # pylint: disable=broad-except
        LOG.warning("people unavailable for the organization model: %s", type(err).__name__)
        return []


def _known_projects(ctx):
    try:
        details = list(getattr(ctx, "project_details", None) or ())
    except Exception as err:  # pylint: disable=broad-except
        LOG.warning("projects unavailable for the organization model: %s", type(err).__name__)
        details = []
    out = {}
    for item in details:
        pid = item.get("id") if isinstance(item, dict) else item
        if isinstance(pid, str) and config.valid_project(pid):
            name = item.get("displayName") or item.get("name") if isinstance(item, dict) else None
            out[pid] = name if isinstance(name, str) and name and name != pid else ""
    return out


def editor(ctx):
    """GET /api/v1/org/editor (administrators): the editable model with member e-mails, and the people, groups and
    projects the control plane already knows, to pick from."""
    _require_admin(ctx)
    model = load(ctx)
    directory = group_directory(ctx)
    live_people = set()
    for key in _known_people(ctx):
        person = _person_storage_key(key)
        if person:
            live_people.add(person)
    for item in (directory or {}).values():
        live_people.update(item["members"])
    people = set(live_people) | set(model.members)
    if getattr(model, "legacy_wif_members", None):
        live_variants = {}
        for p in live_people:
            if identity.is_workforce_key(p):
                lk = identity.person_key(p)
                if lk:
                    live_variants.setdefault(lk, set()).add(p)
        ambig = {lk for lk in model.legacy_wif_members if len(live_variants.get(lk, ())) > 1}
        if ambig and callable(getattr(ctx, "warn", None)):
            n = len(ambig)
            ctx.warn(
                "org_model",
                "ambiguous_legacy_workforce_members",
                "The stored organization model has %d lower-cased workforce %s matching multiple case-distinct users. "
                "Re-import the CSV or save the organization model to record exact workforce subject casing."
                % (n, "entry" if n == 1 else "entries"),
            )
    projects = _known_projects(ctx)
    for pid in model.projects:
        projects.setdefault(pid, "")
    groups = [{"id": gid, "name": item["name"], "members": len(item["members"])}
              for gid, item in sorted((directory or {}).items())]
    for gid in sorted(model.groups):
        if directory is None or gid not in directory:
            groups.append({"id": gid, "name": gid, "members": len(model.group_members.get(gid, ())),
                           "missing": directory is not None})
    units = [{"id": uid, "name": model.units[uid]["name"], "parent": model.units[uid]["parent"],
              "path": model.units[uid]["path"], "depth": model.units[uid]["depth"],
              "costCenter": model.units[uid]["costCenter"]} for uid in model.dfs_order()]
    return {"version": model.version, "updatedAt": model.updated_at, "updatedBy": model.updated_by,
            "source": dict(model.source), "units": units, "members": dict(model.members),
            "groups": dict(model.groups), "projects": dict(model.projects),
            "candidates": {"users": sorted(people)[:MAX_CANDIDATES], "groups": groups[:MAX_GROUPS],
                           "projects": [{"id": pid, "name": name} for pid, name in sorted(projects.items())]
                           [:MAX_CANDIDATES]},
            "groupsAvailable": directory is not None}


def _bad(message):
    return ApiError("bad_request", message)


def _editor_units(raw, current):
    """(units by id in document form, {client key: unit id}) of the editor's unit list; ApiError for a bad list."""
    if not isinstance(raw, list):
        raise _bad("Field 'units' must be a list.")
    if len(raw) > MAX_UNITS:
        raise _bad("At most %d units are allowed." % MAX_UNITS)
    items = {}
    for n, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise _bad("Unit %d is not an object." % n)
        key = item.get("key") if item.get("key") is not None else item.get("id")
        if not isinstance(key, str) or not KEY_RE.fullmatch(key):
            raise _bad("Unit %d has an invalid key." % n)
        if key in items:
            raise _bad("Unit %d repeats the key of another unit." % n)
        name = item.get("name")
        if not isinstance(name, str) or HIDDEN_RE.search(name) or "/" in name:
            raise _bad("Unit %d: the name must be text without '/' or control characters." % n)
        name = " ".join(name.split())
        if not name or len(name) > MAX_SEGMENT:
            raise _bad("Unit %d: the name must have 1 to %d characters." % (n, MAX_SEGMENT))
        center = item.get("costCenter") or ""
        if not isinstance(center, str):
            raise _bad("Unit %d: invalid cost center." % n)
        center = center.strip()
        if center and (len(center) > MAX_COST_CENTER or not COST_CENTER_RE.fullmatch(center)):
            raise _bad("Unit %d: the cost center can have at most %d letters, digits, '_', '.' or '-'."
                       % (n, MAX_COST_CENTER))
        parent = item.get("parent")
        if parent is not None and (not isinstance(parent, str) or not KEY_RE.fullmatch(parent)):
            raise _bad("Unit %d has an invalid parent." % n)
        items[key] = {"n": n, "name": name, "parent": parent or None, "costCenter": center}
    # Paths (parents must exist, no cycles, at most MAX_DEPTH levels) and unique names among siblings.
    paths = {}

    def path_of(start):
        chain, seen, base, key = [], set(), [], start
        while key is not None:
            if key in paths:
                base = paths[key]
                break
            if key not in items:
                raise _bad("Unit %d has an unknown parent." % items[chain[-1]]["n"])
            if key in seen:
                raise _bad("Unit %d is inside a parent cycle." % items[start]["n"])
            seen.add(key)
            chain.append(key)
            key = items[key]["parent"]
        for k in reversed(chain):
            base = base + [items[k]["name"]]
            if len(base) > MAX_DEPTH:
                raise _bad("Unit %d is deeper than %d levels." % (items[k]["n"], MAX_DEPTH))
            paths[k] = base

    siblings = set()
    for key in items:
        path_of(key)
        sib = (items[key]["parent"], items[key]["name"].casefold())
        if sib in siblings:
            raise _bad("Unit %d: another unit with the same name has the same parent." % items[key]["n"])
        siblings.add(sib)
    # Ids: existing units keep their id (budgets and closes refer to it); new units get the id of their path.
    ids, used = {}, set()
    for key in items:
        if UNIT_ID_RE.fullmatch(key) and key in current.units:
            ids[key] = key
            used.add(key)
    for key in items:
        if key in ids:
            continue
        lowered = "/".join(paths[key]).lower()
        uid, salt = _hash_id(lowered), 0
        while uid in used:
            salt += 1
            uid = _hash_id("%s#%d" % (lowered, salt))
        ids[key] = uid
        used.add(uid)
    units = {ids[k]: {"name": v["name"], "parent": ids[v["parent"]] if v["parent"] else None,
                      "path": "/".join(paths[k]), "costCenter": v["costCenter"]} for k, v in items.items()}
    return units, ids


def _editor_map(raw, field_name, ids, limit, clean):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _bad("Field '%s' must be an object." % field_name)
    if len(raw) > limit:
        raise _bad("Field '%s' has more than %d entries." % (field_name, limit))
    out = {}
    for name, unit_key in raw.items():
        key = clean(name)
        if key is None:
            raise _bad("Field '%s' has an invalid entry: %s" % (field_name, _shown(name)))
        if not isinstance(unit_key, str) or unit_key not in ids:
            raise _bad("Field '%s' maps %s to an unknown unit." % (field_name, _shown(name)))
        out[key] = ids[unit_key]
    return out


def _clean_person(raw):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_PRINCIPAL or HIDDEN_RE.search(raw):
        return None
    found = identity.parse(raw.strip())
    if found is None or not found.is_person or (found.kind == identity.GOOGLE_USER and len(found.key) > MAX_EMAIL):
        return None
    return _person_storage_key(raw.strip())


def _clean_project(raw):
    if not isinstance(raw, str):
        return None
    pid = raw.strip().lower()
    return pid if config.valid_project(pid) and not HIDDEN_RE.search(pid) else None


def _clean_group(raw):
    return raw if valid_group_id(raw) else None


def save_model(ctx):
    """POST /api/v1/org/save {"units": [{"key", "name", "parent" (key or null), "costCenter"}], "members": {person:
    unit key}, "groups": {group id: unit key}, "projects": {project id: unit key}, "expectVersion": n}: replaces the
    model with the editor's (version + 1, source kind "manual"). Keys of existing units are their ids; new units get a
    temporary key and the id of their path. expectVersion refuses a save over a model changed meanwhile."""
    _require_admin(ctx)
    body = ctx.body if isinstance(getattr(ctx, "body", None), dict) else {}
    expect = body.get("expectVersion")
    if expect is not None and (isinstance(expect, bool) or not isinstance(expect, int) or expect < 0):
        raise _bad("Field 'expectVersion' must be a whole number.")
    current = load(ctx)
    units, ids = _editor_units(body.get("units"), current)
    members = _editor_map(body.get("members"), "members", ids, MAX_MEMBERS, _clean_person)
    groups = _editor_map(body.get("groups"), "groups", ids, MAX_GROUPS, _clean_group)
    projects = _editor_map(body.get("projects"), "projects", ids, MAX_MEMBERS, _clean_project)
    snapshot = {}
    preserved_legacy_gm = {}
    if groups:
        directory = group_directory(ctx) or {}
        for gid in groups:
            if gid in directory:
                snapshot[gid] = list(directory[gid]["members"][:MAX_GROUP_SNAPSHOT])
            elif gid in current.group_members:
                snapshot[gid] = list(current.group_members[gid])
                if gid in current.legacy_wif_group_members:
                    preserved_legacy_gm[gid] = current.legacy_wif_group_members[gid]
    now = now_iso()
    actor = str(getattr(ctx.identity, "email", "") or "")[:254]
    legacy_members, exact_members = _serialize_members(members, legacy_keys=current.legacy_wif_members)
    legacy_gm, exact_gm = _serialize_group_members(snapshot, legacy_by_group=preserved_legacy_gm)

    def apply(doc):
        version = _count(doc.get("version"))
        if expect is not None and expect != version:
            raise ApiError("conflict", "The organization structure was changed meanwhile. Reload and try again.")
        doc.clear()
        payload = {"version": version + 1, "updatedAt": now, "updatedBy": actor,
                   "source": {"kind": "manual", "savedAt": now, "savedBy": actor},
                   "units": units, "members": legacy_members, "projects": projects, "groups": groups,
                   "groupMembers": legacy_gm}
        if exact_members:
            payload["exactMembers"] = exact_members
        if exact_gm:
            payload["exactGroupMembers"] = exact_gm
        doc.update(payload)
        return version + 1
    store = aux_docs(getattr(ctx, "app", None))
    try:
        version = store.mutate(DOC, apply)
    except StoreConflict:
        raise ApiError("conflict", "The organization structure was changed meanwhile. Reload and try again.")
    except (StoreError, OSError) as err:
        LOG.error("organization model could not be saved: %s", type(err).__name__)
        raise ApiError("upstream_error", "The organization model could not be saved. Try again.")
    finally:
        _forget(store)
    counts = {"units": len(units), "members": len(members), "groups": len(groups), "projects": len(projects)}
    LOG.info("organization model saved version=%d units=%d members=%d groups=%d projects=%d", version,
             counts["units"], counts["members"], counts["groups"], counts["projects"])
    from . import governance  # imported here to avoid an import cycle
    try:
        audit_logged = bool(governance.write_audit(ctx, "org_save", dict(counts, version=version)))
    except Exception as err:  # pylint: disable=broad-except
        LOG.warning("organization model audit entry failed: %s", type(err).__name__)
        audit_logged = False
    invalidate = getattr(getattr(ctx, "app", None), "invalidate_governance", None)
    if callable(invalidate):
        invalidate()
    return dict(counts, version=version, saved=True, auditLogged=audit_logged,
                ids={k: v for k, v in ids.items() if k != v})
