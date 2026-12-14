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
#   - GitHub CLI (`gh`), authenticated, to register the webhook.
#     Without it the script warns and prints manual steps.
#   - Bicep: installed via `az bicep install` if missing.
#   - openssl, to generate the webhook secret on first ensure.
#
# What it does:
#   0. git pull --rebase first, so the template deployed is the
#      latest main, not a stale checkout. A failed pull (dirty
#      tree, divergence, unreachable remote) stops the run loudly
#      and deploys nothing; the script never stashes, discards,
#      or rewrites history to force the pull through. Then it
#      verifies the checkout's origin is warni001/agent-crew-varsity
#      before any Azure side effect.
#   1. Creates the resource group (default rg-agent-crew-varsity;
#      RESOURCE_GROUP / LOCATION override). New group, new
#      everything — nothing here touches agent-crew resources.
#   2. Warn-only quota pre-check for gpt-6.2-sol / gpt-6.2-astra.
#      Zero quota fails the model deployments, not the rest;
#      re-run with DEPLOY_MODELS=false to land infra first.
#   3. Ensures the webhook secret (github-webhook-secret) and,
#      when VARSITY_GITHUB_TOKEN is exported, the GitHub token
#      (github-token) exist in the Key Vault — BEFORE deploying,
#      because the template wires both into the receiver by Key
#      Vault reference and fails on an unresolvable reference.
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
#      the GitHub token from VARSITY_GITHUB_TOKEN when exported
#      (warns and skips otherwise; the crew cannot reach GitHub
#      until it is stored). Secret values are never printed;
#      every secret-touching command runs with -o none.
#   6. Registers/updates the repo webhook (issues events only)
#      pointing at the receiver's ingress FQDN, reusing the
#      ensured secret. Best-effort: without gh or an FQDN it
#      prints the manual steps instead of failing the deploy.
#
# Configuration is environment-only; the script sources no .env:
#   RESOURCE_GROUP, LOCATION, DEPLOY_MODELS (false = infra only),
#   VARSITY_IMAGE, VARSITY_SANDBOX_IMAGE, VARSITY_SOL_CAPACITY,
#   VARSITY_ASTRA_CAPACITY, VARSITY_DAILY_CAP_GB,
#   VARSITY_GITHUB_TOKEN. Owner numbers (region, capacities,
#   daily ingestion cap, image) need his explicit word before
#   they go live — the defaults in main.bicepparam are proposals.
#
# Re-running is safe: the deployment is incremental, existing
# secrets are reused, and the webhook is updated, not duplicated.
# Note a re-run with VARSITY_IMAGE unset restores the placeholder
# image once a real image exists — export it to keep the crew up.
set -euo pipefail

# Pull first, at the repo root, before cd-ing into infra/.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if ! git -C "$REPO_ROOT" pull --rebase; then
  echo "error: git pull --rebase failed in $REPO_ROOT — the checkout may be dirty, diverged, or not a git checkout, or the remote may be unreachable. Nothing was deployed; fix the checkout and re-run." >&2
  exit 1
fi

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-agent-crew-varsity}"
LOCATION="${LOCATION:-westus3}"
BASE_NAME="${BASE_NAME:-varsity}"
GITHUB_REPO="warni001/agent-crew-varsity"
WEBHOOK_SECRET_NAME="github-webhook-secret"
GITHUB_TOKEN_SECRET_NAME="github-token"
export VARSITY_LOCATION="$LOCATION"

cd "$(dirname "$0")"

# A blank exported value must not override a bicepparam default:
# readEnvironmentVariable treats set-but-empty as '' and int('')
# fails the deployment. Unset the empties so defaults apply.
for _var in VARSITY_IMAGE VARSITY_SANDBOX_IMAGE VARSITY_SOL_CAPACITY VARSITY_ASTRA_CAPACITY VARSITY_DAILY_CAP_GB; do
  if [ -z "$(printenv "$_var" 2>/dev/null)" ]; then unset "$_var"; fi
done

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
echo "Tenant: $(az account show --query tenantId -o tsv)"
echo "Resource group: $RESOURCE_GROUP ($LOCATION)"

echo "Creating resource group $RESOURCE_GROUP in $LOCATION ..."
az group create --name "$RESOURCE_GROUP" --location "$LOCATION" -o none

# Quota pre-check (warn-only). -o tsv drops model names (they
# render as None), so the query pulls name.value out explicitly.
echo "Quota pre-check (warn-only)..."
OUT="$(az cognitiveservices usage list --location "$LOCATION" \
  --query "[?contains(name.value, 'gpt-6.2-sol') || contains(name.value, 'gpt-6.2-astra')].{model:name.value, used:currentValue, limit:limit}" \
  -o table 2>/dev/null || true)"
if [ -n "$OUT" ]; then
  echo "$OUT"
else
  echo "  (no quota listed for gpt-6.2-sol / gpt-6.2-astra in $LOCATION — check the portal; DEPLOY_MODELS=false lands infra without models)"
fi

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
    az keyvault secret set --vault-name "$vault_name" --name "$WEBHOOK_SECRET_NAME" --value "$WEBHOOK_SECRET" -o none
    echo "Stored $WEBHOOK_SECRET_NAME in Key Vault $vault_name."
  else
    echo "warning: openssl not found and $WEBHOOK_SECRET_NAME is not in the vault; generate and store one by hand, then re-run." >&2
    WEBHOOK_SECRET=""
  fi
}

