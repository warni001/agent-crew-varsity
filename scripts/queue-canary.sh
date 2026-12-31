#!/usr/bin/env bash
# Queue canary: prove receiver -> queue -> task app -> http sandbox
# -> draft PR end to end, with scripted models ($0, no provider
# calls). Creates the exact canonical issue (varsity/canary_issue.py
# is the single source for title/body/generation), verifies the
# read-back byte-for-byte, then adds the crew-task label -- the
# label is the trigger, exactly as a real task is admitted. Polls
# Log Analytics for the marker sequence and GitHub for the draft PR
# + settlement, then always cleans up (close PR, delete branch,
# close issue) and verifies the cleanup by reading back.
#
# Failure is reported by stage: preflight, create_issue,
# label_trigger, enqueued, dequeue, pre_wipe, claimed,
# sandbox_session_closed, pr_draft, settlement, message_deleted,
# post_wipe, cleanup. Cleanup runs on every failure after the
# issue exists; a cleanup failure flips the verdict too.
#
# Usage: scripts/queue-canary.sh
# Env: BASE_NAME, RESOURCE_GROUP/RG, REPO, AZ, GH, PYTHON,
#      RECEIVER_APP, TASK_APP,
#      SANDBOX_APP, LOG_WORKSPACE,
#      QUEUE_CANARY_TIMEOUT_SECONDS, QUEUE_CANARY_POLL_SECONDS.
# Needs: gh authenticated with issue/PR write on REPO; az logged in
# with read on RG + Log Analytics query (log-analytics extension).
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE_NAME="${BASE_NAME:-varsity}"
RG="${RG:-${RESOURCE_GROUP:-rg-agent-crew-varsity}}"
REPO="${REPO:-warni001/agent-crew-varsity}"
AZ="${AZ:-az}"
GH="${GH:-gh}"
PYTHON="${PYTHON:-python3}"
RECEIVER_APP="${RECEIVER_APP:-ca-$BASE_NAME-receiver}"
TASK_APP="${TASK_APP:-ca-$BASE_NAME-task-app}"
SANDBOX_APP="${SANDBOX_APP:-ca-$BASE_NAME-sandbox-app}"
LOG_WORKSPACE="${LOG_WORKSPACE:-log-$BASE_NAME}"
TIMEOUT="${QUEUE_CANARY_TIMEOUT_SECONDS:-1800}"
POLL="${QUEUE_CANARY_POLL_SECONDS:-20}"

tmp="$(mktemp -d)"
issue_number=""
pr_number=""
admission=""
cleaned=0
trap 'rm -rf "$tmp"' EXIT

# Embedded JSON helper: no jq dependency on the operator machine.
cat >"$tmp/helper.py" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

cmd = sys.argv[1]
data = json.load(sys.stdin) if cmd not in {"github-state"} else None

if cmd == "env":
    env = {e["name"]: e.get("value") for e in data}
    for pair in sys.argv[2:]:
        name, _, want = pair.partition("=")
        if env.get(name) != want:
            print(f"{name}={env.get(name)!r}, want {want!r}", file=sys.stderr)
            sys.exit(1)
elif cmd == "cutoff":
    env = {e["name"]: e.get("value") for e in data}
    raw = env.get("VARSITY_CUTOFF_AT")
    if raw:
        cutoff = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if cutoff <= datetime.now(timezone.utc):
            print(f"VARSITY_CUTOFF_AT {raw} already passed", file=sys.stderr)
            sys.exit(1)
elif cmd == "scale":
    if data.get("minReplicas") != 0 or data.get("maxReplicas") != 1:
        print(f"scale={data}, want minReplicas=0 maxReplicas=1", file=sys.stderr)
        sys.exit(1)
elif cmd == "empty-list":
    if data:
        print(f"{sys.argv[2]}: {json.dumps(data)[:500]}", file=sys.stderr)
        sys.exit(1)
elif cmd == "no-canonical":
    title = Path(sys.argv[2]).read_text()
    hits = [i for i in data if title in (i.get("title") or "")]
    if hits:
        print(f"canonical leftover: {json.dumps(hits)[:500]}", file=sys.stderr)
        sys.exit(1)
