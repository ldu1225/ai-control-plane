"""Google Cloud access: ADC credentials, REST helper and BigQuery execution."""

from __future__ import annotations

import concurrent.futures
import contextvars
import datetime as dt
import logging
import os
import random
import re
import threading
import time
import urllib.parse

from .httpkit import sanitize_log_value

LOG = logging.getLogger("controlplane.gcp")

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
QUERY_TIMEOUT_SECONDS = 60
MAX_RATE_RETRIES = 3
DATASET_LOCATION_TTL = 1800
_KMS_LOCATION_RE = re.compile(r"^projects/[^/]+/locations/([^/]+)/keyRings/[^/]+/cryptoKeys/[^/]+\Z")
_SQL_STRIP_RE = re.compile(
    r"--[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"",
)
_SQL_NON_TABLE_FROM_RES = (
    re.compile(r"\bEXTRACT\s*\(\s*[A-Za-z_][A-Za-z0-9_]*\s+FROM\b", re.IGNORECASE),
    re.compile(r"\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b", re.IGNORECASE),
    re.compile(r"\b(?:TRIM|SUBSTRING)\s*\([^()]*?\bFROM\b", re.IGNORECASE),
)
_BQ_REGION_IS_RE = re.compile(
    r"`?region-([a-z0-9-]+)`?\s*\.\s*`?INFORMATION_SCHEMA`?\s*\.",
    re.IGNORECASE,
)
_BQ_QUOTED_3PART_RE = re.compile(
    r"`([a-z][a-z0-9\-.:]{1,120})\.([A-Za-z0-9_]{1,1024})\.[A-Za-z0-9_*.-]+`"
)
_BQ_TABLE_SPEC_RE = re.compile(
    r"(?!UNNEST\b|\()"
    r"(?:`([^`\s]+)`|([A-Za-z0-9_.:*-]+))"
    r"(?:\s*\.\s*(?:`([^`\s]+)`|([A-Za-z0-9_*.-]+)))?"
    r"(?:\s*\.\s*(?:`([^`\s]+)`|([A-Za-z0-9_*.-]+)))?",
    re.IGNORECASE,
)
_BQ_FROM_OR_JOIN_RE = re.compile(r"\b(FROM|JOIN)\s+", re.IGNORECASE)
_BQ_FROM_ALIAS_COMMA_RE = re.compile(
    r"(?:\s+(?:AS\s+)?(?!(?:WHERE|JOIN|INNER|LEFT|RIGHT|FULL|CROSS|GROUP|ORDER|HAVING|QUALIFY|LIMIT|UNION|"
    r"WINDOW|SET|VALUES|ON|USING|SELECT)\b)[A-Za-z_][A-Za-z0-9_]*)?\s*,\s*",
    re.IGNORECASE,
)


# BigQuery multi-region dataset locations -> Cloud KMS location IDs.
# BigQuery names the Europe multi-region "EU" while Cloud KMS names it "europe";
# single regions match 1:1 case-insensitively and a Cloud KMS "global" key can
# protect BigQuery datasets/queries in any known location via API/bq/SQL.
BQ_TO_KMS_LOCATION = {
    "eu": "europe",
    "us": "us",
}


def kms_key_location(kms_key):
    """Returns the lowercased location segment of a Cloud KMS cryptoKey resource name, or ''."""
    m = _KMS_LOCATION_RE.match(str(kms_key or "").strip())
    return m.group(1).lower() if m else ""


def bq_to_kms_location(bq_location):
    """Maps a BigQuery dataset/job location (e.g. 'EU', 'US', 'asia-northeast3') to its Cloud KMS location ID."""
    loc = str(bq_location or "").strip().lower()
    if not loc:
        return ""
    return BQ_TO_KMS_LOCATION.get(loc, loc)


def kms_location_matches(kms_key_or_loc, bq_location):
    """True when a Cloud KMS key (full CryptoKey resource name or bare KMS location ID) can protect a BigQuery
    resource in `bq_location` (EU <-> europe, US <-> us, case-insensitive regional match, or global KMS key)."""
    raw_kms = str(kms_key_or_loc or "").strip()
    if not raw_kms:
        return False
    kms_loc = kms_key_location(raw_kms) if "/" in raw_kms else raw_kms.lower()
    target_kms_loc = bq_to_kms_location(bq_location)
    if not kms_loc or not target_kms_loc:
        return False
    if kms_loc == "global":
        return True
    return kms_loc == target_kms_loc


