"""Authentication, authorization, rate limiting and PII minimization."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass

from .httpkit import ApiError, coalesce_header, now_iso, sanitize_log_value, trust_proxy_hops
from .identity import SERVICE_ACCOUNT, mask_workforce_in_text, parse as parse_principal

LOG = logging.getLogger("controlplane.security")

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_HEADER = "x-goog-iap-jwt-assertion"
IAP_CACHE_DOC = "iap_certs"
IAP_CACHE_MAX_AGE_SECONDS = 30 * 86400
IAP_CACHE_PERSIST_INTERVAL = 6 * 3600
# Google-signed OIDC ID tokens (Cloud Scheduler HTTP targets with an OIDC token).
GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
CACHED_CERT_URLS = (IAP_CERTS_URL, GOOGLE_CERTS_URL)
STRIPPED_SIGNATURE_SENTINEL = "SIGNATURE_REMOVED_BY_GOOGLE"
UID_SALT = "cp-uid-v1"
_UID_SECRET = None
_UID_SECRET_LOCK = threading.Lock()
LOCAL_IDENTITY = "local-admin@localhost"

AUTH_MODES = ("auto", "iap", "google", "local")
# A request that carries one of these headers came through a proxy, so its peer address is not the client.
LOCAL_ONLY_MESSAGE = ("Local development mode accepts only connections from this computer. Use Google sign-in "
                      "or IAP for shared access.")
FORWARDING_HEADERS = ("X-Forwarded-For", "Forwarded", "X-Real-IP")
# Guest access (security.guest_access, google mode only): a visitor without a session browses as a read-only
# guest. Meant for public demos; customer deployments leave it off.
GUEST_MODE = "guest"
GUEST_READ_ONLY_MESSAGE = "Guests have read-only access. Sign in with an approved account to make changes."


def resolve_auth_mode(configured, environ=None):
    """auto resolves to iap on Cloud Run and to local elsewhere. local is a development mode for one
    computer (the loopback caller is the administrator); it is refused on Cloud Run, where only google
    and iap are valid. Raises ValueError, which aborts startup."""
    environ = os.environ if environ is None else environ
    mode = (configured or "auto").strip().lower()
    if mode not in AUTH_MODES:
        raise ValueError("invalid auth mode")
    on_cloud_run = bool(environ.get("K_SERVICE"))
    if mode == "auto":
        return "iap" if on_cloud_run else "local"
    if mode == "local" and on_cloud_run:
        raise ValueError("auth_mode=local is a development mode for one computer and is refused on Cloud Run; "
                         "use google or iap")
    return mode


def is_loopback_host(host):
    """True for a bind address that only this computer can reach (127.0.0.1, ::1, localhost)."""
    host = (host or "").strip().strip("[]").lower()
    return host == "localhost" or is_loopback(host)


def is_loopback(peer):
    try:
        addr = ipaddress.ip_address((peer or "").split("%")[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback


def is_admin_email(email, admins):
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    domain = email.rpartition("@")[2]
    for entry in admins or []:
        entry = str(entry).strip().lower()
        if entry in ("*", "*@*"):
            return True
        if entry.startswith("*@"):
            if domain == entry[2:]:
                return True
        elif entry == email:
            return True
    return False


@dataclass(frozen=True)
class Identity:
    email: str
    role: str
    auth_mode: str
    rate_key: str
    name: str = ""
    picture: str = ""

    @property
    def is_admin(self):
        return self.role == "admin"

    @property
    def can_write(self):
        return self.role == "admin"


def admin_guard(identity):
    """Settings write check: refuses changes that would remove the caller's own administrator role.
    google and iap derive roles from security.admins (exact emails and *@domain patterns); local mode
    derives the role from the loopback peer and is not affected. Non-email ID accounts (like built-in
    'admin') derive their role from the internal account store and are not affected by security.admins."""
    def check(effective):
        if identity.auth_mode in ("google", "iap") and "@" in (identity.email or "") and \
                not is_admin_email(identity.email, (effective.get("security") or {}).get("admins")):
            raise ApiError("conflict", "This change would remove your own administrator access.")
    return check


# ---------------------------------------------------------------------------
# IAP JWT verification
# ---------------------------------------------------------------------------

def resolve_iap_certs_url(environ=None):
    """Configured IAP JWKS/cert URL (IAP_JWKS_URL), falling back to IAP_CERTS_URL.
    Requires https (http is accepted only for loopback outside Cloud Run for local tests)."""
    env = os.environ if environ is None else environ
    raw = str(env.get("IAP_JWKS_URL") or "").strip()
    if not raw:
        return IAP_CERTS_URL
    if len(raw) > 500 or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        LOG.warning("ignoring malformed IAP_JWKS_URL; falling back to default")
        return IAP_CERTS_URL
    try:
        parts = urllib.parse.urlsplit(raw)
        parts.port  # noqa: B018
    except ValueError:
        LOG.warning("ignoring invalid IAP_JWKS_URL; falling back to default")
        return IAP_CERTS_URL
    host = (parts.hostname or "").lower()
    if parts.username is not None or parts.password is not None or parts.fragment or not host:
        LOG.warning("ignoring unsafe IAP_JWKS_URL; falling back to default")
        return IAP_CERTS_URL
    if parts.scheme == "https":
        return raw
    if parts.scheme == "http" and is_loopback_host(host) and not env.get("K_SERVICE"):
        return raw
    LOG.warning("ignoring non-HTTPS IAP_JWKS_URL; falling back to default")
    return IAP_CERTS_URL


def _parse_iap_public_keys_json(raw):
    """Validates an IAP public-key bundle ({kid: pem} or JWKS {'keys': [...]}) and returns UTF-8 JSON bytes or None."""
    if not raw:
        return None
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    text = text.strip()
    if not text or len(text) > 256 * 1024:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    if "keys" in parsed:
        keys = parsed.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, dict) for k in keys):
            return None
    else:
        if not any(isinstance(k, str) and k and isinstance(v, str) and v.strip() for k, v in parsed.items()):
            return None
    return json.dumps(parsed, separators=(",", ":"), sort_keys=True).encode("utf-8")


class _StaticCertResponse:
    """Minimal google.auth.transport.Response implementation for offline/cached IAP public keys."""

    def __init__(self, data, status=200):
        self.status = int(status)
        self.data = bytes(data)
        self.headers = {"content-type": "application/json"}


IAP_FALLBACK_RETRY_SECONDS = 60


class _CachingRequest:
    """google-auth transport request that caches IAP and Google public key sets for one hour, supports
    air-gapped IAP_PUBLIC_KEYS_JSON / IAP_JWKS_URL overrides, and persists/recovers last-good IAP keys
    in the GCS settings bucket (aux/iap_certs.json) when www.gstatic.com is unreachable."""

    def __init__(self, ttl_seconds=3600, *, environ=None, aux_docs=None, iap_certs_url=IAP_CERTS_URL, inner=None,
                 fallback_ttl_seconds=IAP_FALLBACK_RETRY_SECONDS, clock=time.monotonic, wall_clock=time.time):
        self._inner = inner
        self._ttl = ttl_seconds
        self._fallback_ttl = max(1, int(fallback_ttl_seconds))
        self._clock = clock
        self._wall_clock = wall_clock
        self._environ = environ
        self._aux_docs = aux_docs
        self._iap_certs_url = iap_certs_url or IAP_CERTS_URL
        self._lock = threading.Lock()
        self._cached = {}
        self._stale = {}  # url -> (fetched_wall_epoch, response)
        self._last_persisted = (None, 0.0)  # (sha256_hex, monotonic_ts)

    def _get_inner(self):
        if self._inner is None:
            from google.auth.transport import requests as ga_requests  # lazy import
            self._inner = ga_requests.Request()
        return self._inner

    def _env(self):
        return os.environ if self._environ is None else self._environ

    def _env_keys_bytes(self):
        raw = self._env().get("IAP_PUBLIC_KEYS_JSON")
        if not raw:
            return None
        parsed = _parse_iap_public_keys_json(raw)
        if parsed is None:
            LOG.warning("IAP_PUBLIC_KEYS_JSON is configured but invalid JSON; ignoring")
        return parsed

    def _persist_iap_certs(self, raw_bytes):
        if self._aux_docs is None:
            return
        digest = hashlib.sha256(raw_bytes).hexdigest()
        now_m = self._clock()
        with self._lock:
            prev_digest, prev_at = self._last_persisted
            if prev_digest == digest and (now_m - prev_at) < IAP_CACHE_PERSIST_INTERVAL:
                return
            self._last_persisted = (digest, now_m)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
            fetched_at = int(self._wall_clock())
            fetched_iso = now_iso()

            def _save(doc):
                doc["keys_doc"] = parsed
                doc["fetchedAtEpoch"] = fetched_at
                doc["fetchedAt"] = fetched_iso
                doc["sha256"] = digest
                doc["source"] = sanitize_log_value(self._iap_certs_url, limit=120, replace_ctrl="")

            self._aux_docs.mutate(IAP_CACHE_DOC, _save)
        except Exception as err:  # pylint: disable=broad-except
            LOG.debug("could not persist IAP public keys cache reason=%s", type(err).__name__)

    def _load_persisted_iap_certs(self):
        if self._aux_docs is None:
            return None
        try:
            doc, _gen = self._aux_docs.load(IAP_CACHE_DOC, fresh=False, cache=True)
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("could not read persisted IAP public keys cache reason=%s", type(err).__name__)
            return None
        if not isinstance(doc, dict) or not doc.get("keys_doc"):
            return None
        now_wall = float(self._wall_clock())
        fetched_epoch = doc.get("fetchedAtEpoch")
        if isinstance(fetched_epoch, (int, float)) and not isinstance(fetched_epoch, bool):
            age_s = max(0.0, now_wall - float(fetched_epoch))
            if age_s > IAP_CACHE_MAX_AGE_SECONDS:
                LOG.warning("persisted IAP public keys cache expired age_h=%d", int(age_s // 3600))
                return None
            eff_epoch = float(fetched_epoch)
        else:
            age_s = 0.0
            eff_epoch = now_wall
        raw = _parse_iap_public_keys_json(json.dumps(doc["keys_doc"]))
        if raw is None:
            return None
        LOG.warning("IAP public keys endpoint unreachable; using persisted last-good JWKS cache age_h=%d",
                    int(age_s // 3600))
        return eff_epoch, _StaticCertResponse(raw)

    def _iap_fallback(self, url, reason):
        now_wall = float(self._wall_clock())
        now_m = self._clock()
        with self._lock:
            stale_entry = self._stale.get(url)
            if stale_entry is not None:
                stale_epoch, stale_resp = stale_entry
                if max(0.0, now_wall - stale_epoch) <= IAP_CACHE_MAX_AGE_SECONDS:
                    self._cached[url] = (now_m + self._fallback_ttl, stale_resp)
                    LOG.warning("IAP public keys refresh failed (%s); using in-memory last-good JWKS", reason)
                    return stale_resp
                self._stale.pop(url, None)
                LOG.warning("in-memory IAP public keys cache expired age_h=%d",
                            int(max(0.0, now_wall - stale_epoch) // 3600))
        env_bytes = self._env_keys_bytes()
        if env_bytes is not None:
            resp = _StaticCertResponse(env_bytes)
            with self._lock:
                self._cached[url] = (now_m + self._fallback_ttl, resp)
            LOG.warning("IAP public keys endpoint unreachable (%s); using IAP_PUBLIC_KEYS_JSON", reason)
            return resp
        persisted = self._load_persisted_iap_certs()
        if persisted is not None:
            fetched_epoch, resp = persisted
            with self._lock:
                self._stale[url] = (fetched_epoch, resp)
                self._cached[url] = (now_m + self._fallback_ttl, resp)
            return resp
        return None

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        is_iap_url = (method == "GET" and url in (self._iap_certs_url, IAP_CERTS_URL))
        is_cached_url = is_iap_url or (method == "GET" and url in CACHED_CERT_URLS)
        if is_cached_url:
            now_m = self._clock()
            with self._lock:
                hit = self._cached.get(url)
                if hit and hit[0] > now_m:
                    return hit[1]
            # Air-gapped fast path: when IAP_PUBLIC_KEYS_JSON is supplied without an explicit IAP_JWKS_URL mirror,
            # serve the configured key bundle directly without stalling on an unreachable www.gstatic.com socket.
            if is_iap_url and not str(self._env().get("IAP_JWKS_URL") or "").strip():
                env_bytes = self._env_keys_bytes()
                if env_bytes is not None:
                    resp = _StaticCertResponse(env_bytes)
                    with self._lock:
                        self._cached[url] = (self._clock() + self._ttl, resp)
                        self._stale[url] = (float(self._wall_clock()), resp)
                    return resp
            try:
                resp = self._get_inner()(url, method=method, body=body, headers=headers,
                                         timeout=timeout or 10, **kwargs)
            except Exception as err:  # pylint: disable=broad-except
                if is_iap_url:
                    fb = self._iap_fallback(url, type(err).__name__)
                    if fb is not None:
                        return fb
                raise
            if getattr(resp, "status", None) == 200:
                raw_data = resp.data  # materialize the body so the cached response can be re-read
                if is_iap_url:
                    parsed = _parse_iap_public_keys_json(raw_data)
                    if parsed is not None:
                        self._persist_iap_certs(parsed)
                with self._lock:
                    self._cached[url] = (self._clock() + self._ttl, resp)
                    self._stale[url] = (float(self._wall_clock()), resp)
                return resp
            if is_iap_url:
                fb = self._iap_fallback(url, "HTTP_%s" % getattr(resp, "status", "error"))
                if fb is not None:
                    return fb
            return resp
        return self._get_inner()(url, method=method, body=body, headers=headers, timeout=timeout, **kwargs)


def _reject_json_constant(token):
    raise ValueError("invalid JSON constant: %s" % token)


def _has_header(headers, name):
    """Case-insensitive check for a non-empty header value across dict and http.client.HTTPMessage."""
    if headers is None:
        return False
    val = coalesce_header(headers, name)
    return bool(val and val.strip())


def _unverified_header(token):
    try:
        segment = token.split(".")[0]
        segment += "=" * (-len(segment) % 4)
        obj = json.loads(
            base64.urlsafe_b64decode(segment.encode("ascii")).decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
        return obj if isinstance(obj, dict) else {}
    except Exception:  # pylint: disable=broad-except
        return {}


def _unverified_payload(token):
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        obj = json.loads(
            base64.urlsafe_b64decode(segment.encode("ascii")).decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
        return obj if isinstance(obj, dict) else {}
    except Exception:  # pylint: disable=broad-except
        return {}


def cloud_run_invoker_iam_enabled(environ=None):
    """True ONLY when running on Cloud Run (K_SERVICE set) AND CLOUD_RUN_INVOKER_IAM is explicitly true.
    Edge-stripped SIGNATURE_REMOVED_BY_GOOGLE OIDC tokens are strictly rejected otherwise."""
    environ = os.environ if environ is None else environ
    if not environ.get("K_SERVICE"):
        return False
    return str(environ.get("CLOUD_RUN_INVOKER_IAM") or "").strip().lower() in ("1", "true", "yes", "on")


def _root_service_urls(audiences):
    """Exact HTTPS root service URLs (no path beyond '/') allowed as `aud` for Cloud Run edge-verified OIDC tokens."""
    out = set()
    for aud in audiences or ():
        raw = str(aud or "").strip()
        if not raw:
            continue
        parts = urllib.parse.urlsplit(raw)
        if parts.scheme == "https" and parts.netloc and parts.path in ("", "/") and not parts.query \
                and not parts.fragment:
            root = "%s://%s" % (parts.scheme, parts.netloc)
            out.add(root)
            out.add(root + "/")
    return out


class IapVerifier:
    def __init__(self, *, environ=None, aux_docs=None, inner_request=None):
        self._environ = environ
        self._aux_docs = aux_docs
        self._inner_request = inner_request
        self._request = None
        self._lock = threading.Lock()

    def _certs_url(self):
        return resolve_iap_certs_url(self._environ)

    def _get_request(self):
        with self._lock:
            if self._request is None:
                self._request = _CachingRequest(
                    environ=self._environ,
                    aux_docs=self._aux_docs,
                    iap_certs_url=self._certs_url(),
                    inner=self._inner_request,
                )
            return self._request

    def verify(self, token, audience):
        """Returns the verified, lower-cased email claim or raises ValueError."""
        # Without an expected audience an assertion IAP signed for any other application would pass (same issuer, same
        # keys), so an unset audience refuses every assertion instead of skipping the check.
        audience = str(audience or "").strip()
        if not audience:
            raise ValueError("IAP audience is not configured")
        if not token or len(token) > 8192 or token.count(".") != 2:
            raise ValueError("malformed assertion")
        # Hardcode the expected algorithm; never derive it from the unverified token.
        if _unverified_header(token).get("alg") != "ES256":
            raise ValueError("unexpected algorithm")
        from google.oauth2 import id_token  # lazy import
        certs_url = self._certs_url()
        claims = id_token.verify_token(token, self._get_request(), audience=audience,
                                       certs_url=certs_url, clock_skew_in_seconds=10)
        if claims.get("iss") != IAP_ISSUER:
            raise ValueError("unexpected issuer")
        email = (claims.get("email") or "").strip().lower()
        if not email or "@" not in email:
            raise ValueError("missing email claim")
        return email

    def verify_google_oidc(self, token, audiences, *, environ=None, root_audiences=None, now=None,
                           headers=None, auth_mode=None):
        """Verifies a Google-signed OIDC ID token (for example from Cloud Scheduler) for one of the
        expected audiences. Returns the verified, lower-cased email claim or raises ValueError.

        When BOTH K_SERVICE is set AND CLOUD_RUN_INVOKER_IAM=true (and neither IAP mode nor IAP /
        X-Serverless-Authorization headers are active), accepts Cloud Run edge-verified tokens whose
        signature segment was replaced with SIGNATURE_REMOVED_BY_GOOGLE after strict validation of
        iss, exact HTTPS root service URL aud, finite exp > now, mandatory bounded iat, finite nbf,
        email_verified=True, and email."""
        audiences = [a for a in audiences or [] if a]
        if not audiences:
            raise ValueError("no audience configured")
        if not token or len(token) > 8192 or token.count(".") != 2:
            raise ValueError("malformed token")
        if _unverified_header(token).get("alg") != "RS256":
            raise ValueError("unexpected algorithm")
        sig = token.split(".")[2]
        if sig == STRIPPED_SIGNATURE_SENTINEL:
            if not cloud_run_invoker_iam_enabled(environ):
                raise ValueError("stripped OIDC token rejected without Cloud Run Invoker IAM")
            env_map = os.environ if environ is None else environ
            raw_mode = auth_mode if auth_mode is not None else env_map.get("AUTH_MODE")
            eff_mode = ""
            if isinstance(raw_mode, str) and raw_mode.strip():
                try:
                    eff_mode = resolve_auth_mode(raw_mode, env_map)
                except ValueError:
                    eff_mode = raw_mode.strip().lower()
            if eff_mode == "iap":
                raise ValueError("stripped OIDC token rejected in IAP auth mode")
            if _has_header(headers, IAP_HEADER) or _has_header(headers, "X-Serverless-Authorization"):
                raise ValueError("stripped OIDC token rejected when IAP or X-Serverless-Authorization is present")
            claims = _unverified_payload(token)
            if not claims:
                raise ValueError("malformed token payload")
            if claims.get("iss") not in GOOGLE_ISSUERS:
                raise ValueError("unexpected issuer")
            allowed_roots = _root_service_urls(root_audiences if root_audiences is not None else audiences)
            aud = claims.get("aud")
            if not isinstance(aud, str) or aud not in allowed_roots:
                raise ValueError("unexpected audience")
            cur_time = time.time() if now is None else float(now)
            exp = claims.get("exp")
            if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(float(exp)) \
                    or float(exp) <= cur_time:
                raise ValueError("token expired")
            iat = claims.get("iat")
            if iat is None or isinstance(iat, bool) or not isinstance(iat, (int, float)) \
                    or not math.isfinite(float(iat)):
                raise ValueError("missing or invalid iat claim")
            iat_f, exp_f = float(iat), float(exp)
            if iat_f <= 0 or iat_f > cur_time + 60 or iat_f > exp_f \
                    or (exp_f - iat_f) > 86400 or (cur_time - iat_f) > 86400:
                raise ValueError("invalid iat claim")
            nbf = claims.get("nbf")
            if nbf is not None:
                if isinstance(nbf, bool) or not isinstance(nbf, (int, float)) \
                        or not math.isfinite(float(nbf)) or float(nbf) > cur_time + 10:
                    raise ValueError("token not yet valid")
            if claims.get("email_verified") is not True:
                raise ValueError("email not verified")
            email = (claims.get("email") or "").strip().lower()
            if not email or "@" not in email:
                raise ValueError("missing email claim")
            return email
        from google.oauth2 import id_token  # lazy import
        claims = id_token.verify_token(token, self._get_request(), audience=audiences,
                                       certs_url=GOOGLE_CERTS_URL, clock_skew_in_seconds=10)
        if claims.get("iss") not in GOOGLE_ISSUERS:
            raise ValueError("unexpected issuer")
        if claims.get("email_verified") is not True:
            raise ValueError("email not verified")
        email = (claims.get("email") or "").strip().lower()
        if not email or "@" not in email:
            raise ValueError("missing email claim")
        return email


SCHEDULER_MODE = "scheduler"
# Endpoints the deployment's own runtime service account may call with a Cloud Scheduler OIDC token.
MAINTENANCE_PATHS = frozenset({"/api/v1/system/maintenance", "/api/v1/finops/pricing/sync",
                               "/api/v1/telemetry/routing/enforce"})
# Pub/Sub push endpoints: the push subscription authenticates with an OIDC token of the runtime service account.
PUSH_PATHS = frozenset({"/api/v1/governance/antigravity/usage-event"})
_RUNTIME_SA = {"value": None, "checked": False}
_RUNTIME_SA_LOCK = threading.Lock()


def runtime_service_account(environ=None):
    """E-mail of the service account this deployment runs as: RUNTIME_SERVICE_ACCOUNT, else the metadata server
    (Cloud Run), else None. Only a successful metadata lookup is cached so transient errors retry."""
    environ = os.environ if environ is None else environ
    explicit = (environ.get("RUNTIME_SERVICE_ACCOUNT") or "").strip().lower()
    if explicit:
        return explicit
    if not environ.get("K_SERVICE"):
        return None
    with _RUNTIME_SA_LOCK:
        if _RUNTIME_SA["value"]:
            return _RUNTIME_SA["value"]
        try:
            import urllib.request
            req = urllib.request.Request(
                "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email",
                headers={"Metadata-Flavor": "Google"})
            with urllib.request.urlopen(req, timeout=2) as resp:  # nosec B310 - fixed metadata server URL
                value = resp.read(320).decode("utf-8").strip().lower()
            if "@" in value:
                _RUNTIME_SA["value"] = value
                _RUNTIME_SA["checked"] = True
                return value
        except Exception:  # pylint: disable=broad-except
            pass
        return None


def scheduler_identity(headers, settings, verifier, path, environ=None):
    """Identity of a Cloud Scheduler call authenticated with a Google OIDC token (Authorization:
    Bearer). Service accounts in governance.antigravity.scheduler_invokers are accepted on every scheduler route;
    the deployment's own runtime service account is accepted on the maintenance routes (MAINTENANCE_PATHS) and on the
    Pub/Sub push routes (PUSH_PATHS). The token audience must be this deployment's public URL (with or without the
    path; root URL only for Cloud Run edge-verified SIGNATURE_REMOVED_BY_GOOGLE tokens)."""
    ag = (settings.get("governance") or {}).get("antigravity") or {}
    invokers = [str(e).strip().lower() for e in ag.get("scheduler_invokers") or []]
    if path in MAINTENANCE_PATHS or path in PUSH_PATHS:
        own = runtime_service_account(environ)
        if own and own not in invokers:
            invokers.append(own)
    base = ((settings.get("security") or {}).get("public_base_url") or "").rstrip("/")
    if not invokers or not base:
        raise ApiError("unauthenticated", "Scheduled calls are not configured for this deployment.")
    auth = headers.get("Authorization") or ""
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    try:
        auth_mode = resolve_auth_mode((settings.get("security") or {}).get("auth_mode"), environ)
    except ValueError:
        auth_mode = ""
    if token.count(".") == 2 and token.split(".")[2] == STRIPPED_SIGNATURE_SENTINEL:
        if auth_mode == "iap" or _has_header(headers, IAP_HEADER) \
                or _has_header(headers, "X-Serverless-Authorization"):
            LOG.warning("scheduler stripped token rejected under IAP or dual-header trust boundary")
            raise ApiError("unauthenticated", "Authentication is required.")
    try:
        try:
            email = verifier.verify_google_oidc(token, [base + path, base, base + "/"],
                                                environ=environ, root_audiences=[base, base + "/"],
                                                headers=headers, auth_mode=auth_mode)
        except TypeError:
            email = verifier.verify_google_oidc(token, [base + path, base, base + "/"])
    except Exception as err:  # pylint: disable=broad-except
        LOG.warning("scheduler token rejected reason=%s", type(err).__name__)
        raise ApiError("unauthenticated", "Authentication is required.")
    if email not in invokers:
        LOG.warning("scheduler token from a service account that is not allowed")
        raise ApiError("forbidden", "This service account may not call this scheduled endpoint.")
    return Identity(email, "admin", SCHEDULER_MODE, "scheduler:" + email)


_INTERNAL_PROXY_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_internal_hop(ip_text):
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _INTERNAL_PROXY_NETS)


def client_key(headers, peer, environ=None):
    """Per-visitor key for rate limits. Coalesces duplicate X-Forwarded-For headers via get_all() and selects
    the entry appended by TRUST_PROXY_HOPS trusted proxy hops (default 1: direct Cloud Run; 2 behind GLB).
    When TRUST_PROXY_HOPS > 1, refuses to walk back past an internal/VPC last hop (RFC1918/CGNAT/loopback/
    link-local/ULA) or a Host header that bypasses a configured custom PUBLIC_BASE_URL (e.g. direct *.run.app
    calls), preventing forged X-Forwarded-For spoofing on direct run.app or VPC requests."""
    environ = os.environ if environ is None else environ
    raw = coalesce_header(headers, "X-Forwarded-For")
    entries = [p.strip() for p in raw.split(",") if p.strip()]
    if entries:
        hops = trust_proxy_hops(environ)
        if hops > 1:
            if _is_internal_hop(entries[-1]):
                hops = 1
            else:
                pub = str(environ.get("PUBLIC_BASE_URL") or "").strip()
                host_hdr = (coalesce_header(headers, "Host") or "").strip().lower()
                if pub and host_hdr:
                    pub_host = (urllib.parse.urlsplit(pub).netloc or "").lower()
                    if pub_host and host_hdr != pub_host:
                        hops = 1
        candidate = entries[-hops] if len(entries) >= hops else entries[0]
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            pass
    return peer or "unknown"


def anonymous_key(headers, peer, environ=None):
    """Rate-limit key of a caller without a session (sign-in page, password sign-in, OAuth start and callback). On
    Cloud Run or when TRUST_PROXY_HOPS / TRUST_PROXY_HTTPS is configured, uses client_key(); elsewhere the
    X-Forwarded-For header comes from the client itself and is ignored."""
    environ = os.environ if environ is None else environ
    trust_proxy = bool(
        environ.get("K_SERVICE")
        or str(environ.get("TRUST_PROXY_HOPS") or "").strip()
        or str(environ.get("TRUST_PROXY_HTTPS") or "").strip().lower() in ("1", "true", "yes", "on")
    )
    if trust_proxy:
        return client_key(headers, peer, environ)
    return peer or "unknown"


def guest_identity(headers, peer, environ=None):
    return Identity("", "viewer", GUEST_MODE, "guest:%s" % anonymous_key(headers, peer, environ))


def authenticate(headers, peer, settings, verifier, environ=None, sessions=None, settings_mgr=None):
    """Resolves the caller identity for one request. Fails closed."""
    sec = settings.get("security", {})
    mode = resolve_auth_mode(sec.get("auth_mode"), environ)
    admins = sec.get("admins") or []
    mgr = settings_mgr or getattr(sessions, "settings", None)
    if mode == "google":
        if mgr is not None and not getattr(mgr, "loaded_once", True):
            mgr.require_loaded(retry=True)
        user = sessions.user_from_headers(headers, settings) if sessions is not None else None
        if user is None:
            if sec.get("guest_access"):
                return guest_identity(headers, peer, environ)
            raise ApiError("unauthenticated", "Sign in to continue.")
        email = user["email"]
        role = "admin" if (email == "admin" or user.get("role") == "admin" or
                           is_admin_email(email, admins)) else "viewer"
        return Identity(email, role, mode, "google:" + email, name=str(user.get("name") or ""),
                        picture=str(user.get("picture") or ""))
    if mode == "iap":
        token = headers.get(IAP_HEADER) or ""
        if not str(sec.get("iap_audience") or "").strip():
            # Fail closed whatever verifier is in use: no audience, no IAP sign-in (see IapVerifier.verify).
            LOG.error("IAP sign-in refused: security.iap_audience (IAP_AUDIENCE) is not set")
            raise ApiError("unauthenticated", "Authentication is required.")
        try:
            email = verifier.verify(token, sec.get("iap_audience") or "")
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("IAP assertion rejected reason=%s", type(err).__name__)
            raise ApiError("unauthenticated", "Authentication is required.")
        if mgr is not None and not getattr(mgr, "loaded_once", True):
            mgr.require_loaded(retry=True)
        if mgr is not None and mgr.is_blocked(email):
            bg_fn = getattr(mgr, "is_break_glass_admin", None)
            is_bg = bool(callable(bg_fn) and bg_fn(email))
            exact_admin = email.strip().lower() in {
                str(a).strip().lower() for a in admins if isinstance(a, str) and "*" not in a
            }
            if is_bg:
                LOG.warning(
                    "audit: break-glass admin uid=%s bypassed auth.blocked context=iap "
                    "(remove from deployment ADMIN_EMAILS or clear stale block in settings)",
                    uid_for(email),
                )
            elif not exact_admin:
                raise ApiError("forbidden", "Access to this workspace has been blocked by an administrator.")
        role = "admin" if is_admin_email(email, admins) else "viewer"
        return Identity(email, role, mode, "iap:" + email)
    if mode == "local":
        # Development on one computer: only a direct loopback caller is accepted, as the administrator.
        # Other computers, and requests forwarded by a proxy (even one on this computer), are refused,
        # so nobody reaches the dashboard without a Google identity except the developer at this machine.
        forwarded = any(headers.get(name) for name in FORWARDING_HEADERS)
        if not is_loopback(peer) or forwarded:
            raise ApiError("forbidden", LOCAL_ONLY_MESSAGE)
        return Identity(LOCAL_IDENTITY, "admin", mode, "local:%s" % peer)
    raise ApiError("unauthenticated", "Authentication is required.")


# ---------------------------------------------------------------------------
# Rate limiting (per identity, in-memory token buckets)
# ---------------------------------------------------------------------------

# guest_ai: AI calls (analyst, spike analysis) of all guests together, on top of each guest's own "ai" bucket.
# usage_event: the Pub/Sub push of Antigravity inference log entries (one call per request of every user), used instead
# of "general" on that route only.
# general: per signed-in session (a session cookie; per identity where there is none). One dashboard page load is 12-15
# API calls, so 240/minute per account tripped 429s for an operations account open in several tabs or browsers at once
# (QA WS4-10). general_account is the ceiling of all sessions of one account together; login stays per client.
RATE_LIMITS = {"general": 600, "general_account": 1800, "ai": 20, "governance": 10, "refresh": 6, "login": 120,
               "guest_ai": 30, "usage_event": 6000}


class RateLimiter:
    MAX_BUCKETS = 50000

    def __init__(self, limits=None, max_buckets=None):
        self.limits = dict(limits or RATE_LIMITS)
        self.max_buckets = int(self.MAX_BUCKETS if max_buckets is None else max_buckets)
        self._lock = threading.Lock()
        self._buckets = {}
        self._last_prune = time.monotonic()

    def allow(self, key, bucket):
        """Consumes one token. Returns (allowed, retry_after_seconds)."""
        limit = self.limits[bucket]
        rate = limit / 60.0
        now = time.monotonic()
        with self._lock:
            entry_key = (key, bucket)
            if entry_key not in self._buckets and len(self._buckets) >= self.max_buckets:
                self._prune(now)
                if len(self._buckets) >= self.max_buckets:
                    drop = max(1, self.max_buckets // 4)
                    for k in sorted(self._buckets, key=lambda item: self._buckets[item][1])[:drop]:
                        del self._buckets[k]
            tokens, last = self._buckets.get(entry_key, (float(limit), now))
            tokens = min(float(limit), tokens + (now - last) * rate)
            if tokens < 1.0:
                self._buckets[entry_key] = (tokens, now)
                return False, max(1, int(math.ceil((1.0 - tokens) / rate)))
            self._buckets[entry_key] = (tokens - 1.0, now)
            if now - self._last_prune > 60:
                self._prune(now)
            return True, 0

    def _prune(self, now):
        self._last_prune = now
        stale = [k for k, (_, last) in self._buckets.items() if now - last > 600]
        for k in stale:
            del self._buckets[k]

    def check(self, key, bucket):
        allowed, retry = self.allow(key, bucket)
        if not allowed:
            raise ApiError("rate_limited", "Too many requests. Please retry shortly.",
                           headers=[("Retry-After", str(retry))])

    def check_general(self, identity_key, session_token=None, bucket="general"):
        """The general limit of one request: per session when the request carries a session token (each browser
        session of a shared account gets its own bucket, all of them together the general_account ceiling), else
        per identity as before. Raises ApiError(rate_limited)."""
        if session_token and bucket == "general" and "general_account" in self.limits:
            sid = hashlib.sha256(str(session_token).encode("utf-8", "replace")).hexdigest()[:24]
            self.check("%s|s:%s" % (identity_key, sid), "general")
            self.check(identity_key, "general_account")
            return
        self.check(identity_key, bucket)


# ---------------------------------------------------------------------------
# Failed sign-in throttling (per account, in memory)
# ---------------------------------------------------------------------------

def _split_throttle_client(client):
    raw = str(client or "").strip()
    base, sep, dev = raw.partition("|tdev:")
    return base.strip()[:120], (dev.strip()[:64] if sep else "")


def normalize_throttle_client(client):
    """Normalizes a LoginThrottle client key so IPv6 addresses collapse to their /64 network prefix (blocking
    single-/64 brute-force rotation) and IPv4-mapped IPv6 addresses collapse to their IPv4 address. Strips any
    verified '|tdev:<id>' suffix so per-network limits can never be split or evaded via cookies."""
    raw, _dev = _split_throttle_client(client)
    if not raw:
        return ""
    prefix = ""
    candidate = raw
    for tag in ("anon:", "guest:", "local:"):
        if raw.startswith(tag):
            prefix = tag
            candidate = raw[len(tag):].strip()
            break
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return prefix + str(addr.ipv4_mapped)
        if not addr.is_loopback:
            net = ipaddress.ip_network((addr, 64), strict=False)
            return prefix + str(net)
    return prefix + str(addr)


class LoginThrottle:
    """Counts failed password checks with stateless verified-device isolation.

    - Untrusted callers (no verified '|tdev:<id>' suffix):
      * Per-(account, network) bucket ('c'): `per_client` failures / `client_window` (10 / 900s = 40/hr per IPv4
        or IPv6 /64). Scoped per account so failed guesses on other accounts never lock out users behind a shared
        NAT or load balancer.
      * Account-wide sliding window ('a'): `per_account` failures / `account_window` (100 / 3600s = 100/hr total
        across all untrusted IPs, INCLUDING 'admin').
    - Statelessly verified trusted devices ('|tdev:<id>', emitted ONLY by app.py after HMAC verification of the
      account-bound, revocation-checked cp_known cookie or constant-time active reset token match):
      * Uses its OWN per-device bucket ('d'), isolated from the shared network bucket ('c') so another person
        failing 10 times behind the same NAT/LB address never locks out the trusted admin device, and works
        across multiple Cloud Run instances and restarts with zero instance-local trust state.
      * Limit on ('d'): `per_client` (10 / 900s) normally, tightening to `under_attack_per_client` (2 / 900s)
        while the account-wide window is saturated, plus a global ceiling `per_account_trusted` (20 / 3600s)
        across all trusted devices combined.
    Counters are per instance (in memory) and strictly bounded by MAX_KEYS."""

    MAX_KEYS = 20000

    def __init__(self, per_client=10, client_window=900, per_account=100, account_window=3600,
                 under_attack_per_client=2, per_account_trusted=20, clock=time.monotonic):
        self.per_client = int(per_client)
        self.client_window = float(client_window)
        self.per_account = int(per_account)
        self.account_window = float(account_window)
        self.under_attack_per_client = max(1, int(under_attack_per_client))
        self.per_account_trusted = max(1, int(per_account_trusted))
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = {}

    @staticmethod
    def _norm_account(account):
        return str(account or "").strip().lower()[:254]

    @classmethod
    def _account_key(cls, account):
        text = cls._norm_account(account)
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]

    def _recent(self, key, window, now):
        stamps = self._failures.get(key)
        if not stamps:
            return []
        kept = [t for t in stamps if now - t < window]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def retry_after(self, account, client):
        """Seconds until another attempt on `account` from `client` is accepted (0 = accepted now)."""
        now = self._clock()
        wait = 0.0
        acct = self._account_key(account)
        _base, tdev = _split_throttle_client(client)
        acct_key = ("a", acct)
        with self._lock:
            acct_stamps = self._recent(acct_key, self.account_window, now)
            under_attack = len(acct_stamps) >= self.per_account
            if tdev:
                # Statelessly verified device: isolated per-device bucket (never locked by shared NAT peers),
                # tightened under distributed attack and bounded globally by per_account_trusted.
                dev_key = ("d", acct, tdev)
                dev_stamps = self._recent(dev_key, self.client_window, now)
                dev_limit = min(self.per_client, self.under_attack_per_client) if under_attack else self.per_client
                if len(dev_stamps) >= dev_limit:
                    wait = max(wait, self.client_window - (now - dev_stamps[len(dev_stamps) - dev_limit]))
                t_stamps = self._recent(("t", acct), self.account_window, now)
                if len(t_stamps) >= self.per_account_trusted:
                    wait = max(wait, self.account_window - (now - t_stamps[len(t_stamps) - self.per_account_trusted]))
            else:
                cli_key = ("c", acct, normalize_throttle_client(client))
                cli_stamps = self._recent(cli_key, self.client_window, now)
                if len(cli_stamps) >= self.per_client:
                    wait = max(wait, self.client_window - (now - cli_stamps[len(cli_stamps) - self.per_client]))
                if under_attack:
                    wait = max(wait, self.account_window - (now - acct_stamps[len(acct_stamps) - self.per_account]))
        return int(math.ceil(wait)) if wait > 0 else 0

    def check(self, account, client):
        retry = self.retry_after(account, client)
        if retry:
            raise ApiError("rate_limited", "Too many failed sign-in attempts. Please retry later.",
                           headers=[("Retry-After", str(retry))])

    def fail(self, account, client):
        now = self._clock()
        acct = self._account_key(account)
        _base, tdev = _split_throttle_client(client)
        with self._lock:
            if len(self._failures) >= self.MAX_KEYS:
                horizon = max(self.client_window, self.account_window)
                for key in [k for k, v in self._failures.items() if not v or now - v[-1] >= horizon]:
                    del self._failures[key]
                if len(self._failures) >= self.MAX_KEYS:
                    # Evict unlocked per-client/device buckets before account-wide buckets so floods cannot evict locks.
                    def _evict_priority(k):
                        stamps = self._failures[k]
                        kind = k[0]
                        is_acct = kind in ("a", "t")
                        window = self.account_window if is_acct else self.client_window
                        limit = (self.per_account if kind == "a"
                                 else (self.per_account_trusted if kind == "t" else self.per_client))
                        live = sum(1 for t in stamps if now - t < window)
                        return (live >= limit, is_acct, stamps[-1] if stamps else 0.0)
                    for key in sorted(self._failures, key=_evict_priority)[:max(1, self.MAX_KEYS // 4)]:
                        del self._failures[key]
            buckets = [(("a", acct), self.per_account, self.account_window)]
            if tdev:
                buckets.append((("d", acct, tdev), self.per_client, self.client_window))
                buckets.append((("t", acct), self.per_account_trusted, self.account_window))
            else:
                buckets.append((("c", acct, normalize_throttle_client(client)), self.per_client, self.client_window))
            for key, limit, window in buckets:
                stamps = self._recent(key, window, now)
                stamps.append(now)
                self._failures[key] = stamps[-limit:]

    def success(self, account, client):
        acct = self._account_key(account)
        _base, tdev = _split_throttle_client(client)
        with self._lock:
            if tdev:
                self._failures.pop(("d", acct, tdev), None)
            else:
                self._failures.pop(("c", acct, normalize_throttle_client(client)), None)


# ---------------------------------------------------------------------------
# PII minimization
# ---------------------------------------------------------------------------

EMAIL_IN_TEXT_RE = re.compile(r"[A-Za-z0-9._%+\-']+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")


def set_uid_secret(secret):
    """Sets the deployment-scoped key used by uid_for() to compute HMAC-SHA256 user IDs (derived from
    SESSION_SECRET in App.__init__). Pass None or empty value to clear (offline unit tests)."""
    global _UID_SECRET  # pylint: disable=global-statement
    if not secret:
        key = None
    else:
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        key = hmac.new(raw, b"control-plane/uid-v2", hashlib.sha256).digest()
    with _UID_SECRET_LOCK:
        _UID_SECRET = key


def uid_for(email, secret=None):
    """Stable 16-hex identifier for an identity. Uses deployment-scoped HMAC-SHA256 when a secret is
    configured (preventing offline dictionary de-anonymization against the static fallback salt)."""
    norm = (email or "").strip().lower()
    if secret is not None:
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        key = hmac.new(raw, b"control-plane/uid-v2", hashlib.sha256).digest() if raw else None
    else:
        with _UID_SECRET_LOCK:
            key = _UID_SECRET
    if key is not None:
        return hmac.new(key, norm.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return hashlib.sha256((norm + UID_SALT).encode("utf-8")).hexdigest()[:16]


def is_service_account(principal):
    found = parse_principal(principal)
    return found is not None and found.kind == SERVICE_ACCOUNT


def is_human(principal):
    if not isinstance(principal, str) or "@" not in principal:
        return False
    low = principal.lower()
    return not low.endswith(".gserviceaccount.com") and not low.startswith("principal://")


def mask_email(value):
    """ad***@example.com: keeps the first 2 characters of the local part.
    Service-account emails are not personal data and are returned unchanged."""
    if not isinstance(value, str) or "@" not in value or is_service_account(value):
        return value
    local, _, domain = value.rpartition("@")
    keep = local[:2] if len(local) > 2 else local[:1]
    return "%s***@%s" % (keep, domain)


def mask_text_emails(text):
    """Masks e-mails and the subjects of workforce identity principals in `text` (viewer and guest responses)."""
    if not isinstance(text, str):
        return text
    if "principal://" in text.lower():
        text = mask_workforce_in_text(text)
    if "@" not in text:
        return text
    return EMAIL_IN_TEXT_RE.sub(lambda m: mask_email(m.group(0)), text)


def mask_ip(value):
    if not isinstance(value, str) or not value:
        return value
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return value
    if addr.version == 4:
        return ".".join(value.split(".")[:3] + ["x"])
    groups = addr.exploded.split(":")
    return ":".join(groups[:4] + ["x"])


def mask_for_viewer(payload, restrict_keys=(), ip_keys=("callerIp",), null_keys=(), *, mask_emails=True):
    """Returns a masked deep copy: emails masked in every string and dict key (when mask_emails=True),
    IPs truncated, restricted text fields replaced by null with restricted=true, null_keys replaced by null."""
    restrict_keys = set(restrict_keys)
    ip_keys = set(ip_keys)
    null_keys = set(null_keys)

    def walk(node):
        if isinstance(node, dict):
            out = {}
            restricted = False
            for key, value in node.items():
                out_key = mask_text_emails(key) if (mask_emails and isinstance(key, str)) else key
                if out_key in out and isinstance(out_key, str) and out_key != key:
                    i = 2
                    while "%s (%d)" % (out_key, i) in out:
                        i += 1
                    out_key = "%s (%d)" % (out_key, i)
                if key in restrict_keys:
                    if value is not None:
                        restricted = True
                    out[out_key] = None
                elif key in ip_keys:
                    out[out_key] = mask_ip(value)
                elif key in null_keys:
                    out[out_key] = None
                else:
                    out[out_key] = walk(value)
            if restricted:
                out["restricted"] = True
            return out
        if isinstance(node, (list, tuple)):
            return [walk(v) for v in node]
        if isinstance(node, str):
            return mask_text_emails(node) if mask_emails else node
        return node

    return walk(payload)


# ---------------------------------------------------------------------------
# Guest scrubbing (public demos): applied on top of the viewer masking to every string a guest receives
# ---------------------------------------------------------------------------

BULLET = "\u2022"
# Local part may already be viewer-masked (ad***@...); domain labels may already hold bullets.
_GUEST_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-'*\u2022]+)@((?:[A-Za-z0-9\-\u2022]+\.)+)([A-Za-z]{2,})\b")
_BILLING_ID_RE = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{6}([-_])[0-9A-Fa-f]{6}\1[0-9A-Fa-f]{6}(?![0-9A-Za-z])")
_NUM12_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")  # project numbers
_RRN_RE = re.compile(r"(?<!\d)\d{6}-[1-4]\d{6}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)01[016789][- ]\d{3,4}[- ]\d{4}(?!\d)")
_CARD_RE = re.compile(r"(?<!\d)(?:\d{4}[- ]){3}\d{4}(?!\d)")
_IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.\d{1,3}\.\d{1,3}(?![\d.])")
# Values the browser needs verbatim (CSRF token).
GUEST_VERBATIM_KEYS = frozenset({"csrfToken"})
_TERM_CACHE = {}


def _bullets(n):
    return BULLET * max(3, min(8, n))


def _guest_email(match):
    local, domain, tld = match.group(1), match.group(2), match.group(3)
    labels = domain[:-1].split(".")
    if labels[-1].lower() == "gserviceaccount":
        labels[0] = _bullets(len(labels[0]))  # project ID in a service-account address
        return "%s@%s.%s" % (local, ".".join(labels), tld)
    keep = local.replace("*", "").replace(BULLET, "")[:2]
    return "%s%s@%s.%s" % (keep, BULLET * 3, ".".join(_bullets(len(p)) for p in labels), tld)


def _term_pattern(terms):
    """Case-insensitive alternation of the terms, longest first. A term that starts or ends with an ASCII letter
    or digit only matches at that end on a boundary, so "AB" masks "AB" and "AB전자" but not "crab"."""
    key = tuple(terms or ())
    compiled = _TERM_CACHE.get(key, False)
    if compiled is False:
        parts = []
        for term in sorted({str(t).strip() for t in key if str(t).strip()}, key=len, reverse=True):
            pattern = re.escape(term)
            if re.match(r"[A-Za-z0-9]", term[0]):
                pattern = r"(?<![A-Za-z0-9])" + pattern
            if re.match(r"[A-Za-z0-9]", term[-1]):
                pattern += r"(?![A-Za-z0-9])"
            parts.append(pattern)
        compiled = re.compile("|".join(parts), re.IGNORECASE) if parts else None
        if len(_TERM_CACHE) > 16:
            _TERM_CACHE.clear()
        _TERM_CACHE[key] = compiled
    return compiled


_GCP_RESOURCE_ID_RE = re.compile(
    r"\b(organizations|folders)/\d+\b|\bprojects/[a-z0-9][a-z0-9\-.:]{2,99}\b",
    re.IGNORECASE,
)


def mask_billing_ids(text):
    """`text` with billing account IDs (XXXXXX-XXXXXX-XXXXXX, or with underscores as in the name of a billing export
    table) replaced by X. The billing account ID is an administrator detail; the standard export table name
    (gcp_billing_export_resource_v1_<account id>) carries it too."""
    if not isinstance(text, str) or len(text) < 20:
        return text
    return _BILLING_ID_RE.sub(lambda m: "XXXXXX{0}XXXXXX{0}XXXXXX".format(m.group(1)), text)


def redact_gcp_resource_ids(text):
    """Redacts GCP organization, folder and project resource identifiers from warning text for non-admin callers."""
    if not isinstance(text, str) or not text:
        return text

    def _repl(match):
        raw = match.group(0)
        prefix, _, _ = raw.partition("/")
        return "%s/***" % prefix

    return _GCP_RESOURCE_ID_RE.sub(_repl, text)


def guest_scrub_text(text, terms=()):
    if not isinstance(text, str) or len(text) < 3:
        return text
    out = _GUEST_EMAIL_RE.sub(_guest_email, text)
    # Structured identifiers first: a term that matches part of one must not leave the rest visible.
    out = _BILLING_ID_RE.sub(lambda m: "XXXXXX{0}XXXXXX{0}XXXXXX".format(m.group(1)), out)
    out = _NUM12_RE.sub(BULLET * 12, out)
    term_re = _term_pattern(terms)
    if term_re is not None:
        out = term_re.sub(lambda m: _bullets(len(m.group(0))), out)
    out = _RRN_RE.sub(BULLET * 6 + "-" + BULLET * 7, out)
    out = _PHONE_RE.sub("010-" + BULLET * 4 + "-" + BULLET * 4, out)
    out = _CARD_RE.sub("-".join([BULLET * 4] * 4), out)
    return _IPV4_RE.sub(lambda m: "%s.%s.%s.%s" % (m.group(1), m.group(2), BULLET * 3, BULLET * 3), out)


def guest_scrub(payload, terms=()):
    """Deep copy of an API payload for a guest with identifiers removed from every string value and from dict keys
    that carry emails, project IDs or redacted terms (schema keys, numbers and the CSRF token are kept). Viewer
    masking runs first; this adds whole e-mail domains, the configured terms (security.guest_redact_terms), billing
    account IDs and 12-digit project numbers."""
    def walk(node):
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                if k in GUEST_VERBATIM_KEYS:
                    out[k] = v
                    continue
                sk = guest_scrub_text(k, terms) if isinstance(k, str) else k
                if sk in out and isinstance(sk, str):
                    i = 2
                    while "%s (%d)" % (sk, i) in out:
                        i += 1
                    sk = "%s (%d)" % (sk, i)
                out[sk] = walk(v)
            return out
        if isinstance(node, (list, tuple)):
            return [walk(v) for v in node]
        if isinstance(node, str):
            return guest_scrub_text(node, terms)
        return node

    return walk(payload)


# ---------------------------------------------------------------------------
# Global non-admin output guard (structural fail-closed leak prevention)
# ---------------------------------------------------------------------------

_RAW_SA_EMAIL_RE = re.compile(
    r"(?:serviceaccount:)?([A-Za-z0-9._%+\-'*\u2022]+)@([A-Za-z0-9.\-\u2022*]+\.gserviceaccount\.com)\b",
    re.IGNORECASE,
)
_RAW_AGENT_URI_RE = re.compile(r"(principal://agents\.)([^\s\"'<>(),;\[\]{}]{1,512})", re.IGNORECASE)
_RAW_GCP_HIERARCHY_RE = re.compile(
    r"(?<![0-9A-Za-z])(organizations|folders)/(?:\d+|\u2022{6,})(?![0-9A-Za-z\u2022])",
    re.IGNORECASE,
)
_RAW_SECRET_RE = re.compile(
    r"(?:\bgcpai_[A-Za-z0-9_\-]{4,}"
    r"|\bwhsec_[A-Za-z0-9_\-]{4,}"
    r"|\bacp-init-[A-Za-z0-9_\-]{4,}"
    r"|\bacp-reset-[A-Za-z0-9_\-]{4,}"
    r"|\b(?i:bearer)\s+eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)?"
    r"|\bsk-(?:ant|proj)-[A-Za-z0-9_\-]{6,})"
)
_GCP_PARENT_VALUE_RE = re.compile(r"^(?:organizations|folders)/(?:\d+|\u2022{6,})(?:/|$)", re.IGNORECASE)

FORBIDDEN_NON_ADMIN_KEYS = frozenset({
    "protectedReason",
    "heldProjects",
    "iamGroups",
    "googleGroup",
    "unreadableProjects",
    "anchorProject",
    "resourceName",
    "hubProject",
    "hubRegion",
    "serviceName",
    "scopeIds",
})


def mask_sa_email(value):
    """Masks a service-account email or agent-identity URI so project/org identifiers are never exposed."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    low = cleaned.lower()
    if low.startswith("principal://agents."):
        return "principal://agents.***"
    if "@" not in cleaned:
        return None
    local, _, domain = cleaned.rpartition("@")
    if local.lower().startswith("serviceaccount:"):
        local = local.split(":", 1)[1].strip()
    keep = local[:2] if len(local) > 2 else local[:1]
    dom_low = domain.lower()
    if dom_low.endswith(".iam.gserviceaccount.com"):
        return "%s***@***.iam.gserviceaccount.com" % keep
    if dom_low.endswith(".gserviceaccount.com"):
        return "%s***@***.gserviceaccount.com" % keep
    return "%s***@***" % keep