elif cmd == "exact-issue":
    title = Path(sys.argv[2]).read_text()
    body = Path(sys.argv[3]).read_text()
    labels = [label["name"] for label in data.get("labels") or []]
    if data.get("title") != title or data.get("body") != body:
        print("issue read-back title/body differ from canonical", file=sys.stderr)
        sys.exit(1)
    if labels or data.get("state") != "OPEN":
        print(f"issue labels={labels} state={data.get('state')}", file=sys.stderr)
        sys.exit(1)
elif cmd == "has-label":
    labels = [label["name"] for label in data.get("labels") or []]
    sys.exit(0 if sys.argv[2] in labels else 1)
elif cmd == "labels":
    print(" ".join(label["name"] for label in data.get("labels") or []))
elif cmd == "find-exact":
    title = Path(sys.argv[2]).read_text()
    for issue in data:
        if issue.get("title") == title:
            print(issue["number"])
            break
elif cmd == "markers":
    # stdin: Log Analytics rows; argv: markers.log to append to.
    # Prints only lines not already in the log (poll dedup).
    log = Path(sys.argv[2])
    seen = set(log.read_text().splitlines()) if log.exists() else set()
    rows = data if isinstance(data, list) else []
    with log.open("a") as fh:
        for row in rows:
            line = (row.get("Log_s") or "").strip()
            if "varsity marker=" in line and line not in seen:
                seen.add(line)
                fh.write(line + "\n")
                print(line)
elif cmd == "github-state":
    issue = json.loads(Path(sys.argv[2]).read_text())
    prs = json.loads(Path(sys.argv[3]).read_text())
    labels = [label["name"] for label in issue.get("labels") or []]
    comments = [c.get("body") or "" for c in issue.get("comments") or []]
    pr = prs[0] if prs else {}
    print(f"issue_state={issue.get('state') or ''}")
    print(f"stalled={'stalled' in labels}")
    print(f"pr_number={pr.get('number') or ''}")
    print(f"pr_state={pr.get('state') or ''}")
    print(f"pr_draft={bool(pr.get('isDraft'))}")
    print("settlement_ready=" + str(any(
        "Crew task PR is a verified draft" in c and "total: $0" in c for c in comments)))
    print("settlement_stalled=" + str(any(
        "Crew task stalled" in c or "Crew task refused" in c
        for c in comments)))
else:
    print(f"unknown helper command {cmd}", file=sys.stderr)
    sys.exit(2)
PY

helper() { "$PYTHON" "$tmp/helper.py" "$@"; }

cleanup() {
  [ "$cleaned" = 1 ] && return 0
  cleaned=1
  [ -z "$issue_number" ] && return 0
  local errors=0 labels label pr_state
  echo "queue-canary: cleanup issue=#$issue_number"
  if "$GH" issue view "$issue_number" --repo "$REPO" \
      --json labels >"$tmp/issue.json" 2>/dev/null; then
    labels="$(helper labels <"$tmp/issue.json")"
    for label in crew-task stalled; do
      case " $labels " in
        *" $label "*)
          "$GH" issue edit "$issue_number" --repo "$REPO" \
            --remove-label "$label" >/dev/null 2>&1 || errors=1
          ;;
      esac
    done
  else
    errors=1
  fi
  # PR by head branch, any state; close if open (deletes branch),
  # then delete a leftover branch explicitly and verify both gone.
  if "$GH" pr list --repo "$REPO" --head "crew/task-$issue_number" \
      --state all --json number,state >"$tmp/prs.json" 2>/dev/null; then
    pr_number="$("$PYTHON" -c '
import json,sys
prs=json.load(open(sys.argv[1])); print(prs[0]["number"] if prs else "")' \
      "$tmp/prs.json")"
    pr_state="$("$PYTHON" -c '