def _sql_dataset_refs(sql, default_project="", limit=16):
    """Extracts unique (project, dataset) refs and explicit `region-<loc>.INFORMATION_SCHEMA` locations across
    all BigQuery table spellings (`p.d.t`, `p`.`d`.`t`, `p`.d.t, p.d.t, `d.t`, d.t) inside FROM/JOIN clauses
    only (never mistaking EXTRACT(... FROM col), IS DISTINCT FROM col, or SELECT a.b.c columns for datasets).
    Returns (refs, regions)."""
    cleaned = _SQL_STRIP_RE.sub(" ", str(sql or ""))
    for rx in _SQL_NON_TABLE_FROM_RES:
        cleaned = rx.sub(" __EXPR__ ", cleaned)
    refs = []
    seen_refs = set()
    regions = []
    seen_regions = set()

    def _add_ref(proj, ds):
        proj = str(proj or "").strip()
        ds = str(ds or "").strip()
        if not proj or not ds or ds.upper() == "INFORMATION_SCHEMA":
            return
        if proj.lower().startswith("region-"):
            loc = proj[7:].lower()
            if loc and loc not in seen_regions:
                seen_regions.add(loc)
                regions.append(loc)
            return
        key = (proj, ds)
        if key not in seen_refs and len(refs) < limit:
            seen_refs.add(key)
            refs.append(key)

    def _consume_table_match(tm):
        raw_parts = [tm.group(1) or tm.group(2), tm.group(3) or tm.group(4), tm.group(5) or tm.group(6)]
        parts = []
        for seg in raw_parts:
            if not seg:
                continue
            parts.extend(p for p in seg.split(".") if p)
        if len(parts) >= 3:
            _add_ref(parts[0], parts[1])
        elif len(parts) == 2:
            if parts[0].lower().startswith("region-"):
                loc = parts[0][7:].lower()
                if loc and loc not in seen_regions:
                    seen_regions.add(loc)
                    regions.append(loc)
            elif default_project:
                _add_ref(default_project, parts[0])

    for m in _BQ_REGION_IS_RE.finditer(cleaned):
        loc = m.group(1).lower()
        if loc and loc not in seen_regions:
            seen_regions.add(loc)
            regions.append(loc)

    for proj, ds in _BQ_QUOTED_3PART_RE.findall(cleaned):
        _add_ref(proj, ds)

    for kw_match in _BQ_FROM_OR_JOIN_RE.finditer(cleaned):
        is_from = kw_match.group(1).upper() == "FROM"
        pos = kw_match.end()
        tm = _BQ_TABLE_SPEC_RE.match(cleaned, pos)
        if not tm:
            continue
        _consume_table_match(tm)
        pos = tm.end()
        # Follow comma-separated tables ONLY inside a FROM clause (never SELECT lists).
        while is_from:
            cm = _BQ_FROM_ALIAS_COMMA_RE.match(cleaned, pos)
            if not cm:
                break
            pos = cm.end()
            # Skip UNNEST(...) items in FROM clauses cleanly while continuing to any following comma table.
            if re.match(r"UNNEST\s*\(", cleaned[pos:], re.IGNORECASE):
                depth = 0
                i = cleaned.find("(", pos)
                if i < 0:
                    break
                while i < len(cleaned):
                    if cleaned[i] == "(":
                        depth += 1
                    elif cleaned[i] == ")":
                        depth -= 1
                        if depth == 0:
                            pos = i + 1
                            break
                    i += 1
                else:
                    break
                continue
            tm2 = _BQ_TABLE_SPEC_RE.match(cleaned, pos)
            if not tm2:
                break
            _consume_table_match(tm2)
            pos = tm2.end()

    return refs, regions
DISABLED_API_TTL = 600
MAX_NEGATIVE_CACHE_ENTRIES = 4096
_PARAM_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_QUOTED_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_PROJ_LOC_RE = re.compile(r"/projects/([^/]+)(?:/locations/([^/]+))?")
_REGIONAL_HOST_RE = re.compile(r"^(?:(?:global|us|eu|[a-z]+-[a-z]+\d+)-)?([a-z0-9]+\.googleapis\.com)\Z")


def _base_service_host(host):
    low = (host or "").lower()
    m = _REGIONAL_HOST_RE.match(low)
    return m.group(1) if m else low


def _url_scope(url):
    """Returns (host, base_service, project, location, path) extracted from a Google API URL."""
    parsed = urllib.parse.urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    m = _PROJ_LOC_RE.search(path)
    project = m.group(1) if m else None
    location = m.group(2) if m else None
    return host, _base_service_host(host), project, location, path


def _is_service_disabled_403(status, message):
    if status != 403:
        return False
    text = message or ""
    return ("SERVICE_DISABLED" in text or "has not been used in project" in text or "it is disabled" in text)


