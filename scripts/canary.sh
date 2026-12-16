#!/usr/bin/env bash
# Live canary: run the smoke Job once in canary mode (sandbox edit
# round-trip + credentialed push/draft-PR/close/delete, no model
# spend) without a permanent canary Job. The start override must be
# the containers section alone: --env-vars replaces the whole
# template env (execution ca-varsity-smoke-880yvfe refused on
# missing vars), and a full job YAML is silently ignored (ran smoke
# twice, Dec 15 2026). So: fetch the live job YAML, extract
# properties.template.containers, flip VARSITY_TASK_MODE to canary,
# start with that override, poll, print logs, exit with the verdict.
#
# Usage: scripts/canary.sh [--transform IN OUT]
# Env: RG, JOB, AZ (az binary), CANARY_TIMEOUT_SECONDS.
set -euo pipefail

transform() {
  python3 - "$1" "$2" <<'PY'
import re
import sys

lines = open(sys.argv[1]).readlines()
start = next(i for i, l in enumerate(lines) if l.rstrip() == "  template:")
out = []
for line in lines[start + 1:]:
    if re.match(r"    volumes:", line) or re.match(r"  \S", line):
        break  # containers section ended
    out.append(line[4:] if line.startswith("    ") else line)
text = "".join(out)
assert text.startswith("containers:"), text[:80]
text, n = re.subn(
    r"(VARSITY_TASK_MODE\s*\n\s*value:\s*)(?:smoke|canary)\b", r"\1canary", text
)
assert n == 1, f"VARSITY_TASK_MODE entries flipped: {n}"
import os
if os.environ.get("CANARY_TRANSPORT"):
    text, n = re.subn(r"(VARSITY_TRANSPORT\s*\n\s*value:\s*)\w+", r"\g<1>" + os.environ["CANARY_TRANSPORT"], text)
    assert n == 1, f"VARSITY_TRANSPORT entries flipped: {n}"
open(sys.argv[2], "w").write(text)
PY
}

if [ "${1:-}" = "--transform" ]; then
  transform "$2" "$3"
  exit 0
fi

RG="${RG:-rg-agent-crew-varsity}"
JOB="${JOB:-ca-varsity-smoke}"
AZ="${AZ:-az}"
TIMEOUT="${CANARY_TIMEOUT_SECONDS:-600}"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

"$AZ" containerapp job show -g "$RG" -n "$JOB" -o yaml >"$tmp/job.yaml" 2>/dev/null
transform "$tmp/job.yaml" "$tmp/containers.yaml"
execution="$("$AZ" containerapp job start -g "$RG" -n "$JOB" \
  --yaml "$tmp/containers.yaml" --query name -o tsv)"
echo "canary execution: $execution"

deadline=$((SECONDS + TIMEOUT))
status=Running
while [ "$status" = Running ] && [ "$SECONDS" -lt "$deadline" ]; do
  sleep 20
  status="$("$AZ" containerapp job execution show -g "$RG" -n "$JOB" \
    --job-execution-name "$execution" --query properties.status -o tsv)"
  echo "canary status: $status"
done

"$AZ" containerapp job logs show -g "$RG" -n "$JOB" \
  --execution "$execution" --container task --tail 100 2>/dev/null \
  | grep -iv connecting | grep -iv "Successfully Connected" || true

[ "$status" = Succeeded ]
