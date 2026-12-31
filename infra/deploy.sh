#!/usr/bin/env bash
# Deploy the Agent Crew Varsity Azure resources with Bicep.
#
# OWNER-RUN ONLY. The owner runs this from his Mac (where `az`
# lives). The assistant NEVER runs deploy.sh and never mutates
# Azure; it authors infra, the owner deploys it.
#
# Teardown is NOT automated: this script creates and updates, it
# never deletes. No resource-group auto-delete, ever. Teardown is
# enumerated and deleted individually by hand on the owner's
# word (soft-deleted Cognitive Services hold names 48h — purge
# per-location; a purge-protected Key Vault must be recovered,
# not purged).
#
# Prereqs:
#   - Azure CLI installed and signed in:  az login
#     (check the subscription printed below is the intended one
#     before anything is created)
#   - GitHub CLI (`gh`), authenticated: auto-populates image
#     digests (below) and registers the webhook. Without it the
#     script fails loud unless both images are exported
#     digest-pinned; the webhook step then prints manual steps.
#   - Bicep: installed via `az bicep install` if missing.
#   - openssl, to generate the webhook secret on first ensure.
#   - python3 from the project venv (pydantic for model
#     selection/discovery, cryptography for the session key).
#
# What it does:
#   0. git pull --rebase first, so the template deployed is the
#      latest main, not a stale checkout. If the pull moves HEAD,
#      the script re-execs itself once (VARSITY_DEPLOY_REEXEC
#      guard): bash reads a running script incrementally, so a
#      mid-run replacement can silently skip whole blocks (Dec 15
#      bootstrap landed new bicep but skipped SP/secret creation).
#      A failed pull (dirty
#      tree, divergence, unreachable remote) stops the run loudly
#      and deploys nothing; the script never stashes, discards,
#      or rewrites history to force the pull through. Then it
#      verifies the checkout's origin is warni001/agent-crew-varsity
#      before any Azure side effect.
#   1. Creates the resource group (default rg-agent-crew-varsity;
#      RESOURCE_GROUP / LOCATION override). New group, new
#      everything — nothing here touches agent-crew resources.
#      Then ensures the CI deploy service principal
#      (github-varsity-deploy, Contributor on this resource
#      group only) and, when its credential is created or
#      rotated (ROTATE_DEPLOY_CREDENTIAL=true), sets the
#      AZURE_DEPLOY_CREDENTIALS repo secret via gh — never
#      printed. That is what lets images.yml auto-deploy every
#      merge (smoke Job + rollback watch included); this script
#      is for infra/bicep/secrets and first bootstrap, not
#      image rollouts.
#   2. Resolves selected models against the storage registry
#      before any Azure write, discovering unknown ones into
#      storage (above; first bootstrap defers the registry
#      write until the deployment creates the spend table).
#      Then a
#      warn-only quota pre-check for the role/judge models.
#      Zero quota fails the model deployments; a failed Luna
#      deployment also blocks taskApp/taskJob updates (they
#      depend on lunaDeployment). DEPLOY_MODELS=false skips
#      model provisioning to land infra first, but leaves the
#      reviewer pointed at the selected role model.
#   3. Ensures the webhook secret (github-webhook-secret) and,
#      when VARSITY_GITHUB_APP_PEM_FILE points at the downloaded
#      App private key, the GitHub App PEM
#      (github-app-private-key) exist in the Key Vault — BEFORE
#      deploying, because the template wires both by Key Vault
#      reference and fails on an unresolvable reference. There
#      is no static GitHub token: receiver/task mint short-lived
#      installation tokens from the PEM + App/installation IDs
#      (docs/github-app-setup.md).
#      On a true first bootstrap the vault does not exist yet:
#      this step warns, the deployment creates the vault but
#      fails on the missing secrets, step 5 then ensures them,
#      and a re-run lands clean. Two runs on first bootstrap is
#      expected, same as agent-crew.
#   4. Deploys infra/main.bicep with infra/main.bicepparam.
#      A deployment reporting Failed does not stop the script by
#      itself: parallel PUTs on one Cognitive Services account
#      race into RequestConflict (the model deployments are
#      chained in the template; the tolerance is the safety
#      net), and the first-bootstrap missing-secret failure must
#      not skip step 5. The script continues to the post steps
#      and fails loudly at the end if any operation failed for a
#      reason other than RequestConflict.
#   5. Ensures the webhook secret again (idempotent) and stores
#      the GitHub App PEM from VARSITY_GITHUB_APP_PEM_FILE when
#      set (warns and skips otherwise; the crew cannot mint
#      installation tokens until it is stored). Secret values
#      are never printed and never enter argv: every secret-
#      touching command runs with -o none, the PEM and a newly
#      generated webhook secret are uploaded with --file (the
#      latter via a chmod-600 temp file, removed after), and
#      the webhook registration sends its JSON body on stdin.
#   6. Registers/updates the repo webhook (issues events only)
#      pointing at the receiver's ingress FQDN, reusing the
#      ensured secret. Best-effort: without gh or an FQDN it
#      prints the manual steps instead of failing the deploy.
#
# Configuration: .env (allowlisted non-secrets, parsed) < shell env;
# defaults fallback. Secrets Key Vault only, never .env:
#   RESOURCE_GROUP, LOCATION, DEPLOY_MODELS (false = infra only),
#   VARSITY_ROLE_MODEL + VARSITY_ROLE_CAPACITY (crew model
#   selection + capacity claim; a model missing from the
#   storage registry is discovered -- Foundry identity +
#   quota-chosen SKU + catalog rates -- written to storage,
#   and selection proceeds in the same run; no registry data
#   lives in code and the working tree is never modified),
#   VARSITY_ROLE_PROVIDER / per-role VARSITY_<ROLE>_PROVIDER /
#   VARSITY_JUDGE_PROVIDER (foundry default, or nvidia-nim,
#   issue #261: NIM selections need no capacity claim and no
#   Foundry deployment; discovery queries NIM /models with the
#   Key Vault secret nvidia-nim-api-key, read into the
#   environment for that step only, and the template wires it
#   by secret reference to task workloads only),
#   DEPLOY_RUST_SANDBOX (true = Rust sandbox app;
#   RUST_SANDBOX_IMAGE optional digest-pinned override,
#   auto-fetched like the other images when unset),
#   VARSITY_IMAGE, VARSITY_SANDBOX_IMAGE, VARSITY_JUDGE_MODEL,
#   VARSITY_JUDGE_CAPACITY, VARSITY_ROLE_REASONING_EFFORT +
#   per-role VARSITY_<ROLE>_REASONING_EFFORT overrides and
#   VARSITY_JUDGE / VARSITY_JUDGE_REASONING_EFFORT (desired
#   effort; runtime clamps to each deployment's discovered
#   supported efforts), harness tuning VARSITY_BUILDER_* /
#   VARSITY_ROLE_*_RETRIES / VARSITY_CONNECTION_RETRY_*
#   (issue #244; defaults preserve the live values, see
#   .env.example), VARSITY_DAILY_CAP_GB,
#   supported efforts), VARSITY_JUDGE_SPEND_THRESHOLD_USD /
#   VARSITY_JUDGE_WINDOW_TOKENS / VARSITY_JUDGE_EVERY (judge
#   trigger tuning, issue #240), VARSITY_DAILY_CAP_GB,
#   VARSITY_GITHUB_APP_ID, VARSITY_GITHUB_INSTALLATION_ID,
#   VARSITY_GITHUB_APP_PEM_FILE, VARSITY_BUDGET_USD,
#   VARSITY_CUTOFF_AT, VARSITY_TASK_LIMIT_MINUTES (task
#   hang-safety limit, whole minutes, default 59; dependent
#   bounds derive, issue #243), VARSITY_TASK_CAP_USD (required,
#   no default; receiver/task refuse startup without it),
#   VARSITY_REPO_CONFIGS (repo allowlist JSON, issue #242;
#   unset = bicep derived default, same onboarded repos;
#   webhook registration derives its repo list from it),
#   DEPLOY_SP_NAME,
#   ROTATE_DEPLOY_CREDENTIAL. Owner numbers (region, capacities,
#   daily ingestion cap, image, budget stop, cutoff) need his
#   explicit word before they go live — the defaults in
#   main.bicepparam preserves the $190 stop, always wired
#   explicitly so a deploy without the export cannot drop it;
#   cutoff is deploy config, unset = not enforced.
#
# Re-running is safe: the deployment is incremental, existing
# secrets are reused, and the webhook is updated, not duplicated.
# Images: explicitly exported digest pins are respected;
# unset/tag-form values auto-populate from the latest
# successful main images.yml run, via gh, fail loud if
# unavailable. A failed run's images are never auto-populated
# (Dec 29, 2026: failed run 52657237710 published fine, then
# its deploy job failed; auto-populating it would deploy a
# release the pipeline rejected). Bootstrap with no successful
# run yet: export digest pins explicitly.
# No hand-copied digests, no placeholder restore.
set -euo pipefail