def log_safe(message, limit=200):
    """Upstream error text for server logs: quoted literals (which can echo user questions or prompt text)
    and e-mail addresses are removed, control characters / CRLF / ANSI escapes / double quotes are neutralized,
    and the result is cut to `limit` characters. Clients never receive upstream messages; they get a curated
    message instead."""
    text = _QUOTED_RE.sub("\x00", str(message or "").replace("\x00", ""))
    text = re.sub(r"['\"][^'\"]*$", "\x00", text)  # an unterminated literal runs to the end
    text = _EMAIL_RE.sub("<email>", text.replace("\x00", "'?'"))
    return sanitize_log_value(text, limit=limit, replace_ctrl=" ", escape_quotes=True)


def sql_parameter_names(sql):
    """Named query parameters (@name) outside string literals, comments and quoted identifiers.

    Text such as '%@example.com' inside a literal is not a parameter, and @@system variables
    are ignored."""
    names = set()
    i, n = 0, len(sql or "")
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "#" or (ch == "-" and nxt == "-"):
            end_n = sql.find("\n", i)
            end_r = sql.find("\r", i)
            ends = [p for p in (end_n, end_r) if p != -1]
            i = n if not ends else min(ends) + 1
            continue
        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch * 3 if ch != "`" and sql.startswith(ch * 3, i) else ch
            j = i + len(quote)
            while j < n and not sql.startswith(quote, j):
                j += 2 if (sql[j] == "\\" and ch != "`") else 1
            i = j + len(quote)
            continue
        if ch == "@":
            if nxt == "@":
                i += 2
                while i < n and (sql[i].isalnum() or sql[i] == "_"):
                    i += 1
                continue
            m = _PARAM_NAME_RE.match(sql, i + 1)
            if m:
                names.add(m.group(0))
                i = m.end()
                continue
        i += 1
    return names


