#!/usr/bin/env bash
# bms-dev-autodeploy.sh — DEV pilot: pull-based deploy of the verified main commit to the DEV stand.
#
# Design (pilot, see docs/deploy/DEV_AUTODEPLOY_PILOT.md):
# - Runs on the DEV stand itself, never inside GitHub Actions. CI holds no credentials and no deploy job.
# - Reads the public repository and the public GitHub check-runs API WITHOUT a token.
# - Moves the DEV checkout to origin/main only when every check-run on that exact SHA is completed
#   with success / skipped / neutral. Otherwise it records HOLD and changes nothing.
# - Applies Moodle upgrade (non-interactive) and a smoke command. On smoke failure it returns the
#   checkout to the previous SHA. Database upgrades are NOT reversed by code rollback: DEV is
#   restored from its own dump/vzdump if a schema step must be undone.
# - Production is never touched by this script.
#
# Environment (set in the owner-controlled env file, no secrets):
#   BMS_DEV_REPO          path to the git clone used by the DEV stand (required)
#   BMS_DEV_STATE         state/journal directory (required)
#   BMS_DEV_WEB           container name of the Moodle web service (required)
#   BMS_DEV_SMOKE_CMD     smoke command run on the host, exit 0 = PASS (required)
# Exit: 0 = deployed or nothing to do, 10 = HOLD (no change), 20 = FAIL (rolled back to previous SHA).
set -Eeuo pipefail
umask 027
export LC_ALL=C

REPO_SLUG=rimanfatykhov-arch/bms24
REPO_DIR=${BMS_DEV_REPO:?BMS_DEV_REPO is required}
STATE_DIR=${BMS_DEV_STATE:?BMS_DEV_STATE is required}
WEB=${BMS_DEV_WEB:?BMS_DEV_WEB is required}
SMOKE_CMD=${BMS_DEV_SMOKE_CMD:?BMS_DEV_SMOKE_CMD is required}
LOG=$STATE_DIR/journal.log
LOCK=$STATE_DIR/lock

mkdir -p "$STATE_DIR"
log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "$LOG" >&2; }

# Single run at a time.
exec 9>"$LOCK"
if ! flock -n 9; then log "HOLD another run in progress"; exit 10; fi

git -C "$REPO_DIR" fetch --quiet --prune origin main
TARGET=$(git -C "$REPO_DIR" rev-parse origin/main)
CURRENT=$(git -C "$REPO_DIR" rev-parse HEAD)

if [[ $TARGET == "$CURRENT" ]]; then
  log "NOOP already at $TARGET"
  exit 0
fi

# Gate 1: DEV must only move forward along main.
if ! git -C "$REPO_DIR" merge-base --is-ancestor "$CURRENT" "$TARGET"; then
  log "HOLD non_fast_forward current=$CURRENT target=$TARGET"
  exit 10
fi

# Gate 2: every check-run on the exact target SHA is completed and green (public API, no token).
GATE=$(python3 - "$REPO_SLUG" "$TARGET" <<'PY'
import json, sys, urllib.request
slug, sha = sys.argv[1], sys.argv[2]
url = f"https://api.github.com/repos/{slug}/commits/{sha}/check-runs?per_page=100"
req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "bms-dev-autodeploy"})
with urllib.request.urlopen(req, timeout=30) as resp:
    runs = json.load(resp).get("check_runs", [])
pending = [r["name"] for r in runs if r.get("status") != "completed"]
bad = [r["name"] for r in runs if r.get("conclusion") not in ("success", "skipped", "neutral")]
if not runs or pending or bad:
    print("HOLD " + ",".join(pending + bad) if (pending or bad) else "HOLD no_check_runs")
else:
    print("PASS %d" % len(runs))
PY
) || { log "HOLD gate_api_error target=$TARGET"; exit 10; }

if [[ $GATE != PASS* ]]; then
  log "HOLD gate target=$TARGET detail=\"$GATE\""
  exit 10
fi
log "GATE $GATE target=$TARGET"

# Deploy.
echo "$CURRENT" > "$STATE_DIR/previous.sha"
git -C "$REPO_DIR" merge --ff-only --quiet origin/main
log "CHECKOUT $TARGET from=$CURRENT"

rollback() {
  log "ROLLBACK to=$CURRENT reason=$1"
  git -C "$REPO_DIR" reset --hard --quiet "$CURRENT"
  exit 20
}

# Moodle: apply pending upgrade steps (no prompts), then smoke.
docker exec "$WEB" php admin/cli/upgrade.php --non-interactive >>"$LOG" 2>&1 || rollback upgrade_failed
if ! bash -c "$SMOKE_CMD" >>"$LOG" 2>&1; then
  rollback smoke_failed
fi

log "DEPLOYED $TARGET smoke=PASS"
exit 0