# Pull first, at the repo root, before cd-ing into infra/.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
pull_checkout() {
  local _before _after
  _before="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
  if ! git -C "$REPO_ROOT" pull --rebase; then
    echo "error: git pull --rebase failed in $REPO_ROOT — the checkout may be dirty, diverged, or not a git checkout, or the remote may be unreachable. Nothing was deployed; fix the checkout and re-run." >&2
    exit 1
  fi
  _after="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
  # Bash reads this script incrementally; if the pull replaced
  # it, continuing can skip blocks. Re-exec the pulled version
  # once, preserving args and environment.
  if [ -n "$_before" ] && [ "$_before" != "$_after" ] \
      && [ -z "${VARSITY_DEPLOY_REEXEC:-}" ]; then
    echo "Checkout moved ($_before -> $_after); re-execing pulled deploy.sh." >&2
    VARSITY_DEPLOY_REEXEC=1 exec bash "$REPO_ROOT/infra/deploy.sh" "$@"
  fi
}
pull_checkout "$@"

# Load properly populated .env (repo root) if present: allowlisted
# non-secret keys only, parsed not sourced (no code execution),
# shell env wins, bicepparam defaults are the fallback. Secrets
# live in Key Vault only -- a secret-looking key in .env fails loud.
load_dotenv() {
  local _file="$REPO_ROOT/.env" _line _key _value
  [ -f "$_file" ] || return 0
  echo "Loading deploy values from .env (non-secrets; shell env wins)."
  while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in ''|'#'*) continue;; esac
    _key="${_line%%=*}"; _value="${_line#*=}"
    case "$_key" in
      RESOURCE_GROUP|LOCATION|BASE_NAME|DEPLOY_MODELS|VARSITY_SANDBOXES|RUST_SANDBOX_IMAGE|DEPLOY_SP_NAME|ROTATE_DEPLOY_CREDENTIAL|VARSITY_LOCATION|VARSITY_IMAGE|VARSITY_SANDBOX_IMAGE|VARSITY_ROLE_CAPACITY|VARSITY_JUDGE_CAPACITY|VARSITY_JUDGE_MODEL|VARSITY_DAILY_CAP_GB|VARSITY_GITHUB_APP_ID|VARSITY_GITHUB_INSTALLATION_ID|VARSITY_GITHUB_APP_PEM_FILE|VARSITY_BUDGET_USD|VARSITY_CUTOFF_AT|VARSITY_TASK_CAP_USD|VARSITY_AUTO_MERGE_ARMING|VARSITY_TASK_TRANSPORT|VARSITY_OPERATOR_PRINCIPAL_ID|VARSITY_DEPLOY_PRINCIPAL_ID|VARSITY_ROLE_MODEL|VARSITY_PLANNER_MODEL|VARSITY_BUILDER_MODEL|VARSITY_REVIEWER_MODEL|VARSITY_AUDITOR_MODEL|VARSITY_ROLE_PROVIDER|VARSITY_PLANNER_PROVIDER|VARSITY_BUILDER_PROVIDER|VARSITY_REVIEWER_PROVIDER|VARSITY_AUDITOR_PROVIDER|VARSITY_JUDGE_PROVIDER|VARSITY_NIM_BASE_URL|VARSITY_PLANNER_CAPACITY|VARSITY_BUILDER_CAPACITY|VARSITY_REVIEWER_CAPACITY|VARSITY_AUDITOR_CAPACITY|VARSITY_ROLE_REASONING_EFFORT|VARSITY_PLANNER_REASONING_EFFORT|VARSITY_BUILDER_REASONING_EFFORT|VARSITY_REVIEWER_REASONING_EFFORT|VARSITY_AUDITOR_REASONING_EFFORT|VARSITY_JUDGE|VARSITY_JUDGE_REASONING_EFFORT|VARSITY_RUNTIME_CPU|VARSITY_RUNTIME_MEMORY|VARSITY_SANDBOX_CPU|VARSITY_SANDBOX_MEMORY|VARSITY_RUST_SANDBOX_CPU|VARSITY_RUST_SANDBOX_MEMORY|VARSITY_SCALE_MIN_REPLICAS|VARSITY_SCALE_MAX_REPLICAS|VARSITY_SCALE_COOLDOWN_PERIOD|VARSITY_SCALE_POLLING_INTERVAL|VARSITY_RECEIVER_CONCURRENT_REQUESTS|VARSITY_SANDBOX_CONCURRENT_REQUESTS|VARSITY_LOG_LEVEL|VARSITY_LOG_LEVEL_SDK|VARSITY_RECONCILE_CRON|VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS|VARSITY_ESTIMATE_INPUT_MULTIPLIER|VARSITY_ESTIMATE_INPUT_SLACK_TOKENS|VARSITY_JUDGE_SPEND_THRESHOLD_USD|VARSITY_JUDGE_WINDOW_TOKENS|VARSITY_JUDGE_EVERY|VARSITY_TASK_LIMIT_MINUTES|VARSITY_BUILDER_COMPACTION_TOKENS|VARSITY_BUILDER_LOOP_WINDOW|VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD|VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD|VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD|VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD|VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD|VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS|VARSITY_BUILDER_AUTONOMY|VARSITY_BUILDER_CACHING|VARSITY_BUILDER_WARN_ON_CACHE_BUSTS|VARSITY_ROLE_TOOL_RETRIES|VARSITY_ROLE_OUTPUT_RETRIES|VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS|VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS|VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS|VARSITY_REPO_CONFIGS) ;;
      *) echo "error: .env key '$_key' not allowlisted (secrets belong in Key Vault, never .env); refusing." >&2; exit 1;;
    esac
    _value="${_value%\"}"; _value="${_value#\"}"
    if [ -z "$(printenv "$_key" 2>/dev/null)" ] && [ -n "$_value" ]; then
      export "$_key=$_value"
    fi
  done < "$_file"
}
load_dotenv

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-agent-crew-varsity}"
LOCATION="${LOCATION:-westus3}"
BASE_NAME="${BASE_NAME:-varsity}"
GITHUB_REPO="warni001/agent-crew-varsity"
WEBHOOK_SECRET_NAME="github-webhook-secret"
GITHUB_APP_PEM_SECRET_NAME="github-app-private-key"
SESSION_SIGNING_SECRET_NAME="session-signing-key"
NIM_API_KEY_SECRET_NAME="nvidia-nim-api-key"
export VARSITY_LOCATION="$LOCATION"

cd "$(dirname "$0")"

# A blank exported value must not override a bicepparam default:
# readEnvironmentVariable treats set-but-empty as '' and int('')
# fails the deployment. Unset the empties so defaults apply.
for _var in VARSITY_SANDBOXES RUST_SANDBOX_IMAGE VARSITY_IMAGE VARSITY_SANDBOX_IMAGE VARSITY_ROLE_CAPACITY VARSITY_JUDGE_CAPACITY VARSITY_JUDGE_MODEL VARSITY_DAILY_CAP_GB VARSITY_GITHUB_APP_ID VARSITY_GITHUB_INSTALLATION_ID VARSITY_BUDGET_USD VARSITY_CUTOFF_AT VARSITY_TASK_CAP_USD VARSITY_AUTO_MERGE_ARMING VARSITY_TASK_TRANSPORT VARSITY_OPERATOR_PRINCIPAL_ID VARSITY_ROLE_MODEL VARSITY_PLANNER_MODEL VARSITY_BUILDER_MODEL VARSITY_REVIEWER_MODEL VARSITY_AUDITOR_MODEL VARSITY_ROLE_PROVIDER VARSITY_PLANNER_PROVIDER VARSITY_BUILDER_PROVIDER VARSITY_REVIEWER_PROVIDER VARSITY_AUDITOR_PROVIDER VARSITY_JUDGE_PROVIDER VARSITY_NIM_BASE_URL VARSITY_PLANNER_CAPACITY VARSITY_BUILDER_CAPACITY VARSITY_REVIEWER_CAPACITY VARSITY_AUDITOR_CAPACITY VARSITY_ROLE_REASONING_EFFORT VARSITY_PLANNER_REASONING_EFFORT VARSITY_BUILDER_REASONING_EFFORT VARSITY_REVIEWER_REASONING_EFFORT VARSITY_AUDITOR_REASONING_EFFORT VARSITY_JUDGE VARSITY_JUDGE_REASONING_EFFORT VARSITY_SESSION_PUBLIC_KEY VARSITY_RUNTIME_CPU VARSITY_RUNTIME_MEMORY VARSITY_SANDBOX_CPU VARSITY_SANDBOX_MEMORY VARSITY_RUST_SANDBOX_CPU VARSITY_RUST_SANDBOX_MEMORY VARSITY_SCALE_MIN_REPLICAS VARSITY_SCALE_MAX_REPLICAS VARSITY_SCALE_COOLDOWN_PERIOD VARSITY_SCALE_POLLING_INTERVAL VARSITY_RECEIVER_CONCURRENT_REQUESTS VARSITY_SANDBOX_CONCURRENT_REQUESTS VARSITY_LOG_LEVEL VARSITY_LOG_LEVEL_SDK VARSITY_RECONCILE_CRON VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS VARSITY_ESTIMATE_INPUT_MULTIPLIER VARSITY_ESTIMATE_INPUT_SLACK_TOKENS VARSITY_JUDGE_SPEND_THRESHOLD_USD VARSITY_JUDGE_WINDOW_TOKENS VARSITY_JUDGE_EVERY VARSITY_TASK_LIMIT_MINUTES VARSITY_BUILDER_COMPACTION_TOKENS VARSITY_BUILDER_LOOP_WINDOW VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS VARSITY_BUILDER_AUTONOMY VARSITY_BUILDER_CACHING VARSITY_BUILDER_WARN_ON_CACHE_BUSTS VARSITY_ROLE_TOOL_RETRIES VARSITY_ROLE_OUTPUT_RETRIES VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS VARSITY_REPO_CONFIGS; do
  if [ -z "$(printenv "$_var" 2>/dev/null)" ]; then unset "$_var"; fi
