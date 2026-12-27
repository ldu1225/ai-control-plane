"""CMZ regression tests for AI Control Plane UI, CSS, i18n, Terraform, scripts, CI, Dockerfile, and Day-2 docs.

Supports ACP_TEST_ROOT=<path> so every test can also be executed against an unmodified checkout under /tmp
to prove the test fails before the fix and passes after.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

import yaml

_UNIT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _UNIT_DIR not in sys.path:
    sys.path.insert(0, _UNIT_DIR)
import support  # noqa: E402, F401  (puts src/ on sys.path)

REPO_ROOT = pathlib.Path(os.environ.get("ACP_TEST_ROOT") or pathlib.Path(__file__).resolve().parents[2]).resolve()
EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\U00002600-\U000026FF\U00002702-\U00002712\U00002714-\U000027BF\U0000FE0F]"
)


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _write_exe(path: pathlib.Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IRWXU)


def _extract_ko_keys() -> set[str]:
    ko = _read("src/web/assets/js/i18n/ko.js")
    out = set()
    for m in re.finditer(r'^\s*(["\'])((?:\\.|(?!\1)[^\n])*)\1\s*:', ko, re.MULTILINE):
        out.add(re.sub(r'\\([\'\"\\])', r"\1", m.group(2)))
    return out


class CmzAcpUiInfraDocsTest(unittest.TestCase):
    def test_L5_01_dark_mode_blocked_avatar_opaque_surface_mix(self):
        css = _read("src/web/assets/css/app.css")
        m = re.search(r"\.gv-u\.is-blocked\s+\.gv-u-face\s*\{([^}]+)\}", css)
        self.assertIsNotNone(m, "Missing .gv-u.is-blocked .gv-u-face rule")
        body = m.group(1)
        self.assertNotIn("var(--danger-bg)", body)
        self.assertIn("color-mix(", body)
        self.assertIn("var(--surface)", body)

    def test_L5_02_mobile_390px_card_actions_and_armor_wrap(self):
        css = _read("src/web/assets/css/app.css")
        armor = _read("src/web/assets/js/pages/armor.js")
        self.assertRegex(css, r"@media\s*\(max-width:\s*760px\)[^{]*\{[\s\S]*?\.card-header\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertRegex(css, r"@media\s*\(max-width:\s*760px\)[^{]*\{[\s\S]*?\.card-actions\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertIn("actions: h('div', { class: 'row wrap' }, originToggle, verdictToggle)", armor)

    def test_L5_03_components_unavailable_and_caps_not_configured_error_copy(self):
        comp = _read("src/web/assets/js/core/components.js")
        msgs = _read("src/web/assets/js/core/messages.js")
        ko_keys = _extract_ko_keys()
        self.assertRegex(comp, r"\bunavailable\s*:\s*\[")
        self.assertRegex(comp, r"\bcaps_api_not_configured\s*:\s*\[")
        m = re.search(r"const SHOW_SERVER_DETAIL = new Set\(\[([^\]]+)\]\)", comp)
        self.assertIsNotNone(m)
        self.assertIn("'unavailable'", m.group(1))
        self.assertIn("'caps_api_not_configured'", m.group(1))
        self.assertIn("The Caps API received too many requests. Try again in {a} seconds.", msgs)
        for key in (
            "Service temporarily unavailable",
            "A required backend service is temporarily unavailable. Check Data source health and retry shortly.",
            "Caps API not configured",
            "The Caps API is temporarily unavailable. Try again later.",
            "The Caps API received too many requests. Try again in {a} seconds.",
        ):
            self.assertIn(key, ko_keys, f"Missing ko.js entry for L5-03: {key}")

    def test_L5_07_blocking_layers_localized_and_deduplicates_project_source(self):
        shared = _read("src/web/assets/js/pages/_shared.js")
        msgs = _read("src/web/assets/js/core/messages.js")
        ko_keys = _extract_ko_keys()
        fn = shared.split("export function blockingLayersCallout(", 1)[1].split("\nexport function ", 1)[0]
        self.assertIn("serverText(item.reason)", fn)
        self.assertIn("Group: {name}", fn)
        self.assertIn("Project: {id}", fn)
        self.assertIn("extraProjects", fn)
        self.assertIn("Project hard cap enforced on {a} ({b})", msgs)
        for key in ("Project monthly hard cap reached", "Group quota exceeded", "Project hard cap enforced on {a}"):
            self.assertIn(key, ko_keys, f"Missing ko.js entry for L5-07: {key}")

    def test_L5_08_project_spend_caps_i18n_and_backend_error_translations(self):
        agy = _read("src/web/assets/js/pages/antigravity.js")
        ko_keys = _extract_ko_keys()
        self.assertIn("t(PROJECT_CAP_SERVICE_META[key].label)", agy)
        self.assertIn("t(meta.label)", agy)
        self.assertIn("t('Enterprise Plus')", agy)
        self.assertIn("t('Enterprise Standard')", agy)
        for key in (
            "Gemini Platform (Vertex AI)",
            "Enterprise Plus",
            "Enterprise Standard",
            "You cannot remove your own administrator role.",
            "The built-in 'admin' account cannot be deleted. You can change its password instead.",
            "Too many failed sign-in attempts. Please retry later.",
            "Enter a webhook URL before sending a test message.",
            "This change would remove your own administrator access.",
        ):
            self.assertIn(key, ko_keys, f"Missing ko.js entry for L5-08: {key}")

    def test_L5_09_css_tokens_chart_strokes_and_dark_mode_telemetry_icons(self):
        app_css = _read("src/web/assets/css/app.css")
        login_css = _read("src/web/assets/css/login.css")
        charts = _read("src/web/assets/js/core/charts.js")
        self.assertNotIn("var(--text-1)", app_css)
        self.assertNotIn("var(--font-mono", login_css)
        self.assertIn("var(--mono", login_css)
        self.assertNotIn("stroke: '#fff'", charts)
        self.assertIn("paint(marker, 'stroke', 'var(--surface)')", charts)
        self.assertIn("paint(c, 'stroke', 'var(--surface)')", charts)
        self.assertIn(".src-ai .src-icon { background: var(--violet-bg); color: var(--violet); }", app_css)
        self.assertIn(".src-security .src-icon { background: var(--danger-bg); color: var(--danger); }", app_css)
        self.assertIn(".src-operations .src-icon { background: var(--info-bg); color: var(--info); }", app_css)

    def test_L2_11_L5_14_zero_legacy_models_in_web_ui_and_readmes(self):
        legacy_re = re.compile(r"gemini-(?:3\.8|3\.5|2\.5)")
        for rel in (
            "src/web/assets/js/pages/gemini_features.js",
            "src/web/assets/js/pages/gemini_devtools.js",
            "src/web/assets/js/pages/settings.js",
            "README.md",
            "README.en.md",
        ):
            src = _read(rel)
            self.assertIsNone(legacy_re.search(src), f"Legacy model string found in {rel}")
        self.assertIn("gemini-helium", _read("src/web/assets/js/pages/gemini_features.js"))
        self.assertIn("gemini-helium", _read("src/web/assets/js/pages/gemini_devtools.js"))
        self.assertIn("my-tuned-model=gemini-helium", _read("src/web/assets/js/pages/settings.js"))

    def test_L5_10_smoke_chrome_covers_17_routes_cdp_escape_503_and_contrast(self):
        smoke = _read("tests/ui/smoke_chrome.py")
        for route in (
            "#/overview", "#/gemini-enterprise", "#/notebooklm", "#/gateway", "#/registry", "#/deployments",
            "#/model-armor", "#/models", "#/finops", "#/chargeback", "#/users", "#/antigravity",
            "#/project-caps", "#/wtu", "#/extensions", "#/analyst", "#/settings",
        ):
            self.assertIn(f'"{route}"', smoke, f"Missing route {route} in smoke_chrome.py")
        self.assertIn("VIEWER_ROUTES = ROUTES", smoke)
        self.assertIn("1024", smoke)
        self.assertIn("mobile-light-en", smoke)
        self.assertIn("mobile-dark-ko", smoke)
        self.assertIn("Input.dispatchKeyEvent", smoke)
        self.assertNotIn("new KeyboardEvent('keydown', { key: 'Escape'", smoke)
        self.assertIn("_verify_caps_503_degraded", smoke)
        self.assertIn("_verify_blocked_avatar_contrast", smoke)

    def test_L3_04_terraform_wires_public_base_url(self):
        tf = _read("terraform/main.tf")
        deploy = _read("scripts/deploy.sh")
        self.assertIn("PUBLIC_BASE_URL = local.public_base_url", tf)
        self.assertNotIn('PUBLIC_BASE_URL = var.public_base_url != "" ? local.public_base_url : ""', tf)
        self.assertIn("--public-base-url", deploy)
        self.assertIn('[[ -n "$PUBLIC_BASE_URL" ]] && IAP_ENV+="##PUBLIC_BASE_URL=${PUBLIC_BASE_URL}"', deploy)

        # Verify deploy.sh warns clearly when internal-and-cloud-load-balancing has no PUBLIC_BASE_URL,
        # and forwards PUBLIC_BASE_URL in --access-mode iap when provided.
        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{"bindings":[]}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) echo "[]" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "storage buckets describe"*) exit 0 ;;
                      "billing projects describe"*) echo "true" ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(bindir / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                       CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false")
            res_warn = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                    "--project", "demo-hub",
                    "--caps-api-url", "https://caps.example.net",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--ingress", "internal-and-cloud-load-balancing",
                    "--dry-run",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_warn.returncode, 0, msg=(res_warn.stdout[-1000:], res_warn.stderr[-1000:]))
            self.assertIn("--public-base-url", res_warn.stderr)
            self.assertIn("ALLOWED_OAUTH_HOSTS", res_warn.stderr)

            res_iap = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                    "--project", "demo-hub",
                    "--caps-api-url", "https://caps.example.net",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--access-mode", "iap",
                    "--public-base-url", "https://ai-cp.example.com",
                    "--dry-run",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_iap.returncode, 0, msg=(res_iap.stdout[-1000:], res_iap.stderr[-1000:]))
            self.assertIn("PUBLIC_BASE_URL=https://ai-cp.example.com", res_iap.stdout + res_iap.stderr)

    def test_L4_01_cmek_kms_env_vars_wired_in_terraform_and_deploy(self):
        tf = _read("terraform/main.tf")
        variables = _read("terraform/variables.tf")
        deploy = _read("scripts/deploy.sh")
        self.assertIn('variable "bigquery_kms_key_name"', variables)
        self.assertIn("KMS_KEY                    = var.kms_key_name", tf)
        self.assertIn("BIGQUERY_KMS_KEY           = local.bigquery_kms_key", tf)
        self.assertIn("TELEMETRY_DATASET_LOCATION = local.effective_dataset_location", tf)
        self.assertIn("DATASET_LOCATION           = local.effective_dataset_location", tf)
        self.assertIn('add_env KMS_KEY "${REGION_KMS_KEY-}"', deploy)
        self.assertIn('add_env BIGQUERY_KMS_KEY "$_bq_kms_val"', deploy)
        self.assertIn('add_env DATASET_LOCATION "$DATASET_LOCATION"', deploy)
        # G2I-01: iap_public_keys_json must NOT be sensitive (breaks dynamic env for_each on apply)
        m_var = re.search(r'variable\s+"iap_public_keys_json"\s*\{([^}]+)\}', variables)
        self.assertIsNotNone(m_var)
        self.assertNotIn("sensitive", m_var.group(1))
        # G2I-03 / R2-01: BigQuery default service account data source + CMEK grant with depends_on + location match guard
        self.assertIn('data "google_bigquery_default_service_account" "bq_cmek"', tf)
        self.assertIn('resource "google_kms_crypto_key_iam_member" "cmek_bigquery"', tf)
        self.assertIn("data.google_bigquery_default_service_account.bq_cmek[0].email", tf)
        self.assertNotIn("bq-${data.google_project.this.number}@bigquery-encryption", tf)
        self.assertIn("google_kms_crypto_key_iam_member.cmek_bigquery", tf)
        self.assertIn("lower(local.kms_key_location) == local.effective_dataset_kms_loc", tf)
        # G2-07: TRUST_PROXY_HOPS=2 behind Cloud Load Balancer ingress
        self.assertIn('TRUST_PROXY_HOPS           = local.effective_trust_proxy_hops', tf)
        self.assertIn('add_env TRUST_PROXY_HOPS "2"', deploy)
        # G2I-01 CI mock-provider terraform test file + workflow wiring
        self.assertTrue((REPO_ROOT / "terraform" / "tests" / "deploy_matrix.tftest.hcl").is_file())
        self.assertIn("terraform -chdir=terraform test", _read(".github/workflows/tests.yml"))

    def test_L4_02_discover_existing_inherits_cmek_and_ingress_and_maint_uses_run_url(self):
        deploy = _read("scripts/deploy.sh")
        self.assertIn('MAINT_URL="${RUN_URL}/api/v1/system/maintenance"', deploy)
        self.assertIn('--oidc-token-audience="${BASE_URL}"', deploy)

        kms_key = "projects/demo-hub/locations/asia-northeast3/keyRings/r/cryptoKeys/k1"
        bq_key = "projects/demo-hub/locations/us/keyRings/r/cryptoKeys/bq1"
        svc_json = [{
            "metadata": {
                "name": "ai-control-plane",
                "labels": {"cloud.googleapis.com/location": "asia-northeast3"},
                "annotations": {"run.googleapis.com/ingress": "internal-and-cloud-load-balancing"},
            },
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "run.googleapis.com/encryption-key": kms_key,
                        }
                    },
                    "spec": {
                        "serviceAccountName": "ai-control-plane-sa@demo-hub.iam.gserviceaccount.com",
                        "containers": [{
                            "env": [
                                {"name": "KMS_KEY", "value": kms_key},
                                {"name": "BIGQUERY_KMS_KEY", "value": bq_key},
                                {"name": "DATASET_LOCATION", "value": "asia-northeast3"},
                            ]
                        }],
                    },
                }
            },
        }]
        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                f"#!/usr/bin/env python3\nimport json\nprint(json.dumps({svc_json!r}))\n",
            )
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin")
            res = subprocess.run(
                ["bash", "-c", f'source "{REPO_ROOT}/scripts/lib/common.sh"; acp_discover_existing demo-hub ai-control-plane ""'],
                env=env, capture_output=True, text=True, check=False,
            )
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.splitlines()
        self.assertIn(f"MAP\tKMS_KEY\t{kms_key}", lines)
        self.assertIn(f"MAP\tDATASET_KMS_KEY\t{bq_key}", lines)
        self.assertIn("MAP\tINGRESS\tinternal-and-cloud-load-balancing", lines)
        self.assertFalse(any(l.startswith("EXTRA_ENV\tKMS_KEY") for l in lines), lines)
        self.assertFalse(any(l.startswith("EXTRA_ENV\tBIGQUERY_KMS_KEY") for l in lines), lines)

    def test_L4_03_deploy_and_install_all_support_internal_ingress_iap_audiences_and_enterprise_flags(self):
        deploy = _read("scripts/deploy.sh")
        self.assertIn("--skip-caps-probe", deploy)
        self.assertIn("CAPS_INTERNAL_UNREACHABLE", deploy)

        kms_key = "projects/demo-hub/locations/asia-northeast3/keyRings/r/cryptoKeys/k1"
        ds_key = "projects/demo-hub/locations/us/keyRings/r/cryptoKeys/bq1"
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            trace = root / "trace.log"
            fake_caps = root / "caps-api"
            fake_bin = root / "bin"
            _write_exe(fake_caps / "scripts" / "install.sh", f'#!/usr/bin/env bash\necho "CAPS $*" >> "{trace}"\n')
            # Stub install_all.sh against a temp copy of REPO_ROOT scripts/ so we intercept deploy.sh cleanly
            fake_repo = root / "acp"
            (fake_repo / "scripts").mkdir(parents=True)
            _write_exe(fake_repo / "scripts" / "install_all.sh", _read("scripts/install_all.sh"))
            _write_exe(
                fake_repo / "scripts" / "deploy.sh",
                f"""#!/usr/bin/env bash
