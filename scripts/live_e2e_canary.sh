#!/usr/bin/env bash
# Zero-hardcoded-env Full-Stack Live E2E Canary (Gate-5 + Gate-6 compliant).
#
# Creates 3 fresh blank projects (Hub + Spoke A + Spoke B) under the caller-specified organization
# (or folder) with an immutable pre_snapshot.json and append-before-create manifest.jsonl, runs
# scripts/install_all.sh (full stack or --caps-only), verifies live endpoints + upgrade idempotency
# + Headless Chrome UI smoke, then deletes ONLY test-created projects in reverse order and proves
# zero leftovers and zero pre-existing mutations via pre/post snapshot diff.
#
# Usage:
#   bash scripts/live_e2e_canary.sh --org-id ID --billing-account ID [--region asia-northeast3] [--caps-only] [--dry-run]
set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CAPS_REPO_URL="${CAPS_API_REPO_URL:-https://github.com/ldu1225/gcp-ai-usage-caps-api.git}"

log()  { printf '\n==> [canary] %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '    warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'HELP'
Full-Stack Live E2E Canary (Blank Hub + Spoke A + Spoke B -> Install -> Verify -> Upgrade -> Cleanup Proof)

Usage:
  bash scripts/live_e2e_canary.sh --org-id ID --billing-account ID [options]

Options:
  --org-id ID                 Google Cloud organization ID (digits, required)
  --billing-account ID        Cloud Billing account ID (XXXXXX-XXXXXX-XXXXXX, required)
  --folder-id ID              Optional parent folder ID (creates canary projects inside this folder)
  --region REGION             Deployment region (default: asia-northeast3)
  --timezone TZ               IANA timezone (default: Asia/Seoul)
  --prefix PREFIX             Short lowercase prefix for ephemeral projects (default: acp-canary)
  --caps-api-dir PATH         Local gcp-ai-usage-caps-api checkout (forwarded to install_all.sh)
  --caps-only                 Run Caps API standalone canary only
  --skip-ui-smoke             Skip Headless Chrome UI smoke step
  --keep-on-failure           Leave canary projects intact on failure for debugging (default: always clean up)
  --dry-run                   Print full canary plan and verify dry-run commands without creating projects
  -h, --help                  Show this help
HELP
  exit "${1:-0}"
}

ORG_ID=""
BILLING_ACCOUNT=""
FOLDER_ID=""
REGION="asia-northeast3"
TIMEZONE="Asia/Seoul"
PREFIX="acp-canary"
CAPS_API_DIR=""
CAPS_ONLY=0
SKIP_UI_SMOKE=0
KEEP_ON_FAILURE=0
DRY_RUN=0

require_opt_val() {
  local flag="$1"
  local val="${2-}"
  [[ -n "$val" && "$val" != --* ]] || die "option ${flag} requires a value"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --org-id)
      require_opt_val "$1" "${2-}"; ORG_ID="$2"; shift 2 ;;
    --org-id=*)
      ORG_ID="${1#*=}"; shift ;;
    --billing-account)
      require_opt_val "$1" "${2-}"; BILLING_ACCOUNT="$2"; shift 2 ;;
    --billing-account=*)
      BILLING_ACCOUNT="${1#*=}"; shift ;;
    --folder-id)
      require_opt_val "$1" "${2-}"; FOLDER_ID="$2"; shift 2 ;;
    --folder-id=*)
      FOLDER_ID="${1#*=}"; shift ;;
    --region)
      require_opt_val "$1" "${2-}"; REGION="$2"; shift 2 ;;
    --region=*)
      REGION="${1#*=}"; shift ;;
    --timezone)
      require_opt_val "$1" "${2-}"; TIMEZONE="$2"; shift 2 ;;
    --timezone=*)
      TIMEZONE="${1#*=}"; shift ;;
    --prefix)
      require_opt_val "$1" "${2-}"; PREFIX="$2"; shift 2 ;;
    --prefix=*)
      PREFIX="${1#*=}"; shift ;;
    --caps-api-dir)
      require_opt_val "$1" "${2-}"; CAPS_API_DIR="$2"; shift 2 ;;
    --caps-api-dir=*)
      CAPS_API_DIR="${1#*=}"; shift ;;
    --caps-only)
      CAPS_ONLY=1; shift ;;
    --skip-ui-smoke)
      SKIP_UI_SMOKE=1; shift ;;
    --keep-on-failure)
      KEEP_ON_FAILURE=1; shift ;;
    --dry-run)
      DRY_RUN=1; shift ;;
    -h|--help)
      usage 0 ;;
    *)
      die "unknown option: $1 (run with --help for usage)" ;;
  esac
