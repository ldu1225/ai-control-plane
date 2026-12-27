#!/usr/bin/env python3
"""Stdlib-only Headless Chrome CDP UI smoke harness for AI Control Plane.

Zero external dependencies (no npm, Playwright, or Selenium). Boots a local loopback AI Control Plane
backed by a rich FakeCapsState (including a 3-layer blocked user with `blockingLayers`), launches
headless Chrome/Chromium with remote debugging, talks CDP over a raw stdlib RFC-6455 WebSocket, logs
in via `/login`, and verifies all 9 primary routes across Desktop (1440x900 Light EN + Dark KO) and
Mobile (390x844 Light KO), plus the multi-layer "Active Blocking Layers" drawer callout and Viewer RBAC.

Usage:
    python tests/ui/smoke_chrome.py
    python tests/ui/smoke_chrome.py --verbose
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import http.client
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
for p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "tests" / "unit")):
    if p not in sys.path:
        sys.path.insert(0, p)

import fake_caps_api  # noqa: E402
from controlplane import app as app_module  # noqa: E402
from controlplane import auth, security, settings_store  # noqa: E402
from controlplane.gcp import Gcp, QueryResult  # noqa: E402
from controlplane.services import org_model  # noqa: E402

ROUTES = (
    "#/overview",
    "#/gemini-enterprise",
    "#/notebooklm",
    "#/gateway",
    "#/registry",
    "#/deployments",
    "#/model-armor",
    "#/models",
    "#/finops",
    "#/chargeback",
    "#/users",
    "#/antigravity",
    "#/project-caps",
    "#/wtu",
    "#/extensions",
    "#/analyst",
    "#/settings",
)

VIEWER_ROUTES = ROUTES

# Comprehensive emoji range (excludes plain monochrome U+2713 check mark).
EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\U00002600-\U000026FF\U00002702-\U00002712\U00002714-\U000027BF\U0000FE0F]"
)
RAW_I18N_KEY_RE = re.compile(
    r"\{(?:n|time|v|tok|reqs|services|project|edition|zero|list|r|count|total|reg|ov|inc|ovTok|id|parent)\}"
)
RAW_SA_EMAIL_RE = re.compile(
    r"(?:serviceaccount:)?([A-Za-z0-9._%+\-'*\u2022]+)@([A-Za-z0-9.\-\u2022*]+\.gserviceaccount\.com)\b",
    re.IGNORECASE,
)

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASS = "SmokeAdminPass!2026"
VIEWER_EMAIL = "viewer@example.com"
VIEWER_PASS = "SmokeViewerPass!2026"
BLOCKED_EMAIL = "bob@example.com"
RAW_SA_EMAIL = "worker-sa@secret-proj-1.iam.gserviceaccount.com"
RAW_AGENT_URI = (
    "principal://agents.global.org-123456789012.system.id.goog/resources/aiplatform/"
    "projects/secret-proj-1/locations/us-central1/reasoningEngines/999"
)


def find_chrome() -> str | None:
    """Locate a Chrome/Chromium binary without hardcoding a single path."""
    env_bin = str(os.environ.get("ACP_CHROME_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        hit = shutil.which(name)
        if hit:
            return hit
    mac_path = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if os.path.isfile(mac_path) and os.access(mac_path, os.X_OK):
        return mac_path
    return None


def has_raw_sa_email(text: str) -> list[str]:
    """Returns any unmasked .gserviceaccount.com email found in text."""
    leaks = []
    for m in RAW_SA_EMAIL_RE.finditer(text or ""):
        local, domain = m.group(1), m.group(2)
        if not security._is_masked_sa(local, domain):  # pylint: disable=protected-access
            leaks.append(m.group(0))
    return leaks


def find_raw_i18n_placeholders(text: str) -> list[str]:
    return sorted(set(RAW_I18N_KEY_RE.findall(text or "")))


def find_emojis(text: str) -> list[str]:
    return sorted({hex(ord(m.group(0))) for m in EMOJI_RE.finditer(text or "")})


# ---------------------------------------------------------------------------
# Stdlib-only RFC 6455 WebSocket + Chrome DevTools Protocol client
# ---------------------------------------------------------------------------

class CdpError(RuntimeError):
    pass


class CdpClient:
    """Minimal RFC-6455 WebSocket client for Chrome DevTools Protocol (stdlib only)."""

    def __init__(self, ws_url: str, timeout: float = 20.0):
        parsed = urllib.parse.urlsplit(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("WebSocket handshake closed prematurely")
            buf += chunk
        header_raw, self._extra = buf.split(b"\r\n\r\n", 1)
        status_line = header_raw.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 101 " not in status_line:
            raise CdpError(f"WebSocket handshake failed: {status_line}")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept.encode("ascii") not in header_raw:
            raise CdpError("Invalid Sec-WebSocket-Accept header")
        self._seq = 0
        self.events: list[dict] = []

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            out.extend(self._extra[:take])
            self._extra = self._extra[take:]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise CdpError("WebSocket closed while reading frame")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes):
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        chunks = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask is not None:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:  # Ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise CdpError("WebSocket closed by browser")
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", "replace")

    def call(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self._seq += 1
        req_id = self._seq
        msg = {"id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send_frame(0x1, json.dumps(msg).encode("utf-8"))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CdpError(f"CDP timeout waiting for {method}")
            self.sock.settimeout(remaining)
            raw = self._recv_message()
            data = json.loads(raw)
            if data.get("id") == req_id:
                if "error" in data:
                    raise CdpError(f"CDP error in {method}: {data['error']}")
                return data.get("result") or {}
            if "method" in data:
                self.events.append(data)

    def drain_events(self, wait_s: float = 0.05):
        deadline = time.monotonic() + wait_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.sock.settimeout(remaining)
            try:
                raw = self._recv_message()
            except socket.timeout:
                break
            data = json.loads(raw)
            if "method" in data:
                self.events.append(data)

    def eval_js(self, expr: str, *, await_promise: bool = True, timeout: float = 20.0):
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise CdpError(f"JS eval exception: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")


# ---------------------------------------------------------------------------
# Offline synthetic backend (FakeCapsState + stub Gcp)
# ---------------------------------------------------------------------------

class _SmokeStubGcp(Gcp):
    def __init__(self):
        super().__init__(max_workers=8)

    def query(self, sql, params=None, *, quota_project, module, max_bytes, max_rows=None, timeout=60):
        return QueryResult([], [], 0, 0)

    def bq_client(self, quota_project):
        class _NotFound(Exception):
            code = 404
            message = "Not found"

        class _StubBq:
            def get_table(self, fq, timeout=30):
                raise _NotFound("Not found: " + str(fq))

        return _StubBq()

    def request(self, method, url, *, quota_project="", params=None, json_body=None, data=None,
                headers=None, timeout=30, expect_json=True, quiet_statuses=()):
        u = str(url or "")
        if "cloudresourcemanager.googleapis.com" in u:
            if "/projects/" in u and ":getIamPolicy" in u:
                return {"bindings": [{"role": "roles/aiplatform.user", "members": ["user:alice@example.com"]}]}, {}
            if "/projects/" in u:
                return {"projectId": "demo-project", "displayName": "Demo Project", "state": "ACTIVE"}, {}
            if "/projects" in u:
                return {"projects": [{"projectId": "demo-project", "displayName": "Demo Project", "state": "ACTIVE"}]}, {}
        return {}, {}


def _build_smoke_caps_state():
    state = fake_caps_api.FakeCapsState(v191=True)
    state.hub_project = "demo-project"
    state.managed_projects = {"demo-project", "secret-proj-1"}
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    state.window = (
        (now - dt.timedelta(days=5)).strftime("%Y-%m-%dT00:00:00Z"),
        (now + dt.timedelta(days=25)).strftime("%Y-%m-%dT00:00:00Z"),
    )
    state.policy.update({
        "cost_cap": 100.0,
        "token_cap": 5000000,
        "request_cap": 5000,
        "enforcement_mode": "auto",
        "metered_surfaces": ["antigravity", "gemini_platform"],
        "default_block_services": ["antigravity", "gemini_platform"],
    })
    state.atoms.extend([
        fake_caps_api.fact("alice@example.com", "antigravity", "gemini-4-hydrogen", now - dt.timedelta(hours=2),
                           requests=30, input_tokens=50000, output_tokens=20000, project="demo-project", list_cost=14.25),
        fake_caps_api.fact(BLOCKED_EMAIL, "antigravity", "gemini-4-hydrogen", now - dt.timedelta(hours=3),
                           requests=95, input_tokens=240000, output_tokens=110000, project="secret-proj-1", list_cost=162.5),
        fake_caps_api.fact(RAW_SA_EMAIL, "gemini_platform", "gemini-4-hydrogen", now - dt.timedelta(hours=1),
                           requests=12, input_tokens=12000, output_tokens=4000, project="secret-proj-1", list_cost=3.8),
        fake_caps_api.fact(RAW_AGENT_URI, "gemini_platform", "gemini-4-hydrogen", now - dt.timedelta(hours=1),
                           requests=8, input_tokens=6000, output_tokens=2000, project="secret-proj-1", list_cost=1.9),
    ])
    state.blocks[BLOCKED_EMAIL] = {
        "active": True,
        "services": ["antigravity"],
        "until": "2026-12-31T00:00:00Z",
        "reason": "Manual incident hold",
        "by": ADMIN_EMAIL,
    }
    state.user_blocking_layers[BLOCKED_EMAIL] = [
        {
            "layer": "manual_block",
            "services": ["antigravity"],
            "until": "2026-12-31T00:00:00Z",
            "source": ADMIN_EMAIL,
            "projects": ["secret-proj-1"],
            "reason": "Manual incident hold",
        },
        {
            "layer": "group_block",
            "services": ["antigravity", "gemini_platform"],
            "until": "2026-12-30T00:00:00Z",
            "source": "group:ml-team",
            "projects": ["secret-proj-1"],
            "reason": "Group quota exceeded",
        },
        {
            "layer": "project_hard_cap",
            "services": ["antigravity", "gemini_platform"],
            "until": None,
            "source": "project:secret-proj-1",
            "projects": ["secret-proj-1"],
            "reason": "Project monthly hard cap reached",
        },
    ]
    state.groups["ml-team"] = {
        "id": "ml-team",
        "name": "ML Team",
        "priority": 10,
        "members": [BLOCKED_EMAIL, "alice@example.com"],
        "google_group": "ml-team@example.com",
    }
    state.group_blocks["ml-team"] = {
        "active": True,
        "services": ["antigravity", "gemini_platform"],
        "until": "2026-12-30T00:00:00Z",
        "reason": "Group hold",
        "by": ADMIN_EMAIL,
    }
    state.project_caps["secret-proj-1"] = {
        "project": "secret-proj-1",
        "monthly_usd": 100.0,
        "monthly_cost_cap": 100.0,
        "currency": "USD",
        "services": ["antigravity", "gemini_platform"],
        "status": "blocked",
        "enforcement_status": "enforced",
        "include_service_accounts": False,
    }
    state.wtu_pools = {
        "object": "wtu_pools",
        "data": [{
            "project": "demo-project",
            "edition": "enterprise_plus",
            "used_wtu": 420,
            "limit_wtu": 1000,
            "utilization_pct": 42.0,
            "next_refill_at": "2026-12-30T00:00:00Z",
        }],
        "summary": {
            "total_pools": 1,
            "total_used_wtu": 420,
            "total_limit_wtu": 1000,
        },
        "truncated": False,
    }
    return state


class _SmokeServerHarness:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="acp-ui-smoke-")
        self.caps_srv, self.caps_state, self.caps_url = fake_caps_api.start_fake_caps(_build_smoke_caps_state())
        cfg_path = os.path.join(self.tmp.name, "config.yaml")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write("""workspace:
  project_id: demo-project
  projects: [demo-project, secret-proj-1]
  audit_dataset: ge_analytics
  timezone: UTC