readonly CAPS_UPGRADE_TAG="v1.11.1"
readonly CAPS_UPGRADE_COMMIT="650f807cd53a85f69842824c23af00ac08137656"
echo "ACP $*" >> "{trace}"
""",
            )
            _write_exe(
                fake_bin / "gcloud",
                f"""#!/usr/bin/env bash
echo "GCLOUD $*" >> "{trace}"
if [[ "$*" == *"print-identity-token"* ]]; then
  echo "stub-aud-token"
elif [[ "$*" == *"run services describe"* && "$*" == *"status.url"* ]]; then
  if [[ "$*" == *"gcp-ai-usage-caps-api"* ]]; then
    echo "https://caps-internal.example.net"
  else
    echo "https://acp-internal.example.net"
  fi
elif [[ "$*" == *"run services describe"* && "$*" == *"ingress"* ]]; then
  if [[ "$*" == *"gcp-ai-usage-caps-api"* ]]; then
    printf 'internal\\t\\t\\n'
  else
    printf 'internal-and-cloud-load-balancing\\ttrue\\ttrue\\n'
  fi
fi
""",
            )
            # Simulate 404 (internal ingress) on Caps API and 302 (IAP redirect) on ACP!
            _write_exe(
                fake_bin / "curl",
                """#!/usr/bin/env bash
