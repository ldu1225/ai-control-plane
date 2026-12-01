#!/usr/bin/env bash
# Freezes the AI Control Plane's own cap enforcement before the Caps API takes over (migration step S3), so caps are
# never enforced twice. Dry run by default: prints every gcloud command; --apply runs them.
#
# Default actions (reversible):
#   1. ACP enforcement mode -> manual (settings document overrides.governance.antigravity.enforcement_mode; written
#      with a generation precondition, so a concurrent save is never overwritten)
#   2. pause the enforcement scheduler jobs   (<service>-enforcer, and <service>-enforce when it exists)
#   3. convert the real-time push subscription <service>-agy-usage-push to pull (--push-endpoint=""), so Pub/Sub stops
#      calling the usage-event endpoint
#   Undo: gcloud scheduler jobs resume ...; gcloud pubsub subscriptions modify-push-config ... --push-endpoint=URL;
#   set enforcement_mode back in Settings.
#
# --delete (S6, after the migration created the Caps blocks for everyone the control plane had suspended):
#   4. delete the scheduler jobs, the push subscription and the <service>-agy-usage log sinks (project and the
#      --sink-projects), and
#   5. delete the control plane's deny policy ai-control-plane-caps at every attachment point recorded in the settings
#      document (governance.deny.attachments). Not reversible: the people it lists regain access unless the Caps API
#      blocks them.
#
# Usage:
#   scripts/acp_freeze_enforcement.sh --project PROJECT [--region us-central1] [--job-region REGION]
#       [--service ai-control-plane] [--settings gs://BUCKET/control-plane/settings.json | PATH]
#       [--sink-projects p1,p2] [--apply] [--delete]
# Reads (also in a dry run): the settings document (gcloud storage cat for gs://). Writes only with --apply.
set -euo pipefail

GCLOUD="${GCLOUD:-gcloud}"
PROJECT=""
REGION="us-central1"
JOB_REGION=""
SERVICE="ai-control-plane"
SETTINGS=""
SINK_PROJECTS=""
APPLY=0
DELETE=0
DENY_POLICY_ID_DEFAULT="ai-control-plane-caps"

usage() { sed -n '2,27p' "$0" | sed 's/^# \{0,1\}//'; }
die() { echo "error: $*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    --job-region) JOB_REGION="${2:-}"; shift 2 ;;
    --service) SERVICE="${2:-}"; shift 2 ;;
    --settings) SETTINGS="${2:-}"; shift 2 ;;
    --sink-projects) SINK_PROJECTS="${2:-}"; shift 2 ;;
    --apply) APPLY=1; shift ;;
    --delete) DELETE=1; shift ;;
    --dry-run) APPLY=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ -n "$PROJECT" ]] || die "--project is required"