def require_google_api_url(url):
    """The service account's access token is sent only to Google APIs over HTTPS: https://<name>.googleapis.com on
    the default port, without user info. Every caller builds its URL from constants and validated identifiers; this
    is the one central check behind them, so a mistake in a caller cannot send the token to another host."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except (ValueError, AttributeError, TypeError):
        raise GcpError("invalid", message="malformed request URL")
    if (parts.scheme != "https" or not host.endswith(".googleapis.com") or port not in (None, 443)
            or parts.username is not None or parts.password is not None
            or not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", host)):
        LOG.error("refused an authenticated request to a host that is not a Google API host=%s", log_safe(host)[:120])
        raise GcpError("invalid", message="request URL is not a Google API endpoint")


class GcpError(Exception):
    """An upstream Google Cloud failure. `kind` is one of: credentials, not_found, denied,
    invalid, cost_limit, timeout, conflict, precondition, unavailable, http, network."""

    def __init__(self, kind, status=None, message="", reason=""):
        super().__init__(message or kind)
        self.kind = kind
        self.status = status
        self.message = message or ""
        self.reason = reason or ""


def _kind_for_status(status, reason=""):
    if status == 404:
        return "not_found"
    if status in (401, 403):
        return "denied"
    if status == 409 or reason == "ABORTED":
        return "conflict"
    if status == 412:
        return "precondition"
    if status == 429:
        return "unavailable"
    if status == 400:
        return "invalid"
    if status and status >= 500:
        return "unavailable"
    return "http"


def _google_error(payload):
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        err = payload["error"]
        return str(err.get("message") or "")[:500], str(err.get("status") or "")
    return "", ""


class Gcp:
    """Shared credentials, thread-local HTTP sessions, BigQuery clients and a worker pool."""

    def __init__(self, max_workers=32, *, clock=time.monotonic, negative_ttl=DISABLED_API_TTL,
                 sleep=time.sleep, kms_key="", default_bq_location="", environ=None):
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._base = None
        self._base_error_at = None   # monotonic time of the last ADC failure; None = never failed
        self._scoped = {}
        self._bq = {}
        self._local = threading.local()
        self._clock = clock
        self._sleep = sleep
        self._kms_key = str(kms_key or "").strip()
        self._default_bq_location = str(default_bq_location or "").strip()
        self._environ = environ
        self._neg_ttl = max(0, int(negative_ttl or 0))
        self._neg_cache = {}         # key -> (expires_at, kind, status, message, reason)
        self._ds_loc_cache = {}      # (project, dataset) -> (expires_at, location_lower_or_empty)
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers,
                                                          thread_name_prefix="cp-query")
        self.subpool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers,
                                                             thread_name_prefix="cp-sub")
        self.orchestrator = concurrent.futures.ThreadPoolExecutor(max_workers=16,
                                                                  thread_name_prefix="cp-orch")

    def _env(self):
        env = getattr(self, "_environ", None)
        return os.environ if env is None else env

    # -- negative / disabled API cache ------------------------------------------
    def clear_negative_cache(self, project=None):
        """Drops cached disabled-API negative entries (all, or those matching `project`)."""
        cache = getattr(self, "_neg_cache", None)
        lock = getattr(self, "_lock", None)
        if cache is None or lock is None:
            return
        with lock:
            if project is None:
                cache.clear()
                return
            for key in [k for k in cache if project in k]:
                del cache[key]

    def _lookup_negative(self, url):
        cache = getattr(self, "_neg_cache", None)
        lock = getattr(self, "_lock", None)
        ttl = getattr(self, "_neg_ttl", 0)
        if not cache or lock is None or ttl <= 0:
            return None
        host, base_service, project, location, path = _url_scope(url)
        candidates = []
        if project and base_service:
            candidates.append(("service_disabled", base_service, project))
        if project and base_service == "discoveryengine.googleapis.com":
            candidates.append(("precondition", host, project, location or ""))
        if path.endswith("/projectOverageConfig"):
            candidates.append(("method_unavailable", host, "projectOverageConfig"))
        if not candidates:
            return None
        now = self._clock()
        with lock:
            for key in candidates:
                hit = cache.get(key)
                if hit is None:
                    continue
                if hit[0] <= now:
                    del cache[key]
                    continue
                return hit[1:]
        return None

    def _remember_negative(self, url, status, kind, message, reason):
        cache = getattr(self, "_neg_cache", None)
        lock = getattr(self, "_lock", None)
        ttl = getattr(self, "_neg_ttl", 0)
        if cache is None or lock is None or ttl <= 0:
            return
        host, base_service, project, location, path = _url_scope(url)
        key = None
        if project and base_service and _is_service_disabled_403(status, message):
            key = ("service_disabled", base_service, project)
        elif project and status == 400 and reason == "FAILED_PRECONDITION" and base_service == "discoveryengine.googleapis.com":
            key = ("precondition", host, project, location or "")
        elif status == 404 and (path.endswith("/projectOverageConfig") or "Method not visible to labels" in (message or "")):
            key = ("method_unavailable", host, path.rsplit("/", 1)[-1])
        if key is None:
            return
        now = self._clock()
        with lock:
            cache[key] = (now + ttl, kind, status, message, reason)
            if len(cache) > MAX_NEGATIVE_CACHE_ENTRIES:
                for old_key in [k for k, v in cache.items() if v[0] <= now]:
                    del cache[old_key]
                while len(cache) > MAX_NEGATIVE_CACHE_ENTRIES:
                    oldest = min(cache, key=lambda k: cache[k][0])
                    del cache[oldest]

    # -- credentials ------------------------------------------------------------
    def credentials(self, quota_project):
        with self._lock:
            if self._base is None:
                if self._base_error_at is not None and time.monotonic() - self._base_error_at < 30:
                    raise GcpError("credentials", message="Application Default Credentials unavailable")
                try:
                    import google.auth
                    creds, _ = google.auth.default(scopes=SCOPES)
                except Exception as err:  # pylint: disable=broad-except
                    self._base_error_at = time.monotonic()
                    LOG.error("ADC unavailable: %s", type(err).__name__)
                    raise GcpError("credentials", message=type(err).__name__)
                self._base = creds
            creds = self._scoped.get(quota_project)
            if creds is None:
                creds = self._base
                if quota_project and hasattr(creds, "with_quota_project"):
                    try:
                        creds = creds.with_quota_project(quota_project)
                    except Exception:  # pylint: disable=broad-except
                        creds = self._base
                self._scoped[quota_project] = creds
            return creds

    def auth_headers(self, quota_project):
        creds = self.credentials(quota_project)
        with self._refresh_lock:
            if not creds.valid:
                try:
                    import google.auth.transport.requests as ga_requests
                    creds.refresh(ga_requests.Request())
                except Exception as err:  # pylint: disable=broad-except
                    LOG.error("credential refresh failed: %s", type(err).__name__)
                    raise GcpError("credentials", message=type(err).__name__)
            headers = {}
            creds.apply(headers)
        if quota_project:
            headers["x-goog-user-project"] = quota_project
        return headers

    def _session(self):
        sess = getattr(self._local, "session", None)
        if sess is None:
            import requests
            sess = requests.Session()
            self._local.session = sess
        return sess

    # -- REST ---------------------------------------------------------------------
    def request(self, method, url, *, quota_project, params=None, json_body=None, data=None,
                headers=None, timeout=30, expect_json=True, quiet_statuses=(), retry_on_429=True):
        """Performs an authenticated REST call. Returns (payload, response_headers).

        Idempotent GET/HEAD calls receive bounded jittered backoff retries on HTTP 429/503 (up to
        MAX_RATE_RETRIES times, disabled with retry_on_429=False). All methods retry once on 401 token refresh."""
        require_google_api_url(url)
        method_up = str(method or "GET").upper()
        if method_up == "GET":
            neg = self._lookup_negative(url)
            if neg is not None:
                kind, status, message, reason = neg
                parsed = urllib.parse.urlsplit(url)
                LOG.debug("cached disabled-API error host=%s path=%s status=%s reason=%s",
                          sanitize_log_value(parsed.hostname, 120),
                          sanitize_log_value(parsed.path, 160), status,
                          sanitize_log_value(reason, 60))
                raise GcpError(kind, status=status, message=message, reason=reason)
        import requests
        hdrs = self.auth_headers(quota_project)
        if headers:
            hdrs.update(headers)
        sleep_fn = getattr(self, "_sleep", time.sleep)
        auth_refreshed = False
        rate_retries = 0
        resp = None
        for _attempt in range(MAX_RATE_RETRIES + 2):
            try:
                resp = self._session().request(method_up, url, params=params, json=json_body, data=data,
                                               headers=hdrs, timeout=timeout, allow_redirects=False)
            except requests.exceptions.Timeout:
                raise GcpError("timeout", message="request timed out")
            except requests.exceptions.RequestException as err:
                raise GcpError("network", message=type(err).__name__)
            if resp.status_code == 401 and not auth_refreshed:
                auth_refreshed = True
                creds = self.credentials(quota_project)
                with self._refresh_lock:
                    try:
                        import google.auth.transport.requests as ga_requests
                        creds.refresh(ga_requests.Request())
                    except Exception:  # pylint: disable=broad-except
                        break
                hdrs.update(self.auth_headers(quota_project))
                continue
            if (retry_on_429 and resp.status_code in (429, 503) and method_up in ("GET", "HEAD")
                    and rate_retries < MAX_RATE_RETRIES):
                rate_retries += 1
                ra = (resp.headers or {}).get("Retry-After")
                delay = min(8.0, 0.5 * (2 ** (rate_retries - 1)) + random.uniform(0, 0.25))  # nosec B311
                if ra is not None:
                    try:
                        delay = max(0.1, min(8.0, float(ra)))
                    except (TypeError, ValueError):
                        pass
                sleep_fn(min(8.0, delay))
                continue
            break
        payload = None
        if expect_json and resp.content:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
        if resp.status_code >= 300:
            message, reason = _google_error(payload)
            kind = _kind_for_status(resp.status_code, reason)
            if method_up == "GET":
                self._remember_negative(url, resp.status_code, kind, message, reason)
            parsed = urllib.parse.urlsplit(url)
            log_fn = LOG.debug if resp.status_code in quiet_statuses else LOG.warning
            log_fn("upstream error method=%s host=%s path=%s status=%s reason=%s message=%s",
                   sanitize_log_value(method_up, 16, replace_ctrl=""),
                   sanitize_log_value(parsed.hostname, 120),
                   sanitize_log_value(parsed.path, 160), resp.status_code,
                   sanitize_log_value(reason, 60), log_safe(message))
            raise GcpError(kind, status=resp.status_code, message=message, reason=reason)
        if not expect_json:
            return resp.content, resp.headers
        return payload if payload is not None else {}, resp.headers

    def paginate(self, url, *, quota_project, items_key, params=None, max_pages=10, page_size=None,
                 method="GET", json_body=None, token_param="pageToken"):
        """Collects items across pages. Returns (items, truncated)."""
        items = []
        params = dict(params or {})
        body = dict(json_body or {})
        if page_size:
            if method == "GET":
                params["pageSize"] = page_size
            else:
                body["pageSize"] = page_size
        token = None
        for _ in range(max_pages):
            if token:
                if method == "GET":
                    params[token_param] = token
                else:
                    body[token_param] = token
            payload, _ = self.request(method, url, quota_project=quota_project, params=params or None,
                                      json_body=body if method != "GET" else None)
            items.extend(payload.get(items_key) or [])
            token = payload.get("nextPageToken")
            if not token:
                return items, False
        return items, True

    def stream_lines(self, method, url, *, quota_project, json_body=None, params=None, timeout=60,
                     deadline_seconds=120, max_bytes=1024 * 1024):
        """Performs an authenticated call whose response is a stream of lines (newline-delimited JSON).

        Returns (lines, truncated): the non-empty lines received until the stream ended, the wall-clock deadline
        passed or `max_bytes` was reached; truncated is True in the last two cases. `timeout` bounds each read,
        so the call returns at most `timeout` seconds after the deadline. Raises GcpError like request()."""
        require_google_api_url(url)
        import requests
        hdrs = self.auth_headers(quota_project)
        deadline = time.monotonic() + deadline_seconds
        lines = []
        size = 0
        truncated = False
        try:
            with self._session().request(method, url, params=params, json=json_body, headers=hdrs,
                                         timeout=timeout, allow_redirects=False, stream=True) as resp:
                if resp.status_code >= 300:
                    try:
                        payload = resp.json()
                    except ValueError:
                        payload = None
                    message, reason = _google_error(payload)
                    parsed = urllib.parse.urlsplit(url)
                    LOG.warning("upstream error method=%s host=%s path=%s status=%s reason=%s message=%s",
                                sanitize_log_value(method, 16, replace_ctrl=""),
                                sanitize_log_value(parsed.hostname, 120),
                                sanitize_log_value(parsed.path, 160), resp.status_code,
                                sanitize_log_value(reason, 60), log_safe(message))
                    raise GcpError(_kind_for_status(resp.status_code, reason), status=resp.status_code,
                                   message=message, reason=reason)
                pending = b""
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        size += len(chunk)
                        if size > max_bytes:
                            truncated = True
                            break
                        pending += chunk
                        while b"\n" in pending:
                            line, _, pending = pending.partition(b"\n")
                            if line.strip():
                                lines.append(line.rstrip(b"\r").decode("utf-8", "replace"))
                    if time.monotonic() > deadline:
                        truncated = True
                        break
                else:
                    if pending.strip():
                        lines.append(pending.rstrip(b"\r").decode("utf-8", "replace"))
        except requests.exceptions.Timeout:
            raise GcpError("timeout", message="request timed out")
        except requests.exceptions.RequestException as err:
            raise GcpError("network", message=type(err).__name__)
        return lines, truncated

    # -- BigQuery -----------------------------------------------------------------
    def bq_client(self, quota_project):
        creds = self.credentials(quota_project)
        with self._lock:
            client = self._bq.get(quota_project)
            if client is None:
                from google.cloud import bigquery
                client = bigquery.Client(project=quota_project, credentials=creds)
                self._bq[quota_project] = client
            return client

    @staticmethod
    def build_params(sql, params):
        """Converts {name: value | (type, value)} into BigQuery parameters used by `sql`."""
        from google.cloud import bigquery
        used = sql_parameter_names(sql)
        out = []
        for name, value in (params or {}).items():
            if name not in used:
                continue
            ptype = None
            if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
                ptype, value = value
            if isinstance(value, (list, set, frozenset)):
                values = list(value)
                out.append(bigquery.ArrayQueryParameter(name, ptype or "STRING", values))
                continue
            if ptype is None:
                if isinstance(value, bool):
                    ptype = "BOOL"
                elif isinstance(value, int):
                    ptype = "INT64"
                elif isinstance(value, float):
                    ptype = "FLOAT64"
                elif isinstance(value, dt.datetime):
                    ptype = "TIMESTAMP"
                elif isinstance(value, dt.date):
                    ptype = "DATE"
                else:
                    ptype = "STRING"
            out.append(bigquery.ScalarQueryParameter(name, ptype, value))
        missing = used - {p.name for p in out}
        if missing:
            raise ValueError("missing query parameters: %s" % ", ".join(sorted(missing)))
        return out

    def remember_dataset_location(self, project, dataset, location):
        """Caches the real BigQuery location of `(project, dataset)` so CMEK queries avoid extra metadata RPCs."""
        loc = str(location or "").strip().lower()
        if not project or not dataset or not loc:
            return
        cache = getattr(self, "_ds_loc_cache", None)
        if cache is None:
            cache = {}
            self._ds_loc_cache = cache
        clock = getattr(self, "_clock", time.monotonic)
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                cache[(project, dataset)] = (clock() + DATASET_LOCATION_TTL, loc)
        else:
            cache[(project, dataset)] = (clock() + DATASET_LOCATION_TTL, loc)

    def _dataset_location(self, client, project, dataset):
        """Returns the lowercased real location of `(project, dataset)`, or '' if unknown/unreadable.
        Cached per `(project, dataset)` for DATASET_LOCATION_TTL seconds; only invoked when CMEK is configured."""
        cache = getattr(self, "_ds_loc_cache", None)
        if cache is None:
            cache = {}
            self._ds_loc_cache = cache
        clock = getattr(self, "_clock", time.monotonic)
        now = clock()
        lock = getattr(self, "_lock", None)
        key = (project, dataset)
        if lock is not None:
            with lock:
                hit = cache.get(key)
                if hit is not None and hit[0] > now:
                    return hit[1]
        else:
            hit = cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
        getter = getattr(client, "get_dataset", None)
        if not callable(getter):
            return ""
        try:
            ds_obj = getter("%s.%s" % (project, dataset), timeout=10)
            loc = str(getattr(ds_obj, "location", "") or "").strip().lower()
        except Exception:  # pylint: disable=broad-except
            loc = ""
        ttl = DATASET_LOCATION_TTL if loc else 120
        if lock is not None:
            with lock:
                cache[key] = (now + ttl, loc)
        else:
            cache[key] = (now + ttl, loc)
        return loc

    def _should_attach_cmek(self, client, sql, eff_kms, eff_loc, quota_project=""):
        """Attaches destination_encryption_configuration ONLY when EVERY referenced dataset's location (or explicit
        job location) is known and compatible with `eff_kms` via `kms_location_matches()` (mapping BigQuery 'EU' ->
        Cloud KMS 'europe', 'US' -> 'us', exact case-insensitive regional match, or 'global' KMS key). Otherwise
        omits the key so cross-region queries never fail with a KMS location mismatch."""
        if not eff_kms:
            return False
        kms_loc = kms_key_location(eff_kms)
        if not kms_loc:
            return False
        if eff_loc:
            return kms_location_matches(kms_loc, eff_loc)
        refs, regions = _sql_dataset_refs(sql, default_project=quota_project)
        if not refs and not regions:
            return False
        if any(not kms_location_matches(kms_loc, loc) for loc in regions):
            return False
        for proj, ds in refs:
            ds_loc = self._dataset_location(client, proj, ds)
            if not ds_loc or not kms_location_matches(kms_loc, ds_loc):
                return False
        return True

    def query(self, sql, params=None, *, quota_project, module, max_bytes, max_rows=None,
              timeout=QUERY_TIMEOUT_SECONDS, location=None, quiet_not_found=False, kms_key=None,
              job_timeout_ms=None):
        """Runs a parameterized query. Returns a QueryResult. Raises GcpError."""
        from google.api_core import exceptions as gexc
        from google.cloud import bigquery
        try:
            query_parameters = self.build_params(sql, params)
        except ValueError as err:
            LOG.warning("query parameter error module=%s: %s", module, log_safe(err))
            raise GcpError("invalid", message=str(err))
        client = self.bq_client(quota_project)
        job_config = bigquery.QueryJobConfig(
            query_parameters=query_parameters,
            use_query_cache=True,
            labels={"app": "control-plane", "module": re.sub(r"[^a-z0-9_\-]", "_", module.lower())[:63]},
            maximum_bytes_billed=int(max_bytes),
        )
        if job_timeout_ms is not None and int(job_timeout_ms) > 0:
            job_config.job_timeout_ms = int(job_timeout_ms)
        # Never default job location from DATASET_LOCATION / REGION: BigQuery infers each query's location
        # from the referenced dataset(s) (e.g. US billing export, EU audit dataset, Seoul telemetry dataset).
        eff_loc = str(location or "").strip()
        env = self._env()
        eff_kms = ""
        for raw_kms in (kms_key, getattr(self, "_kms_key", ""), env.get("BIGQUERY_KMS_KEY"), env.get("KMS_KEY")):
            cand = str(raw_kms or "").strip()
            if cand and cand.lower() != "auto":
                eff_kms = cand
                break
        if self._should_attach_cmek(client, sql, eff_kms, eff_loc, quota_project=quota_project):
            # gcp.restrictNonCmekServices: encrypt anonymous query destination tables when key location matches dataset.
            job_config.destination_encryption_configuration = bigquery.EncryptionConfiguration(kms_key_name=eff_kms)
        job = None
        try:
            qkwargs = {"job_config": job_config, "timeout": 30}
            if eff_loc:
                qkwargs["location"] = eff_loc
            job = client.query(sql, **qkwargs)
            rows_iter = job.result(timeout=timeout, max_results=max_rows)
            schema = [(f.name, f.field_type) for f in (rows_iter.schema or [])]
            rows = [dict(row.items()) for row in rows_iter]
            total = getattr(rows_iter, "total_rows", None)
            return QueryResult(rows, schema, job.total_bytes_processed, total)
        except (concurrent.futures.TimeoutError, TimeoutError):
            _cancel_bq_job(client, job, eff_loc)
            raise GcpError("timeout", message="query timed out")
        except gexc.GoogleAPICallError as err:
            classified = _classify_api_error(err, module, quiet_not_found=quiet_not_found)
            if classified.kind == "timeout" and job is not None and getattr(job, "state", None) != "DONE":
                _cancel_bq_job(client, job, eff_loc)
            raise classified
        except GcpError:
            raise
        except Exception as err:  # pylint: disable=broad-except
            name = type(err).__name__
            if "RefreshError" in name or "DefaultCredentialsError" in name or "TransportError" in name:
                raise GcpError("credentials", message=name)
            if "Timeout" in name:
                _cancel_bq_job(client, job, eff_loc)
                raise GcpError("timeout", message=name)
            LOG.warning("query failure module=%s error=%s", module, name)
            raise GcpError("http", message=name)

    def dry_run_query(self, sql, *, quota_project, module, timeout=30):
        """BigQuery dry run of `sql`: the statement is planned, nothing is read, written or billed. Returns
        {"statementType", "tables": [(project, dataset, table)], "routines": [(project, dataset, routine)], "bytes"}
        as BigQuery itself resolved the statement (not as text). Raises GcpError (an invalid statement is "invalid")."""
        body = {"configuration": {
            "dryRun": True,
            "labels": {"app": "control-plane", "module": re.sub(r"[^a-z0-9_\-]", "_", module.lower())[:63]},
            "query": {"query": sql, "useLegacySql": False, "useQueryCache": False}}}
        url = "https://bigquery.googleapis.com/bigquery/v2/projects/%s/jobs" % urllib.parse.quote(quota_project, safe="")
        payload, _ = self.request("POST", url, quota_project=quota_project, json_body=body, timeout=timeout)
        stats = (payload or {}).get("statistics") or {}
        query = stats.get("query") or {}

        def names(items, leaf):
            out = []
            for item in items or []:
                if isinstance(item, dict):
                    out.append((str(item.get("projectId") or ""), str(item.get("datasetId") or ""),
                                str(item.get(leaf) or "")))
            return out
        try:
            total = int(query.get("totalBytesProcessed") or stats.get("totalBytesProcessed") or 0)
        except (TypeError, ValueError):
            total = 0
        return {"statementType": str(query.get("statementType") or ""),
                "tables": names(query.get("referencedTables"), "tableId"),
                "routines": names(query.get("referencedRoutines"), "routineId"),
                "bytes": total}

    # -- concurrency --------------------------------------------------------------
    def run_parallel(self, tasks, pool=None):
        """Runs {name: callable} concurrently. Returns {name: (ok, value_or_exception)}."""
        current = threading.current_thread().name
        if pool is None:
            pool = self.subpool if current.startswith("cp-query") else self.pool
        inline = (current.startswith("cp-sub") or
                  (pool is self.pool and current.startswith("cp-query")) or
                  (pool is self.orchestrator and current.startswith("cp-orch")))
        results = {}
        if inline or len(tasks) <= 1:
            for name, fn in tasks.items():
                try:
                    results[name] = (True, fn())
                except Exception as err:  # pylint: disable=broad-except
                    results[name] = (False, err)
            return results
        futures = {pool.submit(contextvars.copy_context().run, fn): name for name, fn in tasks.items()}
        for fut in concurrent.futures.as_completed(futures):
            name = futures[fut]
            try:
                results[name] = (True, fut.result())
            except Exception as err:  # pylint: disable=broad-except
                results[name] = (False, err)
        return results


class QueryResult:
    def __init__(self, rows, schema, bytes_processed, total_rows):
        self.rows = rows
        self.schema = schema
        self.bytes_processed = bytes_processed or 0
        self.total_rows = total_rows


def _cancel_bq_job(client, job, eff_loc=""):
    """Best-effort confirmed BigQuery job cancellation: calls job.cancel() and falls back to client.cancel_job()
    whenever job.cancel() raises or the job is not yet DONE so timed-out queries are not left running."""
    if job is None:
        return
    cancel_failed = False
    try:
        job.cancel()
    except Exception:  # pylint: disable=broad-except
        cancel_failed = True
    if cancel_failed or getattr(job, "state", None) != "DONE":
        job_id = getattr(job, "job_id", None)
        cancel_fn = getattr(client, "cancel_job", None)
        if job_id and callable(cancel_fn):
            loc = getattr(job, "location", None) or eff_loc or None
            try:
                cancel_fn(job_id, location=loc)
            except Exception:  # pylint: disable=broad-except
                pass


def _classify_api_error(err, module, quiet_not_found=False):
    status = getattr(err, "code", None)
    message = str(getattr(err, "message", "") or "")[:500]
    reasons = []
    for item in getattr(err, "errors", None) or []:
        if isinstance(item, dict) and item.get("reason"):
            reasons.append(str(item["reason"]))
    reason = ",".join(reasons)
    is_not_found = (status == 404 or "notFound" in reason)
    if quiet_not_found and is_not_found:
        LOG.debug("bigquery not_found module=%s status=%s reason=%s message=%s", module, status, reason,
                  log_safe(message))
    else:
        LOG.warning("bigquery error module=%s status=%s reason=%s message=%s", module, status, reason,
                    log_safe(message))
    if "bytesBilledLimitExceeded" in reason or "bytes billed" in message.lower():
        return GcpError("cost_limit", status=status, message=message, reason=reason)
    reason_low = reason.lower()
    msg_low = message.lower()
    if ("timeout" in reason_low or "stopped" in reason_low
            or "timed out" in msg_low or "jobtimeoutms" in msg_low):
        return GcpError("timeout", status=status, message=message, reason=reason)
    if is_not_found:
        return GcpError("not_found", status=status, message=message, reason=reason)
    if status in (401, 403) or "accessDenied" in reason:
        return GcpError("denied", status=status, message=message, reason=reason)
    if status == 400:
        return GcpError("invalid", status=status, message=message, reason=reason)
    return GcpError(_kind_for_status(status or 0), status=status, message=message, reason=reason)