for a in "$@"; do
  if [[ "$a" == *"caps-internal"* ]]; then printf '404'; exit 0; fi
  if [[ "$a" == *"acp-internal"* ]]; then printf '302'; exit 0; fi
done
printf '200'
""",
            )
            env = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                INSTALL_ALL_HEALTH_ATTEMPTS="1",
                INSTALL_ALL_HEALTH_DELAY="0",
            )
            proc = subprocess.run(
                [
                    "bash", str(fake_repo / "scripts" / "install_all.sh"),
                    "--project", "demo-hub",
                    "--region", "asia-northeast3",
                    "--caps-api-dir", str(fake_caps),
                    "--kms-key", kms_key,
                    "--dataset-kms-key", ds_key,
                    "--vpc-network", "corp-vpc",
                    "--vpc-subnet", "corp-sub",
                    "--vpc-egress", "all-traffic",
                    "--ingress", "internal-and-cloud-load-balancing",
                    "--worker-pool", "projects/demo-hub/locations/asia-northeast3/workerPools/wp1",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--oauth-client-json", "/tmp/oauth.json",
                    "--invoker-members", "serviceAccount:caller@demo-hub.iam.gserviceaccount.com",
                    "--scope-type", "folder",
                    "--scope-ids", "123456",
                    "--skip-caps-probe",
                    "--access-mode", "iap",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=(proc.stdout, proc.stderr))
            lines = trace.read_text(encoding="utf-8").splitlines()
        caps_line = next(l for l in lines if l.startswith("CAPS "))
        acp_line = next(l for l in lines if l.startswith("ACP "))
        for flag in (f"--kms-key {kms_key}", f"--dataset-kms-key {ds_key}", "--vpc-network corp-vpc",
                     "--vpc-subnet corp-sub", "--vpc-egress all-traffic",
                     "--worker-pool projects/demo-hub/locations/asia-northeast3/workerPools/wp1",
                     "--invoker-members serviceAccount:caller@demo-hub.iam.gserviceaccount.com",
                     "--scope-type folder", "--scope-ids 123456"):
            self.assertIn(flag, caps_line)
        self.assertNotIn("--ingress", caps_line)
        for flag in (f"--kms-key {kms_key}", f"--dataset-kms-key {ds_key}", "--vpc-network corp-vpc",
                     "--vpc-subnet corp-sub", "--vpc-egress all-traffic",
                     "--ingress internal-and-cloud-load-balancing",
                     "--worker-pool projects/demo-hub/locations/asia-northeast3/workerPools/wp1",
                     "--image asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                     "--oauth-client-json /tmp/oauth.json", "--skip-caps-probe"):
            self.assertIn(flag, acp_line)
        # Verify --audiences is wired into install_all.sh print-identity-token
        self.assertIn('print-identity-token --audiences="${aud}"', _read("scripts/install_all.sh"))

    def test_L4_04_orgpol_locations_restricted_blocks_global_build_and_pins_ai_location(self):
        deploy = _read("scripts/deploy.sh")
        self.assertIn('"${ORGPOL_LOCATIONS_RESTRICTED-0}" != "1"', deploy)

        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(bindir / "gcloud", "#!/usr/bin/env bash\necho fake-token\n")
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin")
            res = subprocess.run(
                [
                    "bash", "-c",
                    f'source "{REPO_ROOT}/scripts/lib/common.sh"; ORGPOL_LOCATIONS_RESTRICTED=1 DRY_RUN=1 '
                    'auto_detect_ai_locations demo-hub asia-northeast3',
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "asia-northeast3|asia-northeast3")

            # Also verify non-dry-run path with no external network never picks global/us-central1 when restricted.
            res2 = subprocess.run(
                [
                    "bash", "-c",
                    f'source "{REPO_ROOT}/scripts/lib/common.sh"; ORGPOL_LOCATIONS_RESTRICTED=1 DRY_RUN=0 '
                    'auto_detect_ai_locations demo-hub asia-northeast3',
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(res2.stdout.strip(), "asia-northeast3|asia-northeast3")

    def test_L4_14_terraform_supports_acp_self_protection_registration(self):
        tf = _read("terraform/main.tf")
        variables = _read("terraform/variables.tf")
        self.assertIn('variable "caps_api_register_self_protection"', variables)
        self.assertIn('resource "terraform_data" "caps_self_protection"', tf)
        self.assertIn("/v1/caps/protected-service-accounts/", tf)
        self.assertIn('output "caps_api_protected_service_account"', tf)

    def test_L2_07_L5_13_deploy_reset_admin_password_and_day2_runbooks(self):
        deploy = _read("scripts/deploy.sh")
        install = _read("scripts/install.sh")
        self.assertIn("--reset-admin-password", deploy)
        self.assertIn("acp-reset-", deploy)
        self.assertIn("--reset-admin-password", install)

        # Dry-run execution with --reset-admin-password prints break-glass rotation plan.
        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{"bindings":[]}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) echo "[]" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "storage buckets describe"*) exit 0 ;;
                      "billing projects describe"*) echo "true" ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(bindir / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                       CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false")
            res = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                    "--project", "demo-hub",
                    "--caps-api-url", "https://caps.example.net",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--reset-admin-password",
                    "--dry-run",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, msg=(res.stdout[-1200:], res.stderr[-1200:]))
            self.assertIn("acp-reset-", res.stdout)

        # README Day-2 runbooks (Break-Glass + Cloud Monitoring SLO) with zero emojis, /health uptime check (G2I-10),
        # non-destructive ADMIN_EMAILS append (G2I-11), IAP limitation (G2I-09), and CHANGELOG dataset format wording (#331).
        for rel, heading_bg, heading_slo in (
            ("README.md", "### 14.6 비상 관리자 잠금 해제 (Break-Glass Admin Lockout Recovery)", "### 14.7 Cloud Monitoring SLO 및 알림 기준"),
            ("README.en.md", "### 14.6 Break-Glass Admin Lockout Recovery", "### 14.7 Cloud Monitoring SLO & Alerting"),
        ):
            doc = _read(rel)
            self.assertIn(heading_bg, doc, rel)
            self.assertIn(heading_slo, doc, rel)
            self.assertIn("--reset-admin-password", doc, rel)
            self.assertIn("acp-reset-", doc, rel)
            self.assertIn("run.googleapis.com/request_count", doc, rel)
            self.assertIn("CURRENT_ADMINS", doc, rel)
            self.assertIn('if [ -n "$CURRENT_ADMINS" ]; then', doc, rel)
            self.assertNotIn("exit 1", doc.split(heading_bg, 1)[1].split(heading_slo, 1)[0], rel)
            self.assertIn("^##^ADMIN_EMAILS=", doc, rel)
            self.assertIn("control-plane/aux/rs_", doc, rel)
            self.assertIn("GET /health`", doc, rel)
            self.assertNotIn("GET /healthz`", doc, rel)
            # R2-06: explicitly warn that Cloud Run reserves /healthz AND /readyz (paths ending in 'z')
            self.assertIn("/readyz", doc, rel)
            self.assertRegex(doc, r"(/healthz.*\/readyz|끝나는 경로.*\/readyz|paths ending in `z`.*\/readyz)")
            # R2-02: extract the documented --format expression from section 14.6 and verify it against real gcloud resource_printer
            sec_146 = doc.split(heading_bg, 1)[1].split(heading_slo, 1)[0]
            m_fmt = re.search(r'--format="(value\([^"]+\))"', sec_146)
            self.assertIsNotNone(m_fmt, f"Missing documented gcloud --format in {rel}")
            fmt_expr = m_fmt.group(1)
            self.assertIn("extract('value').flatten()", fmt_expr)
            sdk_lib = "/usr/lib/google-cloud-sdk/lib"
            if os.path.isdir(sdk_lib):
                probe = subprocess.run(
                    [
                        "python3", "-c",
                        "import io, sys; "
                        f"sys.path.insert(0, {os.path.join(sdk_lib, 'third_party')!r}); "
                        f"sys.path.insert(0, {sdk_lib!r}); "
                        "from googlecloudsdk.core.resource import resource_printer; "
                        "svc={'spec':{'template':{'spec':{'containers':[{'env':["
                        "{'name':'OTHER_ADMIN_EMAILS','value':'wrong@example.org'},"
                        "{'name':'ADMIN_EMAILS','value':'a@example.org,b@example.org'}"
                        "]}]}}}}; "
                        "buf=io.StringIO(); "
                        "resource_printer.Print([svc], sys.argv[1], out=buf); "
                        "print(buf.getvalue().strip())",
                        fmt_expr,
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(probe.returncode, 0, msg=(rel, fmt_expr, probe.stdout, probe.stderr))
                self.assertEqual(probe.stdout.strip(), "a@example.org,b@example.org", msg=(rel, fmt_expr))
            self.assertFalse(EMOJI_RE.search(doc), f"Emoji found in {rel}")
        changelog = _read("CHANGELOG.md")
        self.assertNotIn("golden eval `698/698 PASS`", changelog)
        self.assertNotIn("AI Analyst eval `698/698 PASS`", changelog)

    def test_L2_08_gcs_versioning_200_30d_and_preexisting_bucket_lifecycle(self):
        # G2I-05: derive expected route-snapshot prefix directly from AuxDocStore(GcsStore)!
        from controlplane.settings_store import AuxDocStore, GcsStore  # pylint: disable=import-outside-toplevel
        sample_obj = AuxDocStore(GcsStore(None, "demo-b", "control-plane/settings.json", lambda: ""))._store("rs_probe").obj
        expected_prefix = sample_obj.rsplit("rs_", 1)[0] + "rs_"
        self.assertEqual(expected_prefix, "control-plane/aux/rs_")

        tf = _read("terraform/main.tf")
        deploy = _read("scripts/deploy.sh")
        self.assertIn("num_newer_versions = 200", tf)
        self.assertIn("age                = 30", tf)
        self.assertIn(f'matches_prefix = ["{expected_prefix}"]', tf)
        self.assertIn('"numNewerVersions":200,"age":30,"isLive":false', deploy)
        self.assertIn(f'"age":2,"matchesPrefix":["{expected_prefix}"]', deploy)

        # Execute deploy.sh --dry-run when settings bucket ALREADY exists -> must STILL apply versioning & lifecycle!
        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{"bindings":[]}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) echo "[]" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "storage buckets describe"*) exit 0 ;;
                      "billing projects describe"*) echo "true" ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(bindir / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                       CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false")
            res = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                    "--project", "demo-hub",
                    "--caps-api-url", "https://caps.example.net",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--dry-run",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, msg=(res.stdout[-1200:], res.stderr[-1200:]))
            combined = res.stdout + "\n" + res.stderr
            self.assertIn("storage buckets update gs://demo-hub-ai-control-plane-settings --versioning", combined)
            self.assertIn("200-version/30-day noncurrent + 2-day control-plane/aux/rs_ lifecycle rules", combined)

        # Real-mode pre-existing bucket with customer-defined lifecycle rule MUST merge (never overwrite)!
        customer_rule = {"action": {"type": "SetStorageClass", "storageClass": "NEARLINE"}, "condition": {"age": 90}}
        legacy_acp_rule = {"action": {"type": "Delete"}, "condition": {"numNewerVersions": 50, "isLive": False}}
        existing_meta = {"lifecycle_config": {"rule": [customer_rule, legacy_acp_rule]}}
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bindir = root / "bin"
            captured_lc = root / "captured_lifecycle.json"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent(f"""\
                    #!/usr/bin/env bash
                    for a in "$@"; do
                      if [[ "$a" == --lifecycle-file=* ]]; then
                        cp "${{a#--lifecycle-file=}}" "{captured_lc}"
                      fi
                    done
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{{"bindings":[]}}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) echo "[]" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "billing projects describe"*) echo "true" ;;
                      "secrets versions list"*) echo "1" ;;
                      "secrets versions access"*) printf 'gcp%s\\n' 'ai_stubkey_1234567890' ;;
                      "storage buckets describe"*"--format=json"*) printf '%s\\n' '{json.dumps(existing_meta)}' ;;
                      "storage buckets describe"*) exit 0 ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(
                bindir / "curl",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    out_file=""
                    prev=""
                    for a in "$@"; do
                      if [[ "$prev" == "-o" ]]; then out_file="$a"; fi
                      prev="$a"
                    done
                    if [[ -n "$out_file" ]]; then printf '{"status":"ok"}' > "$out_file"; fi
                    printf '200'
                """),
            )
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                       CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false",
                       AGENT_ENGINE_REGIONS="asia-northeast3", AI_LOCATION="global")
            res_real = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                    "--project", "demo-hub",
                    "--caps-api-url", "https://caps.example.net",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--org-name", "DemoOrg",
                    "--ge-locations", "global",
                    "--access-mode", "password",
                    "--no-data-access-logs",
                    "--no-log-prompts",
                    "--no-maintenance-schedule",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_real.returncode, 0, msg=(res_real.stdout[-1200:], res_real.stderr[-1200:]))
            self.assertTrue(captured_lc.is_file(), "Expected merged --lifecycle-file to be applied")
            merged = json.loads(captured_lc.read_text(encoding="utf-8"))
            rules = merged["rule"]
            self.assertIn(customer_rule, rules, f"Customer lifecycle rule was overwritten: {rules}")
            self.assertNotIn(legacy_acp_rule, rules, f"Legacy 50-version rule should have upgraded: {rules}")
            self.assertIn({"action": {"type": "Delete"}, "condition": {"numNewerVersions": 200, "age": 30, "isLive": False}}, rules)
            self.assertIn({"action": {"type": "Delete"}, "condition": {"age": 2, "matchesPrefix": ["control-plane/aux/rs_"]}}, rules)

            # G2I-06 / R2-05: Customer custom Delete rules (with OR without a prefix) MUST NEVER be shortened!
            for label_case, custom_nc_rule, expect_rs_added in (
                ("age_365_noncurrent", {"action": {"type": "Delete"}, "condition": {"age": 365, "isLive": False}}, True),
                ("days_since_noncurrent_365", {"action": {"type": "Delete"}, "condition": {"daysSinceNoncurrentTime": 365}}, True),
                ("num_newer_1000", {"action": {"type": "Delete"}, "condition": {"numNewerVersions": 1000}}, True),
                ("noncurrent_before", {"action": {"type": "Delete"}, "condition": {"noncurrentTimeBefore": "2027-01-01"}}, True),
                ("200v_2555d", {"action": {"type": "Delete"}, "condition": {"numNewerVersions": 200, "age": 2555, "isLive": False}}, True),
                ("prefix_control_plane_400d", {"action": {"type": "Delete"}, "condition": {"age": 400, "matchesPrefix": ["control-plane/"]}}, False),
                ("prefix_other_team_90d", {"action": {"type": "Delete"}, "condition": {"age": 90, "matchesPrefix": ["other-team/"]}}, True),
            ):
                with self.subTest(customer_retention=label_case):
                    if captured_lc.exists():
                        captured_lc.unlink()
                    custom_nc_meta = {"lifecycle_config": {"rule": [customer_rule, custom_nc_rule]}}
                    _write_exe(
                        bindir / "gcloud",
                        textwrap.dedent(f"""\
                            #!/usr/bin/env bash
                            for a in "$@"; do
                              if [[ "$a" == --lifecycle-file=* ]]; then
                                cp "${{a#--lifecycle-file=}}" "{captured_lc}"
                              fi
                            done
                            case "$*" in
                              "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                              "config get-value project"*) echo "demo-hub" ;;
                              "projects describe"*"projectNumber"*) echo "123456789012" ;;
                              "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                              "projects get-iam-policy"*) echo '{{"bindings":[]}}' ;;
                              "run regions list"*) echo "asia-northeast3" ;;
                              "run services list"*) echo "[]" ;;
                              "logging sinks list"*) echo "[]" ;;
                              "billing projects describe"*) echo "true" ;;
                              "secrets versions list"*) echo "1" ;;
                              "secrets versions access"*) printf 'gcp%s\\n' 'ai_stubkey_1234567890' ;;
                              "storage buckets describe"*"--format=json"*) printf '%s\\n' '{json.dumps(custom_nc_meta)}' ;;
                              "storage buckets describe"*) exit 0 ;;
                              *) exit 0 ;;
                            esac
                        """),
                    )
                    res_custom_nc = subprocess.run(
                        [
                            "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                            "--project", "demo-hub",
                            "--caps-api-url", "https://caps.example.net",
                            "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                            "--org-name", "DemoOrg",
                            "--ge-locations", "global",
                            "--access-mode", "password",
                            "--no-data-access-logs",
                            "--no-log-prompts",
                            "--no-maintenance-schedule",
                        ],
                        env=env, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(res_custom_nc.returncode, 0, msg=(res_custom_nc.stdout[-1200:], res_custom_nc.stderr[-1200:]))
                    self.assertTrue(captured_lc.is_file())
                    nc_rules = json.loads(captured_lc.read_text(encoding="utf-8"))["rule"]
                    self.assertIn(custom_nc_rule, nc_rules, f"{label_case}: customer rule dropped: {nc_rules}")
                    self.assertNotIn({"action": {"type": "Delete"}, "condition": {"numNewerVersions": 200, "age": 30, "isLive": False}}, nc_rules)
                    rs_rule = {"action": {"type": "Delete"}, "condition": {"age": 2, "matchesPrefix": ["control-plane/aux/rs_"]}}
                    if expect_rs_added:
                        self.assertIn(rs_rule, nc_rules)
                        self.assertIn("preserving customer noncurrent retention untouched", res_custom_nc.stderr)
                    else:
                        self.assertNotIn(rs_rule, nc_rules, f"{label_case}: shorter 2d rule must NOT overlap control-plane/ 400d rule")
                        self.assertIn("preserving customer retention untouched without adding shorter ACP Delete rules", res_custom_nc.stderr)

            # Fail-safe: unreadable existing metadata MUST NOT overwrite lifecycle!
            captured_lc.unlink()
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent(f"""\
                    #!/usr/bin/env bash
                    for a in "$@"; do
                      if [[ "$a" == --lifecycle-file=* ]]; then
                        cp "${{a#--lifecycle-file=}}" "{captured_lc}"
                      fi
                    done
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{{"bindings":[]}}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) echo "[]" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "billing projects describe"*) echo "true" ;;
                      "secrets versions list"*) echo "1" ;;
                      "secrets versions access"*) printf 'gcp%s\\n' 'ai_stubkey_1234567890' ;;
                      "storage buckets describe"*"--format=json"*) echo "not-json"; exit 1 ;;
                      "storage buckets describe"*) exit 0 ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            res_unreadable = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                    "--project", "demo-hub",
                    "--caps-api-url", "https://caps.example.net",
                    "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                    "--org-name", "DemoOrg",
                    "--ge-locations", "global",
                    "--access-mode", "password",
                    "--no-data-access-logs",
                    "--no-log-prompts",
                    "--no-maintenance-schedule",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_unreadable.returncode, 0, msg=(res_unreadable.stdout[-1200:], res_unreadable.stderr[-1200:]))
            self.assertFalse(captured_lc.exists(), "Must NOT overwrite lifecycle when existing bucket metadata is unreadable")
            self.assertIn("skipping lifecycle update to avoid overwriting customer rules", res_unreadable.stderr)

    def test_L3_06_L2_15_ci_actions_sha_pinned_and_dockerfile_tzdata(self):
        wf_raw = _read(".github/workflows/tests.yml")
        wf = yaml.safe_load(wf_raw)
        uses_vals = [step["uses"] for step in wf["jobs"]["unit"]["steps"] if "uses" in step]
        self.assertGreaterEqual(len(uses_vals), 3)
        for u in uses_vals:
            self.assertRegex(u, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$", f"Unpinned GitHub Action: {u}")
        for line in wf_raw.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\s+#\s+v\d+\.\d+\.\d+", f"Missing version comment on SHA pin: {line}")

        dockerfile = _read("Dockerfile")
        self.assertIn("tzdata", dockerfile)
        self.assertIn("tzdata-legacy", dockerfile)
        self.assertIn("AS builder", dockerfile)
        self.assertIn("COPY requirements.lock", dockerfile)
        self.assertIn("--require-hashes", dockerfile)
        self.assertIn("!/requirements.lock", _read(".gcloudignore"))
        self.assertIn("!requirements.lock", _read(".dockerignore"))
        self.assertIn("pip install --require-hashes --no-deps -r requirements.lock", wf_raw)

        lock_path = REPO_ROOT / "requirements.lock"
        self.assertTrue(lock_path.is_file(), "Missing hash-locked requirements.lock")
        lock_txt = lock_path.read_text(encoding="utf-8")
        # Every package from requirements.txt plus tzdata must appear pinned with sha256 hashes.
        for pkg in ("google-cloud-bigquery==3.38.0", "google-auth==2.57.0", "google-genai==2.22.0",
                    "pyyaml==6.0.3", "cryptography==50.0.2", "requests==2.34.2", "tzdata=="):
            self.assertIn(pkg.lower(), lock_txt.lower(), f"Missing {pkg} in requirements.lock")
        pkg_lines = [ln for ln in lock_txt.splitlines() if ln and not ln.startswith("#") and not ln.startswith(" ")]
        self.assertGreaterEqual(len(pkg_lines), 20)
        # Every package stanza must carry --hash=sha256:...
        stanzas = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", lock_txt)
        for st in stanzas:
            first = st.lstrip().splitlines()[0] if st.strip() else ""
            if "==" in first and not first.startswith("#"):
                self.assertRegex(st, r"--hash=sha256:[0-9a-f]{64}", f"Package missing sha256 hash: {first}")

    def test_L5_11_L5_12_cli_help_flag_parity_and_valid_markdown_anchors(self):
        freeze_help = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "acp_freeze_enforcement.sh"), "--help"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(freeze_help.returncode, 0, freeze_help.stderr)
        self.assertIn("--dry-run", freeze_help.stdout)

        install_help = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "install.sh"), "--help"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(install_help.returncode, 0, install_help.stderr)
        for flag in ("--auto-discover-projects", "--no-auto-discover-projects",
                     "--prepare-linked-projects", "--no-prepare-linked-projects",
                     "--reset-admin-password", "--skip-caps-probe"):
            self.assertIn(flag, install_help.stdout)

        # Verify every internal anchor link in docs/install-requirements.md resolves to a heading slug.
        doc = _read("docs/install-requirements.md")
        self.assertNotIn("#12-실환경-검증이-남은-항목", doc)
        headings = set()
        for line in doc.splitlines():
            m = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
            if not m:
                continue
            raw = m.group(1).strip().lower()
            raw = re.sub(r"`([^`]+)`", r"\1", raw)
            slug = re.sub(r"[^\w\s-]", "", raw, flags=re.UNICODE)
            slug = re.sub(r"\s+", "-", slug).strip("-")
            headings.add(slug)
        for m in re.finditer(r"\]\(#([^)]+)\)", doc):
            anchor = m.group(1)
            self.assertIn(anchor, headings, f"Broken internal anchor #{anchor} in docs/install-requirements.md")

    def test_G2I_04_inherited_regional_cmek_with_multiregion_dataset_upgrades_without_dying(self):
        kms_key = "projects/demo-hub/locations/us-central1/keyRings/r/cryptoKeys/k1"
        svc_json = [{
            "metadata": {
                "name": "ai-control-plane",
                "labels": {"cloud.googleapis.com/location": "us-central1"},
                "annotations": {"run.googleapis.com/ingress": "all"},
            },
            "spec": {
                "template": {
                    "metadata": {"annotations": {"run.googleapis.com/encryption-key": kms_key}},
                    "spec": {
                        "serviceAccountName": "ai-control-plane-sa@demo-hub.iam.gserviceaccount.com",
                        "containers": [{
                            "env": [
                                {"name": "TELEMETRY_DATASET_LOCATION", "value": "US"},
                                {"name": "CAPS_API_BASE_URL", "value": "https://caps.example.net"},
                            ]
                        }],
                    },
                }
            },
        }]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bindir = root / "bin"
            deploy_args_log = root / "run_deploy.log"
            # Run deploy.sh inside a temp copy of the scripts/ tree so auto-saving deploy.demo-hub.env
            # never touches the real repository root, and so we can verify BOTH run #1 (no env file) and run #2 (re-run)!
            fake_repo = root / "repo"
            (fake_repo / "scripts" / "lib").mkdir(parents=True)
            _write_exe(fake_repo / "scripts" / "deploy.sh", _read("scripts/deploy.sh"))
            for lib_f in (REPO_ROOT / "scripts" / "lib").iterdir():
                if lib_f.is_file():
                    (fake_repo / "scripts" / "lib" / lib_f.name).write_text(lib_f.read_text(encoding="utf-8"), encoding="utf-8")
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent(f"""\
                    #!/usr/bin/env bash
                    if [[ "$1" == "run" && "$2" == "deploy" ]]; then
                      printf '%s\\n' "$*" >> "{deploy_args_log}"
                    fi
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{{"bindings":[]}}' ;;
                      "run regions list"*) echo "us-central1" ;;
                      "run services list"*) printf '%s\\n' '{json.dumps(svc_json)}' ;;
                      "logging sinks list"*) echo "[]" ;;
                      "billing projects describe"*) echo "true" ;;
                      "secrets versions list"*) echo "1" ;;
                      "secrets versions access"*) printf 'gcp%s\\n' 'ai_stubkey_1234567890' ;;
                      "kms keys get-iam-policy"*) echo '{{"bindings":[{{"role":"roles/cloudkms.cryptoKeyEncrypterDecrypter","members":["serviceAccount:service-123456789012@gs-project-accounts.iam.gserviceaccount.com","serviceAccount:service-123456789012@gcp-sa-secretmanager.iam.gserviceaccount.com","serviceAccount:service-123456789012@gcp-sa-artifactregistry.iam.gserviceaccount.com","serviceAccount:service-123456789012@serverless-robot-prod.iam.gserviceaccount.com"]}}]}}' ;;
                      "scheduler cmek-config describe"*) echo "{kms_key}" ;;
                      "storage buckets describe"*"--format=json"*) echo '{{"lifecycle_config":{{}}}}' ;;
                      "storage buckets describe"*) exit 0 ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\necho '{}'\n")
            _write_exe(
                bindir / "curl",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    out_file=""
                    prev=""
                    for a in "$@"; do
                      if [[ "$prev" == "-o" ]]; then out_file="$a"; fi
                      prev="$a"
                    done
                    if [[ -n "$out_file" ]]; then printf '{"status":"ok"}' > "$out_file"; fi
                    printf '200'
                """),
            )
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                       CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false",
                       AGENT_ENGINE_REGIONS="us-central1", AI_LOCATION="global")
            cmd = [
                "bash", str(fake_repo / "scripts" / "deploy.sh"),
                "--project", "demo-hub",
                "--image", "us-central1-docker.pkg.dev/demo-hub/repo/acp:v2",
                "--org-name", "DemoOrg",
                "--ge-locations", "global",
                "--access-mode", "password",
                "--no-data-access-logs",
                "--no-log-prompts",
                "--no-maintenance-schedule",
            ]
            # Run #1: no saved deploy.demo-hub.env (inherits KMS_KEY + TELEMETRY_DATASET_LOCATION=US)
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=(res.stdout[-1200:], res.stderr[-1200:]))
            self.assertIn("leaving BigQuery CMEK unset on upgrade", res.stderr)
            self.assertTrue(deploy_args_log.is_file())
            deployed = deploy_args_log.read_text(encoding="utf-8")
            self.assertIn(f"KMS_KEY={kms_key}", deployed)
            self.assertNotIn(f"BIGQUERY_KMS_KEY={kms_key}", deployed)
            # Run #2: with the auto-saved deploy.demo-hub.env present, re-running upgrade MUST ALSO succeed!
            res2 = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res2.returncode, 0, msg=(res2.stdout[-1200:], res2.stderr[-1200:]))
            self.assertIn("leaving BigQuery CMEK unset on upgrade", res2.stderr)

    def test_G2I_07_readiness_and_caps_probe_reject_404_unless_target_service_is_internal(self):
        # (a) install_all.sh: ACP 404 with ingress=all + --skip-caps-probe MUST FAIL!
        # (b) install_all.sh: Caps API 404 with Caps ingress=all + ACP --ingress=internal MUST FAIL!
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_bin = root / "bin"
            fake_caps = root / "caps-api"
            _write_exe(fake_caps / "scripts" / "install.sh", "#!/usr/bin/env bash\nexit 0\n")
            fake_repo = root / "acp"
            (fake_repo / "scripts").mkdir(parents=True)
            _write_exe(fake_repo / "scripts" / "install_all.sh", _read("scripts/install_all.sh"))
            _write_exe(
                fake_repo / "scripts" / "deploy.sh",
                '#!/usr/bin/env bash\nreadonly CAPS_UPGRADE_TAG="v1.11.1"\nreadonly CAPS_UPGRADE_COMMIT="650f807cd53a85f69842824c23af00ac08137656"\nexit 0\n',
            )
            _write_exe(
                fake_bin / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    if [[ "$*" == *"status.url"* ]]; then
                      if [[ "$*" == *"gcp-ai-usage-caps-api"* ]]; then echo "https://caps.example.net"; else echo "https://acp.example.net"; fi
                    elif [[ "$*" == *"ingress"* ]]; then
                      printf 'all\\tfalse\\tfalse\\n'
                    fi
                """),
            )
            _write_exe(fake_bin / "curl", "#!/usr/bin/env bash\nprintf '404'\n")
            env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                       INSTALL_ALL_HEALTH_ATTEMPTS="1", INSTALL_ALL_HEALTH_DELAY="0")
            # Case (a): --skip-caps-probe must NOT excuse ACP 404 when ACP ingress is all.
            res_a = subprocess.run(
                ["bash", str(fake_repo / "scripts" / "install_all.sh"),
                 "--project", "demo-hub", "--region", "asia-northeast3",
                 "--caps-api-dir", str(fake_caps), "--skip-caps-probe"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(res_a.returncode, 0, msg=(res_a.stdout, res_a.stderr))
            self.assertIn("AI Control Plane health check failed", res_a.stderr)

            # Case (b): ACP --ingress internal must NOT excuse Caps API 404 when Caps API ingress is all.
            res_b = subprocess.run(
                ["bash", str(fake_repo / "scripts" / "install_all.sh"),
                 "--project", "demo-hub", "--region", "asia-northeast3",
                 "--caps-api-dir", str(fake_caps), "--ingress", "internal"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(res_b.returncode, 0, msg=(res_b.stdout, res_b.stderr))
            self.assertIn("Caps API health check failed", res_b.stderr)

        # (c) deploy.sh: Caps API 404 when Caps API service has ingress=all MUST FAIL even when ACP --ingress=internal!
        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{"bindings":[]}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) echo "[]" ;;
                      "run services describe"*"ingress"*) echo "all" ;;
                      "billing projects describe"*) echo "true" ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "curl", "#!/usr/bin/env bash\nprintf '404'\n")
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0")
            res_c = subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                 "--project", "demo-hub", "--caps-api-url", "https://wrong-caps.example.net",
                 "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                 "--ingress", "internal"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(res_c.returncode, 0, msg=(res_c.stdout[-800:], res_c.stderr[-800:]))
            self.assertIn("not reachable or not healthy", res_c.stderr)

        # (d) deploy.sh IAP 403 must say "not verified", never "live readiness verified".
        deploy = _read("scripts/deploy.sh")
        self.assertIn("live readiness not verified without an IAP session", deploy)
        self.assertNotIn("live readiness verified (${BASE_URL} responded HTTP 403", deploy)

    def test_G2I_09_reset_admin_password_refused_in_iap_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "run services list"*) echo "[]" ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0")
            res = subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "deploy.sh"),
                 "--project", "demo-hub", "--caps-api-url", "https://caps.example.net",
                 "--access-mode", "iap", "--reset-admin-password", "--dry-run"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(res.returncode, 0, msg=(res.stdout, res.stderr))
            self.assertIn("--reset-admin-password cannot be used with --access-mode iap", res.stderr)

    def test_G2I_12_G2I_13_fallback_models_no_speculative_default_on_and_kpi_no_clipping(self):
        gf = _read("src/web/assets/js/pages/gemini_features.js")
        fb_block = gf.split("const FALLBACK_MODELS = [", 1)[1].split("];", 1)[0]
        self.assertNotIn("defaultOn: true", fb_block)
        self.assertIn("typeof flags.defaultOn === 'boolean' ? flags.defaultOn : null", gf)
        self.assertNotIn("gemini-2.5", _read("src/web/assets/js/i18n/ko.js"))

        app_css = _read("src/web/assets/css/app.css")
        self.assertIn(".gv-stat.is-main { grid-column: 1 / -1;", app_css)
        self.assertIn(".kpi-label > .kpi-label-text { min-width: 0; white-space: normal; overflow: visible;", app_css)
        smoke = _read("tests/ui/smoke_chrome.py")
        self.assertIn("allKpiLabels", smoke)
        self.assertIn("allKpiValues", smoke)

    def test_G2I_R2_03_trust_proxy_hops_recomputed_on_ingress_change_never_persists_as_extra(self):
        # Covers R2-03 AND R3-01:
        # 1) Auto-set TRUST_PROXY_HOPS=2 + TRUST_PROXY_HOPS_AUTO=1 is recomputed (removed on --ingress all,
        #    re-added with marker on --ingress internal-and-cloud-load-balancing).
        # 2) Hand-set TRUST_PROXY_HOPS=3 (no marker, e.g. behind CDN) is PRESERVED on BOTH LB ingress AND --ingress all
        #    (and warns when >1 on --ingress all).
        # 3) Legacy v2.12.1 hand-set TRUST_PROXY_HOPS=2 (no marker) is ALSO preserved (and warns on --ingress all).
        def _make_svc(ingress_val, env_list):
            return [{
                "metadata": {
                    "name": "ai-control-plane",
                    "labels": {"cloud.googleapis.com/location": "asia-northeast3"},
                    "annotations": {"run.googleapis.com/ingress": ingress_val},
                },
                "spec": {
                    "template": {
                        "metadata": {"annotations": {}},
                        "spec": {
                            "serviceAccountName": "ai-control-plane-sa@demo-hub.iam.gserviceaccount.com",
                            "containers": [{"env": env_list}],
                        },
                    }
                },
            }]

        auto_svc = _make_svc("internal-and-cloud-load-balancing", [
            {"name": "TRUST_PROXY_HOPS", "value": "2"},
            {"name": "TRUST_PROXY_HOPS_AUTO", "value": "1"},
            {"name": "CAPS_API_BASE_URL", "value": "https://caps.example.net"},
        ])
        manual3_svc = _make_svc("internal-and-cloud-load-balancing", [
            {"name": "TRUST_PROXY_HOPS", "value": "3"},
            {"name": "CAPS_API_BASE_URL", "value": "https://caps.example.net"},
        ])
        legacy2_svc = _make_svc("internal-and-cloud-load-balancing", [
            {"name": "TRUST_PROXY_HOPS", "value": "2"},
            {"name": "CAPS_API_BASE_URL", "value": "https://caps.example.net"},
        ])

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bindir = root / "bin"
            deploy_log = root / "run_deploy.log"
            svc_file = root / "svc.json"
            fake_repo = root / "repo"
            (fake_repo / "scripts" / "lib").mkdir(parents=True)
            _write_exe(fake_repo / "scripts" / "deploy.sh", _read("scripts/deploy.sh"))
            for lib_f in (REPO_ROOT / "scripts" / "lib").iterdir():
                if lib_f.is_file():
                    (fake_repo / "scripts" / "lib" / lib_f.name).write_text(lib_f.read_text(encoding="utf-8"), encoding="utf-8")
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent(f"""\
                    #!/usr/bin/env bash
                    if [[ "$1" == "run" && "$2" == "deploy" ]]; then
                      printf '%s\\n' "$*" >> "{deploy_log}"
                    fi
                    case "$*" in
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{{"bindings":[]}}' ;;
                      "run regions list"*) echo "asia-northeast3" ;;
                      "run services list"*) cat "{svc_file}" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "billing projects describe"*) echo "true" ;;
                      "secrets versions list"*) echo "1" ;;
                      "secrets versions access"*) printf 'gcp%s\\n' 'ai_stubkey_1234567890' ;;
                      "storage buckets describe"*"--format=json"*) echo '{{"lifecycle_config":{{}}}}' ;;
                      "storage buckets describe"*) exit 0 ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(
                bindir / "curl",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    out_file=""
                    prev=""
                    for a in "$@"; do
                      if [[ "$prev" == "-o" ]]; then out_file="$a"; fi
                      prev="$a"
                    done
                    if [[ -n "$out_file" ]]; then printf '{"status":"ok"}' > "$out_file"; fi
                    printf '200'
                """),
            )
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                       CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false",
                       AGENT_ENGINE_REGIONS="asia-northeast3", AI_LOCATION="global")

            def _run_deploy(ingress_arg):
                if deploy_log.exists():
                    deploy_log.unlink()
                cfg_empty = root / "empty.env"
                cfg_empty.write_text("", encoding="utf-8")
                res = subprocess.run(
                    [
                        "bash", str(fake_repo / "scripts" / "deploy.sh"),
                        "--config", str(cfg_empty),
                        "--project", "demo-hub",
                        "--ingress", ingress_arg,
                        "--image", "asia-northeast3-docker.pkg.dev/demo-hub/repo/acp:v2",
                        "--org-name", "DemoOrg",
                        "--ge-locations", "global",
                        "--access-mode", "password",
                        "--no-data-access-logs",
                        "--no-log-prompts",
                        "--no-maintenance-schedule",
                    ],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, msg=(ingress_arg, res.stdout[-1200:], res.stderr[-1200:]))
                return res, deploy_log.read_text(encoding="utf-8")

            # (1) Auto-set 2 + marker -> removed on --ingress all; re-added with marker on LB ingress!
            svc_file.write_text(json.dumps(auto_svc), encoding="utf-8")
            disc = subprocess.run(
                ["bash", "-c", f'source "{REPO_ROOT}/scripts/lib/common.sh"; acp_discover_existing demo-hub ai-control-plane ""'],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(disc.returncode, 0, disc.stderr)
            self.assertNotIn("EXTRA_ENV\tTRUST_PROXY_HOPS", disc.stdout)
            _, deployed_all = _run_deploy("all")
            self.assertNotIn("TRUST_PROXY_HOPS=", deployed_all)
            self.assertNotIn("TRUST_PROXY_HOPS_AUTO=", deployed_all)
            _, deployed_lb = _run_deploy("internal-and-cloud-load-balancing")
            self.assertIn("TRUST_PROXY_HOPS=2", deployed_lb)
            self.assertIn("TRUST_PROXY_HOPS_AUTO=1", deployed_lb)

            # (2) Hand-set TRUST_PROXY_HOPS=3 (no marker, behind CDN) -> preserved on BOTH LB ingress and --ingress all!
            svc_file.write_text(json.dumps(manual3_svc), encoding="utf-8")
            res_m3_lb, dep_m3_lb = _run_deploy("internal-and-cloud-load-balancing")
            self.assertIn("TRUST_PROXY_HOPS=3", dep_m3_lb)
            self.assertNotIn("TRUST_PROXY_HOPS=2", dep_m3_lb)
            self.assertNotIn("TRUST_PROXY_HOPS_AUTO=", dep_m3_lb)
            self.assertIn("TRUST_PROXY_HOPS", res_m3_lb.stdout)
            res_m3_all, dep_m3_all = _run_deploy("all")
            self.assertIn("TRUST_PROXY_HOPS=3", dep_m3_all)
            self.assertIn("keeping hand-set TRUST_PROXY_HOPS=3 while ingress is all", res_m3_all.stderr)

            # (3) Legacy v2.12.1 hand-set TRUST_PROXY_HOPS=2 (no marker) -> preserved and warned on --ingress all!
            svc_file.write_text(json.dumps(legacy2_svc), encoding="utf-8")
            res_l2_all, dep_l2_all = _run_deploy("all")
            self.assertIn("TRUST_PROXY_HOPS=2", dep_l2_all)
            self.assertIn("keeping hand-set TRUST_PROXY_HOPS=2 while ingress is all", res_l2_all.stderr)

    def test_R4_minor_region_move_lists_uncarried_hand_set_variables(self):
        # Round-4 minor: moving a deployment to another region with --allow-config-change must list
        # every hand-set env var and secret from the old region that is NOT carried over, and must
        # not falsely claim to keep TRUST_PROXY_HOPS from the old region.
        import shutil
        with tempfile.TemporaryDirectory(prefix="acp-r4-move-") as tmp:
            root = pathlib.Path(tmp)
            fake_repo = root / "repo"
            shutil.copytree(REPO_ROOT / "scripts", fake_repo / "scripts")
            bindir = root / "bin"
            deploy_log = root / "deploy.log"
            existing_svc = [{
                "metadata": {
                    "name": "ai-control-plane",
                    "labels": {"cloud.googleapis.com/location": "asia-northeast3"},
                    "annotations": {"run.googleapis.com/ingress": "all"},
                },
                "spec": {"template": {"metadata": {"annotations": {}}, "spec": {"containers": [{
                    "env": [
                        {"name": "SETTINGS_BUCKET", "value": "demo-hub-settings"},
                        {"name": "CAPS_API_BASE_URL", "value": "https://caps.example.net"},
                        {"name": "KEY_ROTATED_AT", "value": "20261227T000000Z"},
                        {"name": "TRUST_PROXY_HOPS", "value": "3"},
                        {"name": "PARTNER_TOKEN", "valueFrom": {"secretKeyRef": {"name": "partner-token", "key": "3"}}},
                    ]
                }]}}},
            }]
            svc_file = root / "svc.json"
            svc_file.write_text(json.dumps(existing_svc), encoding="utf-8")
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent(f"""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "run deploy --help"*) echo "--no-iap --invoker-iam-check" ;;
                      "run deploy "*) printf '%s\\n' "$*" >> "{deploy_log}"; exit 0 ;;
                      "run services describe"*"status.url"*) echo "https://ai-control-plane.us-central1.example.run.app" ;;
                      "auth list"*|"config get-value account"*|"config get-value core/account"*) echo "admin@example.com" ;;
                      "config get-value project"*) echo "demo-hub" ;;
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "projects describe"*"lifecycleState"*) echo "ACTIVE" ;;
                      "projects get-iam-policy"*) echo '{{"bindings":[]}}' ;;
                      "run regions list"*) printf 'asia-northeast3\\nus-central1\\n' ;;
                      "run services list"*) cat "{svc_file}" ;;
                      "logging sinks list"*) echo "[]" ;;
                      "billing projects describe"*) echo "true" ;;
                      "secrets versions list"*) echo "1" ;;
                      "secrets versions access"*) printf 'gcp%s\\n' 'ai_stubkey_1234567890' ;;
                      "storage buckets describe"*"--format=json"*) echo '{{"lifecycle_config":{{}}}}' ;;
                      "storage buckets describe"*) exit 0 ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(bindir / "bq", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(bindir / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
            base_env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", INSTALL_GUIDE="0", ACP_RETRY_SLEEP="0",
                            CREATE_LOG_SINK="false", ENABLE_GE_OBSERVABILITY="false",
                            AGENT_ENGINE_REGIONS="us-central1", AI_LOCATION="global")
            base_env.pop("TRUST_PROXY_HOPS", None)

            def _move(ingress_arg, extra_env=None):
                if deploy_log.exists():
                    deploy_log.unlink()
                cfg_empty = root / "empty.env"
                cfg_empty.write_text("", encoding="utf-8")
                env = dict(base_env)
                if extra_env:
                    env.update(extra_env)
                res = subprocess.run(
                    [
                        "bash", str(fake_repo / "scripts" / "deploy.sh"),
                        "--config", str(cfg_empty),
                        "--project", "demo-hub",
                        "--region", "us-central1",
                        "--allow-config-change",
                        "--ingress", ingress_arg,
                        "--image", "us-central1-docker.pkg.dev/demo-hub/repo/acp:v2",
                        "--org-name", "DemoOrg",
                        "--ge-locations", "global",
                        "--access-mode", "password",
                        "--no-data-access-logs",
                        "--no-log-prompts",
                        "--no-maintenance-schedule",
                        "--dry-run",
                    ],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, msg=(ingress_arg, res.stdout[-1200:], res.stderr[-1200:]))
                return res

            # (1) Move with --ingress all: warns listing all 3 hand-set vars, never falsely claims keeping TRUST_PROXY_HOPS
            res_all = _move("all")
            self.assertNotIn("keeping hand-set TRUST_PROXY_HOPS", res_all.stderr)
            self.assertIn(
                "these variables set on ai-control-plane in asia-northeast3 by hand are not carried over when deploying to us-central1: KEY_ROTATED_AT TRUST_PROXY_HOPS PARTNER_TOKEN",
                res_all.stderr,
            )
            self.assertIn("--update-env-vars ... --update-secrets ...", res_all.stderr)
            self.assertNotIn("##KEY_ROTATED_AT=", res_all.stderr)
            self.assertNotIn("PARTNER_TOKEN=partner-token:3", res_all.stderr)

            # (2) Move with LB ingress: sets auto TRUST_PROXY_HOPS=2 + marker on new region AND still lists all 3 uncarried vars
            res_lb = _move("internal-and-cloud-load-balancing")
            self.assertIn("##TRUST_PROXY_HOPS=2", res_lb.stderr)
            self.assertIn("##TRUST_PROXY_HOPS_AUTO=1", res_lb.stderr)
            self.assertIn(
                "not carried over when deploying to us-central1: KEY_ROTATED_AT TRUST_PROXY_HOPS PARTNER_TOKEN",
                res_lb.stderr,
            )

            # (3) Move with explicit TRUST_PROXY_HOPS=3 in env: applies TRUST_PROXY_HOPS=3 and lists only remaining 2
            res_exp = _move("all", extra_env={"TRUST_PROXY_HOPS": "3"})
            self.assertIn("##TRUST_PROXY_HOPS=3", res_exp.stderr)
            self.assertIn(
                "not carried over when deploying to us-central1: KEY_ROTATED_AT PARTNER_TOKEN",
                res_exp.stderr,
            )

    def test_eu_europe_bq_kms_location_matching_in_common_deploy_and_terraform(self):
        # #410: BigQuery EU multi-region uses Cloud KMS 'europe' (not 'eu'), US uses 'us',
        # 'global' works via API/bq, and single regions match case-insensitively.
        script = textwrap.dedent(f"""\
            set -euo pipefail
            source "{REPO_ROOT}/scripts/lib/common.sh"
            [[ "$(bq_kms_location EU)" == "europe" ]]
            [[ "$(bq_kms_location eu)" == "europe" ]]
            [[ "$(bq_kms_location US)" == "us" ]]
            [[ "$(bq_kms_location asia-northeast3)" == "asia-northeast3" ]]
            bq_kms_location_matches "projects/p/locations/europe/keyRings/r/cryptoKeys/k" "EU"
            bq_kms_location_matches "projects/p/locations/EUROPE/keyRings/r/cryptoKeys/k" "eu"
            bq_kms_location_matches "projects/p/locations/us/keyRings/r/cryptoKeys/k" "US"
            bq_kms_location_matches "projects/p/locations/global/keyRings/r/cryptoKeys/k" "EU"
            bq_kms_location_matches "projects/p/locations/ASIA-NORTHEAST3/keyRings/r/cryptoKeys/k" "asia-northeast3"
            ! bq_kms_location_matches "projects/p/locations/eu/keyRings/r/cryptoKeys/k" "EU"
            ! bq_kms_location_matches "projects/p/locations/europe-west1/keyRings/r/cryptoKeys/k" "EU"
            ! bq_kms_location_matches "projects/p/locations/us/keyRings/r/cryptoKeys/k" "EU"
            KMS_KEY="auto"
            DATASET_KMS_KEY=""
            cmek_vars "demo-hub" "europe-west1" "EU"
            printf 'AUTO_EU=%s\\n' "$DATASET_KMS_KEY_EFFECTIVE"
        """)
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=(res.stdout, res.stderr))
        self.assertIn(
            "AUTO_EU=projects/demo-hub/locations/europe/keyRings/ai-control-plane/cryptoKeys/ai-control-plane-cmek",
            res.stdout,
        )

        # ensure_cmek must ACCEPT --dataset-location EU with a KMS key in 'europe' and REJECT 'eu' (with 'europe' hint)
        with tempfile.TemporaryDirectory(prefix="acp-eu-cmek-") as tmp:
            bindir = pathlib.Path(tmp) / "bin"
            _write_exe(
                bindir / "gcloud",
                textwrap.dedent("""\
                    #!/usr/bin/env bash
                    case "$*" in
                      "projects describe"*"projectNumber"*) echo "123456789012" ;;
                      "storage service-agent"*) echo "service-123456789012@gs-project-accounts.iam.gserviceaccount.com" ;;
                      "kms keys get-iam-policy"*) echo '{"bindings":[{"role":"roles/cloudkms.cryptoKeyEncrypterDecrypter","members":["serviceAccount:bq-123456789012@bigquery-encryption.iam.gserviceaccount.com"]}]}' ;;
                      *) exit 0 ;;
                    esac
                """),
            )
            _write_exe(
                bindir / "bq",
                "#!/usr/bin/env bash\necho 'bq-123456789012@bigquery-encryption.iam.gserviceaccount.com'\n",
            )
            env = dict(os.environ, PATH=f"{bindir}:/usr/bin:/bin", ACP_RETRY_SLEEP="0", DRY_RUN="0")
            ok_cmd = textwrap.dedent(f"""\
                set -euo pipefail
                source "{REPO_ROOT}/scripts/lib/common.sh"
                KMS_KEY="projects/demo-hub/locations/europe-west1/keyRings/r/cryptoKeys/k1"
                DATASET_KMS_KEY="projects/demo-hub/locations/europe/keyRings/r/cryptoKeys/k2"
                ensure_cmek "demo-hub" "europe-west1" "EU" "demo-hub" 1
                printf 'EFF=%s\\n' "$DATASET_KMS_KEY_EFFECTIVE"
            """)
            r_ok = subprocess.run(["bash", "-c", ok_cmd], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_ok.returncode, 0, msg=(r_ok.stdout, r_ok.stderr))
            self.assertIn("EFF=projects/demo-hub/locations/europe/keyRings/r/cryptoKeys/k2", r_ok.stdout)

            bad_cmd = textwrap.dedent(f"""\
                set -euo pipefail
                source "{REPO_ROOT}/scripts/lib/common.sh"
                KMS_KEY="projects/demo-hub/locations/europe-west1/keyRings/r/cryptoKeys/k1"
                DATASET_KMS_KEY="projects/demo-hub/locations/eu/keyRings/r/cryptoKeys/k2"
                ensure_cmek "demo-hub" "europe-west1" "EU" "demo-hub" 1
            """)
            r_bad = subprocess.run(["bash", "-c", bad_cmd], env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("with a key in europe", r_bad.stderr)

        tf = _read("terraform/main.tf")
        self.assertIn('eu = "europe"', tf)
        deploy = _read("scripts/deploy.sh")
        self.assertIn('bq_kms_location_matches "$REGION_KMS_KEY" "$DATASET_LOCATION"', deploy)


if __name__ == "__main__":
    unittest.main()