done

# GitHub App IDs are owner-supplied (docs/github-app-setup.md),
# not secrets. Reject non-numeric or zero values before any side
# effect, matching varsity.github's positive-ID contract;
# warn when absent — infra can land, but the entrypoints fail
# loud unconfigured and no installation token can be minted.
for _var in VARSITY_GITHUB_APP_ID VARSITY_GITHUB_INSTALLATION_ID; do
  _value="$(printenv "$_var" 2>/dev/null || true)"
  case "$_value" in
    '') echo "note: $_var not set; bicepparam default (this repo App) applies." >&2 ;;
    *[!0-9]*) echo "error: $_var must be a positive numeric GitHub ID." >&2; exit 1 ;;
    *[!0]*) ;; # digits with a nonzero digit: positive
    *) echo "error: $_var must be a positive numeric GitHub ID." >&2; exit 1 ;;
  esac
done
unset _var _value
export VARSITY_TASK_TRANSPORT="${VARSITY_TASK_TRANSPORT:-queue}"
export BASE_NAME
case "$VARSITY_TASK_TRANSPORT" in job|queue) ;; *) echo "error: VARSITY_TASK_TRANSPORT must be job or queue." >&2; exit 1;; esac
case "${VARSITY_AUTO_MERGE_ARMING:-off}" in on|off) ;; *) echo "error: VARSITY_AUTO_MERGE_ARMING must be on or off." >&2; exit 1;; esac
# Repo allowlist (issue #242): validate the JSON shape before any
# Azure side effect (runtime RepoConfig validation stays
# authoritative and fails loud at startup); the webhook step
# registers exactly these repos. Unset keeps today's three via
# the bicep derived default.
WEBHOOK_REPOS="warni001/agent-crew-varsity warni001/crowsglass warni001/drone-swarm"
if [ -n "${VARSITY_REPO_CONFIGS:-}" ]; then
  if ! WEBHOOK_REPOS="$(printf '%s' "$VARSITY_REPO_CONFIGS" | python3 -c '
import json, re, sys
def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result: sys.exit(1)
        result[key] = value
    return result
try:
    configs = json.load(sys.stdin, object_pairs_hook=unique)
except ValueError:
    sys.exit(1)
if not isinstance(configs, dict) or not configs: sys.exit(1)
if any(not re.fullmatch(r"[^/\s]+/[^/\s]+", repo) or not isinstance(config, dict)
       for repo, config in configs.items()): sys.exit(1)
print(" ".join(configs))
')"; then
    echo "error: VARSITY_REPO_CONFIGS must be a non-empty JSON object mapping owner/repo to RepoConfig settings." >&2
    exit 1
  fi
  export VARSITY_REPO_CONFIGS
fi
# Language sandboxes selected in .env, e.g. VARSITY_SANDBOXES=python,rust
DEPLOY_PYTHON_SANDBOX=false; DEPLOY_RUST_SANDBOX=false
IFS=',' read -ra _sandboxes <<< "${VARSITY_SANDBOXES:-python}"
for _sb in "${_sandboxes[@]}"; do
  case "$_sb" in
    python) DEPLOY_PYTHON_SANDBOX=true ;;
    rust) DEPLOY_RUST_SANDBOX=true ;;
    *) echo "error: unknown sandbox '$_sb' in VARSITY_SANDBOXES (known: python, rust)." >&2; exit 1 ;;
  esac
done
if [ "$DEPLOY_PYTHON_SANDBOX" = false ] && [ "$DEPLOY_RUST_SANDBOX" = false ]; then
  echo "error: VARSITY_SANDBOXES selects no sandbox; builder execution needs one." >&2; exit 1
fi
echo "Sandboxes: ${VARSITY_SANDBOXES:-python}"
# DEPLOY_RUST_SANDBOX=true with RUST_SANDBOX_IMAGE unset/tag-form
# auto-fetches the sandbox-rust digest in ensure_image_digests
# below, same as runtime/sandbox; a digest-pinned export is the
# manual override and is respected untouched.

# The images are digest pins (<image>@sha256:<64 hex>); the
# task entrypoint enforces the sandbox-image pin before planning.
# A commit-SHA tag can never roll a sandbox (issue #5). Explicitly exported digest pins
# are respected as-is; anything unset or tag-form is filled
# from the latest successful main images.yml run, so the
# owner never copies digests by hand. Fail loud before any
# Azure side effect if gh, the run, or the digests are missing.
# Registry digest by tag: anonymous GHCR pull token, manifest
# HEAD, Docker-Content-Digest. Deterministic; no log scraping.
_resolve_ghcr_digest() {
  python3 - "$1" "$2" <<'PYEOF'
import json, re, sys, urllib.request
repo, tag = sys.argv[1], sys.argv[2]
tok = json.load(urllib.request.urlopen(
    f"https://ghcr.io/token?scope=repository:{repo}:pull&service=ghcr.io",
    timeout=30))["token"]
req = urllib.request.Request(
    f"https://ghcr.io/v2/{repo}/manifests/{tag}", method="HEAD",
    headers={"Authorization": f"Bearer {tok}",
             "Accept": "application/vnd.oci.image.index.v1+json,"
                       "application/vnd.docker.distribution.manifest.list.v2+json,"
                       "application/vnd.oci.image.manifest.v1+json,"
                       "application/vnd.docker.distribution.manifest.v2+json"})
digest = urllib.request.urlopen(req, timeout=30).headers.get(
    "Docker-Content-Digest", "")
if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
    sys.exit(1)
print(f"ghcr.io/{repo}:{tag}@{digest}")
PYEOF
}
ensure_image_digests() {
  local _pinned='^[^@[:space:]]+@sha256:[0-9a-f]{64}$'
  local _need_runtime=0 _need_sandbox=0 _need_rust=0
  [[ "${VARSITY_IMAGE:-}" =~ $_pinned ]] || _need_runtime=1
  [[ "${VARSITY_SANDBOX_IMAGE:-}" =~ $_pinned ]] || _need_sandbox=1
  if [ "${DEPLOY_RUST_SANDBOX:-false}" = true ]; then
    [[ "${RUST_SANDBOX_IMAGE:-}" =~ $_pinned ]] || _need_rust=1
  fi
  if [ "$_need_runtime" -eq 0 ] && [ "$_need_sandbox" -eq 0 ] \
      && [ "$_need_rust" -eq 0 ]; then
    return 0
  fi
  if ! command -v gh >/dev/null 2>&1; then
    echo "error: VARSITY_IMAGE/VARSITY_SANDBOX_IMAGE/RUST_SANDBOX_IMAGE not digest-pinned and gh CLI not found to fetch them. Install gh, or export them digest-pinned (<image>@sha256:<64 hex>)." >&2
    return 1
  fi
  # Latest successful main run (--status success): a failed
  # run's images are never auto-populated, even when its
  # publish jobs succeeded and only the deploy job failed
  # (Dec 29, 2026, run 52657237710). The publish-job check
  # below stays as the guard against a successful run that
  # skipped publishing. Digests resolve from the registry by
  # tag=head SHA, never by
  # scraping run logs: logs are unavailable until the whole run
  # completes (Dec 15 run 49714526517: publish done, deploy job
  # still running, --log refused), and the deploy log echoes
  # stale rollback refs beside the new ones.
  local _run_id="" _candidate _publish _head_sha
  local _runtime_ref="" _sandbox_ref="" _rust_ref=""
  while IFS= read -r _candidate; do
    [ -n "$_candidate" ] && [ "$_candidate" != "null" ] || continue
    _publish="$(gh run view "$_candidate" --repo "$GITHUB_REPO" \
      --json jobs \
      --jq '[.jobs[] | select(.name | startswith("publish")) | .conclusion] | join(",")' \
      2>/dev/null || true)"
    # Publish matrix: runtime + sandbox, plus sandbox-rust
    # since #177. Rust needed => all three must have succeeded;
    # otherwise a pre-#177 two-publish run still counts.
    if [ "$_need_rust" -eq 1 ]; then
      [ "$_publish" = "success,success,success" ] || continue
    else
      case "$_publish" in success,success|success,success,success) ;;
        *) continue;; esac
    fi
    _head_sha="$(gh run view "$_candidate" --repo "$GITHUB_REPO" \
      --json headSha --jq .headSha 2>/dev/null || true)"
    [ -n "$_head_sha" ] || continue
    _runtime_ref="" _sandbox_ref="" _rust_ref=""
    if [ "$_need_runtime" -eq 1 ]; then
      _runtime_ref="$(_resolve_ghcr_digest \
        warni001/agent-crew-varsity "$_head_sha" || true)"
      [ -n "$_runtime_ref" ] || continue
    fi
    if [ "$_need_sandbox" -eq 1 ]; then
      _sandbox_ref="$(_resolve_ghcr_digest \
        warni001/agent-crew-varsity-sandbox "$_head_sha" || true)"
      [ -n "$_sandbox_ref" ] || continue
    fi
    if [ "$_need_rust" -eq 1 ]; then
      _rust_ref="$(_resolve_ghcr_digest \
        warni001/agent-crew-varsity-sandbox-rust "$_head_sha" || true)"
      [ -n "$_rust_ref" ] || continue
    fi
    _run_id="$_candidate"
    break
  done <<< "$(gh run list --repo "$GITHUB_REPO" --workflow images.yml \
    --branch main --status success --limit 10 \
    --json databaseId --jq '.[].databaseId' 2>/dev/null || true)"
  if [ -z "$_run_id" ]; then
    echo "error: no successful images.yml run on main with the publish jobs successful and the needed digests resolvable in GHCR; refusing to deploy. Export VARSITY_IMAGE, VARSITY_SANDBOX_IMAGE and (with rust selected) RUST_SANDBOX_IMAGE digest-pinned (<image>@sha256:<64 hex>), or fix gh auth." >&2
    return 1
  fi
  if [ "$_need_runtime" -eq 1 ]; then
    export VARSITY_IMAGE="$_runtime_ref"
  fi
  if [ "$_need_sandbox" -eq 1 ]; then
    export VARSITY_SANDBOX_IMAGE="$_sandbox_ref"
  fi
  if [ "$_need_rust" -eq 1 ]; then
    export RUST_SANDBOX_IMAGE="$_rust_ref"
  fi
  echo "Images (auto-populated from GHCR, images.yml run $_run_id):" >&2
  echo "  VARSITY_IMAGE=$VARSITY_IMAGE" >&2
  echo "  VARSITY_SANDBOX_IMAGE=$VARSITY_SANDBOX_IMAGE" >&2
  if [ "${DEPLOY_RUST_SANDBOX:-false}" = true ]; then
    echo "  RUST_SANDBOX_IMAGE=$RUST_SANDBOX_IMAGE" >&2
  fi
}
ensure_image_digests