done

[[ "$ORG_ID" =~ ^[0-9]{6,20}$ ]] || die "--org-id must be a numeric Google Cloud organization ID"
[[ "$BILLING_ACCOUNT" =~ ^[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}$ ]] \
  || die "--billing-account must match XXXXXX-XXXXXX-XXXXXX"
if [[ -n "$FOLDER_ID" ]]; then
  [[ "$FOLDER_ID" =~ ^[0-9]{6,20}$ ]] || die "--folder-id must be numeric"
fi
[[ "$REGION" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || die "invalid --region '${REGION}'"
[[ "$TIMEZONE" =~ ^[A-Za-z_]+(/[A-Za-z0-9_+-]+)*$ ]] || die "invalid --timezone '${TIMEZONE}'"
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{2,13}$ ]] || die "--prefix must be 3-14 lowercase alphanumeric/hyphen chars"
if [[ -n "$CAPS_API_DIR" ]]; then
  [[ -d "$CAPS_API_DIR" && ( -f "${CAPS_API_DIR}/scripts/install.sh" || -f "${CAPS_API_DIR}/scripts/deploy.sh" ) ]] \
    || die "--caps-api-dir '${CAPS_API_DIR}' must contain scripts/install.sh or scripts/deploy.sh"
  [[ -f "${CAPS_API_DIR}/scripts/teardown.sh" ]] \
    || die "--caps-api-dir '${CAPS_API_DIR}' must contain scripts/teardown.sh"
fi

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

RAND4="$(python3 -c 'import secrets; print(secrets.token_hex(2))' 2>/dev/null || printf '%04x' "$$")"
RUN_ID="$(date -u +%m%d%H)-${RAND4}"
HUB_PROJECT="${PREFIX}-${RUN_ID}-hub"
SPOKE_A="${PREFIX}-${RUN_ID}-a"
SPOKE_B="${PREFIX}-${RUN_ID}-b"

WORK_DIR="$(umask 077; mktemp -d "${TMPDIR:-/tmp}/acp-canary.XXXXXX")"
PRE_SNAPSHOT="${WORK_DIR}/pre_snapshot.json"
POST_SNAPSHOT="${WORK_DIR}/post_snapshot.json"
MANIFEST="${WORK_DIR}/manifest.jsonl"
DIFF_REPORT="${WORK_DIR}/diff_report.json"
CAPS_TEARDOWN_DIR=""
: >"$MANIFEST"

CANARY_FAILED=0

append_manifest() {
  local kind="$1"
  local resource_id="$2"
  printf '{"ts":"%s","kind":"%s","id":"%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$kind" "$resource_id" >>"$MANIFEST"
}

ensure_caps_teardown_dir() {
  if [[ -n "$CAPS_API_DIR" ]]; then
    CAPS_TEARDOWN_DIR="$(cd "$CAPS_API_DIR" && pwd)"
    return 0
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    CAPS_TEARDOWN_DIR="<pinned-clone:${CAPS_PIN_TAG}@${CAPS_PIN_COMMIT:0:12}>"
    return 0
  fi
  if [[ -n "$CAPS_TEARDOWN_DIR" && -f "${CAPS_TEARDOWN_DIR}/scripts/teardown.sh" ]]; then
    return 0
  fi
  local clone_dir="${WORK_DIR}/caps-api-teardown"
  rm -rf "$clone_dir"
  info "cloning pinned Caps API (${CAPS_PIN_TAG} @ ${CAPS_PIN_COMMIT:0:12}) for guaranteed Gate-6 teardown..."
  git -c advice.detachedHead=false clone --depth 1 --branch "$CAPS_PIN_TAG" "$CAPS_REPO_URL" "$clone_dir"
  local got_commit=""
  got_commit="$(git -C "$clone_dir" rev-parse HEAD)"
  [[ "$got_commit" == "$CAPS_PIN_COMMIT" ]] \
    || die "Caps API teardown supply-chain mismatch: tag ${CAPS_PIN_TAG} resolved to ${got_commit}, expected ${CAPS_PIN_COMMIT}"
  [[ -f "${clone_dir}/scripts/teardown.sh" ]] \
    || die "pinned Caps API checkout does not contain scripts/teardown.sh"
  CAPS_TEARDOWN_DIR="$clone_dir"
}