import json,sys
prs=json.load(open(sys.argv[1])); print(prs[0]["state"] if prs else "")' \
      "$tmp/prs.json")"
    if [ "$pr_state" = OPEN ]; then
      "$GH" pr close "$pr_number" --repo "$REPO" --delete-branch \
        --comment "Queue canary cleanup: probe PR, closing." \
        >/dev/null 2>&1 || errors=1
    fi
    if [ -n "$pr_number" ]; then
      pr_state="$("$GH" pr view "$pr_number" --repo "$REPO" \
        --json state --jq .state 2>/dev/null || echo UNKNOWN)"
      case "$pr_state" in CLOSED|MERGED) ;; *) errors=1 ;; esac
    fi
  else
    errors=1
  fi
  if "$GH" api "repos/$REPO/branches/crew%2Ftask-$issue_number" \
      >/dev/null 2>&1; then
    "$GH" api -X DELETE \
      "repos/$REPO/git/refs/heads/crew/task-$issue_number" \
      >/dev/null 2>&1 || errors=1
    if "$GH" api "repos/$REPO/branches/crew%2Ftask-$issue_number" \
        >/dev/null 2>&1; then
      errors=1
    fi
  fi
  "$GH" issue close "$issue_number" --repo "$REPO" \
    --comment "Queue canary cleanup: probe issue, closing." \
    >/dev/null 2>&1 || true
  if "$GH" issue view "$issue_number" --repo "$REPO" \
      --json state,labels >"$tmp/issue.json" 2>/dev/null; then
    labels="$(helper labels <"$tmp/issue.json")"
    case " $labels " in *" crew-task "*|*" stalled "*) errors=1 ;; esac
    "$PYTHON" -c '
import json,sys
sys.exit(0 if json.load(open(sys.argv[1]))["state"]=="CLOSED" else 1)' \
      "$tmp/issue.json" || errors=1
  else
    errors=1
  fi
  if [ "$errors" = 0 ]; then
    echo "queue-canary: cleanup verified issue=#$issue_number pr=${pr_number:-none} branch=crew/task-$issue_number"
  else
    echo "queue-canary: FAILED stage=cleanup issue=#$issue_number pr=${pr_number:-none}" >&2
  fi
  return "$errors"
}

fail() { # stage message
  echo "queue-canary: FAILED stage=$1 $2" >&2
  # shortcut: timeout cleanup can race a still-running admission,
  # which may re-push the branch/PR after cleanup verifies;
  # upgrade to fence-cancel + settle-wait if that ever bites.
  [ -n "$issue_number" ] && echo \
    "queue-canary: note cleanup may race a still-running admission; re-check crew/task-$issue_number after" >&2
  cleanup || true
  exit 1
}
trap 'echo "queue-canary: FAILED stage=interrupted" >&2; cleanup || true; exit 130' INT TERM