def _split_agent_trailing(suffix):
    """Separates trailing sentence punctuation ('.' / ':') from an agent-identity URI suffix."""
    core = suffix.rstrip(".:")
    return core, suffix[len(core):]


_mask_sa_email = mask_sa_email


def _is_masked_sa(local, domain):
    """True when both the local part and project/service label of a .gserviceaccount.com address are masked."""
    if "***" not in local and (BULLET * 3) not in local:
        return False
    dom_low = domain.lower()
    if dom_low.endswith(".iam.gserviceaccount.com"):
        prefix = dom_low[:-len(".iam.gserviceaccount.com")]
    elif dom_low.endswith(".gserviceaccount.com"):
        prefix = dom_low[:-len(".gserviceaccount.com")]
    else:
        return False
    return bool(prefix) and all(ch in ("*", BULLET) for ch in prefix)


def redact_sa_and_agent_in_text(text):
    """Masks raw .gserviceaccount.com addresses and principal://agents.* URIs inside free text."""
    if not isinstance(text, str) or not text:
        return text
    out = text
    if ".gserviceaccount.com" in out.lower():
        out = _RAW_SA_EMAIL_RE.sub(
            lambda m: m.group(0) if _is_masked_sa(m.group(1), m.group(2))
            else (mask_sa_email(m.group(0)) or "***@***.gserviceaccount.com"),
            out,
        )
    if "principal://agents." in out.lower():
        def _redact_agent(m):
            core, trail = _split_agent_trailing(m.group(2))
            if not core or core in ("***", BULLET * 3):
                return m.group(0)
            return "principal://agents.***" + trail
        out = _RAW_AGENT_URI_RE.sub(_redact_agent, out)
    return out