modules:
  overview: true
  gemini_enterprise: true
  notebooklm: true
  agent_gateway: true
  agent_registry: true
  agent_deployments: true
  model_armor: true
  model_usage: true
  finops: true
  chargeback: true
  users: true
  antigravity: true
  telemetry: true
  analyst: true
security:
  auth_mode: google
  admins: [admin@example.com]
  allowed_users: [viewer@example.com]
  guest_access: false
  mask_pii_for_viewers: true
storage:
  backend: memory
""")
        env = {
            "CONFIG_PATH": cfg_path,
            "SESSION_SECRET": "smoke-" + ("x" * 48),
            "CAPS_API_BASE_URL": self.caps_url,
            "CAPS_API_KEY": fake_caps_api.API_KEY,
            "ACP_STRICT_VIEWER_GUARD": "1",
        }
        self.app = app_module.App(environ=env)
        self.app.gcp = _SmokeStubGcp()
        self.app.registry = app_module.SchemaRegistry(self.app.gcp)
        self.app.ai.catalog = lambda _s: ([{"id": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"}], "ok")
        for b in list(self.app.limiter.limits):
            self.app.limiter.limits[b] = 100000
        # Seed Admin & Viewer password accounts (no forced password change).
        admin_hash = auth.hash_password(ADMIN_PASS)
        viewer_hash = auth.hash_password(VIEWER_PASS)
        self.app.settings.mutate_auth(
            lambda doc: doc["accounts"].update({
                ADMIN_EMAIL: {
                    "role": "admin", "passwordHash": admin_hash,
                    "mustChangePassword": False, "name": "Smoke Admin",
                },
                VIEWER_EMAIL: {
                    "role": "viewer", "passwordHash": viewer_hash,
                    "mustChangePassword": False, "name": "Smoke Viewer",
                },
            }),
            actor="smoke-harness",
        )
        settings_store.aux_docs(self.app).mutate(
            org_model.DOC,
            lambda d: d.update({
                "version": 1,
                "units": {
                    "u_0000000001": {"name": "Company", "parent": None, "costCenter": "CC-001"},
                    "u_0000000002": {"name": "Engineering", "parent": "u_0000000001", "costCenter": "CC-100"},
                },
                "members": {"alice@example.com": "u_0000000002", BLOCKED_EMAIL: "u_0000000002"},
                "projects": {},
            }),
        )
        self.server = app_module.make_server(self.app, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            try:
                self.caps_srv.shutdown()
                self.caps_srv.server_close()
            finally:
                self.tmp.cleanup()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _launch_chrome(chrome_bin: str, user_data_dir: str, debug_port: int) -> tuple[subprocess.Popen, str]:
    cmd = [
        chrome_bin,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--disable-background-networking",
        "--disable-default-apps",
        "--no-first-run",
        f"--remote-debugging-port={debug_port}",
        f"--user-data-dir={user_data_dir}",
        "about:blank",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20.0
    last_err = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Headless Chrome exited early with code {proc.returncode}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=2) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return proc, t["webSocketDebuggerUrl"]
        except Exception as err:  # pylint: disable=broad-except
            last_err = err
            time.sleep(0.15)
    proc.terminate()
    raise RuntimeError(f"Could not connect to Chrome CDP on port {debug_port}: {last_err}")


def _wait_until(cdp: CdpClient, js_cond: str, timeout: float = 12.0, poll: float = 0.12) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cdp.drain_events(0.02)
        if cdp.eval_js(f"Boolean({js_cond})"):
            return True
        time.sleep(poll)
    return False


def _login_ui(cdp: CdpClient, base_url: str, username: str, password: str):
    cdp.call("Network.clearBrowserCookies")
    cdp.call("Page.navigate", {"url": f"{base_url}/login"})
    ok = _wait_until(cdp, "document.querySelector('input[name=\"username\"]') && document.querySelector('input[name=\"password\"]')")
    if not ok:
        raise AssertionError("Login form did not render at /login")
    cdp.eval_js(
        f"""(() => {{
            const u = document.querySelector('input[name="username"]');
            const p = document.querySelector('input[name="password"]');
            u.value = {json.dumps(username)};
            u.dispatchEvent(new Event('input', {{ bubbles: true }}));
            p.value = {json.dumps(password)};
            p.dispatchEvent(new Event('input', {{ bubbles: true }}));
            const form = u.closest('form');
            form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event('submit', {{ bubbles: true, cancelable: true }}));
            return true;
        }})()"""
    )
    ok = _wait_until(
        cdp,
        "window.location.pathname !== '/login' && Boolean(document.querySelector('.nav-item, .shell, main, #app'))",
        timeout=15.0,
    )
    if not ok:
        body_text = cdp.eval_js("document.body ? document.body.innerText.slice(0, 400) : ''")
        raise AssertionError(f"Login failed for {username}: url={cdp.eval_js('window.location.href')} body={body_text!r}")


def _set_viewport_theme_locale(cdp: CdpClient, base_url: str, *, width: int, height: int,
                               mobile: bool, theme: str, locale: str):
    cdp.call("Emulation.setDeviceMetricsOverride", {
        "width": width,
        "height": height,
        "deviceScaleFactor": 2 if mobile else 1,
        "mobile": mobile,
    })
    cdp.eval_js(
        f"""(() => {{
            localStorage.setItem('cp.theme', {json.dumps(theme)});
            const prefs = JSON.parse(localStorage.getItem('cp.prefs') || '{{}}');
            prefs.locale = {json.dumps(locale)};
            localStorage.setItem('cp.prefs', JSON.stringify(prefs));
            window.location.hash = '#/overview';
            return true;
        }})()"""
    )
    cdp.call("Page.reload", {"ignoreCache": True})
    time.sleep(0.3)
    ok = _wait_until(
        cdp,
        f"document.documentElement.lang === {json.dumps(locale)} && document.querySelectorAll('.skeleton').length === 0 && Boolean(document.querySelector('main')) && document.querySelector('main').innerText.trim().length > 0",
        timeout=15.0,
    )
    if not ok:
        raise AssertionError(f"App did not settle after switching to {theme}/{locale} ({width}x{height})")


def _collect_event_errors(events: list[dict]) -> tuple[list[str], list[str], list[str]]:
    js_errors, console_errors, http_5xx = [], [], []
    for ev in events:
        m = ev.get("method")
        p = ev.get("params") or {}
        if m == "Runtime.exceptionThrown":
            details = p.get("exceptionDetails") or {}
            exc = details.get("exception") or {}
            js_errors.append(exc.get("description") or details.get("text") or "uncaught exception")
        elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
            args = [str(a.get("value") or a.get("description") or "") for a in (p.get("args") or [])]
            console_errors.append(" ".join(args).strip() or "console.error")
        elif m == "Log.entryAdded":
            entry = p.get("entry") or {}
            if entry.get("level") == "error":
                console_errors.append(str(entry.get("text") or "browser log error"))
        elif m == "Network.responseReceived":
            resp = p.get("response") or {}
            status = int(resp.get("status") or 0)
            if status >= 500:
                http_5xx.append(f"{status} {resp.get('url')}")
    return js_errors, console_errors, http_5xx


def _inspect_page(cdp: CdpClient, route: str) -> dict:
    cdp.events.clear()
    cdp.eval_js(f"window.location.hash = {json.dumps(route)}; true;")
    # Wait for route render + skeleton drain + short animation settle.
    _wait_until(
        cdp,
        "document.querySelectorAll('.skeleton').length === 0 && Boolean(document.querySelector('main')) && document.querySelector('main').innerText.trim().length > 0",
        timeout=12.0,
    )
    time.sleep(0.35)
    cdp.drain_events(0.15)
    metrics = cdp.eval_js(
        r"""(() => {
            const doc = document.documentElement;
            const text = document.body ? document.body.innerText : '';
            const html = doc ? doc.innerHTML : '';
            const isVisible = (node) => {
                for (let p = node; p && p.nodeType === 1; p = p.parentElement) {
                    if (p.hidden || (p.tagName === 'DIALOG' && !p.open)) return false;
                    const st = window.getComputedStyle(p);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                }
                return true;
            };
            const svgs = Array.from(document.querySelectorAll('svg'));
            const brokenSvgs = [];
            for (const el of svgs) {
                if (!isVisible(el)) continue;
                const cls = String(el.getAttribute('class') || '');
                if (cls.includes('kpi-spark')) continue;
                const r = el.getBoundingClientRect();
                const empty = el.children.length === 0;
                const badPath = Array.from(el.querySelectorAll('path')).some((p) => {
                    const d = p.getAttribute('d') || '';
                    return !d || d.includes('NaN') || d.includes('undefined');
                });
                if (empty || badPath || r.width === 0 || r.height === 0) {
                    brokenSvgs.push(cls || el.outerHTML.slice(0, 80));
                }
            }
            const kpiGrid = document.querySelector('.page .kpi-grid');
            const kpiLabels = Array.from(document.querySelectorAll('.page .kpi-grid .kpi-label-text')).map((el) => {
                const st = window.getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return {
                    text: (el.innerText || el.textContent || '').trim(),
                    scrollWidth: el.scrollWidth,
                    clientWidth: el.clientWidth,
                    width: Math.round(r.width),
                    height: Math.round(r.height),
                    whiteSpace: st.whiteSpace,
                    textOverflow: st.textOverflow,
                };
            });
            const allKpiLabels = Array.from(document.querySelectorAll('.kpi .kpi-label-text, .kpi .kpi-label > span:first-child, .gv-stat-k, .stat .stat-label'))
                .filter((el) => isVisible(el))
                .map((el) => {
                    const st = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return {
                        cls: el.className,
                        text: (el.innerText || el.textContent || '').trim(),
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth,
                        width: Math.round(r.width),
                        height: Math.round(r.height),
                        whiteSpace: st.whiteSpace,
                    };
                });
            const allKpiValues = Array.from(document.querySelectorAll('.kpi .kpi-value, .gv-stat-v, .stat .stat-value'))
                .filter((el) => isVisible(el))
                .map((el) => {
                    const r = el.getBoundingClientRect();
                    return {
                        cls: el.className,
                        text: (el.innerText || el.textContent || '').trim(),
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth,
                        width: Math.round(r.width),
                    };
                });
            const kpiCols = kpiGrid ? window.getComputedStyle(kpiGrid).gridTemplateColumns.trim().split(/\s+/).length : 0;
            return {
                hash: window.location.hash,
                lang: doc.lang,
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
                innerText: text,
                innerHTML: html,
                svgCount: svgs.length,
                brokenSvgs,
                kpiCols,
                kpiLabels,
                allKpiLabels,
                allKpiValues,
            };
        })()"""
    )
    js_errors, console_errors, http_5xx = _collect_event_errors(cdp.events)
    metrics["jsErrors"] = js_errors
    metrics["consoleErrors"] = console_errors
    metrics["http5xx"] = http_5xx
    return metrics


def _verify_blocking_layers_drawer(cdp: CdpClient, *, locale: str) -> dict:
    cdp.events.clear()
    cdp.eval_js("window.location.hash = '#/users'; true;")
    ok = _wait_until(
        cdp,
        "document.querySelectorAll('.skeleton').length === 0 && Boolean(document.querySelector('[data-testid=\"multi-layer-badge\"]'))",
        timeout=12.0,
    )
    if not ok:
        raise AssertionError(f"multi-layer-badge not rendered on #/users ({locale})")

    # Click the row containing bob@example.com to open the User Detail Drawer.
    clicked = cdp.eval_js(
        f"""(() => {{
            const rows = Array.from(document.querySelectorAll('tbody tr'));
            const target = rows.find((tr) => tr.innerText && tr.innerText.includes({json.dumps(BLOCKED_EMAIL)}));
            if (!target) return false;
            target.click();
            return true;
        }})()"""
    )
    if not clicked:
        raise AssertionError(f"Could not find {BLOCKED_EMAIL} row in #/users table ({locale})")

    ok = _wait_until(
        cdp,
        "Boolean(document.querySelector('[data-testid=\"blocking-layers-callout\"]'))",
        timeout=12.0,
    )
    if not ok:
        raise AssertionError(f"blocking-layers-callout did not render inside user drawer ({locale})")
    time.sleep(0.25)
    cdp.drain_events(0.1)

    drawer_info = cdp.eval_js(
        """(() => {
            const callout = document.querySelector('[data-testid="blocking-layers-callout"]');
            const notice = document.querySelector('[data-testid="multi-layer-notice"]');
            const items = Array.from(callout.querySelectorAll('.blc-item')).map((li) => li.getAttribute('data-layer'));
            const doc = document.documentElement;
            return {
                text: callout.innerText,
                noticeText: notice ? notice.innerText : '',
                layers: items,
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
            };
        })()"""
    )
    js_errors, console_errors, http_5xx = _collect_event_errors(cdp.events)
    if js_errors or console_errors or http_5xx:
        raise AssertionError(f"Errors in user drawer ({locale}): js={js_errors} console={console_errors} 5xx={http_5xx}")
    if drawer_info["scrollWidth"] > drawer_info["clientWidth"] + 2:
        raise AssertionError(f"Horizontal overflow in drawer ({locale}): {drawer_info['scrollWidth']} > {drawer_info['clientWidth']}")
    if find_emojis(drawer_info["text"]):
        raise AssertionError(f"Emoji in blocking-layers-callout ({locale}): {find_emojis(drawer_info['text'])}")
    if set(drawer_info["layers"]) != {"manual_block", "group_block", "project_hard_cap"}:
        raise AssertionError(f"Unexpected blocking layers ({locale}): {drawer_info['layers']}")
    if locale == "en":
        for expected in (
            "Active Blocking Layers",
            "3 layers",
            "3 blocking layers are active. Lifting one layer alone will keep this user blocked until all layers are resolved.",
            "Manual block",
            "Group block",
            "Project hard cap",
        ):
            if expected not in drawer_info["text"]:
                raise AssertionError(f"Missing EN callout text {expected!r} in {drawer_info['text']!r}")
    else:
        for expected in (
            "활성 차단 사유",
            "3중 차단",
            "현재 3개의 차단이 동시에 적용되어 있습니다. 하나만 해제해도 나머지 차단이 풀리기 전까지 접근이 계속 차단됩니다.",
            "수동 차단",
            "그룹 차단",
            "프로젝트 하드캡",
            "프로젝트 월간 하드캡 도달",
            "그룹 한도 초과",
        ):
            if expected not in drawer_info["text"]:
                raise AssertionError(f"Missing KO callout text {expected!r} in {drawer_info['text']!r}")
        for forbidden_raw in ("Project monthly hard cap reached", "Group quota exceeded", "Manual incident hold"):
            if forbidden_raw in drawer_info["text"]:
                raise AssertionError(f"Untranslated English reason {forbidden_raw!r} in KO drawer: {drawer_info['text']!r}")
    if "secret-proj-1 \u00b7 secret-proj-1" in drawer_info["text"] or "project:secret-proj-1" in drawer_info["text"]:
        raise AssertionError(f"Duplicated or raw project prefix in blocking layers ({locale}): {drawer_info['text']!r}")

    # Close native <dialog> via real CDP Input.dispatchKeyEvent Escape (not a synthetic JS KeyboardEvent).
    has_open_before = cdp.eval_js("Boolean(document.querySelector('dialog[open]'))")
    if not has_open_before:
        raise AssertionError(f"Expected open native <dialog> before Escape ({locale})")
    cdp.call("Input.dispatchKeyEvent", {
        "type": "rawKeyDown",
        "key": "Escape",
        "code": "Escape",
        "windowsVirtualKeyCode": 27,
        "nativeVirtualKeyCode": 27,
    })
    cdp.call("Input.dispatchKeyEvent", {
        "type": "keyUp",
        "key": "Escape",
        "code": "Escape",
        "windowsVirtualKeyCode": 27,
        "nativeVirtualKeyCode": 27,
    })
    closed = _wait_until(cdp, "!document.querySelector('dialog[open]')", timeout=5.0)
    if not closed:
        raise AssertionError(f"Native <dialog> did not close after CDP Escape key ({locale})")
    time.sleep(0.15)
    return drawer_info


def _parse_rgba(css_color: str) -> tuple[float, float, float, float]:
    s = (css_color or "").strip()
    m = re.match(r"rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)", s)
    if m:
        return (float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)) if m.group(4) is not None else 1.0)
    m = re.match(r"color\(\s*srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)(?:\s*/\s*([\d.]+))?\s*\)", s)
    if m:
        return (
            float(m.group(1)) * 255.0,
            float(m.group(2)) * 255.0,
            float(m.group(3)) * 255.0,
            float(m.group(4)) if m.group(4) is not None else 1.0,
        )
    return (0.0, 0.0, 0.0, 0.0)


def _composite(fg: tuple[float, float, float, float], bg: tuple[float, float, float]) -> tuple[float, float, float]:
    a = max(0.0, min(1.0, fg[3]))
    return (fg[0] * a + bg[0] * (1.0 - a), fg[1] * a + bg[1] * (1.0 - a), fg[2] * a + bg[2] * (1.0 - a))


def _wcag_contrast(c1: tuple[float, float, float], c2: tuple[float, float, float]) -> float:
    def _lum(rgb: tuple[float, float, float]) -> float:
        def _chan(v: float) -> float:
            s = v / 255.0
            return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
        return 0.2126 * _chan(rgb[0]) + 0.7152 * _chan(rgb[1]) + 0.0722 * _chan(rgb[2])
    l1, l2 = _lum(c1), _lum(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _verify_blocked_avatar_contrast(cdp: CdpClient, label: str) -> float:
    """Assert blocked-user avatar initials on #/overview achieve WCAG AA >= 4.5:1 contrast."""
    info = cdp.eval_js(
        """(() => {
            const face = document.querySelector('.gv-u.is-blocked .gv-u-face');
            if (!face) return null;
            const fg = window.getComputedStyle(face).color;
            const layers = [];
            for (let el = face; el; el = el.parentElement) {
                layers.push(window.getComputedStyle(el).backgroundColor);
            }
            return { fg, layers, text: (face.innerText || '').trim() };
        })()"""
    )
    if not info:
        raise AssertionError(f"[{label}] No .gv-u.is-blocked .gv-u-face rendered on #/overview")
    # Composite background stack bottom-up from opaque root to face.
    bg = (255.0, 255.0, 255.0)
    for raw in reversed(info["layers"]):
        rgba = _parse_rgba(raw)
        if rgba[3] > 0:
            bg = _composite(rgba, bg)
    fg = _composite(_parse_rgba(info["fg"]), bg)
    ratio = _wcag_contrast(fg, bg)
    if ratio < 4.5:
        raise AssertionError(
            f"[{label}] Blocked avatar initials {info['text']!r} fail WCAG AA contrast: "
            f"{ratio:.2f}:1 (< 4.5:1) fg={info['fg']} effective_bg={bg} layers={info['layers'][:3]}"
        )
    return ratio