# -- preflight -------------------------------------------------------
stage=preflight
case "$REPO" in */*) ;; *) fail preflight "REPO must be owner/name" ;; esac
case "$TIMEOUT$POLL" in *[!0-9]*) fail preflight "timeout/poll must be numeric" ;; esac
for cmd in "$GH" "$AZ" "$PYTHON"; do
  command -v "$cmd" >/dev/null 2>&1 || fail preflight "missing command: $cmd"
done
generation="$("$PYTHON" "$ROOT/varsity/canary_issue.py" \
  "$tmp/title" "$tmp/body")" \
  || fail preflight "cannot read canonical issue text"
case "$generation" in
  *[!0-9a-f]*|"") fail preflight "bad generation pin: $generation" ;;
esac
[ "${#generation}" = 64 ] || fail preflight "bad generation pin length"
"$GH" auth status >/dev/null 2>&1 || fail preflight "gh not authenticated"
"$GH" repo view "$REPO" --json nameWithOwner >/dev/null 2>&1 \
  || fail preflight "cannot read repo $REPO"
"$GH" label list --repo "$REPO" --limit 100 --json name >"$tmp/labels.json" 2>/dev/null \
  || fail preflight "cannot list labels"
grep -q '"crew-task"' "$tmp/labels.json" \
  || fail preflight "crew-task label missing on $REPO"
# One crew slot: an open crew-task issue would defer the canary,
# and a canonical leftover would make cleanup ambiguous.
"$GH" issue list --repo "$REPO" --label crew-task --state open \
  --limit 100 --json number,title,url >"$tmp/open.json" 2>/dev/null \
  || fail preflight "cannot list open crew-task issues"
helper empty-list "open crew-task issues block the canary" \
  <"$tmp/open.json" || fail preflight "crew busy (see above)"
"$GH" issue list --repo "$REPO" --state open \
  --limit 100 --json number,title >"$tmp/open.json" 2>/dev/null \
  || fail preflight "cannot list open issues"
helper no-canonical "$tmp/title" <"$tmp/open.json" \
  || fail preflight "canonical leftover issue (see above)"
"$GH" pr list --repo "$REPO" --state open \
  --limit 100 --json number,title,headRefName,url >"$tmp/open.json" 2>/dev/null \
  || fail preflight "cannot list open PRs"
helper no-canonical "$tmp/title" <"$tmp/open.json" \
  || fail preflight "canonical leftover PR (see above)"

"$AZ" account show --query id -o tsv >/dev/null 2>&1 \
  || fail preflight "az not logged in"
app_env() { # app
  "$AZ" containerapp show -g "$RG" -n "$1" \
    --query "properties.template.containers[0].env" -o json 2>/dev/null
}
app_env "$RECEIVER_APP" >"$tmp/env.json" \
  || fail preflight "cannot read $RECEIVER_APP"
helper env VARSITY_TASK_TRANSPORT=queue \
  <"$tmp/env.json" || fail preflight "$RECEIVER_APP transports (see above)"
helper cutoff <"$tmp/env.json" || fail preflight "cutoff (see above)"
app_env "$TASK_APP" >"$tmp/env.json" \
  || fail preflight "cannot read $TASK_APP"
helper env VARSITY_TASK_TRANSPORT=queue \
  <"$tmp/env.json" || fail preflight "$TASK_APP transports (see above)"
for app in "$TASK_APP" "$SANDBOX_APP"; do
  "$AZ" containerapp show -g "$RG" -n "$app" \
    --query "properties.template.scale" -o json >"$tmp/scale.json" 2>/dev/null \
    || fail preflight "cannot read $app scale"
  helper scale <"$tmp/scale.json" \
    || fail preflight "$app scale (see above)"
done
workspace_id="$("$AZ" monitor log-analytics workspace show -g "$RG" \
  -n "$LOG_WORKSPACE" --query customerId -o tsv 2>/dev/null)" \
  || fail preflight "cannot read log workspace $LOG_WORKSPACE"
[ -n "$workspace_id" ] || fail preflight "log workspace $LOG_WORKSPACE has no customerId"
"$AZ" monitor log-analytics query --workspace "$workspace_id" \
  --analytics-query "ContainerAppConsoleLogs_CL | take 1" \
  -o json >/dev/null 2>&1 \
  || fail preflight "log query failed (az extension add --name log-analytics?)"
echo "queue-canary: preflight ok repo=$REPO rg=$RG generation=$generation"

# -- create + label trigger ------------------------------------------
start_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if ! issue_url="$("$GH" issue create --repo "$REPO" \
    --title "$(cat "$tmp/title")" --body-file "$tmp/body" 2>"$tmp/err")"; then
  # Response may have been lost after creation: find the exact
  # title (preflight proved none existed) so cleanup owns it.
  "$GH" issue list --repo "$REPO" --state open \
    --limit 100 --json number,title >"$tmp/open.json" 2>/dev/null || true
  issue_number="$(helper find-exact "$tmp/title" <"$tmp/open.json" 2>/dev/null || true)"
  fail create_issue "$(cat "$tmp/err")"
fi
issue_number="${issue_url##*/}"
case "$issue_number" in
  *[!0-9]*|"") fail create_issue "cannot parse issue number from $issue_url" ;;
esac
echo "queue-canary: issue $issue_url"
"$GH" issue view "$issue_number" --repo "$REPO" \
  --json title,body,labels,state >"$tmp/issue.json" 2>/dev/null \
  || fail create_issue "cannot read back issue #$issue_number"
helper exact-issue "$tmp/title" "$tmp/body" <"$tmp/issue.json" \
  || fail create_issue "read-back mismatch (see above); not labeling"