command -v az >/dev/null || { echo "error: Azure CLI not found. Install: brew install azure-cli" >&2; exit 1; }
az account show >/dev/null 2>&1 || { echo "error: not signed in. Run: az login" >&2; exit 1; }
az bicep version >/dev/null 2>&1 || az bicep install

# Verify the destination before any Azure side effect.
ORIGIN_URL="$(git -C "$REPO_ROOT" config --get remote.origin.url 2>/dev/null || true)"
ORIGIN_REPO="${ORIGIN_URL#*github.com[:/]}"
ORIGIN_REPO="${ORIGIN_REPO%.git}"
if [ "$ORIGIN_REPO" != "$GITHUB_REPO" ]; then
  echo "error: this checkout's origin ($ORIGIN_URL) is not $GITHUB_REPO — refusing to deploy from the wrong repo." >&2
  exit 1
fi
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  GH_OK=true
else
  GH_OK=false
  echo "warning: gh CLI not found or not authenticated; the webhook step will print manual steps." >&2
fi

echo "Subscription: $(az account show --query '{name:name, id:id}' -o tsv)"
SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"
echo "Tenant: $TENANT_ID"
echo "Resource group: $RESOURCE_GROUP ($LOCATION)"

# The model registry lives in storage (#236): one row in the
# spend table, no registry data in code. Discovery writes it
# through varsity/catalog.py as the deployer, so the deployer
# needs Storage Table Data Contributor on the table -- ensured
# here like the Key Vault officer grant below (the template
# grants the runtime identities; the deployer grant is an
# operator act, idempotent, propagation wait only when new).
# The existing spend table URL is discovered from the task
# job's env (the reconcile_apps.py pattern), never constructed
# from a guessed account name.
# vault_secret_exists <vault> <secret>: 0 exists, 1 definitively
# absent (SecretNotFound), 2 the read itself failed. A failed
# read is not proof of absence — never overwrite on a 2.
vault_secret_exists() {
  local _err
  if _err="$(az keyvault secret show --vault-name "$1" --name "$2" 2>&1 >/dev/null)"; then
    return 0
  elif printf '%s' "$_err" | grep -q "SecretNotFound"; then
    return 1
  else
    return 2
  fi
}