def _verify_caps_503_degraded(cdp: CdpClient, harness: _SmokeServerHarness, *, verbose: bool = False) -> list[str]:
    """Verify Caps API HTTP 503 shows actionable error banners (never opaque generic error) on #/wtu & #/chargeback."""
    checked = []
    cache = getattr(harness.app, "cache", None)
    client = getattr(harness.app, "caps_client", None)

    def _clear_all():
        if cache is not None and hasattr(cache, "clear"):
            cache.clear()
        if client is not None and hasattr(client, "invalidate"):
            client.invalidate()

    try:
        for locale, expected_title, forbidden_generic in (
            ("en", "Service temporarily unavailable", "Something went wrong"),
            ("ko", "서비스를 일시적으로 사용할 수 없습니다", "문제가 발생했습니다"),
        ):
            harness.caps_state.faults.clear()
            _clear_all()
            _set_viewport_theme_locale(cdp, harness.base_url, width=1440, height=900,
                                       mobile=False, theme="light", locale=locale)
            for route in ("#/wtu", "#/chargeback"):
                _clear_all()
                harness.caps_state.faults.clear()
                harness.caps_state.fail(503, times=30)
                m = _inspect_page(cdp, route)
                if m["jsErrors"]:
                    raise AssertionError(f"[caps-503 {locale} {route}] uncaught JS errors: {m['jsErrors']}")
                if forbidden_generic in m["innerText"]:
                    raise AssertionError(
                        f"[caps-503 {locale} {route}] opaque generic error rendered instead of actionable banner: {m['innerText'][:400]!r}"
                    )
                if expected_title not in m["innerText"]:
                    raise AssertionError(
                        f"[caps-503 {locale} {route}] missing actionable unavailable copy {expected_title!r} in {m['innerText'][:400]!r}"
                    )
                checked.append(f"{locale}:{route}")
                if verbose:
                    print(f"  PASS [caps-503 {locale}] {route} -> actionable unavailable banner")
    finally:
        harness.caps_state.faults.clear()
        _clear_all()
    return checked


