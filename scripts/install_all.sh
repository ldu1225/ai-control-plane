#!/usr/bin/env bash
# AI Control Plane + Caps API: One-Command Unified Installer.
#
# Deploys BOTH gcp-ai-usage-caps-api AND ai-control-plane wired together in one command
# (or Caps API standalone with --caps-only), keeping scripts/install.sh and scripts/deploy.sh intact.
#
# Usage:
#   # Zero-clone one-liner (recommended; pin a release tag via ACP_REF):
#   ACP_REF=v2.13.0 bash <(curl -fsSL https://github.com/ldu1225/ai-control-plane/raw/v2.13.0/scripts/install_all.sh) \
#     --project HUB [--managed-projects A,B] [--region asia-northeast3] [options]
#
#   # Or from an existing local checkout:
#   bash scripts/install_all.sh --project HUB [--managed-projects A,B] [--region asia-northeast3] [options]
set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
export INSTALL_GUIDE_REPORT_DIR="${INSTALL_GUIDE_REPORT_DIR:-$PWD}"

REPO_URL="${ACP_REPO_URL:-https://github.com/ldu1225/ai-control-plane.git}"
INSTALL_DIR="${ACP_INSTALL_DIR:-$HOME/ai-control-plane}"
REPO_REF="${ACP_REF:-main}"
CAPS_REPO_URL="${CAPS_API_REPO_URL:-https://github.com/ldu1225/gcp-ai-usage-caps-api.git}"