capture_snapshot() {
  local out_file="$1"
  if [[ "$DRY_RUN" == "1" ]]; then
    cat >"$out_file" <<JSON
{
  "dry_run": true,
  "org_id": "${ORG_ID}",
  "billing_account": "${BILLING_ACCOUNT}",
  "active_projects": [],
  "projects": [],
  "org_iam_bindings": [],
  "deleted_sa_tombstones": [],
  "org_deny_policies": [],
  "org_tag_keys": [],
  "billing_linked": [],
  "billing_iam_bindings": [],
  "snapshot_errors": []
}
JSON
    return 0
  fi
  local parent_filter="parent.id=${ORG_ID}"
  [[ -n "$FOLDER_ID" ]] && parent_filter="parent.id=${FOLDER_ID}"
  local f_proj="${WORK_DIR}/snap_projects.json"
  local f_org_iam="${WORK_DIR}/snap_org_iam.json"
  local f_org_deny="${WORK_DIR}/snap_org_deny.json"
  local f_org_tags="${WORK_DIR}/snap_org_tags.json"
  local f_bill_link="${WORK_DIR}/snap_bill_link.json"
  local f_bill_iam="${WORK_DIR}/snap_bill_iam.json"
  local snap_errs=()

  if ! gcloud projects list --filter="${parent_filter} AND lifecycleState:ACTIVE" \
      --format='json(projectId,name,lifecycleState)' >"$f_proj" 2>/dev/null; then
    echo '[]' >"$f_proj"
    snap_errs+=("active_projects")
  fi
  if ! gcloud organizations get-iam-policy "$ORG_ID" --format=json >"$f_org_iam" 2>/dev/null; then
    echo '{}' >"$f_org_iam"
    snap_errs+=("org_iam_bindings")
  fi
  if ! gcloud iam policies list --kind=denypolicies \
      --attachment-point="cloudresourcemanager.googleapis.com%2Forganizations%2F${ORG_ID}" \
      --format=json >"$f_org_deny" 2>/dev/null; then
    echo '[]' >"$f_org_deny"
    snap_errs+=("org_deny_policies")
  fi
  if ! gcloud resource-manager tags keys list --parent="organizations/${ORG_ID}" \
      --format=json >"$f_org_tags" 2>/dev/null; then
    echo '[]' >"$f_org_tags"
    snap_errs+=("org_tag_keys")
  fi
  if ! gcloud billing projects list --billing-account="$BILLING_ACCOUNT" \
      --format='json(projectId,billingEnabled)' >"$f_bill_link" 2>/dev/null; then
    echo '[]' >"$f_bill_link"
    snap_errs+=("billing_linked")
  fi
  if ! gcloud billing accounts get-iam-policy "$BILLING_ACCOUNT" --format=json >"$f_bill_iam" 2>/dev/null; then
    echo '{}' >"$f_bill_iam"
    snap_errs+=("billing_iam_bindings")
  fi

  local errs_csv=""
  if [[ ${#snap_errs[@]} -gt 0 ]]; then
    errs_csv="$(IFS=','; printf '%s' "${snap_errs[*]}")"
  fi
  python3 - "$out_file" "$ORG_ID" "$BILLING_ACCOUNT" \
    "$f_proj" "$f_org_iam" "$f_org_deny" "$f_org_tags" "$f_bill_link" "$f_bill_iam" "$errs_csv" <<'PYEOF'
import json, sys

(
    out_path, org_id, billing_account,
    f_proj, f_org_iam, f_org_deny, f_org_tags, f_bill_link, f_bill_iam, errs_csv
) = sys.argv[1:11]
snap_errors = [e for e in errs_csv.split(",") if e]

def load_json(path, default, label):
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read().strip()
        return json.loads(raw) if raw else default
    except Exception:
        if label not in snap_errors:
            snap_errors.append(label)
        return default

def norm_bindings(pol):
    items = set()
    tombstones = set()
    if not isinstance(pol, dict):
        return [], []
    for b in pol.get("bindings") or []:
        if not isinstance(b, dict):
            continue
        role = str(b.get("role") or "")
        cond = b.get("condition") if isinstance(b.get("condition"), dict) else {}
        cond_key = f"{cond.get('title') or ''}|{cond.get('expression') or ''}" if cond else ""
        for m in b.get("members") or []:
            ms = str(m or "")
            if not ms:
                continue
            items.add((role, ms, cond_key))
            if ms.lower().startswith("deleted:serviceaccount:"):
                tombstones.add((role, ms))
    return (
        [{"role": r, "member": m, "condition": c} for r, m, c in sorted(items)],
        [{"role": r, "member": m} for r, m in sorted(tombstones)],
    )

raw_proj = load_json(f_proj, [], "active_projects")
active_projects = sorted(
    [{"projectId": p.get("projectId"), "lifecycleState": p.get("lifecycleState")}
     for p in (raw_proj if isinstance(raw_proj, list) else [])
     if isinstance(p, dict) and p.get("projectId")],
    key=lambda x: x["projectId"],
)

org_iam_bindings, org_tombstones = norm_bindings(load_json(f_org_iam, {}, "org_iam_bindings"))
bill_iam_bindings, bill_tombstones = norm_bindings(load_json(f_bill_iam, {}, "billing_iam_bindings"))
all_tombstones = sorted(
    {("org", t["role"], t["member"]) for t in org_tombstones}
    | {("billing", t["role"], t["member"]) for t in bill_tombstones}
)

raw_deny = load_json(f_org_deny, [], "org_deny_policies")
org_deny_policies = sorted({
    str(d.get("name") or "") for d in (raw_deny if isinstance(raw_deny, list) else [])
    if isinstance(d, dict) and d.get("name")
})

raw_tags = load_json(f_org_tags, [], "org_tag_keys")
org_tag_keys = sorted({
    f"{t.get('name') or ''}|{t.get('shortName') or ''}"
    for t in (raw_tags if isinstance(raw_tags, list) else [])
    if isinstance(t, dict) and (t.get("name") or t.get("shortName"))
})

raw_bill_link = load_json(f_bill_link, [], "billing_linked")
billing_linked = sorted({
    str(b.get("projectId") or "")
    for b in (raw_bill_link if isinstance(raw_bill_link, list) else [])
    if isinstance(b, dict) and b.get("projectId") and b.get("billingEnabled", True) is not False
})

snap = {
    "org_id": org_id,
    "billing_account": billing_account,
    "active_projects": active_projects,
    "projects": active_projects,
    "org_iam_bindings": org_iam_bindings,
    "deleted_sa_tombstones": [{"scope": s, "role": r, "member": m} for s, r, m in all_tombstones],
    "org_deny_policies": org_deny_policies,
    "org_tag_keys": org_tag_keys,
    "billing_linked": billing_linked,
    "billing_iam_bindings": bill_iam_bindings,
    "snapshot_errors": sorted(set(snap_errors)),
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(snap, fh, indent=2, sort_keys=True)
PYEOF
  rm -f "$f_proj" "$f_org_iam" "$f_org_deny" "$f_org_tags" "$f_bill_link" "$f_bill_iam"
}

check_no_test_sa_bindings_remain() {
  local pid="$1"
  local org_pol="" bill_pol=""
  if ! org_pol="$(gcloud organizations get-iam-policy "$ORG_ID" --format=json 2>/dev/null)"; then
    warn "cannot read org IAM policy for ${ORG_ID}; refusing to delete ${pid} to prevent deleted:serviceAccount: tombstones"
    return 1
  fi
  if ! bill_pol="$(gcloud billing accounts get-iam-policy "$BILLING_ACCOUNT" --format=json 2>/dev/null)"; then
    warn "cannot read billing IAM policy for ${BILLING_ACCOUNT}; refusing to delete ${pid} to prevent tombstones"
    return 1
  fi
  python3 - "$pid" "$org_pol" "$bill_pol" <<'PYEOF'
import json, sys
pid, raw_org, raw_bill = sys.argv[1], sys.argv[2], sys.argv[3]
needle = f"@{pid.lower()}.iam.gserviceaccount.com"
found = []
for scope, raw in (("org", raw_org), ("billing", raw_bill)):
    try:
        pol = json.loads(raw)
    except Exception:
        print(f"unparseable {scope} IAM policy", file=sys.stderr)
        sys.exit(2)
    if not isinstance(pol, dict):
        print(f"invalid {scope} IAM policy", file=sys.stderr)
        sys.exit(2)
    for b in pol.get("bindings") or []:
        role = str(b.get("role") or "")
        for m in b.get("members") or []:
            ms = str(m or "")
            if needle in ms.lower():
                found.append(f"{scope}:{role}:{ms}")
if found:
    for item in sorted(set(found)):
        print(item)
    sys.exit(1)
PYEOF
}

verify_cleanup_diff() {
  capture_snapshot "$POST_SNAPSHOT"
  python3 - "$PRE_SNAPSHOT" "$POST_SNAPSHOT" "$MANIFEST" "$DIFF_REPORT" <<'PYEOF'
import json, sys
pre_p, post_p, man_p, diff_p = sys.argv[1:5]
pre = json.load(open(pre_p, encoding="utf-8"))
post = json.load(open(post_p, encoding="utf-8"))
created = set()
with open(man_p, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if rec.get("kind") == "project" and rec.get("id"):
            created.add(rec["id"])

pre_ids = {p["projectId"] for p in (pre.get("active_projects") or pre.get("projects") or []) if isinstance(p, dict) and p.get("projectId")}
post_ids = {p["projectId"] for p in (post.get("active_projects") or post.get("projects") or []) if isinstance(p, dict) and p.get("projectId")}
test_leftovers = sorted(created & post_ids)
pre_existing_mutations = sorted((pre_ids - post_ids) - created)

def binding_tuples(doc, key):
    return {(b.get("role", ""), b.get("member", ""), b.get("condition", "")) for b in (doc.get(key) or []) if isinstance(b, dict)}

pre_org_iam = binding_tuples(pre, "org_iam_bindings")
post_org_iam = binding_tuples(post, "org_iam_bindings")
test_sa_needles = [f"@{pid.lower()}.iam.gserviceaccount.com" for pid in created]
leaked_test_org_iam = sorted(
    f"{r}:{m}" for r, m, _ in post_org_iam
    if any(n in m.lower() for n in test_sa_needles)
)
org_iam_added = sorted(f"{r}:{m}" for r, m, _ in (post_org_iam - pre_org_iam))
org_iam_removed = sorted(f"{r}:{m}" for r, m, _ in (pre_org_iam - post_org_iam))

pre_bill_iam = binding_tuples(pre, "billing_iam_bindings")
post_bill_iam = binding_tuples(post, "billing_iam_bindings")
leaked_test_billing_iam = sorted(
    f"{r}:{m}" for r, m, _ in post_bill_iam
    if any(n in m.lower() for n in test_sa_needles)
)
billing_iam_removed = sorted(f"{r}:{m}" for r, m, _ in (pre_bill_iam - post_bill_iam))

def tombstone_tuples(doc):
    return {(t.get("scope", ""), t.get("role", ""), t.get("member", "")) for t in (doc.get("deleted_sa_tombstones") or []) if isinstance(t, dict)}

new_tombstones = sorted(f"{s}:{r}:{m}" for s, r, m in (tombstone_tuples(post) - tombstone_tuples(pre)))

pre_deny = set(pre.get("org_deny_policies") or [])
post_deny = set(post.get("org_deny_policies") or [])
leaked_org_deny_policies = sorted(post_deny - pre_deny)
removed_org_deny_policies = sorted(pre_deny - post_deny)

pre_tags = set(pre.get("org_tag_keys") or [])
post_tags = set(post.get("org_tag_keys") or [])
leaked_org_tag_keys = sorted(post_tags - pre_tags)
removed_org_tag_keys = sorted(pre_tags - post_tags)

pre_bill = set(pre.get("billing_linked") or [])
post_bill = set(post.get("billing_linked") or [])
leaked_billing_linked = sorted(created & post_bill)
removed_billing_linked = sorted((pre_bill - post_bill) - created)

snapshot_errors = sorted(set(pre.get("snapshot_errors") or []) | set(post.get("snapshot_errors") or []))

clean = (
    not test_leftovers
    and not pre_existing_mutations
    and len(new_tombstones) == 0
    and not leaked_test_org_iam
    and not org_iam_added
    and not org_iam_removed
    and not leaked_test_billing_iam
    and not billing_iam_removed
    and not leaked_org_deny_policies
    and not removed_org_deny_policies
    and not leaked_org_tag_keys
    and not removed_org_tag_keys
    and not leaked_billing_linked
    and not removed_billing_linked
    and not snapshot_errors
)
report = {
    "created_count": len(created),
    "test_leftovers": test_leftovers,
    "pre_existing_mutations": pre_existing_mutations,
    "new_deleted_sa_tombstones": len(new_tombstones),
    "new_deleted_sa_tombstone_details": new_tombstones,
    "leaked_test_org_iam": leaked_test_org_iam,
    "org_iam_added": org_iam_added,
    "org_iam_removed": org_iam_removed,
    "leaked_test_billing_iam": leaked_test_billing_iam,
    "billing_iam_removed": billing_iam_removed,
    "leaked_org_deny_policies": leaked_org_deny_policies,
    "removed_org_deny_policies": removed_org_deny_policies,
    "leaked_org_tag_keys": leaked_org_tag_keys,
    "removed_org_tag_keys": removed_org_tag_keys,
    "leaked_billing_linked": leaked_billing_linked,
    "removed_billing_linked": removed_billing_linked,
    "snapshot_errors": snapshot_errors,
    "clean": clean,
}
with open(diff_p, "w", encoding="utf-8") as fh:
    json.dump(report, fh, indent=2, sort_keys=True)
print(json.dumps(report))
if not report["clean"]:
    sys.exit(1)
PYEOF
}

canary_probe_200() {
  local label="$1"
  local url="$2"
  local code="" id_tok="" hdr_file=""
  code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "$url" 2>/dev/null || true)"
  if [[ "$code" == "200" ]]; then
    info "${label} verified: GET ${url} -> HTTP 200"
    return 0
  fi
  if [[ "$code" == "401" || "$code" == "403" ]]; then
    id_tok="$(gcloud auth print-identity-token 2>/dev/null || true)"
    if [[ -n "$id_tok" ]]; then
      hdr_file="$(umask 077; mktemp "${WORK_DIR}/probe-hdr.XXXXXX")"
      (umask 077; printf 'Authorization: Bearer %s\n' "$id_tok" >"$hdr_file")
      code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 \
        -H "@${hdr_file}" "$url" 2>/dev/null || true)"
      rm -f "$hdr_file"
      id_tok=""
      if [[ "$code" == "200" ]]; then
        info "${label} verified (IAM-authenticated): GET ${url} -> HTTP 200"
        return 0
      fi
    fi
  fi
  die "${label} check failed: GET ${url} returned HTTP ${code:-000}"
}

cleanup_canary() {
  local exit_code=$?
  trap - EXIT
  if [[ $exit_code -ne 0 ]]; then
    CANARY_FAILED=1
  fi
  if [[ "$CANARY_FAILED" == "1" && "$KEEP_ON_FAILURE" == "1" ]]; then
    warn "canary failed and --keep-on-failure is set; leaving projects intact. Manifest: ${MANIFEST}"
    exit 1
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    log "Gate-6 [dry-run]: reverse cleanup & pre/post snapshot diff proof"
    if [[ "$CAPS_ONLY" != "1" ]]; then
      info "[dry-run] bash ${ROOT_DIR}/scripts/teardown.sh --project ${HUB_PROJECT} --region ${REGION} --link-projects ${SPOKE_A},${SPOKE_B} --delete-data --delete-roles --yes"
    fi
    info "[dry-run] bash ${CAPS_TEARDOWN_DIR}/scripts/teardown.sh --project ${HUB_PROJECT} --region ${REGION} --managed-projects ${SPOKE_A},${SPOKE_B} --org-id ${ORG_ID} --billing-account ${BILLING_ACCOUNT} --delete-all --yes"
    info "[dry-run] verify zero *@<test-project>.iam.gserviceaccount.com bindings remain on org ${ORG_ID} and billing ${BILLING_ACCOUNT}"
    info "[dry-run] delete manifest projects in reverse order: ${SPOKE_B}, ${SPOKE_A}, ${HUB_PROJECT}"
    if ! verify_cleanup_diff; then
      CANARY_FAILED=1
    fi
    rm -rf "$WORK_DIR"
    [[ "$CANARY_FAILED" == "0" ]] || exit 1
    exit 0
  fi
  log "Gate-6: Reverse cleanup of test-created resources only"
  if [[ -s "$MANIFEST" ]]; then
    # Teardown deployed services on HUB before deleting projects so org/billing IAM bindings,
    # deny policies, and tags are released cleanly without creating deleted:serviceAccount: tombstones.
    if [[ "$CAPS_ONLY" != "1" && -f "${ROOT_DIR}/scripts/teardown.sh" ]]; then
      if ! bash "${ROOT_DIR}/scripts/teardown.sh" \
          --project "$HUB_PROJECT" \
          --region "$REGION" \
          --link-projects "${SPOKE_A},${SPOKE_B}" \
          --delete-data \
          --delete-roles \
          --yes; then
        warn "ACP teardown returned non-zero"
        CANARY_FAILED=1
      fi
    fi
    if ! ensure_caps_teardown_dir; then
      warn "could not resolve Caps API teardown script; skipping Caps teardown"
      CANARY_FAILED=1
    elif ! bash "${CAPS_TEARDOWN_DIR}/scripts/teardown.sh" \
        --project "$HUB_PROJECT" \
        --region "$REGION" \
        --managed-projects "${SPOKE_A},${SPOKE_B}" \
        --org-id "$ORG_ID" \
        --billing-account "$BILLING_ACCOUNT" \
        --delete-all \
        --yes; then
      warn "Caps API teardown returned non-zero"
      CANARY_FAILED=1
    fi
    # Delete ONLY manifest-recorded projects in reverse creation order, refusing deletion if any
    # org or billing IAM binding still references a service account in that test project.
    local rev_projects=()
    while IFS= read -r pid; do
      [[ -n "$pid" ]] && rev_projects+=("$pid")
    done < <(python3 - "$MANIFEST" <<'PYEOF'
import json, sys
pids = []
with open(sys.argv[1], encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if rec.get("kind") == "project" and rec.get("id"):
            pids.append(rec["id"])
for pid in reversed(pids):
    print(pid)
PYEOF
    )
    local lingering=""
    for pid in "${rev_projects[@]+"${rev_projects[@]}"}"; do
      if ! lingering="$(check_no_test_sa_bindings_remain "$pid")"; then
        warn "REFUSING to delete project ${pid}: org/billing IAM bindings still reference *@${pid}.iam.gserviceaccount.com (prevents deleted:serviceAccount: tombstones): ${lingering}"
        CANARY_FAILED=1
        continue
      fi
      info "deleting test project ${pid}..."
      if ! gcloud projects delete "$pid" --quiet; then
        warn "failed to delete ${pid}"
        CANARY_FAILED=1
      fi
    done
  fi
  log "Gate-6: Independent pre/post snapshot diff proof"
  if [[ -f "$PRE_SNAPSHOT" ]]; then
    if ! verify_cleanup_diff; then
      warn "Gate-6 cleanup diff reported leftovers, tombstones, or mutations; inspect ${DIFF_REPORT}"
      CANARY_FAILED=1
    else
      info "Gate-6 cleanup proof PASS (test_leftovers=[], pre_existing_mutations=[], new_deleted_sa_tombstones=0)"
    fi
  else
    warn "pre_snapshot was not created before failure; skipping diff proof"
    CANARY_FAILED=1
  fi
  if [[ "$CANARY_FAILED" == "0" ]]; then
    rm -rf "$WORK_DIR"
    exit 0
  fi
  warn "canary finished with failure(s); artifacts retained at ${WORK_DIR}"
  exit 1
}
trap cleanup_canary EXIT

create_blank_project() {
  local pid="$1"
  local display_name="$2"
  # Gate-6 append-before-create invariant: record in manifest BEFORE creating the resource.
  append_manifest "project" "$pid"
  if [[ "$DRY_RUN" == "1" ]]; then
    info "[dry-run] gcloud projects create ${pid} --name='${display_name}' $([[ -n "$FOLDER_ID" ]] && echo "--folder=${FOLDER_ID}" || echo "--organization=${ORG_ID}")"
    info "[dry-run] gcloud billing projects link ${pid} --billing-account=${BILLING_ACCOUNT}"
    return 0
  fi
  local parent_flag=()
  if [[ -n "$FOLDER_ID" ]]; then
    parent_flag=(--folder="$FOLDER_ID")
  else
    parent_flag=(--organization="$ORG_ID")
  fi
  gcloud projects create "$pid" --name="$display_name" "${parent_flag[@]}" --quiet
  gcloud billing projects link "$pid" --billing-account="$BILLING_ACCOUNT" --quiet
}

# ---------------------------------------------------------------------------
# Phase 0: Pre-snapshot & Create Blank Hub + Spoke A + Spoke B
# ---------------------------------------------------------------------------

log "Phase 0: Capture immutable pre_snapshot.json"
ensure_caps_teardown_dir
capture_snapshot "$PRE_SNAPSHOT"
info "pre_snapshot saved to ${PRE_SNAPSHOT}"

log "Phase 1: Create blank Hub + Spoke A + Spoke B projects (append-before-create)"
create_blank_project "$HUB_PROJECT" "ACP Canary Hub ${RUN_ID}"
create_blank_project "$SPOKE_A" "ACP Canary Spoke A ${RUN_ID}"
create_blank_project "$SPOKE_B" "ACP Canary Spoke B ${RUN_ID}"

# ---------------------------------------------------------------------------
# Phase 2: Run Unified Installer (install_all.sh)
# ---------------------------------------------------------------------------

INSTALL_ARGS=(
  --project "$HUB_PROJECT"
  --managed-projects "${SPOKE_A},${SPOKE_B}"
  --region "$REGION"
  --timezone "$TIMEZONE"
  --billing-account "$BILLING_ACCOUNT"
  --grant-org-roles
  --no-auto-discover-projects
  --yes
)
[[ -n "$CAPS_API_DIR" ]] && INSTALL_ARGS+=(--caps-api-dir "$CAPS_API_DIR")
[[ "$CAPS_ONLY" == "1" ]] && INSTALL_ARGS+=(--caps-only)
[[ "$DRY_RUN" == "1" ]] && INSTALL_ARGS+=(--dry-run)

log "Phase 2: Run scripts/install_all.sh (initial deploy)"
bash "${ROOT_DIR}/scripts/install_all.sh" "${INSTALL_ARGS[@]}"

# ---------------------------------------------------------------------------
# Phase 3: Live Endpoint Verification
# ---------------------------------------------------------------------------

log "Phase 3: Live E2E endpoint verification"
if [[ "$DRY_RUN" == "1" ]]; then
  info "[dry-run] verify Caps API /v1/health + /v1/caps/policy + ACP /health + /api/v1/auth/state"
else
  CAPS_URL="$(gcloud run services describe gcp-ai-usage-caps-api --project "$HUB_PROJECT" --region "$REGION" --format='value(status.url)' | tr -d '[:space:]')"
  [[ -n "$CAPS_URL" ]] || die "Caps API URL not found after install"
  if [[ -n "$CAPS_TEARDOWN_DIR" && -f "${CAPS_TEARDOWN_DIR}/scripts/e2e_live.sh" ]]; then
    info "running Caps API live E2E script..."
    bash "${CAPS_TEARDOWN_DIR}/scripts/e2e_live.sh" --project "$HUB_PROJECT" --region "$REGION"
  else
    canary_probe_200 "Caps API /v1/health" "${CAPS_URL}/v1/health"
  fi
  if [[ "$CAPS_ONLY" != "1" ]]; then
    ACP_URL="$(gcloud run services describe ai-control-plane --project "$HUB_PROJECT" --region "$REGION" --format='value(status.url)' | tr -d '[:space:]')"
    [[ -n "$ACP_URL" ]] || die "AI Control Plane URL not found after install"
    canary_probe_200 "AI Control Plane /health" "${ACP_URL}/health"
    canary_probe_200 "AI Control Plane /api/v1/auth/state" "${ACP_URL}/api/v1/auth/state"
  fi
fi

# ---------------------------------------------------------------------------
# Phase 4: Upgrade Re-Run Idempotency
# ---------------------------------------------------------------------------

log "Phase 4: Upgrade re-run idempotency check (scripts/install_all.sh)"
bash "${ROOT_DIR}/scripts/install_all.sh" "${INSTALL_ARGS[@]}"

# ---------------------------------------------------------------------------
# Phase 5: Headless Chrome UI Smoke (offline loopback harness)
# ---------------------------------------------------------------------------

if [[ "$CAPS_ONLY" != "1" && "$SKIP_UI_SMOKE" != "1" ]]; then
  log "Phase 5: Headless Chrome UI smoke harness"
  if [[ "$DRY_RUN" == "1" ]]; then
    info "[dry-run] python3 ${ROOT_DIR}/tests/ui/smoke_chrome.py"
  elif command -v google-chrome >/dev/null 2>&1 || command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1; then
    python3 "${ROOT_DIR}/tests/ui/smoke_chrome.py"
  else
    warn "no Chrome/Chromium binary found; skipping Headless Chrome UI smoke"
  fi
fi

log "Canary phases 0-5 completed cleanly; proceeding to Gate-6 cleanup proof on exit"