def _is_non_empty_value(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, (list, tuple, dict, set, frozenset)):
        return len(value) > 0
    return True


def _empty_like(value):
    if isinstance(value, (list, tuple)):
        return []
    if isinstance(value, dict):
        return {}
    return None


def sanitize_non_admin_payload(payload, strict=False, *, route=None):
    """Central fail-closed response sanitizer invoked at the final JSON response boundary for EVERY
    non-admin (viewer / guest) response.

    Deep-walks dicts, lists, and strings without mutating `payload`, detecting and redacting:
      1. Raw `.gserviceaccount.com` emails not already masked with `***` -> `mask_sa_email()`.
      2. Raw `principal://agents.` URIs not already `principal://agents.***` -> `principal://agents.***`.
      3. Raw `organizations/<id>` or `folders/<id>` strings -> `organizations/***` / `folders/***`.
      4. Raw Cloud Billing account IDs -> `mask_billing_ids()`.
      5. Raw secret prefixes (`gcpai_`, `whsec_`, `acp-init-`, `Bearer eyJ...`, `sk-ant-`, `sk-proj-`) -> `[redacted]`.
      6. Non-empty forbidden admin-only dict keys (`protectedReason`, `heldProjects`, `iamGroups`,
         `googleGroup`, `unreadableProjects`, `anchorProject`, `resourceName`, `hubProject`, `hubRegion`,
         `serviceName`, `scopeIds`), plus `parent` ONLY when its value matches `^(organizations|folders)/\\d+`
         (chargeback org-unit `parent` IDs such as `"u_root"` are preserved untouched).

    In production (`strict=False`): scrubs any hit and logs a structured warning.
    In CI tests (`strict=True`): raises `AssertionError` detailing every hit so routes implement explicit
    `viewer_view` redaction instead of relying on fallback scrubbing."""
    hits = []

    def scrub_str(text, path):
        out = text

        def _sa_repl(match):
            local, domain = match.group(1), match.group(2)
            if _is_masked_sa(local, domain):
                return match.group(0)
            hits.append(("sa_email", path))
            return mask_sa_email(match.group(0)) or "***@***.gserviceaccount.com"

        if ".gserviceaccount.com" in out.lower():
            out = _RAW_SA_EMAIL_RE.sub(_sa_repl, out)

        def _agent_repl(match):
            core, trail = _split_agent_trailing(match.group(2))
            if not core or core in ("***", BULLET * 3):
                return match.group(0)
            hits.append(("agent_identity", path))
            return "principal://agents.***" + trail

        if "principal://agents." in out.lower():
            out = _RAW_AGENT_URI_RE.sub(_agent_repl, out)

        def _hier_repl(match):
            hits.append(("gcp_hierarchy", path))
            return "%s/***" % match.group(1).lower()

        if "organizations/" in out.lower() or "folders/" in out.lower():
            out = _RAW_GCP_HIERARCHY_RE.sub(_hier_repl, out)

        if len(out) >= 20 and _BILLING_ID_RE.search(out):
            hits.append(("billing_id", path))
            out = mask_billing_ids(out)

        if _RAW_SECRET_RE.search(out):
            hits.append(("secret", path))
            out = _RAW_SECRET_RE.sub("[redacted]", out)

        return out

    def walk(node, path):
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                key_path = "%s.%s" % (path, key) if path else str(key)
                if key in GUEST_VERBATIM_KEYS:
                    out[key] = scrub_str(value, key_path) if isinstance(value, str) else walk(value, key_path)
                    continue
                clean_key = scrub_str(key, key_path + "[key]") if isinstance(key, str) else key
                if clean_key in out and isinstance(clean_key, str) and clean_key != key:
                    i = 2
                    while "%s (%d)" % (clean_key, i) in out:
                        i += 1
                    clean_key = "%s (%d)" % (clean_key, i)
                if key in FORBIDDEN_NON_ADMIN_KEYS:
                    if _is_non_empty_value(value):
                        hits.append(("forbidden_key:" + key, key_path))
                        out[clean_key] = _empty_like(value)
                    else:
                        out[clean_key] = walk(value, key_path)
                    continue
                if key == "parent" and isinstance(value, str) and _GCP_PARENT_VALUE_RE.match(value.strip()):
                    hits.append(("forbidden_key:parent", key_path))
                    out[clean_key] = None
                    continue
                out[clean_key] = walk(value, key_path)
            return out
        if isinstance(node, (list, tuple)):
            return [walk(item, "%s[%d]" % (path, idx)) for idx, item in enumerate(node)]
        if isinstance(node, str):
            return scrub_str(node, path)
        return node

    sanitized = walk(payload, "")
    if hits:
        kinds = sorted({k for k, _ in hits})
        route_label = str(route or "-")
        if strict:
            sample = ", ".join("%s@%s" % (k, p or "<root>") for k, p in hits[:12])
            raise AssertionError(
                "viewer_output_guard_violation route=%s count=%d kinds=%s hits=[%s]"
                % (route_label, len(hits), ",".join(kinds), sample)
            )
        LOG.warning("viewer_output_guard_redacted route=%s count=%d kinds=%s",
                    route_label, len(hits), ",".join(kinds))
    return sanitized