# The vault is RBAC-only and the template grants the runtime
# identities read access only, so the deployer needs Key Vault
# Secrets Officer to store/read secrets. Grant idempotently;
# wait for propagation only when the grant is new.
ensure_deployer_vault_access() {
  local vault_name="$1" deployer_oid vault_scope
  deployer_oid="$(az ad signed-in-user show --query id -o tsv)"
  vault_scope="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$vault_name"
  if [ -z "$(az role assignment list --assignee "$deployer_oid" --role "Key Vault Secrets Officer" --scope "$vault_scope" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$deployer_oid" --role "Key Vault Secrets Officer" --scope "$vault_scope" -o none
    echo "Granted Key Vault Secrets Officer on $vault_name to the deployer; waiting 45s for propagation..."
    sleep 45
  fi
}

discover_spend_table_url() {
  az containerapp job show -g "$RESOURCE_GROUP" -n "ca-$BASE_NAME-task" \
    --query "properties.template.containers[0].env[?name=='VARSITY_SPEND_TABLE_URL'].value | [0]" \
    -o tsv 2>/dev/null || true
}
ensure_deployer_table_access() {
  local _url="$1" _account _table _scope _oid
  _account="${_url#https://}"; _account="${_account%%.*}"
  _table="${_url##*/}"
  _scope="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.Storage/storageAccounts/$_account/tableServices/default/tables/$_table"
  _oid="$(az ad signed-in-user show --query id -o tsv)"
  if [ -z "$(az role assignment list --assignee "$_oid" --role "Storage Table Data Contributor" --scope "$_scope" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$_oid" --role "Storage Table Data Contributor" --scope "$_scope" -o none
    echo "Granted Storage Table Data Contributor on $_table to the deployer; waiting 45s for propagation..."
    sleep 45
  fi
}

# Resolve selected models (per-role overrides fall back to
# VARSITY_ROLE_MODEL; judge independent) against the storage
# registry and build the distinct deployments array with
# capacity claims from .env -- BEFORE any Azure write (the
# deployer grant above aside), so a bad selection, a model
# Foundry does not know, or a missing catalog rate row fails
# loud with nothing deployed. A selected model missing from
# the registry is discovered (varsity/catalog.py: Foundry
# identity/capabilities, quota-chosen SKU, catalog rates in
# that SKU's price zone), written to storage, and proceeds in
# this same run. Known models resolve with no Foundry/catalog
# call. Unset selections derive their defaults from the one
# home, varsity/agents.py (issue #241) -- never re-typed here;
# capacities have no default (owner numbers). First bootstrap
# has no spend table yet: resolution discovers against an
# empty registry and the registry write is deferred to after
# the deployment creates the table (write-registry below) --
# the working tree is never modified either way.
if [ -z "${VARSITY_ROLE_MODEL:-}" ] || [ -z "${VARSITY_JUDGE_MODEL:-}" ]; then
  _model_defaults="$(PYTHONPATH="$REPO_ROOT" python3 -c 'from varsity.agents import JUDGE_DEFAULT_DEPLOYMENT, ROLE_DEFAULT_MODEL; print(ROLE_DEFAULT_MODEL); print(JUDGE_DEFAULT_DEPLOYMENT)')" || {
    echo "error: could not derive model defaults from varsity.agents; run deploy.sh from the project venv." >&2
    exit 1
  }
  VARSITY_ROLE_MODEL="${VARSITY_ROLE_MODEL:-$(printf '%s\n' "$_model_defaults" | sed -n '1p')}"
  VARSITY_JUDGE_MODEL="${VARSITY_JUDGE_MODEL:-$(printf '%s\n' "$_model_defaults" | sed -n '2p')}"
  unset _model_defaults
fi
export VARSITY_ROLE_MODEL VARSITY_JUDGE_MODEL
# NIM selections (issue #261): discovery queries NIM /models
# with the owner's key, read from Key Vault into the
# environment for the resolve step only -- never argv, never
# printed, unset right after. The secret must already exist
# (owner-stored); deploy.sh never creates it. No NIM selection
# = no vault read, current behavior exactly.
NIM_SELECTED=false
for _var in VARSITY_ROLE_PROVIDER VARSITY_PLANNER_PROVIDER VARSITY_BUILDER_PROVIDER VARSITY_REVIEWER_PROVIDER VARSITY_AUDITOR_PROVIDER VARSITY_JUDGE_PROVIDER; do
  if [ "$(printenv "$_var" 2>/dev/null || true)" = "nvidia-nim" ]; then
    NIM_SELECTED=true
  fi
done
unset _var
if [ "$NIM_SELECTED" = true ]; then
  NIM_VAULT="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
  if [ -z "$NIM_VAULT" ] || [ "$NIM_VAULT" = "null" ]; then
    echo "error: a selection names provider nvidia-nim but no Key Vault exists in $RESOURCE_GROUP to read $NIM_API_KEY_SECRET_NAME from; store the NIM key in Key Vault first, then re-run." >&2
    exit 1
  fi
  ensure_deployer_vault_access "$NIM_VAULT"
  if ! VARSITY_NVIDIA_NIM_API_KEY="$(az keyvault secret show --vault-name "$NIM_VAULT" --name "$NIM_API_KEY_SECRET_NAME" --query value -o tsv 2>/dev/null)" || [ -z "$VARSITY_NVIDIA_NIM_API_KEY" ]; then
    echo "error: could not read $NIM_API_KEY_SECRET_NAME from Key Vault $NIM_VAULT; store the NIM key there first, then re-run." >&2
    exit 1
  fi
  export VARSITY_NVIDIA_NIM_API_KEY
  unset NIM_VAULT
fi
SPEND_TABLE_URL="$(discover_spend_table_url)"
REGISTRY_TMP=""

# Deployment-ownership lease (issue #234): the Dec 29, 2026
# collision -- deploy.sh ran against a CI deploy roll, revisions
# moved under both. deploy.sh takes the same manifest-row lease
# (lock_owner/lock_expires, the reconciler's 15 minutes, owned by
# scripts/lease.py) before any Azure mutation and releases it on
# exit, success or failure. A background renewer extends the
# lease every third of its duration while the deploy runs, so a
# long deploy never outlives its own lease; the exit trap stops
# the renewer before releasing. A live lease held by another owner
# defers: name the owner and expiry, touch nothing, never wait or
# retry -- the operator re-runs. Expired leases are taken over
# (the reconciler's rule); fields deploy.sh does not own are
# preserved on write. LEASE_BIN is the single test seam; the
# default is the real helper.
LEASE_BIN="${LEASE_BIN:-python3 $REPO_ROOT/scripts/lease.py}"
LEASE_OWNER="deploy-$(date -u +%s)-$$"
LEASE_ACQUIRED=false
LEASE_RENEWER_PID=""
# Grace between stopping the renewer and releasing: a renew call
# already in flight when the trap kills the loop can still land
# for a few seconds; release after it, so it cannot resurrect
# the lease behind the release's back.
LEASE_RELEASE_GRACE_SECS=5
stop_lease_renewer() {
  if [ -n "${LEASE_RENEWER_PID:-}" ]; then
    kill "$LEASE_RENEWER_PID" 2>/dev/null || true
    wait "$LEASE_RENEWER_PID" 2>/dev/null || true
    LEASE_RENEWER_PID=""
  fi
}
release_deployment_lease() {
  local _status=$?
  if [ -n "${LEASE_RENEWER_PID:-}" ]; then
    stop_lease_renewer
    sleep "$LEASE_RELEASE_GRACE_SECS"
  fi
  if [ "$LEASE_ACQUIRED" = true ]; then
    $LEASE_BIN release --resource-group "$RESOURCE_GROUP" \
      --owner "$LEASE_OWNER" \
      || echo "warning: deployment lease release failed; the lease expires on its own." >&2
  fi
  exit "$_status"
}
acquire_deployment_lease() {
  echo "Acquiring deployment-ownership lease (owner $LEASE_OWNER) ..."
  if ! $LEASE_BIN acquire --resource-group "$RESOURCE_GROUP" --owner "$LEASE_OWNER"; then
    echo "error: deploy deferred by the deployment-ownership lease; nothing was mutated. Re-run deploy.sh when the lease stands no more." >&2
    return 1
  fi
  LEASE_ACQUIRED=true
}
renew_deployment_lease_loop() {
  # Renew every third of the lease duration (LEASE_RENEW_INTERVAL_SECS,
  # derived from reconcile_apps.LEASE_DURATION by the caller). A
  # failed renew warns and the loop continues: the lease may still
  # have time, and the deploy's own verdict stands.
  while :; do
    sleep "$LEASE_RENEW_INTERVAL_SECS"
    $LEASE_BIN renew --resource-group "$RESOURCE_GROUP" \
      --owner "$LEASE_OWNER" \
      || echo "warning: deployment lease renew failed; the lease may expire before this deploy finishes." >&2
  done
}
start_lease_renewer() {
  renew_deployment_lease_loop &
  LEASE_RENEWER_PID=$!
}

if [ -n "$SPEND_TABLE_URL" ] && [ "$SPEND_TABLE_URL" != "null" ]; then
  # The RBAC grant above is idempotent lease-read setup (the
  # deployer must reach the table to read the manifest at all);
  # the lease is taken before the first mutating operation (the
  # registry write inside resolve-deployments, the group create
  # below, and the deployment).
  ensure_deployer_table_access "$SPEND_TABLE_URL"
  # Renew interval is a third of the reconciler's lease duration,
  # read from reconcile_apps.LEASE_DURATION itself -- never a
  # restated number here.
  LEASE_RENEW_INTERVAL_SECS="$(python3 - "$REPO_ROOT/scripts/reconcile_apps.py" <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("reconcile_apps", sys.argv[1])
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(int(mod.LEASE_DURATION.total_seconds() // 3))
PYEOF
)" || { echo "error: could not derive the lease renew interval from reconcile_apps.LEASE_DURATION; nothing was mutated." >&2; exit 1; }
  trap release_deployment_lease EXIT
  acquire_deployment_lease || exit 1
  start_lease_renewer
  MODEL_DEPLOYMENTS="$(PYTHONPATH="$REPO_ROOT" python3 -m varsity.catalog resolve-deployments --location "$LOCATION" --table-url "$SPEND_TABLE_URL")" || exit 1
else
  echo "note: no spend table yet (first bootstrap); no deployment lease exists and no CI deploy roll is in flight; continuing without one." >&2
  REGISTRY_TMP="$(mktemp)"
  if ! MODEL_DEPLOYMENTS="$(PYTHONPATH="$REPO_ROOT" python3 -m varsity.catalog resolve-deployments --location "$LOCATION" --registry-out "$REGISTRY_TMP")"; then
    rm -f "$REGISTRY_TMP"
    exit 1
  fi
  echo "note: no existing spend table discovered; registry write deferred until after the deployment creates it."
fi
# Discovery is the only deploy step that needs the NIM key in
# this process; the template wires it by Key Vault reference.
unset VARSITY_NVIDIA_NIM_API_KEY

echo "Creating resource group $RESOURCE_GROUP in $LOCATION ..."
az group create --name "$RESOURCE_GROUP" --location "$LOCATION" -o none

# Deploy service principal for CI auto-deploy, copied from
# agent-crew's deploy.sh (the working model): the images.yml
# deploy job logs in as this SP (AZURE_DEPLOY_CREDENTIALS repo
# secret) and updates the receiver + Jobs on every merge, so
# image rollouts never wait on this script. Contributor scoped
# to this resource group only — its own SP, not agent-crew's.
# Created once; a plain re-run leaves the credential alone (the
# repo secret cannot be read back, so there is nothing to
# re-set without rotating). ROTATE_DEPLOY_CREDENTIAL=true
# rotates it. The credential JSON is piped to `gh secret set`
# and never printed; the password never enters argv (it reaches
# the JSON builder through the environment, unset after).
DEPLOY_SP_NAME="${DEPLOY_SP_NAME:-github-varsity-deploy}"
echo "Ensuring deploy service principal '$DEPLOY_SP_NAME' ..."
DEPLOY_SP_APP_ID="$(az ad sp list --display-name "$DEPLOY_SP_NAME" --query "[0].appId" -o tsv)"
RG_SCOPE="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP"
CREDENTIAL_JSON=""
if [ -n "$DEPLOY_SP_APP_ID" ] && [ "${ROTATE_DEPLOY_CREDENTIAL:-}" != true ]; then
  echo "Deploy SP '$DEPLOY_SP_NAME' already exists (appId $DEPLOY_SP_APP_ID); leaving its credential alone. ROTATE_DEPLOY_CREDENTIAL=true rotates it."
elif [ -n "$DEPLOY_SP_APP_ID" ]; then
  echo "Deploy SP '$DEPLOY_SP_NAME' already exists (appId $DEPLOY_SP_APP_ID); rotating its credential (requested)..."
  DEPLOY_SP_PASSWORD="$(az ad sp credential reset --id "$DEPLOY_SP_APP_ID" --query password -o tsv)"
  [ -n "$DEPLOY_SP_PASSWORD" ] || { echo "Failed to rotate deploy SP credential."; exit 1; }
  CREDENTIAL_JSON="$(DEPLOY_SP_PASSWORD="$DEPLOY_SP_PASSWORD" python3 -c 'import json,os,sys; print(json.dumps({"clientId": sys.argv[1], "clientSecret": os.environ["DEPLOY_SP_PASSWORD"], "subscriptionId": sys.argv[2], "tenantId": sys.argv[3], "activeDirectoryEndpointUrl": "https://login.microsoftonline.com/", "resourceManagerEndpointUrl": "https://management.azure.com/", "activeDirectoryGraphResourceId": "https://graph.windows.net/", "sqlManagementEndpointUrl": "https://management.core.windows.net:8443/", "galleryEndpointUrl": "https://gallery.azure.com/", "managementEndpointUrl": "https://management.core.windows.net/"}, indent=2))' "$DEPLOY_SP_APP_ID" "$SUBSCRIPTION_ID" "$TENANT_ID")"
  unset DEPLOY_SP_PASSWORD
else
  echo "Creating deploy SP '$DEPLOY_SP_NAME' with Contributor on $RESOURCE_GROUP ..."
  CREDENTIAL_JSON="$(az ad sp create-for-rbac --name "$DEPLOY_SP_NAME" --role Contributor --scopes "$RG_SCOPE" --sdk-auth)"
  DEPLOY_SP_APP_ID="$(printf '%s' "$CREDENTIAL_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["clientId"])')"
fi

# Set AZURE_DEPLOY_CREDENTIALS only when a credential was just
# created or rotated; a plain re-run leaves the repo secret
# alone. Piped on stdin, never printed.
if [ -n "$CREDENTIAL_JSON" ]; then
  if [ "$GH_OK" = true ]; then
    printf '%s' "$CREDENTIAL_JSON" | gh secret set AZURE_DEPLOY_CREDENTIALS --repo "$GITHUB_REPO"
    echo "Set AZURE_DEPLOY_CREDENTIALS in $GITHUB_REPO."
  else
    echo "warning: gh unavailable; AZURE_DEPLOY_CREDENTIALS was NOT set in $GITHUB_REPO — CI auto-deploy cannot log in until it is. Re-run with gh authenticated and ROTATE_DEPLOY_CREDENTIAL=true." >&2
  fi
  unset CREDENTIAL_JSON
fi

# Ensure the Contributor assignment exists (idempotent — covers
# the already-exists path and any drift).
if [ -n "$DEPLOY_SP_APP_ID" ]; then
  if [ -z "$(az role assignment list --assignee "$DEPLOY_SP_APP_ID" --role Contributor --scope "$RG_SCOPE" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$DEPLOY_SP_APP_ID" --role Contributor --scope "$RG_SCOPE" -o none
    echo "Granted Contributor on $RESOURCE_GROUP to '$DEPLOY_SP_NAME'."
  else
    echo "Contributor on $RESOURCE_GROUP already assigned to '$DEPLOY_SP_NAME'."
  fi
fi

# Derive the object ID for the bicep table grant after the SP
# is ensured, so a first-time create is covered too; .env may
# override (Copilot review, Dec 29, 2026).
if [ -z "${VARSITY_DEPLOY_PRINCIPAL_ID:-}" ] && [ -n "$DEPLOY_SP_APP_ID" ]; then
  VARSITY_DEPLOY_PRINCIPAL_ID="$(az ad sp list --display-name "$DEPLOY_SP_NAME" --query "[0].id" -o tsv)"
  export VARSITY_DEPLOY_PRINCIPAL_ID
fi

# Quota pre-check (warn-only). -o tsv drops model names (they
# render as None), so the query pulls name.value out explicitly.
echo "Quota pre-check (warn-only)..."
if [ "$NIM_SELECTED" = true ] && [ "${VARSITY_ROLE_PROVIDER:-foundry}" = "nvidia-nim" ] && [ "${VARSITY_JUDGE_PROVIDER:-foundry}" = "nvidia-nim" ]; then
  echo "  (role and judge on nvidia-nim; no Foundry quota to check)"
else
  OUT="$(az cognitiveservices usage list --location "$LOCATION" \
    --query "[?contains(name.value, '$VARSITY_ROLE_MODEL') || contains(name.value, '$VARSITY_JUDGE_MODEL')].{model:name.value, used:currentValue, limit:limit}" \
    -o table 2>/dev/null || true)"
  if [ -n "$OUT" ]; then
    echo "$OUT"
  else
    echo "  (no quota listed for $VARSITY_ROLE_MODEL / $VARSITY_JUDGE_MODEL in $LOCATION — allocation may be 0; quota requests are portal/form only, DEPLOY_MODELS=false lands infra without models)"
  fi
fi

# Ensure the webhook secret exists; read it into WEBHOOK_SECRET
# for the GitHub webhook registration. Never printed.
WEBHOOK_SECRET=""
ensure_webhook_secret() {
  local vault_name="$1" status=0
  ensure_deployer_vault_access "$vault_name"
  vault_secret_exists "$vault_name" "$WEBHOOK_SECRET_NAME" || status=$?
  if [ "$status" -eq 0 ]; then
    echo "$WEBHOOK_SECRET_NAME already in Key Vault $vault_name; reusing it."
    WEBHOOK_SECRET="$(az keyvault secret show --vault-name "$vault_name" --name "$WEBHOOK_SECRET_NAME" --query value -o tsv)"
  elif [ "$status" -eq 2 ]; then
    echo "error: could not read $WEBHOOK_SECRET_NAME from Key Vault $vault_name; refusing to overwrite a value that may already exist." >&2
    exit 1
  elif command -v openssl >/dev/null 2>&1; then
    WEBHOOK_SECRET="$(openssl rand -hex 32)"
    # Protected temp file, like the PEM --file path: the secret
    # value never enters argv (same-user ps) or the environment.
    local _secret_file
    _secret_file="$(mktemp)"
    chmod 600 "$_secret_file"
    printf '%s' "$WEBHOOK_SECRET" > "$_secret_file"
    local _status=0
    az keyvault secret set --vault-name "$vault_name" --name "$WEBHOOK_SECRET_NAME" --file "$_secret_file" --encoding utf-8 -o none || _status=$?
    rm -f "$_secret_file"
    [ "$_status" -eq 0 ] || return "$_status"
    echo "Stored $WEBHOOK_SECRET_NAME in Key Vault $vault_name."
  else
    echo "warning: openssl not found and $WEBHOOK_SECRET_NAME is not in the vault; generate and store one by hand, then re-run." >&2
    WEBHOOK_SECRET=""
  fi
}

# Store the GitHub App PEM from VARSITY_GITHUB_APP_PEM_FILE (the
# .pem GitHub downloads when the owner generates a private key;
# docs/github-app-setup.md). An explicitly supplied file always
# stores/updates — that is also the key-rotation path — and is
# consumed (unset) so the post-deploy ensure does not store a
# second version. Without a file, an existing secret is reused
# and a missing one warns. The PEM is uploaded with --file: its
# value never enters argv, the environment, or this script's
# output, and the command runs with -o none.
ensure_github_app_pem() {
  local vault_name="$1" status=0
  if [ -n "${VARSITY_GITHUB_APP_PEM_FILE:-}" ]; then
    if [ ! -f "$VARSITY_GITHUB_APP_PEM_FILE" ] || [ ! -r "$VARSITY_GITHUB_APP_PEM_FILE" ]; then
      echo "error: VARSITY_GITHUB_APP_PEM_FILE does not name a readable file; nothing was stored." >&2
      exit 1
    fi
    # shortcut: marker check only, not a PEM parse; upgrade when
    # deploy validates the key with openssl/runtime validator
    # before storing it. Runtime minting still fails loud on a
    # malformed key, but only after the secret is stored.
    if ! grep -q "PRIVATE KEY-----" "$VARSITY_GITHUB_APP_PEM_FILE"; then
      echo "error: VARSITY_GITHUB_APP_PEM_FILE does not look like a PEM private key; nothing was stored." >&2
      exit 1
    fi
    ensure_deployer_vault_access "$vault_name"
    az keyvault secret set --vault-name "$vault_name" --name "$GITHUB_APP_PEM_SECRET_NAME" --file "$VARSITY_GITHUB_APP_PEM_FILE" --encoding utf-8 -o none
    unset VARSITY_GITHUB_APP_PEM_FILE
    echo "Stored $GITHUB_APP_PEM_SECRET_NAME in Key Vault $vault_name."
    return 0
  fi
  vault_secret_exists "$vault_name" "$GITHUB_APP_PEM_SECRET_NAME" || status=$?
  if [ "$status" -eq 0 ]; then
    echo "$GITHUB_APP_PEM_SECRET_NAME already in Key Vault $vault_name; skipping."
  elif [ "$status" -eq 2 ]; then
    echo "error: could not read $GITHUB_APP_PEM_SECRET_NAME from Key Vault $vault_name; refusing to overwrite a value that may already exist." >&2
    exit 1
  else
    echo "warning: VARSITY_GITHUB_APP_PEM_FILE not set and $GITHUB_APP_PEM_SECRET_NAME is not in the vault; the crew cannot mint GitHub installation tokens until it is stored." >&2
    echo "  Create/install the App (docs/github-app-setup.md), then export VARSITY_GITHUB_APP_PEM_FILE, VARSITY_GITHUB_APP_ID and VARSITY_GITHUB_INSTALLATION_ID and re-run." >&2
  fi
}


# Ed25519 session-signing keypair: private in Key Vault (task only),
# public exported for bicep sandbox config. Private never printed/argv.
# Keygen/derive via python3+cryptography (project dep, same library
# varsity/sandbox_http.py verifies with): macOS LibreSSL openssl
# genpkey ED25519 failed silently under set -e with stderr
# suppressed, exiting before bicep with no message (Dec 15).
# Nothing here suppresses stderr; every failure names itself.
ensure_session_signing() {
  local vault_name="$1" status=0 _key_file
  echo "Ensuring $SESSION_SIGNING_SECRET_NAME in Key Vault $vault_name ..."
  ensure_deployer_vault_access "$vault_name"
  vault_secret_exists "$vault_name" "$SESSION_SIGNING_SECRET_NAME" || status=$?
  _key_file="$(mktemp)"; chmod 600 "$_key_file"
  if [ "$status" -eq 0 ]; then
    az keyvault secret show --vault-name "$vault_name" --name "$SESSION_SIGNING_SECRET_NAME" --query value -o tsv > "$_key_file" \
      || { rm -f "$_key_file"; echo "error: reading $SESSION_SIGNING_SECRET_NAME from $vault_name failed." >&2; exit 1; }
    echo "$SESSION_SIGNING_SECRET_NAME already in Key Vault $vault_name; reusing it."
  elif [ "$status" -eq 2 ]; then
    rm -f "$_key_file"; echo "error: cannot read $SESSION_SIGNING_SECRET_NAME; refusing overwrite." >&2; exit 1
  else
    python3 - "$_key_file" <<'PYEOF' || { rm -f "$_key_file"; echo "error: Ed25519 keygen failed; run deploy.sh from the project venv (cryptography is a project dep)." >&2; exit 1; }
import sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding, NoEncryption, PrivateFormat,
)
pem = Ed25519PrivateKey.generate().private_bytes(
    Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
with open(sys.argv[1], "wb") as fh:
    fh.write(pem)
PYEOF
    az keyvault secret set --vault-name "$vault_name" --name "$SESSION_SIGNING_SECRET_NAME" --file "$_key_file" --encoding utf-8 -o none \
      || { rm -f "$_key_file"; echo "error: storing $SESSION_SIGNING_SECRET_NAME in $vault_name failed." >&2; exit 1; }
    echo "Stored $SESSION_SIGNING_SECRET_NAME in Key Vault $vault_name."
  fi
  VARSITY_SESSION_PUBLIC_KEY="$(python3 - "$_key_file" <<'PYEOF'
import sys
from cryptography.hazmat.primitives.serialization import (
    Encoding, PublicFormat, load_pem_private_key,
)
with open(sys.argv[1], "rb") as fh:
    key = load_pem_private_key(fh.read(), password=None)
sys.stdout.write(key.public_key().public_bytes(
    Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode())
PYEOF
)" || { rm -f "$_key_file"; echo "error: deriving session public key failed; run deploy.sh from the project venv." >&2; exit 1; }
  rm -f "$_key_file"
  [ -n "$VARSITY_SESSION_PUBLIC_KEY" ] \
    || { echo "error: derived session public key is empty." >&2; exit 1; }
  export VARSITY_SESSION_PUBLIC_KEY
}

# upsert_webhook <hook-id-or-empty> <url>: register/update the repo
# webhook with the secret in the JSON body on stdin (gh api --input -,
# per `gh api --help`), never in argv. python3 builds the JSON from
# the secret on its stdin so no shell quoting can leak or corrupt it;
# url/method/endpoint are non-secret argv.
upsert_webhook() {
  local hook_id="$1" webhook_url="$2" method endpoint
  if [ -n "$hook_id" ]; then
    method=PATCH; endpoint="repos/$GITHUB_REPO/hooks/$hook_id"
  else
    method=POST; endpoint="repos/$GITHUB_REPO/hooks"
  fi
  printf '%s' "$WEBHOOK_SECRET" | python3 -c '
import json, sys
secret = sys.stdin.read()
url = sys.argv[1]
print(json.dumps({
    "name": "web",
    "active": True,
    "events": ["issues"],
    "config": {
        "url": url,
        "content_type": "json",
        "secret": secret,
        "insecure_ssl": "0",
    },
}))' "$webhook_url" | gh api "$endpoint" --method "$method" --input - >/dev/null
}

# Pre-deployment ensure: the template references both secrets, so
# they must exist before it runs. First bootstrap has no vault
# yet — warn and continue; the deployment creates the vault, the
# post steps ensure the secrets, and a re-run lands clean.
PRE_DEPLOY_VAULT="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
if [ -n "$PRE_DEPLOY_VAULT" ]; then
  ensure_webhook_secret "$PRE_DEPLOY_VAULT"
  ensure_github_app_pem "$PRE_DEPLOY_VAULT"
  ensure_session_signing "$PRE_DEPLOY_VAULT"
else
  echo "warning: no Key Vault in $RESOURCE_GROUP yet — first bootstrap. The deployment below creates the vault but will fail on the missing secret references; this script then ensures the secrets, and a re-run of deploy.sh lands clean." >&2
fi

# Compile gate: a bicep syntax/validation break must abort here,
# before any Azure side effect or webhook update. (Dec 15: an
# unescaped apostrophe broke main.bicep; the deployment failed
# with no operations, the empty failure list read as the known
# RequestConflict no-op, and the script continued to the webhook
# step against a deployment that never happened.)
echo "Compiling infra/main.bicep + main.bicepparam ..."
az bicep build --file main.bicep --stdout >/dev/null
az bicep build-params --file main.bicepparam --stdout >/dev/null

echo "Deploying infra/main.bicep ..."
DEPLOY_ARGS=(--resource-group "$RESOURCE_GROUP" --template-file main.bicep --parameters main.bicepparam)
# Model deployments were resolved (and unknown models
# discovered into the storage registry) before any Azure
# write, above.
DEPLOY_ARGS+=(--parameters "modelDeployments=$MODEL_DEPLOYMENTS")
if [ "${DEPLOY_MODELS:-}" = "false" ]; then
  DEPLOY_ARGS+=(--parameters deployModels=false)
  echo "DEPLOY_MODELS=false: deploying infrastructure without model deployments."
fi
DEPLOY_ARGS+=(--parameters "deployPythonSandbox=$DEPLOY_PYTHON_SANDBOX" "deployRustSandbox=$DEPLOY_RUST_SANDBOX")
if [ "$DEPLOY_RUST_SANDBOX" = "true" ]; then
  DEPLOY_ARGS+=(--parameters "rustSandboxImage=$RUST_SANDBOX_IMAGE")
fi
# Capture status instead of dying under set -e: a Failed record
# can be the known RequestConflict no-op, or the first-bootstrap
# missing-secret failure that step 5 exists to fix. Post steps
# run either way; the verdict is enforced at the end.
set +e
RESULT="$(az deployment group create "${DEPLOY_ARGS[@]}" --query properties.outputs -o json)"
DEPLOY_STATUS=$?
set -e
DEPLOY_FAILED=false
if [ "$DEPLOY_STATUS" -ne 0 ]; then
  FAILED_CODES="$(az deployment operation group list -g "$RESOURCE_GROUP" -n main --query "[?properties.provisioningState=='Failed'].properties.statusMessage.error.code" -o tsv 2>/dev/null || true)"
  NON_CONFLICT_FAILURES="$(printf '%s\n' "$FAILED_CODES" | grep -v -e '^RequestConflict$' -e '^$' || true)"
  if [ -z "$(printf '%s' "$FAILED_CODES" | tr -d '[:space:]')" ]; then
    # Nonzero exit with zero failed operations is a compile or
    # validation failure, not a deployment outcome. Never read
    # an empty failure list as the RequestConflict no-op.
    echo "error: deployment command failed with no failed operations recorded (compile/validation failure?). Aborting before secret/webhook steps." >&2
    exit 1
  elif [ -n "$NON_CONFLICT_FAILURES" ]; then
    DEPLOY_FAILED=true
    echo "warning: deployment reported Failed (codes: $(printf '%s' "$NON_CONFLICT_FAILURES" | tr '\n' ' ')). Continuing to the secret/webhook steps; if this was first bootstrap, re-run deploy.sh after they complete." >&2
  else
    echo "warning: deployment reported Failed, but the only failures are the known parallel-PUT RequestConflict no-op; continuing." >&2
  fi
fi

KEY_VAULT_NAME="$(printf '%s' "$RESULT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["keyVaultName"]["value"])' 2>/dev/null || true)"
if [ -z "$KEY_VAULT_NAME" ]; then
  KEY_VAULT_NAME="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
fi
[ -n "$KEY_VAULT_NAME" ] || { echo "error: cannot determine the Key Vault name; the deployment may not have created it." >&2; exit 1; }

# Post-deployment ensure (idempotent; this is what unblocks the
# re-run after first bootstrap).
ensure_webhook_secret "$KEY_VAULT_NAME"
ensure_github_app_pem "$KEY_VAULT_NAME"
ensure_session_signing "$KEY_VAULT_NAME"

# Deferred registry write (first bootstrap): the deployment
# above created the spend table; merge the resolved registry
# into storage now. Failure marks the deploy failed (final
# verdict below) without skipping the webhook step -- runtime
# pricing fails loud on an empty registry until a re-run lands
# this write, so it must not read as Done.
if [ -n "$REGISTRY_TMP" ]; then
  SPEND_TABLE_URL="$(printf '%s' "$RESULT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["spendTableUrl"]["value"])' 2>/dev/null || true)"
  if [ -z "$SPEND_TABLE_URL" ] || [ "$SPEND_TABLE_URL" = "null" ]; then
    SPEND_TABLE_URL="$(discover_spend_table_url)"
  fi
  if [ -z "$SPEND_TABLE_URL" ] || [ "$SPEND_TABLE_URL" = "null" ]; then
    echo "error: cannot determine the spend table URL; registry write deferred again -- re-run deploy.sh." >&2
    DEPLOY_FAILED=true
  else
    ensure_deployer_table_access "$SPEND_TABLE_URL"
    if PYTHONPATH="$REPO_ROOT" python3 -m varsity.catalog write-registry --table-url "$SPEND_TABLE_URL" --registry-file "$REGISTRY_TMP"; then
      echo "Model registry written to storage."
    else
      echo "error: registry write to storage failed; re-run deploy.sh (runtime fails loud on an empty registry until it lands)." >&2
      DEPLOY_FAILED=true
    fi
  fi
  rm -f "$REGISTRY_TMP"
  REGISTRY_TMP=""
fi

# Register/update the webhook (issues events only) against the
# receiver FQDN. Best-effort: warn + manual steps, never fail
# the deploy here. The secret value is never printed.
RECEIVER_APP="ca-$BASE_NAME-receiver"
if [ -n "$WEBHOOK_SECRET" ]; then
  WEBHOOK_FQDN="$(az containerapp show -g "$RESOURCE_GROUP" -n "$RECEIVER_APP" --query properties.configuration.ingress.fqdn -o tsv 2>/dev/null || true)"
  if [ -z "$WEBHOOK_FQDN" ] || [ "$WEBHOOK_FQDN" = "null" ]; then
    echo "warning: no ingress FQDN for $RECEIVER_APP yet (first bootstrap?); re-run deploy.sh to register the webhook." >&2
  elif [ "$GH_OK" = true ]; then
    WEBHOOK_URL="https://$WEBHOOK_FQDN/"
   # Repo list derived from VARSITY_REPO_CONFIGS (or today's
   # three when unset), validated above (issue #242).
   for GITHUB_REPO in $WEBHOOK_REPOS; do
    HOOK_IDS="$(gh api "repos/$GITHUB_REPO/hooks" --jq '.[] | select(.config.url | test("azurecontainerapps\\.io")) | .id' 2>/dev/null || true)"
    HOOK_COUNT="$(printf '%s' "$HOOK_IDS" | grep -c . || true)"
    if [ "$HOOK_COUNT" -gt 1 ]; then
      echo "warning: more than one receiver webhook found ($HOOK_IDS) — not guessing; update the right one by hand." >&2
    elif [ "$HOOK_COUNT" -eq 1 ]; then
      echo "Updating existing receiver webhook $HOOK_IDS to $WEBHOOK_URL."
      upsert_webhook "$HOOK_IDS" "$WEBHOOK_URL" \
        || echo "warning: webhook update failed; check the repo hooks by hand." >&2
    else
      echo "Creating webhook for $WEBHOOK_URL."
      upsert_webhook "" "$WEBHOOK_URL" \
        || echo "warning: webhook creation failed; check the repo hooks by hand." >&2
    fi
    gh api "repos/$GITHUB_REPO/hooks" --jq '.[] | {id, url: .config.url, active, events}' 2>/dev/null || true
   done
  else
    echo "warning: gh unavailable; register the webhook by hand:" >&2
    echo "    # Read the secret from Key Vault $WEBHOOK_SECRET_NAME into the file; do not put it in argv." >&2
    echo "    gh api repos/$GITHUB_REPO/hooks --method POST --input webhook.json" >&2
    echo "    # webhook.json: {\"name\":\"web\",\"active\":true,\"events\":[\"issues\"]," >&2
    echo "    #  \"config\":{\"url\":\"https://$WEBHOOK_FQDN/\",\"content_type\":\"json\"," >&2
    echo "    #  \"secret\":\"<from Key Vault $WEBHOOK_SECRET_NAME>\",\"insecure_ssl\":\"0\"}}" >&2
  fi
  unset WEBHOOK_SECRET
fi

echo
echo "Done. Key outputs:"
if [ -n "$RESULT" ]; then
  printf '%s' "$RESULT" | python3 -c 'import json,sys; [print("  %s: %s" % (k, v["value"])) for k, v in json.load(sys.stdin).items()]' 2>/dev/null \
    || echo "  (outputs unreadable; Key Vault is $KEY_VAULT_NAME)"
else
  echo "  (no deployment outputs — the deployment reported Failed; Key Vault is $KEY_VAULT_NAME)"
fi
echo
echo "Next steps:"
echo "  1. First bootstrap only: re-run deploy.sh so the receiver"
echo "     picks up the secrets ensured above."
echo "  2. If a model deployment failed on quota, request TPM quota"
echo "     in the portal (Foundry -> Quotas) for that model in"
echo "     $LOCATION, then re-run. DEPLOY_MODELS=false lands infra"
echo "     without models in the meantime."
echo "  3. Images auto-populate digest-pinned from the latest"
echo "     successful images.yml run on main; export"
echo "     VARSITY_IMAGE / VARSITY_SANDBOX_IMAGE / RUST_SANDBOX_IMAGE"
echo "     digest-pinned only to pin a specific build. Never"
echo "     deploy :latest:"
echo "     an unchanged string mints no new revision."
echo "     The GHCR packages must be public — no registry"
echo "     credentials are wired, by design."
echo "  4. Deploy values: .env (see .env.example) or shell env;"
echo "     defaults fallback. Secrets Key Vault only; PEM as"
echo "     $GITHUB_APP_PEM_SECRET_NAME."
echo "  5. Teardown is manual and enumerated, on the owner's word"
echo "     only — this script never deletes anything."

# Deploy verification: a Failed deployment that partially landed
# must not read as Done. When the queue transport is requested,
# both apps must exist Succeeded and receiver/task env must carry
# the requested flag; anything else fails loud here.
if [ "${VARSITY_TASK_TRANSPORT:-}" = "queue" ]; then
  for app in "ca-$BASE_NAME-task-app" "ca-$BASE_NAME-sandbox-app"; do
    state="$(az containerapp show -g "$RESOURCE_GROUP" -n "$app" --query properties.provisioningState -o tsv 2>/dev/null || true)"
    [ "$state" = "Succeeded" ] || { echo "error: deploy verification failed: $app provisioningState='$state' (want Succeeded)" >&2; exit 1; }
  done
  for app in "ca-$BASE_NAME-receiver" "ca-$BASE_NAME-task-app"; do
    flags="$(az containerapp show -g "$RESOURCE_GROUP" -n "$app" --query "properties.template.containers[0].env[?name=='VARSITY_TASK_TRANSPORT'].value" -o tsv 2>/dev/null || true)"
    case "$flags" in *queue*) ;; *) echo "error: deploy verification failed: $app transport flags='$flags' (want queue)" >&2; exit 1;; esac
    ids="$(az containerapp show -g "$RESOURCE_GROUP" -n "$app" --query "properties.template.containers[0].env[?name=='VARSITY_GITHUB_APP_ID'||name=='VARSITY_GITHUB_INSTALLATION_ID'].value" -o tsv 2>/dev/null || true)"
    case "$ids" in *[!0-9[:space:]]*|'') echo "error: deploy verification failed: $app GitHub App IDs empty/invalid" >&2; exit 1;; esac
    [ "$(printf '%s\n' "$ids" | grep -c '[1-9]')" = 2 ] || { echo "error: deploy verification failed: $app GitHub App IDs not both positive" >&2; exit 1; }
  done
  echo "Deploy verified: task/sandbox apps Succeeded, queue flag live."
fi

if [ "$DEPLOY_FAILED" = true ]; then
  echo "error: the deployment itself failed (see warning above). Post steps ran; fix the cause (first bootstrap: just re-run) and re-run deploy.sh." >&2
  exit 1
fi
