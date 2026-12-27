"""Unit tests for scripts/install_all.sh and scripts/live_e2e_canary.sh."""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
INSTALL_ALL = REPO_ROOT / "scripts" / "install_all.sh"
LIVE_CANARY = REPO_ROOT / "scripts" / "live_e2e_canary.sh"


def _write_exe(path: pathlib.Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class InstallAllScriptTest(unittest.TestCase):
    def test_help_flags_and_syntax(self):
        for script in (INSTALL_ALL, LIVE_CANARY):
            syn = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(syn.returncode, 0, f"bash -n failed for {script.name}: {syn.stderr}")
            hlp = subprocess.run(["bash", str(script), "--help"], capture_output=True, text=True, check=False)
            self.assertEqual(hlp.returncode, 0, f"--help failed for {script.name}: {hlp.stderr}")
            self.assertIn("Usage:", hlp.stdout)

    def test_arg_validation_rejects_missing_or_invalid_flags(self):
        cases = (
            [],
            ["--project", "BAD_PROJECT"],
            ["--project", "demo-hub", "--region", "not-a-region"],
            ["--project", "demo-hub", "--access-mode", "kerberos"],
            ["--project", "demo-hub", "--billing-account", "not-a-billing-id"],
            ["--project", "demo-hub", "--deny-attachment", "bogus"],
            ["--project", "demo-hub", "--mode", "bogus"],
            ["--project", "demo-hub", "--caps-api-dir", "/nonexistent/path"],
            ["--project", "demo-hub", "--unknown-flag"],
        )
        for args in cases:
            proc = subprocess.run(
                ["bash", str(INSTALL_ALL), *args],
                cwd=REPO_ROOT, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected failure for args={args}, got stdout={proc.stdout}")

    def test_dry_run_without_caps_api_dir_uses_pinned_commit(self):
        proc = subprocess.run(
            [
                "bash", str(INSTALL_ALL),
                "--dry-run",
                "--project", "demo-hub",
                "--managed-projects", "demo-a,demo-b",
                "--region", "asia-northeast3",
                "--timezone", "Asia/Seoul",
                "--access-mode", "password",
                "--admins", "admin@example.com",
                "--viewers", "viewer@example.com",
                "--billing-account", "012345-6789AB-CDEF01",
                "--deny-attachment", "projects",
                "--mode", "auto",
                "--grant-org-roles",
                "--no-auto-discover-projects",
                "--rebuild",
                "--yes",
            ],
            cwd=REPO_ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("Step 0/4: Resolve pinned Caps API release", proc.stdout)
        self.assertIn("verify git rev-parse HEAD ==", proc.stdout)
        self.assertIn("Step 1/4: Deploy Caps API", proc.stdout)
        self.assertIn("scripts/install.sh", proc.stdout)
        self.assertIn("Step 2/4: Verify Caps API health", proc.stdout)
        self.assertIn("Step 3/4: Deploy AI Control Plane", proc.stdout)
        self.assertIn("CAPS_API_SERVICE=gcp-ai-usage-caps-api", proc.stdout)
        self.assertIn("Step 4/4: Verify AI Control Plane health", proc.stdout)
        self.assertIn("Unified install complete", proc.stdout)
        # P2-3: Teardown summary must never point to ephemeral temp or <pinned-clone:...> path.
        teardown_section = proc.stdout.split("Teardown (both services):", 1)[-1]
        self.assertNotIn("<pinned-clone:", teardown_section)
        self.assertNotIn("acp-caps-api.", teardown_section)
        self.assertIn("git clone --depth 1 --branch", teardown_section)

    def test_dry_run_caps_only_skips_acp_and_preserves_omitted_region(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_caps = pathlib.Path(tmp) / "caps-api"
            _write_exe(
                fake_caps / "scripts" / "install.sh",
                "#!/usr/bin/env bash\necho \"STUB_CAPS_INSTALL $*\"\n",
            )
            proc = subprocess.run(
                [
                    "bash", str(INSTALL_ALL),
                    "--dry-run", "--caps-only",
                    "--project", "demo-hub",
                    "--link-projects", "demo-a",
                    "--caps-api-dir", str(fake_caps),
                ],
                cwd=REPO_ROOT, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("[dry-run] bash", proc.stdout)
            self.assertIn("scripts/install.sh --project demo-hub --service-name gcp-ai-usage-caps-api --managed-projects demo-a", proc.stdout)
            # P2-1: Omitting --region must NOT force --region asia-northeast3 on child scripts.
            self.assertNotIn("--region asia-northeast3", proc.stdout)
            self.assertIn("auto-discover region & URL", proc.stdout)
            self.assertIn("skipped (--caps-only)", proc.stdout)
            self.assertNotIn("Step 3/4: Deploy AI Control Plane", proc.stdout)

    def test_dry_run_custom_caps_service_name_exports_env(self):
        proc = subprocess.run(
            [
                "bash", str(INSTALL_ALL),
                "--dry-run",
                "--project", "demo-hub",
                "--caps-service-name", "custom-caps-svc",
                "--region", "us-central1",
            ],
            cwd=REPO_ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("CAPS_API_SERVICE=custom-caps-svc bash", proc.stdout)
        self.assertIn("--service-name custom-caps-svc", proc.stdout)
        self.assertIn("--region us-central1", proc.stdout)

    def test_stubbed_end_to_end_execution_order_and_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            trace = root / "trace.log"
            fake_repo = root / "acp"
            fake_caps = root / "caps-api"
            fake_bin = root / "bin"

            # Copy install_all.sh and a minimal scripts/deploy.sh pin stub into fake_repo.
            (fake_repo / "scripts").mkdir(parents=True, exist_ok=True)
            _write_exe(fake_repo / "scripts" / "install_all.sh", INSTALL_ALL.read_text(encoding="utf-8"))
            _write_exe(
                fake_repo / "scripts" / "deploy.sh",
                f"""#!/usr/bin/env bash
readonly CAPS_UPGRADE_TAG="v1.10.4"
readonly CAPS_UPGRADE_COMMIT="4ca2c52c7830bcef4fe19977240647763cc3a58d"
echo "ACP_DEPLOY CAPS_SVC=${{CAPS_API_SERVICE:-}} TZ=${{WORKSPACE_TIMEZONE:-}} $*" >> "{trace}"
""",
            )
            _write_exe(
                fake_caps / "scripts" / "install.sh",
                f"""#!/usr/bin/env bash
echo "CAPS_INSTALL $*" >> "{trace}"
""",
            )
            _write_exe(
                fake_bin / "gcloud",
                f"""#!/usr/bin/env bash
echo "GCLOUD $*" >> "{trace}"
if [[ "$*" == *"custom-caps-api"* ]]; then
  echo "https://caps-stub.example.net"
elif [[ "$*" == *"ai-control-plane"* ]]; then
  echo "https://acp-stub.example.net"
fi
""",
            )
            _write_exe(
                fake_bin / "curl",
                f"""#!/usr/bin/env bash
echo "CURL $*" >> "{trace}"
printf '200'
""",
            )
            env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
            proc = subprocess.run(
                [
                    "bash", str(fake_repo / "scripts" / "install_all.sh"),
                    "--project", "demo-hub",
                    "--managed-projects", "demo-a,demo-b",
                    "--region", "asia-northeast3",
                    "--timezone", "Asia/Seoul",
                    "--access-mode", "google",
                    "--admins", "admin@example.com",
                    "--viewers", "viewer@example.com",
                    "--billing-account", "012345-6789AB-CDEF01",
                    "--deny-attachment", "projects",
                    "--mode", "auto",
                    "--caps-service-name", "custom-caps-api",
                    "--grant-org-roles",
                    "--no-auto-discover-projects",
                    "--caps-api-dir", str(fake_caps),
                    "--rebuild",
                    "--yes",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            lines = trace.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 6, f"Unexpected execution trace: {lines}")
            # Verify strict execution order: Caps install -> Caps URL -> Caps health -> ACP deploy -> ACP URL -> ACP health
            self.assertTrue(lines[0].startswith("CAPS_INSTALL "))
            self.assertIn("--project demo-hub", lines[0])
            self.assertIn("--service-name custom-caps-api", lines[0])
            self.assertIn("--region asia-northeast3", lines[0])
            self.assertIn("--managed-projects demo-a,demo-b", lines[0])
            self.assertIn("--timezone Asia/Seoul", lines[0])
            self.assertIn("--grant-org-roles", lines[0])
            self.assertIn("--rebuild", lines[0])
            self.assertTrue(lines[1].startswith("GCLOUD run services describe custom-caps-api"))
            self.assertIn("https://caps-stub.example.net/v1/health", lines[2])
            self.assertTrue(lines[3].startswith("ACP_DEPLOY CAPS_SVC=custom-caps-api TZ=Asia/Seoul "))
            self.assertIn("--caps-api-url https://caps-stub.example.net", lines[3])
            self.assertIn("--caps-api-project demo-hub", lines[3])
            self.assertIn("--link-projects demo-a,demo-b", lines[3])
            self.assertIn("--no-auto-discover-projects", lines[3])
            self.assertTrue(lines[4].startswith("GCLOUD run services describe ai-control-plane"))
            self.assertIn("https://acp-stub.example.net/health", lines[5])

    def test_stubbed_fallback_prepare_plus_deploy_omitted_region_and_header_file_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            trace = root / "trace.log"
            hdr_dump = root / "hdr_seen.txt"
            fake_repo = root / "acp"
            fake_caps = root / "caps-api"
            fake_bin = root / "bin"

            (fake_repo / "scripts").mkdir(parents=True, exist_ok=True)
            _write_exe(fake_repo / "scripts" / "install_all.sh", INSTALL_ALL.read_text(encoding="utf-8"))
            _write_exe(
                fake_repo / "scripts" / "deploy.sh",
                f"""#!/usr/bin/env bash
readonly CAPS_UPGRADE_TAG="v1.10.4"
readonly CAPS_UPGRADE_COMMIT="4ca2c52c7830bcef4fe19977240647763cc3a58d"
echo "ACP_DEPLOY CAPS_SVC=${{CAPS_API_SERVICE:-}} $*" >> "{trace}"
""",
            )
            # Legacy checkout WITHOUT scripts/install.sh -> must run prepare.sh then deploy.sh!
            _write_exe(
                fake_caps / "scripts" / "prepare.sh",
                f"""#!/usr/bin/env bash
echo "CAPS_PREPARE $*" >> "{trace}"
""",
            )
            _write_exe(
                fake_caps / "scripts" / "deploy.sh",
                f"""#!/usr/bin/env bash
echo "CAPS_DEPLOY $*" >> "{trace}"
""",
            )
            fake_tok = "stub-" + "identity-token-987654"
            _write_exe(
                fake_bin / "gcloud",
                f"""#!/usr/bin/env bash
echo "GCLOUD $*" >> "{trace}"
if [[ "$*" == *"print-identity-token"* ]]; then
  echo "{fake_tok}"
elif [[ "$*" == *"run services list"* && "$*" == *"gcp-ai-usage-caps-api"* ]]; then
  printf 'us-central1\\thttps://caps-us.example.net\\n'
elif [[ "$*" == *"run services list"* && "$*" == *"ai-control-plane"* ]]; then
  printf 'us-central1\\thttps://acp-us.example.net\\n'
fi
""",
            )
            _write_exe(
                fake_bin / "curl",
                f"""#!/usr/bin/env bash
echo "CURL $*" >> "{trace}"
for arg in "$@"; do
  if [[ "$arg" == @* ]]; then
    cat "${{arg#@}}" >> "{hdr_dump}"
    printf '200'
    exit 0
  fi
done
# Force IAM identity-token fallback on unauthenticated probe
printf '403'
""",
            )
            env = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                INSTALL_ALL_HEALTH_ATTEMPTS="2",
                INSTALL_ALL_HEALTH_DELAY="0",
            )
            proc = subprocess.run(
                [
                    "bash", str(fake_repo / "scripts" / "install_all.sh"),
                    "--project", "demo-hub",
                    "--caps-api-dir", str(fake_caps),
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            lines = trace.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(l.startswith("CAPS_PREPARE ") and "--region" not in l for l in lines), lines)
            self.assertTrue(any(l.startswith("CAPS_DEPLOY ") and "--region" not in l for l in lines), lines)
            self.assertTrue(any(l.startswith("ACP_DEPLOY CAPS_SVC=gcp-ai-usage-caps-api ") and "--region" not in l for l in lines), lines)
            # P2-1: Auto-discovered region appears in summary
            self.assertIn("Region           : us-central1", proc.stdout)
            # P2-2: Bearer token MUST NEVER appear in curl CLI argv, ONLY inside the -H @file header file!
            curl_lines = [l for l in lines if l.startswith("CURL ")]
            self.assertTrue(any("-H @" in l for l in curl_lines), curl_lines)
            for cl in curl_lines:
                self.assertNotIn(fake_tok, cl)
                self.assertNotIn("Authorization: Bearer", cl)
            self.assertIn(f"Authorization: Bearer {fake_tok}", hdr_dump.read_text(encoding="utf-8"))

    def test_live_e2e_canary_dry_run_clean(self):
        proc = subprocess.run(
            [
                "bash", str(LIVE_CANARY),
                "--org-id", "123456789012",
                "--billing-account", "012345-6789AB-CDEF01",
                "--region", "asia-northeast3",
                "--dry-run",
            ],
            cwd=REPO_ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("Phase 0: Capture immutable pre_snapshot.json", proc.stdout)
        self.assertIn("Phase 2: Run scripts/install_all.sh (initial deploy)", proc.stdout)
        self.assertIn("--no-auto-discover-projects", proc.stdout)
        self.assertIn("Phase 4: Upgrade re-run idempotency check", proc.stdout)
        # P0-2: Teardown must include full flags for BOTH ACP and Caps API even without --caps-api-dir.
        self.assertIn("--delete-data --delete-roles --yes", proc.stdout)
        self.assertIn("--delete-all --yes", proc.stdout)
        self.assertIn('"new_deleted_sa_tombstones": 0', proc.stdout)
        self.assertIn('"clean": true', proc.stdout)

    def test_live_e2e_canary_refuses_delete_on_lingering_org_sa_binding_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            trace = root / "trace.log"
            fake_repo = root / "acp"
            fake_caps = root / "caps-api"
            fake_bin = root / "bin"

            (fake_repo / "scripts").mkdir(parents=True, exist_ok=True)
            _write_exe(fake_repo / "scripts" / "live_e2e_canary.sh", LIVE_CANARY.read_text(encoding="utf-8"))
            _write_exe(
                fake_repo / "scripts" / "deploy.sh",
                '#!/usr/bin/env bash\nreadonly CAPS_UPGRADE_TAG="v1.10.4"\nreadonly CAPS_UPGRADE_COMMIT="4ca2c52c7830bcef4fe19977240647763cc3a58d"\n',
            )
            _write_exe(fake_repo / "scripts" / "install_all.sh", f'#!/usr/bin/env bash\necho "INSTALL_ALL $*" >> "{trace}"\n')
            _write_exe(fake_repo / "scripts" / "teardown.sh", f'#!/usr/bin/env bash\necho "ACP_TD $*" >> "{trace}"\n')
            _write_exe(fake_caps / "scripts" / "install.sh", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(fake_caps / "scripts" / "teardown.sh", f'#!/usr/bin/env bash\necho "CAPS_TD $*" >> "{trace}"\n')

            # Track created projects so gcloud stub can simulate a lingering org binding on HUB!
            created_file = root / "created.txt"
            created_file.write_text("", encoding="utf-8")
            _write_exe(
                fake_bin / "gcloud",
                f"""#!/usr/bin/env bash
echo "GCLOUD $*" >> "{trace}"
if [[ "$1 $2" == "projects create" ]]; then
  echo "$3" >> "{created_file}"
  exit 0
elif [[ "$1 $2" == "projects delete" ]]; then
  echo "DELETED $3" >> "{trace}"
  exit 0
elif [[ "$1 $2" == "projects list" ]]; then
  echo '[]'
  exit 0
elif [[ "$1 $2" == "organizations get-iam-policy" ]]; then
  hub="$(grep -m1 -- '-hub$' "{created_file}" 2>/dev/null || true)"
  if [[ -n "$hub" ]]; then
    printf '{{"bindings":[{{"role":"roles/iam.denyAdmin","members":["serviceAccount:ai-usage-caps-enforcer@%s.iam.gserviceaccount.com"]}}]}}\\n' "$hub"
  else
    echo '{{"bindings":[]}}'
  fi
  exit 0
elif [[ "$1 $2" == "billing accounts" && "$3" == "get-iam-policy" ]]; then
  echo '{{"bindings":[]}}'
  exit 0
elif [[ "$1 $2" == "billing projects" && "$3" == "list" ]]; then
  echo '[]'
  exit 0
elif [[ "$1 $2" == "iam policies" ]]; then
  echo '[]'
  exit 0
elif [[ "$1 $2" == "resource-manager tags" ]]; then
  echo '[]'
  exit 0
elif [[ "$1 $2" == "run services" ]]; then
  echo "https://stub.example.net"
  exit 0
elif [[ "$1 $2" == "auth print-identity-token" ]]; then
  echo "stub-canary-id-token"
  exit 0
fi
exit 0
""",
            )
            _write_exe(
                fake_bin / "curl",
                f"""#!/usr/bin/env bash
echo "CURL $*" >> "{trace}"
for arg in "$@"; do
  if [[ "$arg" == @* ]]; then
    printf '200'
    exit 0
  fi
done
printf '403'
""",
            )
            env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
            proc = subprocess.run(
                [
                    "bash", str(fake_repo / "scripts" / "live_e2e_canary.sh"),
                    "--org-id", "123456789012",
                    "--billing-account", "012345-6789AB-CDEF01",
                    "--region", "asia-northeast3",
                    "--caps-api-dir", str(fake_caps),
                    "--skip-ui-smoke",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            # EXIT trap MUST exit non-zero because HUB had a lingering org SA binding!
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero exit!\nstdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("REFUSING to delete project", proc.stderr)
            lines = trace.read_text(encoding="utf-8").splitlines()
            hub = next(l for l in created_file.read_text(encoding="utf-8").splitlines() if l.endswith("-hub"))
            # HUB must NOT have been deleted while org IAM binding remained!
            self.assertFalse(any(l == f"DELETED {hub}" for l in lines), lines)
            # Teardown MUST have received full flags
            self.assertTrue(any(l.startswith("ACP_TD ") and "--delete-data --delete-roles --yes" in l for l in lines), lines)
            self.assertTrue(any(l.startswith("CAPS_TD ") and "--delete-all --yes" in l for l in lines), lines)
            # Canary Phase 3 must have used IAM header file fallback (never raw bearer on CLI)
            curl_lines = [l for l in lines if l.startswith("CURL ")]
            self.assertTrue(any("-H @" in l for l in curl_lines), curl_lines)
            for cl in curl_lines:
                self.assertNotIn("stub-canary-id-token", cl)

    def test_live_e2e_canary_detects_new_deleted_sa_tombstone_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_repo = root / "acp"
            fake_caps = root / "caps-api"
            fake_bin = root / "bin"
            phase_flag = root / "deleted_flag"

            (fake_repo / "scripts").mkdir(parents=True, exist_ok=True)
            _write_exe(fake_repo / "scripts" / "live_e2e_canary.sh", LIVE_CANARY.read_text(encoding="utf-8"))
            _write_exe(
                fake_repo / "scripts" / "deploy.sh",
                '#!/usr/bin/env bash\nreadonly CAPS_UPGRADE_TAG="v1.10.4"\nreadonly CAPS_UPGRADE_COMMIT="4ca2c52c7830bcef4fe19977240647763cc3a58d"\n',
            )
            _write_exe(fake_repo / "scripts" / "install_all.sh", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(fake_repo / "scripts" / "teardown.sh", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(fake_caps / "scripts" / "install.sh", "#!/usr/bin/env bash\nexit 0\n")
            _write_exe(fake_caps / "scripts" / "teardown.sh", "#!/usr/bin/env bash\nexit 0\n")

            _write_exe(
                fake_bin / "gcloud",
                f"""#!/usr/bin/env bash
if [[ "$1 $2" == "projects delete" ]]; then
  touch "{phase_flag}"
  exit 0
elif [[ "$1 $2" == "organizations get-iam-policy" ]]; then
  if [[ -f "{phase_flag}" ]]; then
    echo '{{"bindings":[{{"role":"roles/iam.denyAdmin","members":["deleted:serviceAccount:old@ghost.iam.gserviceaccount.com?uid=123"]}}]}}'
  else
    echo '{{"bindings":[]}}'
  fi
  exit 0
elif [[ "$1 $2" == "billing accounts" && "$3" == "get-iam-policy" ]]; then
  echo '{{"bindings":[]}}'
  exit 0
elif [[ "$1 $2" == "projects list" || "$1 $2" == "billing projects" || "$1 $2" == "iam policies" || "$1 $2" == "resource-manager tags" ]]; then
  echo '[]'
  exit 0
elif [[ "$1 $2" == "run services" ]]; then
  echo "https://stub.example.net"
  exit 0
fi
exit 0
""",
            )
            _write_exe(fake_bin / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
            env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
            proc = subprocess.run(
                [
                    "bash", str(fake_repo / "scripts" / "live_e2e_canary.sh"),
                    "--org-id", "123456789012",
                    "--billing-account", "012345-6789AB-CDEF01",
                    "--region", "asia-northeast3",
                    "--caps-api-dir", str(fake_caps),
                    "--skip-ui-smoke",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero exit on tombstone!\nstdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn('"new_deleted_sa_tombstones": 1', proc.stdout)
            self.assertIn('"clean": false', proc.stdout)

    def _make_local_acp_git_repo(self, root: pathlib.Path, *, deploy_body: str | None = None, tag: str = "v2.12.1") -> pathlib.Path:
        work = root / "work-acp"
        bare = root / "acp-origin.git"
        (work / "scripts").mkdir(parents=True, exist_ok=True)
        _write_exe(work / "scripts" / "install_all.sh", INSTALL_ALL.read_text(encoding="utf-8"))
        _write_exe(
            work / "scripts" / "deploy.sh",
            deploy_body or (
                '#!/usr/bin/env bash\n'
                'readonly CAPS_UPGRADE_TAG="v1.11.0"\n'
                'readonly CAPS_UPGRADE_COMMIT="0123456789abcdef0123456789abcdef01234567"\n'
                'exit 0\n'
            ),
        )
        git_env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work), "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work), "tag", tag], env=git_env, check=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], env=git_env, check=True)
        return bare

    def test_process_substitution_self_bootstrap_dry_run_and_cleanup(self):
        """HO-FS-P1-01: `bash <(cat scripts/install_all.sh) --dry-run ...` self-bootstraps and cleans up."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bare = self._make_local_acp_git_repo(root, tag="v2.12.1")
            fake_home = root / "home"
            fake_home.mkdir()
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            env = dict(
                os.environ,
                HOME=str(fake_home),
                TMPDIR=str(tmp_dir),
                ACP_REPO_URL=str(bare),
                ACP_REF="v2.12.1",
            )
            env.pop("ACP_INSTALL_DIR", None)
            env.pop("_ACP_INSTALL_ALL_BOOTSTRAPPED", None)
            env.pop("_ACP_INSTALL_ALL_CLEANUP_DIR", None)

            # 1) --help via process substitution exits 0 immediately without cloning
            hlp = subprocess.run(
                ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --help'],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(hlp.returncode, 0, hlp.stderr)
            self.assertIn("Usage:", hlp.stdout)
            self.assertEqual(list(tmp_dir.glob("acp-install-all.*")), [])

            # 2) --dry-run via process substitution clones, executes, leaves HOME untouched, cleans up temp dir
            proc = subprocess.run(
                [
                    "bash", "-c",
                    f'bash <(cat "{INSTALL_ALL}") --dry-run --project demo-hub '
                    '--managed-projects demo-a --region asia-northeast3',
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("Step 0/4: Resolve pinned Caps API release", proc.stdout)
            self.assertIn("Unified install complete", proc.stdout)
            # Existing/default HOME/ai-control-plane must not be created by --dry-run
            self.assertFalse((fake_home / "ai-control-plane").exists())
            # Ephemeral bootstrap directory must be cleaned up on exit
            self.assertEqual(list(tmp_dir.glob("acp-install-all.*")), [])
            # Teardown hint must not point to deleted ephemeral temp path
            teardown_section = proc.stdout.split("Teardown (both services):", 1)[-1]
            self.assertNotIn("acp-install-all.", teardown_section)
            self.assertIn("git clone --depth 1 --branch v2.12.1", teardown_section)

    def test_process_substitution_preserves_env_and_args_into_install_dir(self):
        """HO-FS-P1-01: Persistent bootstrap preserves CLI args and env vars (SERVICE_ACCOUNT_SUBJECTS, etc.)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            trace = root / "trace.log"
            bare = self._make_local_acp_git_repo(
                root,
                tag="v2.12.1",
                deploy_body=(
                    "#!/usr/bin/env bash\n"
                    'readonly CAPS_UPGRADE_TAG="v1.11.0"\n'
                    'readonly CAPS_UPGRADE_COMMIT="0123456789abcdef0123456789abcdef01234567"\n'
                    f'echo "ENV SA=${{SERVICE_ACCOUNT_SUBJECTS:-}} RPT=${{INSTALL_GUIDE_REPORT_DIR:-}} REF=${{ACP_REF:-}} ARGS=$*" >> "{trace}"\n'
                ),
            )
            fake_caps = root / "caps-api"
            _write_exe(fake_caps / "scripts" / "install.sh", f'#!/usr/bin/env bash\necho "CAPS $*" >> "{trace}"\n')
            fake_bin = root / "bin"
            _write_exe(fake_bin / "gcloud", "#!/usr/bin/env bash\necho https://stub.example.net\n")
            _write_exe(fake_bin / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
            install_dir = root / "custom-install-dir"
            report_dir = root / "reports"
            report_dir.mkdir()
            env = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                ACP_REPO_URL=str(bare),
                ACP_REF="v2.12.1",
                ACP_INSTALL_DIR=str(install_dir),
                SERVICE_ACCOUNT_SUBJECTS="bot@demo-hub.iam.gserviceaccount.com",
                INSTALL_GUIDE_REPORT_DIR=str(report_dir),
            )
            env.pop("_ACP_INSTALL_ALL_BOOTSTRAPPED", None)
            proc = subprocess.run(
                [
                    "bash", "-c",
                    f'bash <(cat "{INSTALL_ALL}") --project demo-hub --region asia-northeast3 '
                    f'--caps-api-dir "{fake_caps}" --yes',
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertTrue((install_dir / "scripts" / "install_all.sh").is_file())
            lines = trace.read_text(encoding="utf-8").splitlines()
            env_line = next((l for l in lines if l.startswith("ENV ")), "")
            self.assertIn("SA=bot@demo-hub.iam.gserviceaccount.com", env_line)
            self.assertIn(f"RPT={report_dir}", env_line)
            self.assertIn("REF=v2.12.1", env_line)
            self.assertIn("--project demo-hub", env_line)
            self.assertIn("--yes", env_line)
            # Persistent install teardown hint points directly to install_dir/scripts/teardown.sh
            self.assertIn(f"bash {install_dir}/scripts/teardown.sh", proc.stdout)

    def test_process_substitution_rejects_invalid_ref_url_and_prevents_recursion(self):
        """HO-FS-P1-01: Rejects unsafe ACP_REF / ACP_REPO_URL and refuses infinite bootstrap recursion."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # Invalid ACP_REF values must be rejected immediately
            for bad_ref in ("--upload-pack=x", "../main", "v2.12.1;id", "bad ref", "a" * 81):
                env = dict(os.environ, ACP_REF=bad_ref)
                env.pop("_ACP_INSTALL_ALL_BOOTSTRAPPED", None)
                proc = subprocess.run(
                    ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --dry-run --project demo-hub'],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(proc.returncode, 0, f"Expected rejection for ACP_REF={bad_ref!r}")
                self.assertIn("ACP_REF", proc.stderr)

            # Invalid ACP_REPO_URL values must be rejected immediately
            for bad_url in ("ext::sh -c id", "-u/tmp/evil", "http://insecure.example/repo.git", "ssh://git@example/r.git"):
                env = dict(os.environ, ACP_REPO_URL=bad_url, ACP_REF="main")
                env.pop("_ACP_INSTALL_ALL_BOOTSTRAPPED", None)
                proc = subprocess.run(
                    ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --dry-run --project demo-hub'],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(proc.returncode, 0, f"Expected rejection for ACP_REPO_URL={bad_url!r}")
                self.assertIn("ACP_REPO_URL", proc.stderr)

            # Infinite recursion guard: _ACP_INSTALL_ALL_BOOTSTRAPPED=1 must fail fast without calling git
            fake_bin = root / "bin"
            git_called = root / "git_called"
            _write_exe(fake_bin / "git", f'#!/usr/bin/env bash\ntouch "{git_called}"\nexit 0\n')
            env = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                _ACP_INSTALL_ALL_BOOTSTRAPPED="1",
                ACP_REF="main",
            )
            proc = subprocess.run(
                ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --dry-run --project demo-hub'],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("refusing to recurse", proc.stderr)
            self.assertFalse(git_called.exists(), "git must never be invoked when recursion guard triggers")

    def test_process_substitution_protects_dirty_checkout_nongit_dir_dryrun_and_old_tag(self):
        """Gate-2 P1/P2 regressions: never clobber dirty checkouts, non-git dirs, ACP_INSTALL_DIR on dry-run, or old tags."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bare = self._make_local_acp_git_repo(root, tag="v2.12.1")
            # Add an older tag without scripts/install_all.sh to the bare repo
            old_work = root / "old_work"
            git_env = dict(
                os.environ,
                GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com",
            )
            subprocess.run(["git", "clone", "-q", str(bare), str(old_work)], env=git_env, check=True)
            (old_work / "scripts" / "install_all.sh").unlink()
            subprocess.run(["git", "-C", str(old_work), "add", "-A"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(old_work), "commit", "-q", "-m", "old"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(old_work), "tag", "v2.11.0"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(old_work), "push", "-q", "origin", "v2.11.0"], env=git_env, check=True)

            # 1) Dirty git checkout in ACP_INSTALL_DIR MUST be refused without overwriting local edits
            dirty_dir = root / "dirty-checkout"
            subprocess.run(["git", "clone", "-q", str(bare), str(dirty_dir)], env=git_env, check=True)
            marker = "# LOCAL EDIT DO NOT WIPE\n"
            deploy_f = dirty_dir / "scripts" / "deploy.sh"
            deploy_f.write_text(deploy_f.read_text(encoding="utf-8") + marker, encoding="utf-8")
            env_dirty = dict(
                os.environ,
                ACP_REPO_URL=str(bare),
                ACP_REF="v2.12.1",
                ACP_INSTALL_DIR=str(dirty_dir) + "/",
            )
            env_dirty.pop("_ACP_INSTALL_ALL_BOOTSTRAPPED", None)
            p1 = subprocess.run(
                ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --project demo-hub --yes'],
                env=env_dirty, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p1.returncode, 0)
            self.assertIn("uncommitted local changes", p1.stderr)
            self.assertIn(marker, deploy_f.read_text(encoding="utf-8"))

            # 2) --dry-run with ACP_INSTALL_DIR set to dirty_dir MUST use ephemeral temp dir and leave dirty_dir untouched!
            p2 = subprocess.run(
                ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --dry-run --project demo-hub --region asia-northeast3'],
                env=env_dirty, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertIn(marker, deploy_f.read_text(encoding="utf-8"))

            # 3) Non-empty non-git directory MUST be refused without rm -rf
            nongit_dir = root / "nongit"
            nongit_dir.mkdir()
            secret_file = nongit_dir / "terraform.tfvars"
            secret_file.write_text("keep=true\n", encoding="utf-8")
            env_ng = dict(env_dirty, ACP_INSTALL_DIR=str(nongit_dir))
            p3 = subprocess.run(
                ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --project demo-hub --yes'],
                env=env_ng, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p3.returncode, 0)
            self.assertIn("non-git directory", p3.stderr)
            self.assertTrue(secret_file.is_file())

            # 4) Fetching an older tag without install_all.sh MUST abort BEFORE hard-resetting a clean checkout
            clean_dir = root / "clean-checkout"
            subprocess.run(["git", "clone", "-q", str(bare), str(clean_dir)], env=git_env, check=True)
            (clean_dir / "deploy.demo-hub.env").write_text("SAVED=1\n", encoding="utf-8")
            env_old = dict(env_dirty, ACP_INSTALL_DIR=str(clean_dir), ACP_REF="v2.11.0")
            p4 = subprocess.run(
                ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --project demo-hub --yes'],
                env=env_old, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p4.returncode, 0)
            self.assertIn("does not contain scripts/install_all.sh", p4.stderr)
            self.assertTrue((clean_dir / "scripts" / "install_all.sh").is_file())
            self.assertEqual((clean_dir / "deploy.demo-hub.env").read_text(encoding="utf-8"), "SAVED=1\n")

            # 5) Unsafe ACP_INSTALL_DIR=$HOME or / MUST be refused
            fake_home = root / "safe_home"
            fake_home.mkdir()
            for unsafe in ("/", str(fake_home), str(fake_home) + "/"):
                env_u = dict(env_dirty, HOME=str(fake_home), ACP_INSTALL_DIR=unsafe)
                pu = subprocess.run(
                    ["bash", "-c", f'bash <(cat "{INSTALL_ALL}") --project demo-hub --yes'],
                    env=env_u, capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(pu.returncode, 0, f"Expected refusal for {unsafe}")
                self.assertIn("unsafe ACP_INSTALL_DIR", pu.stderr)


if __name__ == "__main__":
    unittest.main()