log()  { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '    warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'HELP'
AI Control Plane + Caps API: One-Command Unified Installer

Usage:
  # Zero-clone one-liner (pin a release tag via ACP_REF):
  ACP_REF=v2.13.0 bash <(curl -fsSL https://github.com/ldu1225/ai-control-plane/raw/v2.13.0/scripts/install_all.sh) \
    --project HUB [--managed-projects A,B] [--region asia-northeast3] [options]

  # Local checkout:
  bash scripts/install_all.sh --project HUB [--managed-projects A,B] [--region asia-northeast3] [options]

Options:
  --project HUB                     Hub Google Cloud project ID (required)
  --managed-projects A,B            Comma-separated spoke/managed project IDs (alias: --link-projects)
  --region REGION                   Google Cloud region (default: asia-northeast3)
  --timezone TZ                     IANA timezone, e.g. Asia/Seoul or UTC (passed to Caps API and ACP)
  --access-mode MODE                ACP sign-in mode: google | password | iap | google_oauth
  --admins EMAILS                   Comma-separated ACP admin emails or *@domain (alias: --admin)
  --viewers EMAILS                  Comma-separated ACP viewer emails or *@domain (alias: --viewer, --allowed-users)
  --billing-account ID              Cloud Billing account ID (XXXXXX-XXXXXX-XXXXXX)
  --deny-attachment MODE            Caps API IAM Deny attachment mode: projects | scope | auto
  --mode MODE                       Caps API default enforcement mode: manual | auto
  --grant-org-roles                 Grant organization-level IAM Deny roles during Caps API deploy
  --scope-type TYPE                 Caps API workspace scope: projects | folder | organization
  --scope-ids IDS                   Comma-separated folder/organization IDs for --scope-type
  --invoker-members MEMBERS         Comma-separated IAM members granted roles/run.invoker on Caps API
  --kms-key auto|KEY                CMEK Cloud KMS key for buckets, secrets, AR, BigQuery, Cloud Run & Scheduler
  --dataset-kms-key KEY             Separate Cloud KMS key for BigQuery dataset when location differs
  --vpc-network NAME                Direct VPC egress network (paired with --vpc-subnet)
  --vpc-subnet NAME                 Direct VPC egress subnet (Private Google Access enabled)
  --vpc-egress MODE                 Direct VPC egress mode: all-traffic | private-ranges-only
  --ingress MODE                    Cloud Run ingress for ACP: all | internal-and-cloud-load-balancing | internal
  --public-base-url URL             Public https:// URL for ACP custom domain or HTTPS Load Balancer (PUBLIC_BASE_URL)
  --worker-pool POOL                Cloud Build private worker pool (projects/P/locations/R/workerPools/NAME)
  --image IMAGE                     Prebuilt AI Control Plane container image (skips ACP image build)
  --caps-image IMAGE                Prebuilt Caps API container image (skips Caps API image build)
  --oauth-client-json FILE          Web application OAuth client JSON for ACP direct Google OAuth (google_oauth)
  --iap-oauth-client-json FILE      Web application OAuth client JSON wired into Cloud Run IAP
  --skip-caps-probe                 Skip direct operator-host Caps API curl probes (for internal ingress)
  --reset-admin-password            Break-glass: rotate ACP built-in 'admin' one-time reset token (acp-reset-...)
  --no-auto-discover-projects       Disable ACP automatic organization project discovery
  --caps-api-dir PATH               Use an existing local gcp-ai-usage-caps-api checkout instead of downloading
  --caps-service-name NAME          Caps API Cloud Run service name (default: gcp-ai-usage-caps-api)
  --service-name NAME               AI Control Plane Cloud Run service name (default: ai-control-plane)
  --caps-only                       Install gcp-ai-usage-caps-api standalone and skip AI Control Plane
  --dry-run                         Print what would run without modifying cloud resources
  --rebuild                         Force rebuilding the Caps API container image
  -y, --yes                         Non-interactive confirmation (forwarded to deploy scripts)
  -h, --help                        Show this help

Supply chain:
  When --caps-api-dir is omitted, this script downloads the exact pinned CAPS_UPGRADE_TAG /
  CAPS_UPGRADE_COMMIT declared in scripts/deploy.sh and verifies HEAD matches that commit before running.
HELP
  exit "${1:-0}"
}

for _arg in "$@"; do
  [[ "$_arg" == "-h" || "$_arg" == "--help" ]] && usage 0
done

[[ "$REPO_REF" =~ ^[A-Za-z0-9._/-]{1,80}$ && "$REPO_REF" != -* && "$REPO_REF" != *".."* ]] \
  || die "ACP_REF must be a branch or tag name such as v2.13.0 (got '${REPO_REF}')"
export ACP_REF="$REPO_REF"
[[ "$REPO_URL" =~ ^(https://|file://|/)[^[:space:]\'\"\`\;\&\|\$\\]+$ && "$REPO_URL" != -* ]] \
  || die "ACP_REPO_URL must be an https://, file://, or absolute local path without spaces or shell metacharacters (got '${REPO_URL}')"

# Detect whether we are running from a local repository checkout or streamed via process substitution / standalone file.
SCRIPT_PATH="${BASH_SOURCE[0]:-}"
ROOT_DIR=""
if [[ -n "$SCRIPT_PATH" && -f "$SCRIPT_PATH" ]]; then
  _cand_root="$(cd "$(dirname "$SCRIPT_PATH")/.." 2>/dev/null && pwd || true)"
  if [[ -n "$_cand_root" && "$_cand_root" != "/dev" && -f "$_cand_root/scripts/deploy.sh" ]]; then
    ROOT_DIR="$_cand_root"
  fi
fi

if [[ -z "$ROOT_DIR" ]]; then
  if [[ "${_ACP_INSTALL_ALL_BOOTSTRAPPED:-0}" == "1" ]]; then
    die "bootstrap failed: scripts/deploy.sh not found after cloning ${REPO_URL} (${REPO_REF}); refusing to recurse"
  fi
  command -v git >/dev/null \
    || die "git is required to download the installer (or unpack a release archive and run scripts/install_all.sh from it)"

  _want_dry_run=0
  for _arg in "$@"; do
    [[ "$_arg" == "--dry-run" ]] && _want_dry_run=1
  done

  if [[ "$_want_dry_run" == "1" ]]; then
    BOOTSTRAP_TMP="$(umask 077; mktemp -d "${TMPDIR:-/tmp}/acp-install-all.XXXXXX")"
    log "Downloading AI Control Plane (${REPO_REF}) for dry-run preview"
    if ! git -c advice.detachedHead=false clone --depth 1 --branch "$REPO_REF" -- "$REPO_URL" "$BOOTSTRAP_TMP"; then
      rm -rf "$BOOTSTRAP_TMP"
      die "failed to clone ${REPO_URL} (${REPO_REF}); verify ACP_REF with: git ls-remote --tags ${REPO_URL}"
    fi
    if [[ ! -f "$BOOTSTRAP_TMP/scripts/install_all.sh" || ! -f "$BOOTSTRAP_TMP/scripts/deploy.sh" ]]; then
      rm -rf "$BOOTSTRAP_TMP"
      die "cloned ${REPO_URL} (${REPO_REF}) does not contain scripts/install_all.sh and scripts/deploy.sh (use v2.12.0 or newer)"
    fi
    chmod +x "$BOOTSTRAP_TMP/scripts/"*.sh 2>/dev/null || true
    export _ACP_INSTALL_ALL_BOOTSTRAPPED=1
    export _ACP_INSTALL_ALL_CLEANUP_DIR="$BOOTSTRAP_TMP"
    exec bash "$BOOTSTRAP_TMP/scripts/install_all.sh" ${1+"$@"}
  fi

  # Normalize INSTALL_DIR and guard against unsafe paths before touching anything on disk.
  while [[ "$INSTALL_DIR" == */ && "$INSTALL_DIR" != "/" ]]; do INSTALL_DIR="${INSTALL_DIR%/}"; done
  _home_norm="${HOME:-}"
  while [[ "$_home_norm" == */ && "$_home_norm" != "/" ]]; do _home_norm="${_home_norm%/}"; done
  if [[ -z "$INSTALL_DIR" || "$INSTALL_DIR" == "/" || "$INSTALL_DIR" == "." || "$INSTALL_DIR" == ".." \
        || ( -n "$_home_norm" && "$INSTALL_DIR" == "$_home_norm" ) ]]; then
    die "refusing unsafe ACP_INSTALL_DIR='${INSTALL_DIR}' (use a dedicated directory such as \$HOME/ai-control-plane)"
  fi

  # Refuse to overwrite a dirty git checkout or a non-empty non-git directory containing user files.
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    _dirty_lines="$(git -C "$INSTALL_DIR" status --porcelain 2>/dev/null || true)"
    _has_dirty=0
    while IFS= read -r _line; do
      [[ -n "$_line" ]] || continue
      _st="${_line:0:2}"
      _p="${_line:3}"
      if [[ "$_st" == "??" && ( "$_p" == deploy.*.env || "$_p" == "deploy.env" || "$_p" == "deploy.env.bak" ) ]]; then
        continue
      fi
      _has_dirty=1
      break
    done <<<"$_dirty_lines"
    if [[ "$_has_dirty" == "1" ]]; then
      die "existing checkout in ${INSTALL_DIR} has uncommitted local changes; refusing to overwrite (run 'bash ${INSTALL_DIR}/scripts/install_all.sh ...' directly or pass a clean ACP_INSTALL_DIR)"
    fi
  elif [[ -d "$INSTALL_DIR" ]]; then
    _has_other=0
    while IFS= read -r -d '' _entry; do
      _base="$(basename "$_entry")"
      case "$_base" in
        deploy.*.env|deploy.env|deploy.env.bak) continue ;;
      esac
      _has_other=1
      break
    done < <(find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)
    if [[ "$_has_other" == "1" ]]; then
      die "existing non-git directory ${INSTALL_DIR} is not empty; refusing to delete it (choose a clean ACP_INSTALL_DIR)"
    fi
  fi

  # Move out of INSTALL_DIR if $PWD is inside it so replacing INSTALL_DIR never orphans $PWD.
  case "${PWD:-}" in
    "$INSTALL_DIR"|"$INSTALL_DIR"/*) cd "$HOME" 2>/dev/null || cd /tmp ;;
  esac
  if [[ -f "$INSTALL_DIR/deploy.env" ]]; then
    cp -f "$INSTALL_DIR/deploy.env" "$INSTALL_DIR/deploy.env.bak" 2>/dev/null || true
    rm -f "$INSTALL_DIR/deploy.env" 2>/dev/null || true
  fi
  _updated=0
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    log "Updating AI Control Plane in ${INSTALL_DIR} (${REPO_REF})"
    rm -f "$INSTALL_DIR/.git/index.lock" 2>/dev/null || true
    # A pinned release (ACP_REF other than main) is fetched as exactly that ref and never falls back to HEAD.
    if git -C "$INSTALL_DIR" remote set-url origin -- "$REPO_URL" >/dev/null 2>&1 \
        && (git -C "$INSTALL_DIR" fetch --depth 1 --quiet origin "$REPO_REF" >/dev/null 2>&1 \
            || { [[ "$REPO_REF" == "main" ]] && git -C "$INSTALL_DIR" fetch --depth 1 --quiet origin HEAD >/dev/null 2>&1; }); then
      if ! git -C "$INSTALL_DIR" cat-file -e FETCH_HEAD:scripts/install_all.sh >/dev/null 2>&1 \
          || ! git -C "$INSTALL_DIR" cat-file -e FETCH_HEAD:scripts/deploy.sh >/dev/null 2>&1; then
        die "fetched ${REPO_URL} (${REPO_REF}) does not contain scripts/install_all.sh and scripts/deploy.sh (use v2.12.0 or newer); existing checkout in ${INSTALL_DIR} was kept untouched"
      fi
      if git -C "$INSTALL_DIR" checkout -f -B main FETCH_HEAD >/dev/null 2>&1 \
          && git -C "$INSTALL_DIR" reset --hard --quiet FETCH_HEAD >/dev/null 2>&1; then
        _updated=1
      fi
    else
      info "existing checkout could not be fast-updated; performing clean re-clone..."
    fi
  fi
  if [[ "$_updated" != "1" ]]; then
    _clone_parent="$(dirname "$INSTALL_DIR")"
    mkdir -p "$_clone_parent" 2>/dev/null || true
    _clone_tmp="$(umask 077; mktemp -d "${_clone_parent}/.acp-clone.XXXXXX" 2>/dev/null || mktemp -d)"
    log "Downloading AI Control Plane (${REPO_REF}) into ${INSTALL_DIR}"
    if ! git -c advice.detachedHead=false clone --depth 1 --branch "$REPO_REF" -- "$REPO_URL" "$_clone_tmp"; then
      rm -rf "$_clone_tmp"
      die "failed to clone ${REPO_URL} (${REPO_REF}); existing files in ${INSTALL_DIR} were kept untouched"
    fi
    if [[ ! -f "$_clone_tmp/scripts/install_all.sh" || ! -f "$_clone_tmp/scripts/deploy.sh" ]]; then
      rm -rf "$_clone_tmp"
      die "cloned ${REPO_URL} (${REPO_REF}) does not contain scripts/install_all.sh and scripts/deploy.sh (use v2.12.0 or newer)"
    fi
    if [[ -d "$INSTALL_DIR" ]]; then
      for _kept in "$INSTALL_DIR"/deploy.*.env "$INSTALL_DIR/deploy.env.bak"; do
        [[ -f "$_kept" ]] && cp -p "$_kept" "$_clone_tmp/" 2>/dev/null || true
      done
      rm -rf "$INSTALL_DIR"
    fi
    mv "$_clone_tmp" "$INSTALL_DIR"
  fi
  if [[ ! -f "$INSTALL_DIR/scripts/install_all.sh" || ! -f "$INSTALL_DIR/scripts/deploy.sh" ]]; then
    die "checkout at ${INSTALL_DIR} (${REPO_REF}) does not contain scripts/install_all.sh and scripts/deploy.sh (use v2.12.0 or newer)"
  fi
  chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
  export _ACP_INSTALL_ALL_BOOTSTRAPPED=1
  unset _ACP_INSTALL_ALL_CLEANUP_DIR
  exec bash "$INSTALL_DIR/scripts/install_all.sh" ${1+"$@"}
fi

TMP_CAPS_CLONE=""
TMP_PROBE_HDR=""
EPHEMERAL_ROOT=""
if [[ -n "${_ACP_INSTALL_ALL_CLEANUP_DIR:-}" \
      && "$_ACP_INSTALL_ALL_CLEANUP_DIR" == "${TMPDIR:-/tmp}/acp-install-all."* \
      && "$_ACP_INSTALL_ALL_CLEANUP_DIR" != *".."* \
      && -d "$_ACP_INSTALL_ALL_CLEANUP_DIR" ]]; then
  _ephemeral_real="$(cd "$_ACP_INSTALL_ALL_CLEANUP_DIR" 2>/dev/null && pwd -P || true)"
  _root_real="$(cd "$ROOT_DIR" 2>/dev/null && pwd -P || true)"
  if [[ -n "$_ephemeral_real" && "$_ephemeral_real" == "$_root_real" ]]; then
    EPHEMERAL_ROOT="$_ephemeral_real"
  fi
fi
cleanup() {
  if [[ -n "${TMP_PROBE_HDR:-}" && -f "$TMP_PROBE_HDR" ]]; then
    rm -f "$TMP_PROBE_HDR"
  fi
  if [[ -n "${TMP_CAPS_CLONE:-}" && -d "$TMP_CAPS_CLONE" ]]; then
    rm -rf "$TMP_CAPS_CLONE"
  fi
  if [[ -n "${EPHEMERAL_ROOT:-}" && -d "$EPHEMERAL_ROOT" ]]; then
    rm -rf "$EPHEMERAL_ROOT"
  fi
}
trap cleanup EXIT

PROJECT_ID=""
MANAGED_PROJECTS=""
REGION=""
REGION_EXPLICIT=0
RESOLVED_REGION=""
TIMEZONE=""
ACCESS_MODE=""
ADMINS=""
VIEWERS=""
BILLING_ACCOUNT=""
DENY_ATTACHMENT=""
ENFORCEMENT_MODE=""
GRANT_ORG_ROLES=0
NO_AUTO_DISCOVER=0
SCOPE_TYPE=""
SCOPE_IDS=""
INVOKER_MEMBERS=""
KMS_KEY=""
DATASET_KMS_KEY=""
VPC_NETWORK=""
VPC_SUBNET=""
VPC_EGRESS=""
INGRESS=""
PUBLIC_BASE_URL=""
WORKER_POOL=""
ACP_IMAGE=""
CAPS_IMAGE=""
OAUTH_CLIENT_JSON=""
IAP_OAUTH_CLIENT_JSON=""
SKIP_CAPS_PROBE=0
RESET_ADMIN_PASSWORD=0
CAPS_API_DIR=""
CAPS_SERVICE_NAME="gcp-ai-usage-caps-api"
ACP_SERVICE_NAME="ai-control-plane"
CAPS_ONLY=0
DRY_RUN=0
REBUILD=0
AUTO_YES=0

require_opt_val() {
  local flag="$1"
  local val="${2-}"
  [[ -n "$val" && "$val" != --* ]] || die "option ${flag} requires a value"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)
      require_opt_val "$1" "${2-}"
      PROJECT_ID="$2"; shift 2 ;;
    --project=*)
      PROJECT_ID="${1#*=}"; shift ;;
    --managed-projects|--link-projects)
      require_opt_val "$1" "${2-}"
      MANAGED_PROJECTS="$2"; shift 2 ;;
    --managed-projects=*|--link-projects=*)
      MANAGED_PROJECTS="${1#*=}"; shift ;;
    --region)
      require_opt_val "$1" "${2-}"
      REGION="$2"; REGION_EXPLICIT=1; shift 2 ;;
    --region=*)
      REGION="${1#*=}"; REGION_EXPLICIT=1; shift ;;
    --timezone)
      require_opt_val "$1" "${2-}"
      TIMEZONE="$2"; shift 2 ;;
    --timezone=*)
      TIMEZONE="${1#*=}"; shift ;;
    --access-mode)
      require_opt_val "$1" "${2-}"
      ACCESS_MODE="$2"; shift 2 ;;
    --access-mode=*)
      ACCESS_MODE="${1#*=}"; shift ;;
    --admins|--admin)
      require_opt_val "$1" "${2-}"
      ADMINS="$2"; shift 2 ;;
    --admins=*|--admin=*)
      ADMINS="${1#*=}"; shift ;;
    --viewers|--viewer|--allowed-users)
      require_opt_val "$1" "${2-}"
      VIEWERS="$2"; shift 2 ;;
    --viewers=*|--viewer=*|--allowed-users=*)
      VIEWERS="${1#*=}"; shift ;;
    --billing-account)
      require_opt_val "$1" "${2-}"
      BILLING_ACCOUNT="$2"; shift 2 ;;
    --billing-account=*)
      BILLING_ACCOUNT="${1#*=}"; shift ;;
    --deny-attachment)
      require_opt_val "$1" "${2-}"
      DENY_ATTACHMENT="$2"; shift 2 ;;
    --deny-attachment=*)
      DENY_ATTACHMENT="${1#*=}"; shift ;;
    --mode)
      require_opt_val "$1" "${2-}"
      ENFORCEMENT_MODE="$2"; shift 2 ;;
    --mode=*)
      ENFORCEMENT_MODE="${1#*=}"; shift ;;
    --grant-org-roles)
      GRANT_ORG_ROLES=1; shift ;;
    --scope-type)
      require_opt_val "$1" "${2-}"
      SCOPE_TYPE="$2"; shift 2 ;;
    --scope-type=*)
      SCOPE_TYPE="${1#*=}"; shift ;;
    --scope-ids)
      require_opt_val "$1" "${2-}"
      SCOPE_IDS="$2"; shift 2 ;;
    --scope-ids=*)
      SCOPE_IDS="${1#*=}"; shift ;;
    --invoker-members)
      require_opt_val "$1" "${2-}"
      INVOKER_MEMBERS="$2"; shift 2 ;;
    --invoker-members=*)
      INVOKER_MEMBERS="${1#*=}"; shift ;;
    --kms-key)
      require_opt_val "$1" "${2-}"
      KMS_KEY="$2"; shift 2 ;;
    --kms-key=*)
      KMS_KEY="${1#*=}"; shift ;;
    --dataset-kms-key)
      require_opt_val "$1" "${2-}"
      DATASET_KMS_KEY="$2"; shift 2 ;;
    --dataset-kms-key=*)
      DATASET_KMS_KEY="${1#*=}"; shift ;;
    --vpc-network)
      require_opt_val "$1" "${2-}"
      VPC_NETWORK="$2"; shift 2 ;;
    --vpc-network=*)
      VPC_NETWORK="${1#*=}"; shift ;;
    --vpc-subnet)
      require_opt_val "$1" "${2-}"
      VPC_SUBNET="$2"; shift 2 ;;
    --vpc-subnet=*)
      VPC_SUBNET="${1#*=}"; shift ;;
    --vpc-egress)
      require_opt_val "$1" "${2-}"
      VPC_EGRESS="$2"; shift 2 ;;
    --vpc-egress=*)
      VPC_EGRESS="${1#*=}"; shift ;;
    --ingress)
      require_opt_val "$1" "${2-}"
      INGRESS="$2"; shift 2 ;;
    --ingress=*)
      INGRESS="${1#*=}"; shift ;;
    --public-base-url)
      require_opt_val "$1" "${2-}"
      PUBLIC_BASE_URL="$2"; shift 2 ;;
    --public-base-url=*)
      PUBLIC_BASE_URL="${1#*=}"; shift ;;
    --worker-pool)
      require_opt_val "$1" "${2-}"
      WORKER_POOL="$2"; shift 2 ;;
    --worker-pool=*)
      WORKER_POOL="${1#*=}"; shift ;;
    --image)
      require_opt_val "$1" "${2-}"
      ACP_IMAGE="$2"; shift 2 ;;
    --image=*)
      ACP_IMAGE="${1#*=}"; shift ;;
    --caps-image)
      require_opt_val "$1" "${2-}"
      CAPS_IMAGE="$2"; shift 2 ;;
    --caps-image=*)
      CAPS_IMAGE="${1#*=}"; shift ;;
    --oauth-client-json)
      require_opt_val "$1" "${2-}"
      OAUTH_CLIENT_JSON="$2"; shift 2 ;;
    --oauth-client-json=*)
      OAUTH_CLIENT_JSON="${1#*=}"; shift ;;
    --iap-oauth-client-json)
      require_opt_val "$1" "${2-}"
      IAP_OAUTH_CLIENT_JSON="$2"; shift 2 ;;
    --iap-oauth-client-json=*)
      IAP_OAUTH_CLIENT_JSON="${1#*=}"; shift ;;
    --skip-caps-probe)
      SKIP_CAPS_PROBE=1; shift ;;
    --reset-admin-password)
      RESET_ADMIN_PASSWORD=1; shift ;;
    --no-auto-discover-projects)
      NO_AUTO_DISCOVER=1; shift ;;
    --caps-api-dir)
      require_opt_val "$1" "${2-}"
      CAPS_API_DIR="$2"; shift 2 ;;
    --caps-api-dir=*)
      CAPS_API_DIR="${1#*=}"; shift ;;
    --caps-service-name)
      require_opt_val "$1" "${2-}"
      CAPS_SERVICE_NAME="$2"; shift 2 ;;
    --caps-service-name=*)
      CAPS_SERVICE_NAME="${1#*=}"; shift ;;
    --service-name)
      require_opt_val "$1" "${2-}"
      ACP_SERVICE_NAME="$2"; shift 2 ;;
    --service-name=*)
      ACP_SERVICE_NAME="${1#*=}"; shift ;;
    --caps-only)
      CAPS_ONLY=1; shift ;;
    --dry-run)
      DRY_RUN=1; shift ;;
    --rebuild)
      REBUILD=1; shift ;;
    -y|--yes)
      AUTO_YES=1; shift ;;
    -h|--help)
      usage 0 ;;
    *)
      die "unknown option: $1 (run with --help for usage)" ;;
  esac
done

# ---------------------------------------------------------------------------
# Strict input validation
# ---------------------------------------------------------------------------

[[ -n "$PROJECT_ID" ]] || die "--project HUB is required (run with --help for usage)"
[[ "$PROJECT_ID" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] \
  || die "invalid --project '${PROJECT_ID}': must be a valid GCP project ID"
if [[ "$REGION_EXPLICIT" == "1" ]]; then
  [[ "$REGION" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] \
    || die "invalid --region '${REGION}': expected a GCP region such as asia-northeast3"
  RESOLVED_REGION="$REGION"
fi
if [[ -n "$MANAGED_PROJECTS" && "$MANAGED_PROJECTS" != "none" ]]; then
  IFS=',' read -r -a _mp_check <<<"$MANAGED_PROJECTS"
  for _p in "${_mp_check[@]}"; do
    _p="$(printf '%s' "$_p" | tr -d '[:space:]')"
    [[ -z "$_p" ]] && continue
    [[ "$_p" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] \
      || die "invalid project ID '${_p}' in --managed-projects"
  done
fi
if [[ -n "$TIMEZONE" ]]; then
  [[ "$TIMEZONE" =~ ^[A-Za-z_]+(/[A-Za-z0-9_+-]+)*$ ]] \
    || die "invalid --timezone '${TIMEZONE}': expected an IANA timezone such as Asia/Seoul or UTC"
fi
if [[ -n "$ACCESS_MODE" ]]; then
  case "$ACCESS_MODE" in
    google|password|iap|google_oauth) ;;
    *) die "invalid --access-mode '${ACCESS_MODE}': must be google, password, iap, or google_oauth" ;;
  esac
fi
if [[ -n "$BILLING_ACCOUNT" ]]; then
  [[ "$BILLING_ACCOUNT" =~ ^[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}$ ]] \
    || die "invalid --billing-account '${BILLING_ACCOUNT}': expected XXXXXX-XXXXXX-XXXXXX"
fi
if [[ -n "$DENY_ATTACHMENT" ]]; then
  case "$DENY_ATTACHMENT" in
    projects|scope|auto) ;;
    *) die "invalid --deny-attachment '${DENY_ATTACHMENT}': must be projects, scope, or auto" ;;
  esac
fi
if [[ -n "$ENFORCEMENT_MODE" ]]; then
  case "$ENFORCEMENT_MODE" in
    manual|auto) ;;
    *) die "invalid --mode '${ENFORCEMENT_MODE}': must be manual or auto" ;;
  esac
fi
if [[ -n "$SCOPE_TYPE" ]]; then
  case "$SCOPE_TYPE" in
    projects|folder|organization) ;;
    *) die "invalid --scope-type '${SCOPE_TYPE}': must be projects, folder, or organization" ;;
  esac
fi
if [[ -n "$VPC_EGRESS" ]]; then
  case "$VPC_EGRESS" in
    all-traffic|private-ranges-only) ;;
    *) die "invalid --vpc-egress '${VPC_EGRESS}': must be all-traffic or private-ranges-only" ;;
  esac
fi
if [[ -n "$INGRESS" ]]; then
  case "$INGRESS" in
    all|internal|internal-and-cloud-load-balancing) ;;
    *) die "invalid --ingress '${INGRESS}': must be all, internal, or internal-and-cloud-load-balancing" ;;
  esac
fi
if [[ -n "$KMS_KEY" && "$KMS_KEY" != "auto" ]]; then
  [[ "$KMS_KEY" =~ ^projects/[a-z][a-z0-9.:-]{4,99}/locations/[a-z0-9-]+/keyRings/[A-Za-z0-9_-]+/cryptoKeys/[A-Za-z0-9_-]+$ ]] \
    || die "invalid --kms-key '${KMS_KEY}': expected 'auto' or full Cloud KMS crypto key resource name"
fi
if [[ -n "$DATASET_KMS_KEY" ]]; then
  [[ "$DATASET_KMS_KEY" =~ ^projects/[a-z][a-z0-9.:-]{4,99}/locations/[a-z0-9-]+/keyRings/[A-Za-z0-9_-]+/cryptoKeys/[A-Za-z0-9_-]+$ ]] \
    || die "invalid --dataset-kms-key '${DATASET_KMS_KEY}': expected full Cloud KMS crypto key resource name"
fi
[[ "$CAPS_SERVICE_NAME" =~ ^[a-z][a-z0-9-]{1,61}[a-z0-9]$ ]] \
  || die "invalid --caps-service-name '${CAPS_SERVICE_NAME}'"
[[ "$ACP_SERVICE_NAME" =~ ^[a-z][a-z0-9-]{1,61}[a-z0-9]$ ]] \
  || die "invalid --service-name '${ACP_SERVICE_NAME}'"

# Read pinned Caps API release tag + commit directly from scripts/deploy.sh (single source of truth).
extract_deploy_pin() {
  local var_name="$1"
  local line=""
  line="$(grep -E "^readonly ${var_name}=\"[^\"]+\"" "${ROOT_DIR}/scripts/deploy.sh" | head -n 1 || true)"
  [[ -n "$line" ]] || die "could not read ${var_name} from scripts/deploy.sh"
  printf '%s' "$line" | sed -E 's/^readonly [^=]+="([^"]+)"/\1/'
}

CAPS_PIN_TAG="$(extract_deploy_pin CAPS_UPGRADE_TAG)"
CAPS_PIN_COMMIT="$(extract_deploy_pin CAPS_UPGRADE_COMMIT)"
[[ "$CAPS_PIN_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "invalid CAPS_UPGRADE_TAG pin '${CAPS_PIN_TAG}'"
[[ "$CAPS_PIN_COMMIT" =~ ^[0-9a-f]{40}$ ]] || die "invalid CAPS_UPGRADE_COMMIT pin '${CAPS_PIN_COMMIT}'"

# ---------------------------------------------------------------------------
# Resolve Caps API directory (local checkout or pinned verified clone)
# ---------------------------------------------------------------------------

CAPS_WORK_DIR=""
CAPS_ENTRY_MODE=""
if [[ -n "$CAPS_API_DIR" ]]; then
  [[ -d "$CAPS_API_DIR" ]] || die "--caps-api-dir '${CAPS_API_DIR}' does not exist"
  CAPS_WORK_DIR="$(cd "$CAPS_API_DIR" && pwd)"
  if [[ -f "${CAPS_WORK_DIR}/scripts/install.sh" ]]; then
    CAPS_ENTRY_MODE="install"
  elif [[ -f "${CAPS_WORK_DIR}/scripts/deploy.sh" ]]; then
    CAPS_ENTRY_MODE="legacy"
  else
    die "--caps-api-dir '${CAPS_WORK_DIR}' does not contain scripts/install.sh or scripts/deploy.sh"
  fi
  info "using local Caps API checkout: ${CAPS_WORK_DIR}"
else
  if [[ "$DRY_RUN" == "1" ]]; then
    CAPS_WORK_DIR="<pinned-clone:${CAPS_PIN_TAG}@${CAPS_PIN_COMMIT:0:12}>"
    CAPS_ENTRY_MODE="install"
    log "Step 0/4: Resolve pinned Caps API release (${CAPS_PIN_TAG} @ ${CAPS_PIN_COMMIT:0:12})"
    info "[dry-run] git clone --depth 1 --branch ${CAPS_PIN_TAG} ${CAPS_REPO_URL} <secure-tmp-dir>"
    info "[dry-run] verify git rev-parse HEAD == ${CAPS_PIN_COMMIT}"
  else
    command -v git >/dev/null || die "git is required when --caps-api-dir is not provided"
    log "Step 0/4: Download pinned Caps API release (${CAPS_PIN_TAG} @ ${CAPS_PIN_COMMIT:0:12})"
    TMP_CAPS_CLONE="$(umask 077; mktemp -d "${TMPDIR:-/tmp}/acp-caps-api.XXXXXX")"
    git -c advice.detachedHead=false clone --depth 1 --branch "$CAPS_PIN_TAG" "$CAPS_REPO_URL" "$TMP_CAPS_CLONE"
    GOT_COMMIT="$(git -C "$TMP_CAPS_CLONE" rev-parse HEAD)"
    if [[ "$GOT_COMMIT" != "$CAPS_PIN_COMMIT" ]]; then
      die "Caps API supply-chain mismatch: tag ${CAPS_PIN_TAG} resolved to ${GOT_COMMIT}, expected ${CAPS_PIN_COMMIT}"
    fi
    CAPS_WORK_DIR="$TMP_CAPS_CLONE"
    if [[ -f "${CAPS_WORK_DIR}/scripts/install.sh" ]]; then
      CAPS_ENTRY_MODE="install"
    elif [[ -f "${CAPS_WORK_DIR}/scripts/deploy.sh" ]]; then
      CAPS_ENTRY_MODE="legacy"
    else
      die "pinned Caps API checkout does not contain scripts/install.sh or scripts/deploy.sh"
    fi
    info "verified Caps API commit ${GOT_COMMIT}"
  fi
fi

# ---------------------------------------------------------------------------
# Build exact argument lists for Caps API and AI Control Plane
# ---------------------------------------------------------------------------

CAPS_ARGS=(--project "$PROJECT_ID" --service-name "$CAPS_SERVICE_NAME")
[[ "$REGION_EXPLICIT" == "1" ]] && CAPS_ARGS+=(--region "$REGION")
[[ -n "$MANAGED_PROJECTS" ]] && CAPS_ARGS+=(--managed-projects "$MANAGED_PROJECTS")
[[ -n "$TIMEZONE" ]] && CAPS_ARGS+=(--timezone "$TIMEZONE")
[[ -n "$BILLING_ACCOUNT" ]] && CAPS_ARGS+=(--billing-account "$BILLING_ACCOUNT")
[[ -n "$DENY_ATTACHMENT" ]] && CAPS_ARGS+=(--deny-attachment "$DENY_ATTACHMENT")
[[ -n "$ENFORCEMENT_MODE" ]] && CAPS_ARGS+=(--mode "$ENFORCEMENT_MODE")
[[ "$GRANT_ORG_ROLES" == "1" ]] && CAPS_ARGS+=(--grant-org-roles)
[[ -n "$SCOPE_TYPE" ]] && CAPS_ARGS+=(--scope-type "$SCOPE_TYPE")
[[ -n "$SCOPE_IDS" ]] && CAPS_ARGS+=(--scope-ids "$SCOPE_IDS")
[[ -n "$INVOKER_MEMBERS" ]] && CAPS_ARGS+=(--invoker-members "$INVOKER_MEMBERS")
[[ -n "$KMS_KEY" ]] && CAPS_ARGS+=(--kms-key "$KMS_KEY")
[[ -n "$DATASET_KMS_KEY" ]] && CAPS_ARGS+=(--dataset-kms-key "$DATASET_KMS_KEY")
[[ -n "$VPC_NETWORK" ]] && CAPS_ARGS+=(--vpc-network "$VPC_NETWORK")
[[ -n "$VPC_SUBNET" ]] && CAPS_ARGS+=(--vpc-subnet "$VPC_SUBNET")
[[ -n "$VPC_EGRESS" ]] && CAPS_ARGS+=(--vpc-egress "$VPC_EGRESS")
[[ -n "$WORKER_POOL" ]] && CAPS_ARGS+=(--worker-pool "$WORKER_POOL")
[[ -n "$CAPS_IMAGE" ]] && CAPS_ARGS+=(--image "$CAPS_IMAGE")
[[ "$REBUILD" == "1" ]] && CAPS_ARGS+=(--rebuild)
[[ "$DRY_RUN" == "1" ]] && CAPS_ARGS+=(--dry-run)

_probe_service_meta() {
  local svc="$1" reg="${RESOLVED_REGION:-${REGION:-}}"
  [[ -n "$svc" && -n "$reg" ]] || return 0
  gcloud run services describe "$svc" --project "$PROJECT_ID" --region "$reg" \
    --format='value(metadata.annotations["run.googleapis.com/ingress"],spec.template.metadata.annotations["run.googleapis.com/iap-enabled"],metadata.annotations["run.googleapis.com/iap-enabled"])' \
    2>/dev/null || true
}

CAPS_HEALTH_SUMMARY="HTTP 200 (/v1/health)"
ACP_HEALTH_SUMMARY="HTTP 200 (/health)"

_set_probe_summary() {
  local label="$1" text="$2"
  if [[ "$label" == "Caps API" ]]; then
    CAPS_HEALTH_SUMMARY="$text"
  else
    ACP_HEALTH_SUMMARY="$text"
  fi
}

http_probe_200() {
  local label="$1"
  local url="$2"
  local svc_name="${3:-}"
  local attempts="${INSTALL_ALL_HEALTH_ATTEMPTS:-10}"
  local delay="${INSTALL_ALL_HEALTH_DELAY:-3}"
  local attempt=1 code="" id_tok="" aud="" meta="" svc_ingress="" svc_iap=""
  if [[ "$label" == "Caps API" && "$SKIP_CAPS_PROBE" == "1" ]]; then
    info "${label} health not verified (--skip-caps-probe; skipping external probe)"
    _set_probe_summary "$label" "not verified (--skip-caps-probe)"
    return 0
  fi
  aud="$(printf '%s' "$url" | sed -E 's#^(https?://[^/]+).*#\1#')"
  while [[ $attempt -le $attempts ]]; do
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "$url" 2>/dev/null || true)"
    if [[ "$code" == "200" ]]; then
      info "${label} healthy: GET ${url} -> HTTP 200"
      _set_probe_summary "$label" "HTTP 200 ($( [[ "$label" == "Caps API" ]] && echo "/v1/health" || echo "/health" ))"
      return 0
    fi
    if [[ "$code" == "404" ]]; then
      meta=""
      [[ -n "$svc_name" ]] && meta="$(_probe_service_meta "$svc_name")"
      svc_ingress="$(printf '%s' "$meta" | awk '{print tolower($1)}')"
      if [[ "$label" == "Caps API" ]]; then
        if [[ "$svc_ingress" == "internal" || "$svc_ingress" == "internal-and-cloud-load-balancing" ]]; then
          info "${label} health not verified from this host (HTTP 404; Caps API '${svc_name}' has ingress=${svc_ingress})"
          _set_probe_summary "$label" "not verified (internal ingress)"
          return 0
        fi
      else
        if [[ "$INGRESS" == "internal" || "$INGRESS" == "internal-and-cloud-load-balancing" || "$svc_ingress" == "internal" || "$svc_ingress" == "internal-and-cloud-load-balancing" ]]; then
          info "${label} readiness not verified from this host (HTTP 404; ingress=${svc_ingress:-$INGRESS}; reach via internal VPC or Load Balancer)"
          _set_probe_summary "$label" "not verified (internal ingress)"
          return 0
        fi
      fi
    fi
    if [[ "$code" == "302" && "$label" == "AI Control Plane" ]]; then
      meta=""
      [[ -n "$svc_name" ]] && meta="$(_probe_service_meta "$svc_name")"
      if [[ "$ACCESS_MODE" == "iap" || "$meta" == *true* ]]; then
        info "${label} reachable behind IAP (HTTP 302 redirect; live readiness not verified without an IAP session)"
        _set_probe_summary "$label" "not verified (behind IAP; HTTP 302)"
        return 0
      fi
    fi
    if [[ "$code" == "401" || "$code" == "403" ]]; then
      id_tok="$(gcloud auth print-identity-token --audiences="${aud}" 2>/dev/null | tail -n 1 | tr -d '\r\n' || true)"
      if [[ -z "$id_tok" ]]; then
        id_tok="$(gcloud auth print-identity-token 2>/dev/null | tail -n 1 | tr -d '\r\n' || true)"
      fi
      if [[ -n "$id_tok" ]]; then
        TMP_PROBE_HDR="$(umask 077; mktemp "${TMPDIR:-/tmp}/acp-probe-hdr.XXXXXX")"
        (umask 077; printf 'Authorization: Bearer %s\n' "$id_tok" >"$TMP_PROBE_HDR")
        code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 \
          -H "@${TMP_PROBE_HDR}" "$url" 2>/dev/null || true)"
        rm -f "$TMP_PROBE_HDR"
        TMP_PROBE_HDR=""
        id_tok=""
        if [[ "$code" == "200" ]]; then
          info "${label} healthy (IAM-authenticated): GET ${url} -> HTTP 200"
          _set_probe_summary "$label" "HTTP 200 (IAM-authenticated)"
          return 0
        fi
      fi
      if [[ "$label" == "AI Control Plane" && ( "$code" == "302" || "$code" == "401" || "$code" == "403" ) ]]; then
        meta=""
        [[ -n "$svc_name" ]] && meta="$(_probe_service_meta "$svc_name")"
        if [[ "$ACCESS_MODE" == "iap" || "$meta" == *true* ]]; then
          info "${label} reachable behind IAP (HTTP ${code}; live readiness not verified without an IAP session)"
          _set_probe_summary "$label" "not verified (behind IAP; HTTP ${code})"
          return 0
        fi
      fi
    fi
    if [[ $attempt -lt $attempts ]]; then
      info "${label} probe ${attempt}/${attempts} returned HTTP ${code:-000}; retrying in ${delay}s..."
      sleep "$delay"
    fi
    attempt=$((attempt + 1))
  done
  die "${label} health check failed: GET ${url} returned HTTP ${code:-000} after ${attempts} attempts"
}

resolve_run_service() {
  local svc="$1"
  local url=""
  if [[ "$REGION_EXPLICIT" == "1" ]]; then
    url="$(gcloud run services describe "$svc" --project "$PROJECT_ID" --region "$REGION" \
      --format='value(status.url)' 2>/dev/null | tr -d '[:space:]' || true)"
    [[ -n "$url" && "$url" == https://* ]] \
      || die "could not resolve HTTPS Cloud Run URL for service '${svc}' in ${PROJECT_ID}/${REGION}"
    printf '%s|%s' "$REGION" "${url%/}"
    return 0
  fi
  local rows="" r_found="" u_found="" count=0 _r="" _u=""
  rows="$(gcloud run services list --project "$PROJECT_ID" \
    --filter="metadata.name=${svc}" \
    --format='value(region,status.url)' 2>/dev/null || true)"
  while IFS=$'\t' read -r _r _u; do
    if [[ -z "${_u:-}" && "${_r:-}" == *" "* ]]; then
      _u="${_r##* }"
      _r="${_r%% *}"
    fi
    _r="$(printf '%s' "${_r:-}" | tr -d '[:space:]')"
    _u="$(printf '%s' "${_u:-}" | tr -d '[:space:]')"
    if [[ -z "$_u" && "$_r" == https://* ]]; then
      _u="$_r"
      _r=""
    fi
    [[ -n "$_u" && "$_u" == https://* ]] || continue
    count=$((count + 1))
    if [[ $count -eq 1 ]]; then
      r_found="$_r"
      u_found="$_u"
    fi
  done <<<"$rows"
  if [[ $count -gt 1 ]]; then
    die "multiple Cloud Run services named '${svc}' found in ${PROJECT_ID}; pass --region REGION to select one"
  fi
  [[ -n "$u_found" ]] \
    || die "could not resolve HTTPS Cloud Run URL for service '${svc}' in ${PROJECT_ID} (auto-discovered region)"
  printf '%s|%s' "$r_found" "${u_found%/}"
}

format_caps_teardown_hint() {
  local reg_flag="" mp_flag=""
  [[ -n "${RESOLVED_REGION:-}" ]] && reg_flag=" --region ${RESOLVED_REGION}"
  [[ -n "${MANAGED_PROJECTS:-}" ]] && mp_flag=" --managed-projects ${MANAGED_PROJECTS}"
  if [[ -n "$CAPS_API_DIR" ]]; then
    printf 'bash %s/scripts/teardown.sh --project %s%s%s --service-name %s' \
      "$CAPS_WORK_DIR" "$PROJECT_ID" "$reg_flag" "$mp_flag" "$CAPS_SERVICE_NAME"
  else
    printf 'git clone --depth 1 --branch %s %s /tmp/gcp-ai-usage-caps-api && bash /tmp/gcp-ai-usage-caps-api/scripts/teardown.sh --project %s%s%s --service-name %s' \
      "$CAPS_PIN_TAG" "$CAPS_REPO_URL" "$PROJECT_ID" "$reg_flag" "$mp_flag" "$CAPS_SERVICE_NAME"
  fi
}

format_acp_teardown_hint() {
  local reg_flag="" lp_flag=""
  [[ -n "${RESOLVED_REGION:-}" ]] && reg_flag=" --region ${RESOLVED_REGION}"
  [[ -n "${MANAGED_PROJECTS:-}" ]] && lp_flag=" --link-projects ${MANAGED_PROJECTS}"
  if [[ -n "${EPHEMERAL_ROOT:-}" ]]; then
    printf 'git clone --depth 1 --branch %s %s /tmp/ai-control-plane && bash /tmp/ai-control-plane/scripts/teardown.sh --project %s%s%s' \
      "$REPO_REF" "$REPO_URL" "$PROJECT_ID" "$reg_flag" "$lp_flag"
  else
    printf 'bash %s/scripts/teardown.sh --project %s%s%s' \
      "$ROOT_DIR" "$PROJECT_ID" "$reg_flag" "$lp_flag"
  fi
}

REGION_DISPLAY="${REGION:-auto}"

# ---------------------------------------------------------------------------
# Step 1: Deploy Caps API (via install.sh so prepare.sh + deploy.sh both run)
# ---------------------------------------------------------------------------

log "Step 1/4: Deploy Caps API (${CAPS_SERVICE_NAME} -> ${PROJECT_ID}/${REGION_DISPLAY})"
if [[ "$DRY_RUN" == "1" ]]; then
  if [[ "$CAPS_ENTRY_MODE" == "install" ]]; then
    info "[dry-run] bash ${CAPS_WORK_DIR}/scripts/install.sh ${CAPS_ARGS[*]}"
  else
    if [[ -f "${CAPS_WORK_DIR}/scripts/prepare.sh" ]]; then
      info "[dry-run] bash ${CAPS_WORK_DIR}/scripts/prepare.sh ${CAPS_ARGS[*]}"
    fi
    info "[dry-run] bash ${CAPS_WORK_DIR}/scripts/deploy.sh ${CAPS_ARGS[*]}"
  fi
else
  if [[ "$CAPS_ENTRY_MODE" == "install" ]]; then
    bash "${CAPS_WORK_DIR}/scripts/install.sh" "${CAPS_ARGS[@]}"
  else
    if [[ -f "${CAPS_WORK_DIR}/scripts/prepare.sh" ]]; then
      bash "${CAPS_WORK_DIR}/scripts/prepare.sh" "${CAPS_ARGS[@]}"
    fi
    bash "${CAPS_WORK_DIR}/scripts/deploy.sh" "${CAPS_ARGS[@]}"
  fi
fi

# ---------------------------------------------------------------------------
# Step 2: Verify Caps API Health
# ---------------------------------------------------------------------------

log "Step 2/4: Verify Caps API health (GET /v1/health)"
if [[ "$DRY_RUN" == "1" ]]; then
  CAPS_URL="https://${CAPS_SERVICE_NAME}-dryrun.example.run.app"
  if [[ "$REGION_EXPLICIT" == "1" ]]; then
    info "[dry-run] resolve URL via: gcloud run services describe ${CAPS_SERVICE_NAME} --project ${PROJECT_ID} --region ${REGION} --format='value(status.url)'"
  else
    info "[dry-run] auto-discover region & URL via: gcloud run services list --project ${PROJECT_ID} --filter=\"metadata.name=${CAPS_SERVICE_NAME}\" --format='value(region,status.url)'"
  fi
  info "[dry-run] verify HTTP 200: GET ${CAPS_URL}/v1/health"
else
  _caps_resolved="$(resolve_run_service "$CAPS_SERVICE_NAME")"
  _caps_region="${_caps_resolved%%|*}"
  CAPS_URL="${_caps_resolved#*|}"
  [[ -n "$_caps_region" ]] && RESOLVED_REGION="$_caps_region"
  http_probe_200 "Caps API" "${CAPS_URL}/v1/health" "$CAPS_SERVICE_NAME"
fi

if [[ "$CAPS_ONLY" == "1" ]]; then
  log "Unified install complete (--caps-only)"
  cat <<SUMMARY
  Hub project      : ${PROJECT_ID}
  Managed projects : ${MANAGED_PROJECTS:-none}
  Region           : ${RESOLVED_REGION:-auto (inherit existing or asia-northeast3)}
  Caps API URL     : ${CAPS_URL}
  Caps API health  : $([[ "$DRY_RUN" == "1" ]] && echo "dry-run" || echo "${CAPS_HEALTH_SUMMARY}")
  AI Control Plane : skipped (--caps-only)

  Teardown:
    $(format_caps_teardown_hint)
SUMMARY
  exit 0
fi

# ---------------------------------------------------------------------------
# Step 3: Deploy AI Control Plane wired to Caps API
# ---------------------------------------------------------------------------

ACP_ARGS=(
  --project "$PROJECT_ID"
  --service-name "$ACP_SERVICE_NAME"
  --caps-api-url "$CAPS_URL"
  --caps-api-project "$PROJECT_ID"
)
[[ "$REGION_EXPLICIT" == "1" ]] && ACP_ARGS+=(--region "$REGION")
[[ -n "$MANAGED_PROJECTS" ]] && ACP_ARGS+=(--link-projects "$MANAGED_PROJECTS")
[[ -n "$ACCESS_MODE" ]] && ACP_ARGS+=(--access-mode "$ACCESS_MODE")
[[ -n "$ADMINS" ]] && ACP_ARGS+=(--admins "$ADMINS")
[[ -n "$VIEWERS" ]] && ACP_ARGS+=(--viewers "$VIEWERS")
[[ -n "$BILLING_ACCOUNT" ]] && ACP_ARGS+=(--billing-account "$BILLING_ACCOUNT")
[[ -n "$KMS_KEY" ]] && ACP_ARGS+=(--kms-key "$KMS_KEY")
[[ -n "$DATASET_KMS_KEY" ]] && ACP_ARGS+=(--dataset-kms-key "$DATASET_KMS_KEY")
[[ -n "$VPC_NETWORK" ]] && ACP_ARGS+=(--vpc-network "$VPC_NETWORK")
[[ -n "$VPC_SUBNET" ]] && ACP_ARGS+=(--vpc-subnet "$VPC_SUBNET")
[[ -n "$VPC_EGRESS" ]] && ACP_ARGS+=(--vpc-egress "$VPC_EGRESS")
[[ -n "$INGRESS" ]] && ACP_ARGS+=(--ingress "$INGRESS")
[[ -n "$PUBLIC_BASE_URL" ]] && ACP_ARGS+=(--public-base-url "$PUBLIC_BASE_URL")
[[ -n "$WORKER_POOL" ]] && ACP_ARGS+=(--worker-pool "$WORKER_POOL")
[[ -n "$ACP_IMAGE" ]] && ACP_ARGS+=(--image "$ACP_IMAGE")
[[ -n "$OAUTH_CLIENT_JSON" ]] && ACP_ARGS+=(--oauth-client-json "$OAUTH_CLIENT_JSON")
[[ -n "$IAP_OAUTH_CLIENT_JSON" ]] && ACP_ARGS+=(--iap-oauth-client-json "$IAP_OAUTH_CLIENT_JSON")
[[ "$SKIP_CAPS_PROBE" == "1" ]] && ACP_ARGS+=(--skip-caps-probe)
[[ "$RESET_ADMIN_PASSWORD" == "1" ]] && ACP_ARGS+=(--reset-admin-password)
[[ "$NO_AUTO_DISCOVER" == "1" ]] && ACP_ARGS+=(--no-auto-discover-projects)
[[ "$DRY_RUN" == "1" ]] && ACP_ARGS+=(--dry-run)
[[ "$AUTO_YES" == "1" ]] && ACP_ARGS+=(--yes)

ACP_ENV=(CAPS_API_SERVICE="$CAPS_SERVICE_NAME")
[[ -n "$TIMEZONE" ]] && ACP_ENV+=(WORKSPACE_TIMEZONE="$TIMEZONE")

log "Step 3/4: Deploy AI Control Plane (${ACP_SERVICE_NAME} -> ${PROJECT_ID}/${RESOLVED_REGION:-${REGION_DISPLAY}})"
if [[ "$DRY_RUN" == "1" ]]; then
  info "[dry-run] ${ACP_ENV[*]} bash ${ROOT_DIR}/scripts/deploy.sh ${ACP_ARGS[*]}"
else
  env "${ACP_ENV[@]}" bash "${ROOT_DIR}/scripts/deploy.sh" "${ACP_ARGS[@]}"
fi

# ---------------------------------------------------------------------------
# Step 4: Verify AI Control Plane Health
# ---------------------------------------------------------------------------

log "Step 4/4: Verify AI Control Plane health (GET /health)"
if [[ "$DRY_RUN" == "1" ]]; then
  ACP_URL="https://${ACP_SERVICE_NAME}-dryrun.example.run.app"
  if [[ "$REGION_EXPLICIT" == "1" ]]; then
    info "[dry-run] resolve URL via: gcloud run services describe ${ACP_SERVICE_NAME} --project ${PROJECT_ID} --region ${REGION} --format='value(status.url)'"
  else
    info "[dry-run] auto-discover region & URL via: gcloud run services list --project ${PROJECT_ID} --filter=\"metadata.name=${ACP_SERVICE_NAME}\" --format='value(region,status.url)'"
  fi
  info "[dry-run] verify HTTP 200: GET ${ACP_URL}/health"
else
  _acp_resolved="$(resolve_run_service "$ACP_SERVICE_NAME")"
  _acp_region="${_acp_resolved%%|*}"
  ACP_URL="${_acp_resolved#*|}"
  [[ -n "$_acp_region" && -z "${RESOLVED_REGION:-}" ]] && RESOLVED_REGION="$_acp_region"
  http_probe_200 "AI Control Plane" "${ACP_URL}/health" "$ACP_SERVICE_NAME"
fi

log "Unified install complete"
cat <<SUMMARY
  Hub project      : ${PROJECT_ID}
  Managed projects : ${MANAGED_PROJECTS:-none}
  Region           : ${RESOLVED_REGION:-auto (inherit existing or asia-northeast3)}
  Timezone         : ${TIMEZONE:-default}
  Caps API URL     : ${CAPS_URL}
  Caps API health  : $([[ "$DRY_RUN" == "1" ]] && echo "dry-run" || echo "${CAPS_HEALTH_SUMMARY}")
  Dashboard URL    : ${ACP_URL}
  Dashboard health : $([[ "$DRY_RUN" == "1" ]] && echo "dry-run" || echo "${ACP_HEALTH_SUMMARY}")

  Teardown (both services):
    $(format_acp_teardown_hint)
    $(format_caps_teardown_hint)
SUMMARY