[[ "$PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "invalid project id: $PROJECT"
[[ "$SERVICE" =~ ^[a-z][a-z0-9-]{0,48}$ ]] || die "invalid service name: $SERVICE"
[[ "$REGION" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || die "invalid region: $REGION"
JOB_REGION="${JOB_REGION:-$REGION}"
[[ "$JOB_REGION" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || die "invalid job region: $JOB_REGION"

ENFORCER_JOB="${SERVICE}-enforcer"
WEB_JOB="${SERVICE}-enforce"
SUBSCRIPTION="${SERVICE}-agy-usage-push"
SINK="${SERVICE}-agy-usage"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [[ "$APPLY" == "1" ]]; then MODE="apply"; else MODE="dry run"; fi
echo "# ACP enforcement freeze ($MODE) project=$PROJECT service=$SERVICE region=$REGION job-region=$JOB_REGION"

show() { printf '+'; printf ' %q' "$@"; printf '\n'; }
run() {  # run CMD...: printed; executed with --apply (a failure stops the script)
  show "$@"
  if [[ "$APPLY" == "1" ]]; then "$@"; fi
}
run_soft() {  # run_soft CMD...: like run, but a failure (for example a resource that does not exist) is reported only
  show "$@"
  if [[ "$APPLY" == "1" ]]; then
    if ! "$@"; then echo "  (failed or not found; continuing)"; fi
  fi
}

# --- settings document ----------------------------------------------------------------------------------------------
SETTINGS_FILE=""
if [[ -n "$SETTINGS" ]]; then
  SETTINGS_FILE="$WORK/settings.json"
  if [[ "$SETTINGS" == gs://* ]]; then
    "$GCLOUD" storage cat "$SETTINGS" --project="$PROJECT" > "$SETTINGS_FILE" || die "could not read $SETTINGS"
  else
    [[ -f "$SETTINGS" ]] || die "settings file not found: $SETTINGS"
    cp "$SETTINGS" "$SETTINGS_FILE"
  fi
fi

settings_value() {  # settings_value KIND: mode | deny_id | attachments (one per line)
  python3 - "$SETTINGS_FILE" "$1" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
kind = sys.argv[2]
ag = ((doc.get("overrides") or {}).get("governance") or {}).get("antigravity") or {}
deny = (doc.get("governance") or {}).get("deny") or {}
if kind == "mode":
    print(ag.get("enforcement_mode") or "manual")
elif kind == "deny_id":
    print(deny.get("policyId") or "")
else:
    for ap in deny.get("attachments") or []:
        if isinstance(ap, str) and ap:
            print(ap)
PY
}

echo "## 1. Enforcement mode -> manual"
if [[ -z "$SETTINGS_FILE" ]]; then
  echo "  skipped: pass --settings to change the enforcement mode (or set Manual in Settings > Governance policy)"
else
  CURRENT_MODE="$(settings_value mode)"
  if [[ "$CURRENT_MODE" == "manual" ]]; then
    echo "  already manual"
  else
    python3 - "$SETTINGS_FILE" "$WORK/settings.manual.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
doc.setdefault("overrides", {}).setdefault("governance", {}).setdefault("antigravity", {})["enforcement_mode"] = "manual"
json.dump(doc, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False, indent=2, sort_keys=True)
PY
    if [[ "$SETTINGS" == gs://* ]]; then
      GEN="$("$GCLOUD" storage objects describe "$SETTINGS" --project="$PROJECT" --format='value(generation)')"
      [[ "$GEN" =~ ^[0-9]+$ ]] || die "could not read the generation of $SETTINGS"
      run "$GCLOUD" storage cp "$WORK/settings.manual.json" "$SETTINGS" --if-generation-match="$GEN" \
        --project="$PROJECT"
    else
      run cp "$WORK/settings.manual.json" "$SETTINGS"
    fi
  fi
fi

echo "## 2. Pause the enforcement scheduler jobs"
run_soft "$GCLOUD" scheduler jobs pause "$ENFORCER_JOB" --location="$JOB_REGION" --project="$PROJECT"
run_soft "$GCLOUD" scheduler jobs pause "$WEB_JOB" --location="$REGION" --project="$PROJECT"

echo "## 3. Real-time push subscription -> pull"
run_soft "$GCLOUD" pubsub subscriptions modify-push-config "$SUBSCRIPTION" --push-endpoint="" --project="$PROJECT"

DENY_ID="$DENY_POLICY_ID_DEFAULT"
ATTACHMENTS=()
if [[ -n "$SETTINGS_FILE" ]]; then
  RECORDED_ID="$(settings_value deny_id)"
  if [[ -n "$RECORDED_ID" ]]; then DENY_ID="$RECORDED_ID"; fi
  [[ "$DENY_ID" =~ ^ai-control-plane-[a-z0-9-]{1,40}$ ]] || die "unexpected deny policy id: $DENY_ID"
  while IFS= read -r ap; do
    [[ "$ap" =~ ^cloudresourcemanager\.googleapis\.com/(projects|folders|organizations)/[a-z0-9-]{1,63}$ ]] \
      || die "unexpected deny attachment point: $ap"
    ATTACHMENTS+=("$ap")
  done < <(settings_value attachments)
fi

if [[ "$DELETE" != "1" ]]; then
  echo "## 4-5. Deletion (S6) not requested"
  echo "  pass --delete to delete $ENFORCER_JOB, $WEB_JOB, $SUBSCRIPTION, the $SINK sinks and the deny policy"
  echo "  $DENY_ID (recorded at ${#ATTACHMENTS[@]} attachment point(s))"
  exit 0
fi

echo "## 4. Delete the scheduler jobs, the push subscription and the log sinks"
run_soft "$GCLOUD" scheduler jobs delete "$ENFORCER_JOB" --location="$JOB_REGION" --project="$PROJECT" --quiet
run_soft "$GCLOUD" scheduler jobs delete "$WEB_JOB" --location="$REGION" --project="$PROJECT" --quiet
run_soft "$GCLOUD" pubsub subscriptions delete "$SUBSCRIPTION" --project="$PROJECT" --quiet
SINK_TARGETS=("$PROJECT")
if [[ -n "$SINK_PROJECTS" ]]; then
  IFS=',' read -r -a EXTRA <<< "$SINK_PROJECTS"
  for p in "${EXTRA[@]}"; do
    [[ "$p" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "invalid sink project: $p"
    [[ "$p" == "$PROJECT" ]] || SINK_TARGETS+=("$p")
  done
fi
for p in "${SINK_TARGETS[@]}"; do
  run_soft "$GCLOUD" logging sinks delete "$SINK" --project="$p" --quiet
done

echo "## 5. Delete the deny policy $DENY_ID at the recorded attachment points"
if [[ ${#ATTACHMENTS[@]} -eq 0 ]]; then
  echo "  none recorded"
fi
for ap in "${ATTACHMENTS[@]+"${ATTACHMENTS[@]}"}"; do
  run_soft "$GCLOUD" iam policies delete "$DENY_ID" --attachment-point="${ap//\//%2F}" --kind=denypolicies --quiet
done
echo "# done ($MODE)"