"$GH" issue edit "$issue_number" --repo "$REPO" \
  --add-label crew-task >/dev/null 2>"$tmp/err" \
  || fail label_trigger "$(cat "$tmp/err")"
"$GH" issue view "$issue_number" --repo "$REPO" --json labels \
  >"$tmp/issue.json" 2>/dev/null || fail label_trigger "cannot verify label"
helper has-label crew-task <"$tmp/issue.json" \
  || fail label_trigger "crew-task label not present after edit"
echo "queue-canary: labeled crew-task issue=#$issue_number; polling markers"

# -- poll markers + GitHub -------------------------------------------
: >"$tmp/markers.log"
count_marker() { grep -c "marker=$1 " "$tmp/markers.log" || true; }
next_stage() {
  local pair marker want
  for pair in enqueued:1 dequeue:1 pre_wipe:1 claimed:1 \
      sandbox_session_closed:2 pr_draft:1 message_deleted:1 post_wipe:1; do
    marker="${pair%%:*}"; want="${pair##*:}"
    if [ "$(count_marker "$marker")" -lt "$want" ]; then
      echo "$marker"; return
    fi
  done
  echo settlement
}
deadline=$((SECONDS + TIMEOUT))
while :; do
  kql="ContainerAppConsoleLogs_CL | where TimeGenerated >= datetime($start_iso) | where Log_s contains \"varsity marker=\" | where Log_s contains \"issue=$REPO#$issue_number\""
  if [ -n "$admission" ]; then
    kql="$kql or Log_s contains \"admission=$admission\""
  fi
  kql="$kql | project TimeGenerated, ContainerAppName_s, Log_s | order by TimeGenerated asc"
  if "$AZ" monitor log-analytics query --workspace "$workspace_id" \
      --analytics-query "$kql" -o json >"$tmp/logs.json" 2>"$tmp/err"; then
    helper markers "$tmp/markers.log" <"$tmp/logs.json" \
      | sed 's/^/queue-canary: /' || true
  else
    echo "queue-canary: log query failed (retrying): $(head -c 300 "$tmp/err")" >&2
  fi
  if [ -z "$admission" ]; then
    admission="$(grep "marker=enqueued " "$tmp/markers.log" \
      | sed -n 's/.*admission=\([A-Za-z0-9-]*\).*/\1/p' | head -1)"
    [ -n "$admission" ] && echo "queue-canary: admission=$admission"
  fi
  "$GH" issue view "$issue_number" --repo "$REPO" \
    --json state,labels,comments >"$tmp/issue.json" 2>/dev/null || true
  "$GH" pr list --repo "$REPO" --head "crew/task-$issue_number" \
    --state all --json number,state,isDraft,url >"$tmp/prs.json" \
    2>/dev/null || echo '[]' >"$tmp/prs.json"
  state="$(helper github-state "$tmp/issue.json" "$tmp/prs.json" 2>/dev/null || true)"
  get() { echo "$state" | sed -n "s/^$1=//p"; }
  pr_number="$(get pr_number)"
  if [ "$(get settlement_stalled)" = True ] || [ "$(get stalled)" = True ]; then
    fail settlement "stalled/refused issue=#$issue_number next_missing_marker=$(next_stage)"
  fi
  if [ -n "$pr_number" ] && [ "$(get pr_state)" != OPEN ]; then
    fail pr_draft "PR #$pr_number state=$(get pr_state), want OPEN draft"
  fi
  if [ "$(next_stage)" = settlement ] \
      && [ "$(get settlement_ready)" = True ] \
      && [ "$(get pr_draft)" = True ] \
      && [ "$(get issue_state)" = OPEN ]; then
    echo "queue-canary: markers complete admission=$admission pr=#$pr_number draft settlement ready cost \$0"
    break
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    fail "$(next_stage)" "timeout ${TIMEOUT}s issue=#$issue_number admission=${admission:-unknown} markers: $(tr '\n' ';' <"$tmp/markers.log")"
  fi
  sleep "$POLL"
done

cleanup || exit 1
echo "queue-canary: healthy (ok) issue=#$issue_number pr=#$pr_number admission=$admission"