# Store the GitHub token from the environment when supplied;
# skip when already stored; warn when neither. Never printed.
ensure_github_token() {
  local vault_name="$1" status=0
  vault_secret_exists "$vault_name" "$GITHUB_TOKEN_SECRET_NAME" || status=$?
  if [ "$status" -eq 0 ]; then
    echo "$GITHUB_TOKEN_SECRET_NAME already in Key Vault $vault_name; skipping."
  elif [ "$status" -eq 2 ]; then
    echo "error: could not read $GITHUB_TOKEN_SECRET_NAME from Key Vault $vault_name; refusing to overwrite a value that may already exist." >&2
    exit 1
  elif [ -n "${VARSITY_GITHUB_TOKEN:-}" ]; then
    ensure_deployer_vault_access "$vault_name"
    az keyvault secret set --vault-name "$vault_name" --name "$GITHUB_TOKEN_SECRET_NAME" --value "$VARSITY_GITHUB_TOKEN" -o none
    unset VARSITY_GITHUB_TOKEN
    echo "Stored $GITHUB_TOKEN_SECRET_NAME in Key Vault $vault_name."
  else
    echo "warning: VARSITY_GITHUB_TOKEN not set and $GITHUB_TOKEN_SECRET_NAME is not in the vault; the crew cannot reach GitHub until it is stored." >&2
    echo "  Export VARSITY_GITHUB_TOKEN and re-run, or store it by hand:" >&2
    echo "    az keyvault secret set --vault-name $vault_name --name $GITHUB_TOKEN_SECRET_NAME --value \"\$TOKEN\" -o none" >&2
  fi
}

# Pre-deployment ensure: the template references both secrets, so
# they must exist before it runs. First bootstrap has no vault
# yet — warn and continue; the deployment creates the vault, the
# post steps ensure the secrets, and a re-run lands clean.
PRE_DEPLOY_VAULT="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
if [ -n "$PRE_DEPLOY_VAULT" ]; then
  ensure_webhook_secret "$PRE_DEPLOY_VAULT"
  ensure_github_token "$PRE_DEPLOY_VAULT"
else
  echo "warning: no Key Vault in $RESOURCE_GROUP yet — first bootstrap. The deployment below creates the vault but will fail on the missing secret references; this script then ensures the secrets, and a re-run of deploy.sh lands clean." >&2
fi

echo "Deploying infra/main.bicep ..."
DEPLOY_ARGS=(--resource-group "$RESOURCE_GROUP" --template-file main.bicep --parameters main.bicepparam)
if [ "${DEPLOY_MODELS:-}" = "false" ]; then
  DEPLOY_ARGS+=(--parameters deployModels=false)
  echo "DEPLOY_MODELS=false: deploying infrastructure without model deployments."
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
  if [ -n "$NON_CONFLICT_FAILURES" ]; then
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
ensure_github_token "$KEY_VAULT_NAME"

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
    HOOK_IDS="$(gh api "repos/$GITHUB_REPO/hooks" --jq '.[] | select(.config.url | test("azurecontainerapps\\.io")) | .id' 2>/dev/null || true)"
    HOOK_COUNT="$(printf '%s' "$HOOK_IDS" | grep -c . || true)"
    if [ "$HOOK_COUNT" -gt 1 ]; then
      echo "warning: more than one receiver webhook found ($HOOK_IDS) — not guessing; update the right one by hand." >&2
    elif [ "$HOOK_COUNT" -eq 1 ]; then
      echo "Updating existing receiver webhook $HOOK_IDS to $WEBHOOK_URL."
      gh api "repos/$GITHUB_REPO/hooks/$HOOK_IDS" --method PATCH -F active=true -f 'events[]=issues' -f "config[url]=$WEBHOOK_URL" -f 'config[content_type]=json' -f "config[secret]=$WEBHOOK_SECRET" -f 'config[insecure_ssl]=0' >/dev/null \
        || echo "warning: webhook update failed; check the repo hooks by hand." >&2
    else
      echo "Creating webhook for $WEBHOOK_URL."
      gh api "repos/$GITHUB_REPO/hooks" --method POST -f name=web -F active=true -f 'events[]=issues' -f "config[url]=$WEBHOOK_URL" -f 'config[content_type]=json' -f "config[secret]=$WEBHOOK_SECRET" -f 'config[insecure_ssl]=0' >/dev/null \
        || echo "warning: webhook creation failed; check the repo hooks by hand." >&2
    fi
    gh api "repos/$GITHUB_REPO/hooks" --jq '.[] | {id, url: .config.url, active, events}' 2>/dev/null || true
  else
    echo "warning: gh unavailable; register the webhook by hand:" >&2
    echo "    SECRET=\$(az keyvault secret show --vault-name $KEY_VAULT_NAME --name $WEBHOOK_SECRET_NAME --query value -o tsv)" >&2
    echo "    gh api repos/$GITHUB_REPO/hooks --method POST -f name=web -F active=true -f 'events[]=issues' -f \"config[url]=https://$WEBHOOK_FQDN/\" -f 'config[content_type]=json' -f \"config[secret]=\$SECRET\" -f 'config[insecure_ssl]=0'" >&2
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
echo "  3. The apps run the placeholder image until Phase 2 ships"
echo "     the real public GHCR image; then export VARSITY_IMAGE"
echo "     (and VARSITY_SANDBOX_IMAGE) on every run — a re-run"
echo "     without them restores the placeholder. Never deploy"
echo "     :latest: an unchanged string mints no new revision."
echo "  4. Teardown is manual and enumerated, on the owner's word"
echo "     only — this script never deletes anything."

if [ "$DEPLOY_FAILED" = true ]; then
  echo "error: the deployment itself failed (see warning above). Post steps ran; fix the cause (first bootstrap: just re-run) and re-run deploy.sh." >&2
  exit 1
fi