def run_smoke(*, verbose: bool = False) -> dict:
    chrome_bin = find_chrome()
    if not chrome_bin:
        raise RuntimeError("No Chrome or Chromium binary found (set ACP_CHROME_BIN to specify one)")

    harness = _SmokeServerHarness()
    chrome_dir = tempfile.TemporaryDirectory(prefix="acp-chrome-profile-")
    proc = None
    cdp = None
    summary = {
        "checks": 0,
        "profiles": [],
        "drawerVerified": [],
        "contrastChecked": {},
        "caps503Verified": [],
        "viewerChecked": [],
    }
    try:
        debug_port = _free_port()
        proc, ws_url = _launch_chrome(chrome_bin, chrome_dir.name, debug_port)
        cdp = CdpClient(ws_url, timeout=20.0)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Network.enable")
        cdp.call("Log.enable")

        # 1. Admin login and 5-profile x 17-route sweep (1440px, 1024px, 390px; Light & Dark; EN & KO)
        _login_ui(cdp, harness.base_url, ADMIN_EMAIL, ADMIN_PASS)
        profiles = (
            ("desktop-light-en", 1440, 900, False, "light", "en"),
            ("desktop-dark-ko", 1440, 900, False, "dark", "ko"),
            ("tablet-light-en", 1024, 768, False, "light", "en"),
            ("mobile-light-en", 390, 844, True, "light", "en"),
            ("mobile-dark-ko", 390, 844, True, "dark", "ko"),
        )
        for label, w, h, mobile, theme, locale in profiles:
            _set_viewport_theme_locale(cdp, harness.base_url, width=w, height=h,
                                       mobile=mobile, theme=theme, locale=locale)
            for route in ROUTES:
                m = _inspect_page(cdp, route)
                summary["checks"] += 1
                if m["jsErrors"]:
                    raise AssertionError(f"[{label} {route}] uncaught JS errors: {m['jsErrors']}")
                if m["consoleErrors"]:
                    raise AssertionError(f"[{label} {route}] console errors: {m['consoleErrors']}")
                if m["http5xx"]:
                    raise AssertionError(f"[{label} {route}] HTTP 5xx: {m['http5xx']}")
                if m["scrollWidth"] > m["clientWidth"] + 2:
                    raise AssertionError(
                        f"[{label} {route}] horizontal overflow: scrollWidth={m['scrollWidth']} clientWidth={m['clientWidth']}"
                    )
                raw_keys = find_raw_i18n_placeholders(m["innerText"])
                if raw_keys:
                    raise AssertionError(f"[{label} {route}] raw i18n placeholders rendered: {raw_keys}")
                if m["brokenSvgs"]:
                    raise AssertionError(f"[{label} {route}] broken SVG icons: {m['brokenSvgs'][:5]}")
                emojis = find_emojis(m["innerText"])
                if emojis:
                    raise AssertionError(f"[{label} {route}] emoji rendered in DOM: {emojis}")
                if route == "#/overview" and label in ("desktop-light-en", "desktop-dark-ko", "mobile-dark-ko"):
                    ratio = _verify_blocked_avatar_contrast(cdp, label)
                    summary["contrastChecked"][label] = round(ratio, 2)
                for item in (m.get("allKpiLabels") or []):
                    if item["text"] and item["scrollWidth"] > item["clientWidth"] + 2:
                        raise AssertionError(
                            f"[{label} {route}] KPI/stat label clipped: {item}"
                        )
                for item in (m.get("allKpiValues") or []):
                    if item["text"] and item["scrollWidth"] > item["clientWidth"] + 2:
                        raise AssertionError(
                            f"[{label} {route}] KPI/stat value clipped: {item}"
                        )
                if mobile and route == "#/users":
                    kpi_labels = m.get("kpiLabels") or []
                    if len(kpi_labels) < 5:
                        raise AssertionError(f"[{label} {route}] expected 5 KPI labels, got {len(kpi_labels)}")
                    if m.get("kpiCols") != 2:
                        raise AssertionError(
                            f"[{label} {route}] expected 2-column KPI grid on mobile 390px, got {m.get('kpiCols')} columns"
                        )
                    for item in kpi_labels:
                        if item["scrollWidth"] > item["clientWidth"] + 2 or item["whiteSpace"] == "nowrap":
                            raise AssertionError(
                                f"[{label} {route}] mobile KPI label clipped/nowrap: {item}"
                            )
                        if item["width"] < 40 or item["height"] < 12 or not item["text"]:
                            raise AssertionError(
                                f"[{label} {route}] mobile KPI label collapsed: {item}"
                            )
                if verbose:
                    print(f"  PASS [{label}] {route} (svgs={m['svgCount']}, w={m['scrollWidth']}/{m['clientWidth']})")
            summary["profiles"].append(label)
            if label in ("desktop-light-en", "desktop-dark-ko"):
                _verify_blocking_layers_drawer(cdp, locale=locale)
                summary["drawerVerified"].append(locale)
                if verbose:
                    print(f"  PASS [{label}] Active Blocking Layers drawer + CDP Escape verified ({locale})")

        # 2. Caps API HTTP 503 degraded-state UX check on #/wtu & #/chargeback (EN & KO)
        summary["caps503Verified"] = _verify_caps_503_degraded(cdp, harness, verbose=verbose)

        # 3. Viewer login & DOM leak check across ALL 17 routes (0 JS errors, 0 raw .gserviceaccount.com in DOM)
        _login_ui(cdp, harness.base_url, VIEWER_EMAIL, VIEWER_PASS)
        _set_viewport_theme_locale(cdp, harness.base_url, width=1440, height=900,
                                   mobile=False, theme="light", locale="en")
        for route in VIEWER_ROUTES:
            m = _inspect_page(cdp, route)
            summary["checks"] += 1
            if m["jsErrors"]:
                raise AssertionError(f"[viewer {route}] uncaught JS errors: {m['jsErrors']}")
            if m["consoleErrors"]:
                raise AssertionError(f"[viewer {route}] console errors: {m['consoleErrors']}")
            if m["http5xx"]:
                raise AssertionError(f"[viewer {route}] HTTP 5xx: {m['http5xx']}")
            raw_sas = has_raw_sa_email(m["innerText"]) + has_raw_sa_email(m["innerHTML"])
            if raw_sas:
                raise AssertionError(f"[viewer {route}] raw service account email leaked in DOM: {raw_sas[:5]}")
            if "secret-proj-1.iam.gserviceaccount.com" in m["innerHTML"]:
                raise AssertionError(f"[viewer {route}] raw SA project leaked in DOM")
            if route in ("#/overview", "#/project-caps", "#/wtu", "#/settings"):
                if ".gserviceaccount.com" in m["innerText"]:
                    raise AssertionError(f"[viewer {route}] unexpected .gserviceaccount.com string in DOM")
            summary["viewerChecked"].append(route)
            if verbose:
                print(f"  PASS [viewer] {route} (0 JS errors, 0 SA leaks)")
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # pylint: disable=broad-except
                proc.kill()
        chrome_dir.cleanup()
        harness.close()
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Headless Chrome CDP UI smoke harness for AI Control Plane")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print per-route check output")
    args = parser.parse_args(argv)
    t0 = time.monotonic()
    summary = run_smoke(verbose=args.verbose)
    elapsed = time.monotonic() - t0
    print(
        f"UI SMOKE PASS: {summary['checks']} route checks across {len(summary['profiles'])} profiles "
        f"+ blocking-layers drawer & CDP Escape ({','.join(summary['drawerVerified'])}) "
        f"+ avatar contrast ({summary['contrastChecked']}) "
        f"+ caps-503 ({len(summary['caps503Verified'])}) "
        f"+ viewer RBAC ({len(summary['viewerChecked'])} routes) in {elapsed:.1f}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
