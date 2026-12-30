// Agent Crew Varsity — Azure infrastructure (Phase 2, authored ahead).
//
// OWNER-RUN ONLY: deploy.sh is run by the owner from his Mac. The
// assistant never runs deploy.sh and never mutates Azure.
//
// New resource group, new everything — nothing here touches the
// agent-crew resources. Same bicep+script technique as agent-crew,
// slimmed to what varsity needs:
//   Log Analytics + workspace-based Application Insights. The
//     workspace daily cap is the ingestion-cost knob (see
//     dailyIngestionCapGb): OpenTelemetry traces land here, and
//     stall debugging is ex post facto, so the cap trades cost
//     against trace fidelity when it trips.
//   Container Apps environment; receiver container app
//     (minReplicas 0, wakes on a webhook delivery); task job and
//     builder sandbox job (Container Apps Jobs, manual trigger);
//     reconcile job (schedule trigger, issue #7) so pending
//     disarm/settlement/admission work does not depend on the
//     receiver being awake for its in-process timer.
//     All three start on a public placeholder image (GHCR public
//     later, so no registry credentials / AcrPull anywhere).
//   Storage account (LRS) with the VarsitySpend table for the
//     spend counters (per-admission cap required deploy config; total stop line + cutoff
//     operator-configurable via budgetUsd/cutoffAt; $190 stop
//     default, cutoff deploy config unset = unenforced —
//     enforced in code, counters durable here).
//   Key Vault (RBAC, purge protection) for the GitHub App
//     private key (PEM) and the webhook secret. No secret values
//     in this template; deploy.sh stores them. Receiver and task
//     wire the PEM by Key Vault reference and mint short-lived
//     installation tokens in code (wave 2) — there is no static
//     GitHub token anywhere. The receiver wires both secrets by
//     Key Vault reference, so they must exist before a deployment
//     can fully succeed: first bootstrap creates the vault, the
//     deployment fails on the missing references, deploy.sh then
//     ensures the secrets, and a re-run lands clean (same
//     two-run bootstrap as agent-crew).
//   User-assigned managed identities for the receiver and the
//     task job (created before the apps, so their role
//     assignments exist before any revision starts). The sandbox
//     job gets NO identity, NO secrets, NO vault/model access —
//     builder isolation is the point of the separate job.
//   Foundry AIServices account + the model deployments
//     deploy.sh resolved from the storage registry
//     (modelDeployments param). Model names, versions, and
//     SKUs were verified in the westus3 catalog (Dec 2026).
//     deploy.sh pre-checks quota warn-only, and
//     deployModels=false deploys infra first.
//
// Teardown is NOT automated: no resource-group auto-delete, no
// kill switch in infra. Teardown is enumerated and deleted
// individually by hand on the owner's word (soft-deleted
// Cognitive Services hold names 48h — purge per-location; a
// purge-protected Key Vault must be recovered, not purged).
//
// Owner numbers (his word before this goes live): location,
// model capacities, dailyIngestionCapGb, container image.

targetScope = 'resourceGroup'

@description('Base name for resources; a unique suffix is appended where global uniqueness is required. Kept short: Key Vault names cap at 24 chars.')
param baseName string = 'varsity'

@description('Azure region. OWNER NUMBER: default westus3 mirrors agent-crew, where the model catalog/quota were verified; confirm before first deploy.')
param location string = resourceGroup().location

@description('Log Analytics workspace daily ingestion cap in GB/day, as a string because bicep has no float type (converted with json()). OWNER NUMBER: this is the telemetry spend knob — when the cap trips, ingestion stops until the daily reset, including the traces stall debugging needs. Default 0.1 is deliberately conservative; -1 means unlimited.')
param dailyIngestionCapGb string = '0.1'

@description('Container image for the receiver app and task job. Placeholder until Phase 2 ships a real (public GHCR) image. OWNER NUMBER.')
param containerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('Container image for the builder sandbox job, digest-pinned (<image>@sha256:<64 hex>) once real; placeholder until then. Kept separate so the sandbox image can diverge from the crew image. OWNER NUMBER.')
param sandboxImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('Language sandboxes to deploy, selected in .env VARSITY_SANDBOXES (comma list, e.g. python,rust); deploy.sh maps to these. At least one required: builder execution happens in a sandbox.')
param deployPythonSandbox bool = true
param deployRustSandbox bool = false

@description('Container image for the Rust sandbox app, digest-pinned once real; placeholder until then. OWNER NUMBER.')
param rustSandboxImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('Runtime container size for receiver, task job/app, reconcile, and smoke (issue #246). CPU is a string because bicep has no float type (converted with json(), like dailyIngestionCapGb). OWNER NUMBERS: defaults preserve the live 0.5 vCPU / 1Gi exactly; set VARSITY_RUNTIME_CPU / VARSITY_RUNTIME_MEMORY in .env, and any new size needs the owner word on that number. ACA ties memory to CPU (2Gi per vCPU); Azure rejects invalid pairs at deploy.')
param runtimeCpu string = '0.5'
param runtimeMemory string = '1Gi'

@description('Python sandbox container size for the sandbox job and sandbox app (issue #246). OWNER NUMBERS: defaults preserve the live 2 vCPU / 4Gi exactly (strict mypy peaks ~1.25GiB RSS measured Dec 16, 2026; 1Gi OOM-killed it); set VARSITY_SANDBOX_CPU / VARSITY_SANDBOX_MEMORY in .env, and any new size needs the owner word on that number.')
param sandboxCpu string = '2'
param sandboxMemory string = '4Gi'

@description('Rust sandbox container size, distinct from sandboxCpu/sandboxMemory on purpose: cargo builds may want more than the Python sandbox (issue #246). OWNER NUMBERS: defaults preserve the live 2 vCPU / 4Gi exactly; set VARSITY_RUST_SANDBOX_CPU / VARSITY_RUST_SANDBOX_MEMORY in .env, and any new size needs the owner word on that number.')
param rustSandboxCpu string = '2'
param rustSandboxMemory string = '4Gi'

@description('Replica bounds shared by every container app (receiver, task, sandboxes): scale-to-zero, single replica (issue #246). OWNER NUMBERS: defaults preserve live min 0 / max 1 exactly; set VARSITY_SCALE_MIN_REPLICAS / VARSITY_SCALE_MAX_REPLICAS in .env. Raising max is a spend and concurrency decision needing the owner word on that number.')
param scaleMinReplicas int = 0
param scaleMaxReplicas int = 1

@description('Scale-in cooldown and KEDA polling interval in seconds, shared by the task and sandbox apps (the receiver HTTP rule sets neither) (issue #246). Defaults preserve live 300 / 30 exactly; set VARSITY_SCALE_COOLDOWN_PERIOD / VARSITY_SCALE_POLLING_INTERVAL in .env.')
param scaleCooldownPeriod int = 300
param scalePollingInterval int = 30

@description('Receiver HTTP scale trigger: concurrent requests per replica before scale-out (issue #246). Distinct from the sandbox value on purpose: webhook bursts vs one builder session. Default preserves live 100 exactly; set VARSITY_RECEIVER_CONCURRENT_REQUESTS in .env. String because the scale-rule metadata value is a string.')
param receiverConcurrentRequests string = '100'

@description('Sandbox HTTP scale trigger shared by the Python and Rust sandbox apps: concurrent requests per replica (issue #246). Default preserves live 1 exactly (one builder session per replica); set VARSITY_SANDBOX_CONCURRENT_REQUESTS in .env. String because the scale-rule metadata value is a string.')
param sandboxConcurrentRequests string = '1'

@description('GitHub App ID for agent-crew-varsity (docs/github-app-setup.md). Owner-supplied via VARSITY_GITHUB_APP_ID; empty until the owner creates the App, in which case the entrypoints fail loud rather than run unconfigured. Not a secret.')
param githubAppId string = ''

@description('GitHub App installation ID on warni001/agent-crew-varsity. Owner-supplied via VARSITY_GITHUB_INSTALLATION_ID; empty until the owner installs the App. Not a secret.')
param githubInstallationId string = ''

@description('Auto-merge arming operator switch (issue #7). Only the exact value on enables unattended arming; default off ships to a ready PR awaiting manual merge. Enabling is a deliberate operator act.')
param autoMergeArming string = 'off'

@description('Task transport: job (rollback) or queue (scale-to-zero task app). Owner approved queue design Dec 15; default job until deploy flips it.')
param taskTransport string = 'job'
@description('Ed25519 public key PEM for sandbox session-create verification. Not a secret; deploy.sh derives/stores pair.')
param sessionPublicKey string = ''

@description('Per-admission cap in USD (issue #207), wired to VARSITY_TASK_CAP_USD on receiver and task. Required deploy config with no default anywhere: empty means the env var is set blank and startup refuses loud naming it, never a code default. OWNER NUMBER: set via VARSITY_TASK_CAP_USD in .env; changing it needs the owner word on that number.')
param taskCapUsd string = ''

@description('Total spend stop line in USD (issue #13), wired to VARSITY_BUDGET_USD on receiver and task. Absolute cap on the durable total counter, not a remaining-spend allowance. OWNER NUMBER: default 190 preserves the current stop; changing it needs the owner word on that number. Always set explicitly so a deploy cannot silently drop the stop; invalid values refuse startup in code.')
param budgetUsd string = '190'

@description('Cutoff instant, ISO 8601 with timezone (issue #13), wired to VARSITY_CUTOFF_AT on receiver and task when set. Admission refuses at/after it. Deploy config tied to credit expiry (owner, Dec 27, 2026): empty default = not enforced and the env var is omitted; setting one needs the owner word on that date. Invalid values refuse startup in code.')
param cutoffAt string = ''

@description('Task time limit in whole minutes (issue #243), wired to VARSITY_TASK_LIMIT_MINUTES on receiver, task, and sandbox apps. Hang/liveness safety only, not spend enforcement: the dollar gate alone enforces spending, and this changes no gate/cap/stop. Default 59 preserves the current limit; dependent bounds derive from it (claim-stale +6m in code, sandbox session TTL and sandbox-job replicaTimeout +60s below). OWNER NUMBER: set via VARSITY_TASK_LIMIT_MINUTES in .env; changing it needs the owner word on that number.')
param taskLimitMinutes int = 59
// Derived duration stack (issue #243), mirroring
// varsity/durations.py margins exactly: session TTL outlives
// its task by 60s. The sandbox-job replicaTimeout is that same
// bound. Task-job replicaTimeout is the platform maximum, not
// derived: the in-code task limit must trip first, so a
// configured limit approaching a day needs owner review first.
// Reconcile/smoke replicaTimeouts are explicitly separate
// settings: short passes, unrelated to the task limit.
var sessionTtlSeconds = taskLimitMinutes * 60 + 60
var taskJobReplicaTimeoutSeconds = 86400
var reconcileJobReplicaTimeoutSeconds = 600
var smokeJobReplicaTimeoutSeconds = 600
@description('Missing-usage estimate conservatism (issue #245), wired to VARSITY_ESTIMATE_* on receiver and task. Bounds size a labeled estimate only, never sent as max_tokens, not a cap. Defaults preserve current estimate sizes exactly (output base 16384 scaled per role, input bound max(2x estimate, estimate + 1024)); invalid values refuse startup in code.')
param estimateOutputBaseTokens string = '16384'
param estimateInputMultiplier string = '2'
param estimateInputSlackTokens string = '1024'

@description('Reconcile schedule, 5-field cron in UTC (issue #7). OWNER NUMBER: each execution is billed compute, so the interval is a spend decision needing the owner word before it goes live. Owner decision Dec 15, 2026: every 30 minutes, the old agent-crew cadence, for cost (~1,440 runs/mo vs 8,640 at 5 minutes). Backstop cadence -- operator cancel/global-stop drive disarm synchronously, and the receiver timer still runs every minute while it is awake; this job only guarantees a pending disarm is driven when the receiver has scaled to zero.')
param reconcileCron string = '*/30 * * * *'

@description('Root log level wired to VARSITY_LOG_LEVEL on every workload (issue #248). Default INFO preserves current live verbosity; set VARSITY_LOG_LEVEL in .env (DEBUG to debug a live run, WARNING to quiet a chatty deploy) and redeploy -- no image rebuild. Invalid values are refused here and again at startup in varsity/logsetup.py.')
@allowed(['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
param logLevel string = 'INFO'

@description('Level for the chatty SDK loggers (azure/httpx/httpcore/openai) wired to VARSITY_LOG_LEVEL_SDK on every workload (issue #248). Default WARNING preserves current live behaviour; set VARSITY_LOG_LEVEL_SDK in .env to override.')
@allowed(['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
param logLevelSdk string = 'WARNING'

@description('Set false to deploy infrastructure without model deployments (use when TPM quota is not granted yet), then re-run with true.')
param deployModels bool = true


@description('Trajectory judge switch wired to VARSITY_JUDGE; off by default (owner D3, Dec 27, 2026), on only for A/B re-earn.')
@allowed(['on', 'off'])
param judge string = 'off'

@description('Foundry deployment for all pipeline roles (planner/builder/reviewer/auditor), wired to VARSITY_<ROLE>_MODEL. Empty = the default role model (roleDeployment below, parity-pinned to ROLE_DEFAULT_MODEL in varsity/agents.py, issue #241); set VARSITY_ROLE_MODEL=deepseek-v4.1-flash-1017 for the Flash crew test (owner, Dec 28, 2026). Judge stays independent.')
param roleModel string = ''

@description('Per-role deployment overrides (VARSITY_<ROLE>_MODEL in .env); empty = roleDeployment.')
param plannerModel string = ''
param builderModel string = ''
param reviewerModel string = ''
param auditorModel string = ''

@description('Provider for all pipeline roles (issue #261), wired to VARSITY_<ROLE>_PROVIDER. foundry (default) preserves current behavior exactly; nvidia-nim runs the selected model ID as-is over NIM chat completions with no Foundry deployment for it, the API key wired from the Key Vault secret nvidia-nim-api-key to task workloads only. Judge provider is independent.')
@allowed(['foundry', 'nvidia-nim'])
param roleProvider string = 'foundry'

@description('Per-role provider overrides (VARSITY_<ROLE>_PROVIDER in .env); empty = roleProvider.')
@allowed(['', 'foundry', 'nvidia-nim'])
param plannerProvider string = ''
@allowed(['', 'foundry', 'nvidia-nim'])
param builderProvider string = ''
@allowed(['', 'foundry', 'nvidia-nim'])
param reviewerProvider string = ''
@allowed(['', 'foundry', 'nvidia-nim'])
param auditorProvider string = ''

@description('NVIDIA NIM base URL (issue #261), wired to VARSITY_NIM_BASE_URL. Config with the hosted endpoint as default; only read when a selection names provider nvidia-nim.')
param nimBaseUrl string = 'https://integrate.api.nvidia.com/v1'

// The one structural copy of the default role model name: a
// template applied without deploy.sh (which derives the
// default from varsity/agents.py) still needs a literal.
// Parity test pins this to ROLE_DEFAULT_MODEL; change the
// default in agents.py and here, nowhere else.
var roleDeployment = roleModel != '' ? roleModel : 'gpt-6-luna'
var plannerDeployment = plannerModel != '' ? plannerModel : roleDeployment
var builderDeployment = builderModel != '' ? builderModel : roleDeployment
var reviewerDeployment = reviewerModel != '' ? reviewerModel : roleDeployment
var auditorDeployment = auditorModel != '' ? auditorModel : roleDeployment
var plannerProviderName = plannerProvider != '' ? plannerProvider : roleProvider
var builderProviderName = builderProvider != '' ? builderProvider : roleProvider
var reviewerProviderName = reviewerProvider != '' ? reviewerProvider : roleProvider
var auditorProviderName = auditorProvider != '' ? auditorProvider : roleProvider

@description('Desired reasoning effort for all pipeline roles, wired to VARSITY_<ROLE>_REASONING_EFFORT. Default max; set VARSITY_ROLE_REASONING_EFFORT in .env. Desired, not sent blindly: runtime clamps it to the deployment supported efforts discovery recorded in the storage registry (issue #221). Judge stays independent.')
@allowed(['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
param roleReasoningEffort string = 'max'

@description('Per-role desired-effort overrides (VARSITY_<ROLE>_REASONING_EFFORT in .env); empty = roleReasoningEffort.')
param plannerReasoningEffort string = ''
param builderReasoningEffort string = ''
param reviewerReasoningEffort string = ''
param auditorReasoningEffort string = ''

var plannerEffort = plannerReasoningEffort != '' ? plannerReasoningEffort : roleReasoningEffort
var builderEffort = builderReasoningEffort != '' ? builderReasoningEffort : roleReasoningEffort
var reviewerEffort = reviewerReasoningEffort != '' ? reviewerReasoningEffort : roleReasoningEffort
var auditorEffort = auditorReasoningEffort != '' ? auditorReasoningEffort : roleReasoningEffort

@description('Foundry deployment for the trajectory judge, independent of the reviewer; wired to VARSITY_JUDGE_MODEL on the task app and rollback task job. Empty = the default judge model (judgeDeployment below, parity-pinned to JUDGE_DEFAULT_DEPLOYMENT in varsity/agents.py, issue #241).')
param judgeModel string = ''

// Structural copy of the default judge model name, same
// parity pin as roleDeployment above.
var judgeDeployment = judgeModel != '' ? judgeModel : 'gpt-6.3-astra'

@description('Desired reasoning effort for the trajectory judge; wired to VARSITY_JUDGE_REASONING_EFFORT on the task app and rollback task job. Clamped to the judge deployment supported efforts like the roles.')
@allowed(['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
param judgeReasoningEffort string = 'medium'

@description('Provider for the trajectory judge (issue #261), wired to VARSITY_JUDGE_PROVIDER; independent of the role provider like the judge model.')
@allowed(['foundry', 'nvidia-nim'])
param judgeProvider string = 'foundry'

// The NIM secret reference and grant exist only when a
// selection actually names NIM, so a Foundry-only deploy never
// requires the nvidia-nim-api-key secret to exist.
var nimSelected = contains([
  plannerProviderName
  builderProviderName
  reviewerProviderName
  auditorProviderName
  judgeProvider
], 'nvidia-nim')

@description('Builder/role harness tuning (issue #244), wired to the VARSITY_BUILDER_* / VARSITY_ROLE_*_RETRIES / VARSITY_CONNECTION_RETRY_* task env vars. Defaults are exactly the values live before they became config; a changed value is a tuning decision from live-run evidence, validated fail-loud at agent build. None is a spend limit: tooling never enforces spending, the dollar gate alone does.')
param builderCompactionTokens string = '60000'
param builderLoopWindow string = '25'
param builderLoopRepeatedCallThreshold string = '3'
param builderLoopRepeatedResultThreshold string = '2'
param builderLoopAlternatingCallsThreshold string = '2'
param builderLoopRepeatedTextThreshold string = '2'
param builderLoopRepeatedParallelCallThreshold string = '3'
param builderWrapUpMarginSeconds string = '180'
@allowed(['low', 'medium', 'high', 'max'])
param builderAutonomy string = 'max'
@allowed(['on', 'off'])
param builderCaching string = 'on'
@allowed(['on', 'off'])
param builderWarnOnCacheBusts string = 'off'
param roleToolRetries string = '1'
param roleOutputRetries string = '1'
param connectionRetryMaxAttempts string = '3'
param connectionRetryInitialDelaySeconds string = '0.1'
param connectionRetryMaxDelaySeconds string = '0.1'
@description('Trajectory judge trigger: builder spend (USD) since last verdict before evaluating; wired to VARSITY_JUDGE_SPEND_THRESHOLD_USD. Default preserves the owner Dec 24, 2026 $0.20; runtime validates positive and fails loud (issue #240).')
param judgeSpendThresholdUsd string = '0.20'
@description('Trajectory judge trajectory window in tokens; wired to VARSITY_JUDGE_WINDOW_TOKENS. Default preserves 20000; runtime validates positive and fails loud (issue #240).')
param judgeWindowTokens string = '20000'
@description('Trajectory judge cadence: evaluate every N threshold-qualified responses; wired to VARSITY_JUDGE_EVERY. Default preserves 1; runtime validates positive and fails loud (issue #240).')
param judgeEvery string = '1'

@description('Distinct model deployments to create, resolved by deploy.sh from the storage registry + .env selections/capacities (unknown selections discovered into storage first). Objects: name/format/model/version/sku/capacity.')
param modelDeployments array = []

@description('Operator (assistant) service-principal object ID granted Cognitive Services User on the Foundry account only, for operator-run model reviews (John, Dec 16 2026). Empty = no assignment.')
param operatorPrincipalId string = ''

@description('GitHub deploy service-principal object ID granted Storage Table Data Contributor on VarsitySpend so the reconciler can write the release manifest (Dec 29, 2026). Empty = no assignment.')
param deployPrincipalId string = ''

// Multi-repo allowlist (issues #163, #242): JSON mapping
// owner/repo to RepoConfig, set via VARSITY_REPO_CONFIGS in .env
// (deploy.sh allowlist -> main.bicepparam -> here). Central
// config only, never in-repo config. Empty = the derived
// defaultRepoConfigs below, preserving the onboarded repos;
// onboarding/removing a repo is a .env edit + deploy.sh, no
// bicep or code edit.
@description('Repo allowlist JSON (VARSITY_REPO_CONFIGS in .env); empty preserves the current onboarded repos with sandbox apps derived from baseName.')
param repoConfigs string = ''

var suffix = uniqueString(resourceGroup().id)
var vaultName = 'kv-${baseName}-${take(suffix, 8)}'
var storageAccountName = 'st${replace(baseName, '-', '')}${take(suffix, 8)}'
var foundryAccountName = 'foundry-${baseName}-${take(suffix, 8)}'
var foundryProjectName = 'varsity'
var foundryProjectEndpoint = 'https://${foundryAccountName}.services.ai.azure.com/api/projects/${foundryProjectName}'
var logAnalyticsName = 'log-${baseName}'
var appInsightsName = 'appi-${baseName}'
var containerEnvName = 'cae-${baseName}'
var receiverAppName = 'ca-${baseName}-receiver'
var taskJobName = 'ca-${baseName}-task'
var sandboxJobName = 'ca-${baseName}-sandbox'
var reconcileJobName = 'ca-${baseName}-reconcile'
var smokeJobName = 'ca-${baseName}-smoke'
var taskAppName = 'ca-${baseName}-task-app'
var sandboxAppName = 'ca-${baseName}-sandbox-app'
var rustSandboxAppName = 'ca-${baseName}-sandbox-rust-app'
// Derived allowlist default (issue #242): same onboarded repos,
// test commands, and sandbox apps as the former baked JSON, with
// sandbox names derived from baseName instead of re-typed.
// VARSITY_REPO_CONFIGS in .env overrides it wholesale.
var defaultRepoConfigs = string({
  'warni001/agent-crew-varsity': {
    sandbox_app: sandboxAppName
  }
  'warni001/crowsglass': {
    test_command: ['uv', 'run', '--with', 'pytest', 'pytest', '-q']
    sandbox_app: sandboxAppName
  }
  'warni001/drone-swarm': {
    test_command: ['sh', '-c', 'cargo check --message-format=short && cargo clippy --all-targets -- -D warnings && cargo test']
    sandbox_app: rustSandboxAppName
  }
})
var effectiveRepoConfigs = empty(repoConfigs) ? defaultRepoConfigs : repoConfigs
var admissionQueueName = 'varsity-admissions'
var spendTableName = 'VarsitySpend'
var spendTableUrl = 'https://${storageAccountName}.table.${environment().suffixes.storage}/${spendTableName}'
var githubAppPemSecretName = 'github-app-private-key'
var webhookSecretName = 'github-webhook-secret'
var sessionSigningSecretName = 'session-signing-key'
var nimApiKeySecretName = 'nvidia-nim-api-key'

// Built-in role definition IDs.
var tableContributorRoleId = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3' // Storage Table Data Contributor
var keyVaultSecretsUserRoleId = '4633458b-17de-408a-b874-0445c86b69e6' // Key Vault Secrets User
var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908' // Cognitive Services User
var queueSenderRoleId = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a' // Storage Queue Data Message Sender
// Storage Queue Data Contributor: messages read/write/delete/process.
// The write dataAction is what update_message (visibility renewal)
// requires (issue #76); Processor+Reader lacked it, so renewal died
// at the first 600s visibility expiry. Contributor supersets both
// Processor (read/process) and Reader (read, KEDA scaler); Sender
// (messages/add) is not in Contributor and stays. GUID verified
// live from `az role definition list` and script-copied, never typed.
// shortcut: Processor/Reader assignments kept until Contributor is
// proven live on a deploy; remove the redundant pair after that.
var queueContributorRoleId = '974c5e8b-45b9-4653-ba55-5f855dd0fb88' // Storage Queue Data Contributor

// --- Observability -------------------------------------------------

// Workspace-based App Insights: traces and container logs share
// this workspace, so the one daily cap bounds all ingestion cost.
resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: logAnalyticsName
  location: location
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
    workspaceCapping: {
      dailyQuotaGb: json(dailyIngestionCapGb)
    }
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: appInsightsName
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
    IngestionMode: 'LogAnalytics'
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
  }
}

// --- Key Vault -----------------------------------------------------

// RBAC authorization, purge protection on. No secrets are created
// by this template; deploy.sh stores the webhook secret and the
// GitHub App PEM (never printed, -o none on every secret command).
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: vaultName
  location: location
  properties: {
    tenantId: subscription().tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    enableRbacAuthorization: true
    enablePurgeProtection: true
    enabledForDeployment: false
    enabledForTemplateDeployment: false
    enabledForDiskEncryption: false
  }
}

// The two secrets as existing resources so role assignments scope
// to the secret, not the whole vault. On first bootstrap these do
// not exist yet and the assignments (and the receiver's secret
// references) fail; deploy.sh ensures the secrets post-deploy and
// a re-run lands them.
resource githubAppPemSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: vault
  name: githubAppPemSecretName
}

resource webhookSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: vault
  name: webhookSecretName
}

resource sessionSigningSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: vault
  name: sessionSigningSecretName
}

// Owner-stored NIM key (issue #261); deploy.sh never creates
// or prints it. Existing + conditional: referenced only when
// a selection names nvidia-nim.
resource nimApiKeySecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = if (nimSelected) {
  parent: vault
  name: nimApiKeySecretName
}

// --- Identities ----------------------------------------------------

// User-assigned, so grants exist before the app/job revisions
// that reference vault secrets start. Sandbox gets none.
resource receiverIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${baseName}-receiver'
  location: location
}

resource taskIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${baseName}-task'
  location: location
}

// --- Storage: spend counters ---------------------------------------

// LRS, Hot: kilobytes of counters, nothing to pay more for.
// Shared-key access off — identities reach the table via Entra ID.
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource spendTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  name: '${storage.name}/default/${spendTableName}'
}

resource admissionQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  name: '${storage.name}/default/${admissionQueueName}'
}


// --- Foundry + models ----------------------------------------------

resource foundry 'Microsoft.CognitiveServices/accounts@2025-10-01-preview' = {
  name: foundryAccountName
  location: location
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: foundryAccountName
    allowProjectManagement: true
    publicNetworkAccess: 'Enabled'
    disableLocalAuth: false
  }
}

// Foundry request logs to the workspace: 429s consume no tokens
// and never appear in usage, so this is the only per-attempt
// record of them. Metrics off (already a platform metric).
resource foundryDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'foundry-to-loganalytics'
  scope: foundry
  properties: {
    workspaceId: logAnalytics.id
    logs: [
      {
        category: 'Audit'
        enabled: true
      }
      {
        category: 'RequestResponse'
        enabled: true
      }
      {
        category: 'AzureOpenAIRequestUsage'
        enabled: true
      }
    ]
    metrics: [
      {
        category: 'AllMetrics'
        enabled: false
      }
    ]
  }
}

resource foundryProject 'Microsoft.CognitiveServices/accounts/projects@2025-10-01-preview' = {
  parent: foundry
  name: foundryProjectName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {}
}

// Model deployments, identity/SKU/capacity from the storage registry
// via deploy.sh (SKU is per-deployment: discovery picks it by
// quota, so a model with no GlobalStandard quota can land on
// DataZoneStandard instead of failing). One per distinct
// selected model.
@batchSize(1)
resource modelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = [for d in modelDeployments: if (deployModels) {
  parent: foundry
  name: d.name
  sku: {
    name: d.sku
    capacity: d.capacity
  }
  properties: {
    model: {
      format: d.format
      name: d.model
      version: d.version
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    foundryProject
  ]
}]

// --- Container Apps ------------------------------------------------

resource containerEnv 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: containerEnvName
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
  }
}

// Shared non-secret env for receiver and task job. The App
// Insights connection string rides as a config secret (below),
// not a plain env value, and is never an output.
var sharedEnvBase = [
  {
    name: 'KEY_VAULT_URL'
    value: vault.properties.vaultUri
  }
  {
    name: 'VARSITY_SPEND_TABLE_URL'
    value: spendTableUrl
  }
  {
    name: 'FOUNDRY_ENDPOINT'
    value: foundry.properties.endpoint
  }
  {
    name: 'FOUNDRY_PROJECT_ENDPOINT'
    value: foundryProjectEndpoint
  }
  {
    name: 'VARSITY_TASK_JOB_NAME'
    value: taskJobName
  }
  {
    name: 'VARSITY_AZURE_SUBSCRIPTION_ID'
    value: subscription().subscriptionId
  }
  {
    name: 'VARSITY_AZURE_RESOURCE_GROUP'
    value: resourceGroup().name
  }
  {
    name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
    secretRef: 'appinsights'
  }
  {
    // GitHub App identity (not secret): wave-2 code mints
    // installation tokens from these plus the PEM secretRef.
    name: 'VARSITY_GITHUB_APP_ID'
    value: githubAppId
  }
  {
    name: 'VARSITY_GITHUB_INSTALLATION_ID'
    value: githubInstallationId
  }
  {
    // Arming switch, explicit off unless the operator sets
    // VARSITY_AUTO_MERGE_ARMING=on at deploy time (issue #7).
    name: 'VARSITY_AUTO_MERGE_ARMING'
    value: autoMergeArming
  }
  {
    // Stop line (issue #13), always explicit: unset in code
    // means not enforced, so the template must never omit it
    // and silently drop the owner's stop on deploy. Cutoff env
    // is appended below only when configured.
    name: 'VARSITY_BUDGET_USD'
    value: budgetUsd
  }
  {
    // Per-admission cap (issue #207), required with no default:
    // always wired, blank when unconfigured, so startup refuses
    // loud naming VARSITY_TASK_CAP_USD instead of guessing.
    name: 'VARSITY_TASK_CAP_USD'
    value: taskCapUsd
  }
  {
    // Task limit (issue #243), always explicit so a deploy
    // cannot silently reset the duration stack to the default.
    name: 'VARSITY_TASK_LIMIT_MINUTES'
    value: '${taskLimitMinutes}'
  }
  {
    name: 'VARSITY_TASK_TRANSPORT'
    value: taskTransport
  }
  {
    name: 'VARSITY_ADMISSION_QUEUE_URL'
    value: '${storage.properties.primaryEndpoints.queue}${admissionQueueName}'
  }
  {
    // Central repo allowlist (issue #242); empty deploy config
    // resolves to the derived default above, never in-repo.
    name: 'VARSITY_REPO_CONFIGS'
    value: effectiveRepoConfigs
  }
  {
    // Lets code fallbacks derive ca-<base>-sandbox-app when no
    // sandbox URL/allowlist entry names the app (issue #242).
    name: 'BASE_NAME'
    value: baseName
  }
  { name: 'VARSITY_PLANNER_MODEL', value: plannerDeployment }
  { name: 'VARSITY_BUILDER_MODEL', value: builderDeployment }
  { name: 'VARSITY_REVIEWER_MODEL', value: reviewerDeployment }
  { name: 'VARSITY_AUDITOR_MODEL', value: auditorDeployment }
  { name: 'VARSITY_PLANNER_PROVIDER', value: plannerProviderName }
  { name: 'VARSITY_BUILDER_PROVIDER', value: builderProviderName }
  { name: 'VARSITY_REVIEWER_PROVIDER', value: reviewerProviderName }
  { name: 'VARSITY_AUDITOR_PROVIDER', value: auditorProviderName }
  { name: 'VARSITY_NIM_BASE_URL', value: nimBaseUrl }
  { name: 'VARSITY_PLANNER_REASONING_EFFORT', value: plannerEffort }
  { name: 'VARSITY_BUILDER_REASONING_EFFORT', value: builderEffort }
  { name: 'VARSITY_REVIEWER_REASONING_EFFORT', value: reviewerEffort }
  { name: 'VARSITY_AUDITOR_REASONING_EFFORT', value: auditorEffort }
  { name: 'VARSITY_JUDGE', value: judge }
  { name: 'VARSITY_JUDGE_MODEL', value: judgeDeployment }
  { name: 'VARSITY_JUDGE_PROVIDER', value: judgeProvider }
  { name: 'VARSITY_JUDGE_REASONING_EFFORT', value: judgeReasoningEffort }
  { name: 'VARSITY_BUILDER_COMPACTION_TOKENS', value: builderCompactionTokens }
  { name: 'VARSITY_BUILDER_LOOP_WINDOW', value: builderLoopWindow }
  { name: 'VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD', value: builderLoopRepeatedCallThreshold }
  { name: 'VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD', value: builderLoopRepeatedResultThreshold }
  { name: 'VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD', value: builderLoopAlternatingCallsThreshold }
  { name: 'VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD', value: builderLoopRepeatedTextThreshold }
  { name: 'VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD', value: builderLoopRepeatedParallelCallThreshold }
  { name: 'VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS', value: builderWrapUpMarginSeconds }
  { name: 'VARSITY_BUILDER_AUTONOMY', value: builderAutonomy }
  { name: 'VARSITY_BUILDER_CACHING', value: builderCaching }
  { name: 'VARSITY_BUILDER_WARN_ON_CACHE_BUSTS', value: builderWarnOnCacheBusts }
  { name: 'VARSITY_ROLE_TOOL_RETRIES', value: roleToolRetries }
  { name: 'VARSITY_ROLE_OUTPUT_RETRIES', value: roleOutputRetries }
  { name: 'VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS', value: connectionRetryMaxAttempts }
  { name: 'VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS', value: connectionRetryInitialDelaySeconds }
  { name: 'VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS', value: connectionRetryMaxDelaySeconds }
  { name: 'VARSITY_JUDGE_SPEND_THRESHOLD_USD', value: judgeSpendThresholdUsd }
  { name: 'VARSITY_JUDGE_WINDOW_TOKENS', value: judgeWindowTokens }
  { name: 'VARSITY_JUDGE_EVERY', value: judgeEvery }
  { name: 'VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS', value: estimateOutputBaseTokens }
  { name: 'VARSITY_ESTIMATE_INPUT_MULTIPLIER', value: estimateInputMultiplier }
  { name: 'VARSITY_ESTIMATE_INPUT_SLACK_TOKENS', value: estimateInputSlackTokens }
  { name: 'VARSITY_LOG_LEVEL', value: logLevel }
  { name: 'VARSITY_LOG_LEVEL_SDK', value: logLevelSdk }
]

// Cutoff (issue #13): omitted entirely when unconfigured —
// code refuses a blank VARSITY_CUTOFF_AT rather than guessing.
var sharedEnv = concat(
  sharedEnvBase,
  empty(cutoffAt)
    ? []
    : [
        {
          name: 'VARSITY_CUTOFF_AT'
          value: cutoffAt
        }
      ]
)

// Receiver: webhook ingress, scales to zero, wakes on delivery.
// Listens on 8080 (non-root container cannot bind 80).
resource receiverApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: receiverAppName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${receiverIdentity.id}': {}
    }
  }
  properties: {
    managedEnvironmentId: containerEnv.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8080
        transport: 'auto'
      }
      secrets: [
        {
          name: 'githubapppem'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${githubAppPemSecretName}'
          identity: receiverIdentity.id
        }
        {
          name: 'webhooksecret'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${webhookSecretName}'
          identity: receiverIdentity.id
        }
        {
          name: 'appinsights'
          value: appInsights.properties.ConnectionString
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'receiver'
          image: containerImage
          // Explicit role argv: receiver and task share the crew
          // image; the template, not the image default, picks
          // the entrypoint. On the placeholder image this fails
          // loud instead of looking alive.
          command: [
            'python'
            '-m'
            'varsity.receiver'
          ]
          resources: {
            cpu: json(runtimeCpu)
            memory: runtimeMemory
          }
          env: concat(sharedEnv, [
            {
              // App private key; minting happens in code. No
              // static GITHUB_TOKEN/GH_TOKEN is wired anywhere.
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              name: 'VARSITY_WEBHOOK_SECRET'
              secretRef: 'webhooksecret'
            }
            {
              name: 'VARSITY_RECEIVER_PORT'
              value: '8080'
            }
            {
              // Managed-identity client ID for DefaultAzureCredential.
              name: 'AZURE_CLIENT_ID'
              value: receiverIdentity.properties.clientId
            }
          ])
        }
      ]
      scale: {
        minReplicas: scaleMinReplicas
        maxReplicas: scaleMaxReplicas
        rules: [
          {
            name: 'http-scale'
            http: {
              metadata: {
                concurrentRequests: receiverConcurrentRequests
              }
            }
          }
        ]
      }
    }
  }
}

// Task job: one execution per admitted task, started by the
// receiver via the ARM Jobs API. Manual trigger, no retries —
// a failed execution is a settlement fact, not something Azure
// silently re-runs against the spend counters.
resource taskJob 'Microsoft.App/jobs@2024-03-01' = {
  name: taskJobName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${taskIdentity.id}': {}
    }
  }
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      replicaRetryLimit: 0
      // Platform maximum, not a tuned limit: the per-task caps
      // in code are the real bound and must trip first.
      replicaTimeout: taskJobReplicaTimeoutSeconds
      secrets: concat([
        {
          name: 'githubapppem'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${githubAppPemSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'sessionsigning'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${sessionSigningSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'appinsights'
          value: appInsights.properties.ConnectionString
        }
      ], nimSelected ? [
        {
          // NIM key (issue #261): task workloads only, never
          // receiver/reconcile/sandbox.
          name: 'nvidiaapikey'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${nimApiKeySecretName}'
          identity: taskIdentity.id
        }
      ] : [])
    }
    template: {
      containers: [
        {
          name: 'task'
          image: containerImage
          command: [
            'python'
            '-m'
            'varsity.task'
          ]
          resources: {
            cpu: json(runtimeCpu)
            memory: runtimeMemory
          }
          env: concat(sharedEnv, [
            {
              // App private key; minting happens in code. No
              // static GITHUB_TOKEN/GH_TOKEN is wired anywhere.
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              // Digest-pinned sandbox image: deployment
              // pending-record the images workflow rolls from.
              name: 'VARSITY_SANDBOX_IMAGE'
              value: sandboxImage
            }
            {
              name: 'VARSITY_SANDBOX_APP_URL'
              value: 'https://${sandboxAppName}.internal.${containerEnv.properties.defaultDomain}'
            }
            {
              name: 'VARSITY_SESSION_SIGNING_KEY'
              secretRef: 'sessionsigning'
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: taskIdentity.properties.clientId
            }
          ], nimSelected ? [
            {
              name: 'VARSITY_NVIDIA_NIM_API_KEY'
              secretRef: 'nvidiaapikey'
            }
          ] : [])
        }
      ]
    }
  }
  dependsOn: [
    modelDeployment
  ]
}

// Reconcile job (issue #7): schedule-triggered liveness pass, so a
// pending disarm (kill driver died, GitHub was unreachable) is
// driven even when the receiver has scaled to zero and its
// in-process timer is not running. Shares the task job's image,
// identity, secrets, and shared env. A reconcile pass needs the
// fence and journal tables, the GitHub App PEM, and starting the task job
// (task identity already holds all of those; no new grants, and
// deliberately no webhook secret). VARSITY_TASK_MODE=reconcile
// selects the pass in varsity.entrypoints.task_main. Passes are
// idempotent and CAS-guarded, so overlapping the receiver timer
// (or a slow previous execution) cannot double-start a task.
resource reconcileJob 'Microsoft.App/jobs@2024-03-01' = {
  name: reconcileJobName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${taskIdentity.id}': {}
    }
  }
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Schedule'
      scheduleTriggerConfig: {
        cronExpression: reconcileCron
        parallelism: 1
        replicaCompletionCount: 1
      }
      replicaRetryLimit: 0
      // Cost bound per pass, not a tuned limit: a pass is a few
      // Table/GitHub/ARM calls; 600s is generous headroom and caps
      // a hung execution's compute. Owner-visible with the cron.
      replicaTimeout: reconcileJobReplicaTimeoutSeconds
      secrets: [
        {
          name: 'githubapppem'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${githubAppPemSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'sessionsigning'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${sessionSigningSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'appinsights'
          value: appInsights.properties.ConnectionString
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'task'
          image: containerImage
          command: [
            'python'
            '-m'
            'varsity.task'
          ]
          resources: {
            cpu: json(runtimeCpu)
            memory: runtimeMemory
          }
          env: concat(sharedEnv, [
            {
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              // Digest-pinned sandbox image: deployment
              // pending-record the images workflow rolls from.
              name: 'VARSITY_SANDBOX_IMAGE'
              value: sandboxImage
            }
            {
              name: 'VARSITY_SANDBOX_APP_URL'
              value: 'https://${sandboxAppName}.internal.${containerEnv.properties.defaultDomain}'
            }
            {
              name: 'VARSITY_SESSION_SIGNING_KEY'
              secretRef: 'sessionsigning'
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: taskIdentity.properties.clientId
            }
            {
              name: 'VARSITY_TASK_MODE'
              value: 'reconcile'
            }
          ])
        }
      ]
    }
  }
}

// Smoke job: manual only, started by the deploy rollback watch
// after an image update (agent-crew's ca-agent-crew-smoke model).
// Same image, identity, secrets, and shared env as the task job;
// VARSITY_TASK_MODE=smoke selects varsity.smoke: one small model
// call through the role wiring, a Table probe, and a $0 spend
// accrual read-back. Clean signal: no admission, no issue writes,
// nothing a real task can satisfy or fail.
resource smokeJob 'Microsoft.App/jobs@2024-03-01' = {
  name: smokeJobName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${taskIdentity.id}': {}
    }
  }
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      replicaRetryLimit: 0
      // Cost bound per smoke, not a tuned limit: one model call
      // plus a few Table calls; 600s caps a hung execution.
      replicaTimeout: smokeJobReplicaTimeoutSeconds
      secrets: concat([
        {
          name: 'githubapppem'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${githubAppPemSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'sessionsigning'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${sessionSigningSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'appinsights'
          value: appInsights.properties.ConnectionString
        }
      ], nimSelected ? [
        {
          // NIM key (issue #261): task workloads only, never
          // receiver/reconcile/sandbox.
          name: 'nvidiaapikey'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${nimApiKeySecretName}'
          identity: taskIdentity.id
        }
      ] : [])
    }
    template: {
      containers: [
        {
          name: 'task'
          image: containerImage
          command: [
            'python'
            '-m'
            'varsity.task'
          ]
          resources: {
            cpu: json(runtimeCpu)
            memory: runtimeMemory
          }
          env: concat(sharedEnv, [
            {
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              // Digest-pinned sandbox image: deployment
              // pending-record the images workflow rolls from.
              name: 'VARSITY_SANDBOX_IMAGE'
              value: sandboxImage
            }
            {
              name: 'VARSITY_SANDBOX_APP_URL'
              value: 'https://${sandboxAppName}.internal.${containerEnv.properties.defaultDomain}'
            }
            {
              name: 'VARSITY_SESSION_SIGNING_KEY'
              secretRef: 'sessionsigning'
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: taskIdentity.properties.clientId
            }
            {
              name: 'VARSITY_TASK_MODE'
              value: 'smoke'
            }
          ], nimSelected ? [
            {
              name: 'VARSITY_NVIDIA_NIM_API_KEY'
              secretRef: 'nvidiaapikey'
            }
          ] : [])
        }
      ]
    }
  }
}

// Builder sandbox job: manual only, NO identity, NO secrets, NO
// env. The task job supplies a pinned image and per-execution
// inputs at start time; nothing here can reach the vault, the
// models, or the spend table.
resource sandboxJob 'Microsoft.App/jobs@2024-03-01' = {
  name: sandboxJobName
  location: location
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      replicaRetryLimit: 0
      // Derived: session TTL bound (task limit + 60s, #243).
      replicaTimeout: sessionTtlSeconds
    }
    template: {
      containers: [
        {
          name: 'sandbox'
          image: sandboxImage
          // Template default must not do work if started by
          // hand. Nothing starts this job since issue #206; its
          // image is the deployment pending-record the reconciler
          // rolls the sandbox app from. No identity, secrets, or
          // env are declared here and none may be added (spike #3).
          command: [
            'false'
          ]
          // sandboxCpu/sandboxMemory (default 2 vCPU / 4 GiB,
          // owner Dec 16): strict mypy peaks ~1.25 GiB RSS
          // measured; 1 GiB OOM-killed it. ACA ties 2 GiB per
          // vCPU. One param pair sizes this job and sandboxApp.
          resources: {
            cpu: json(sandboxCpu)
            memory: sandboxMemory
          }
        }
      ]
    }
  }
}


// Scale-to-zero task app (design PR #59): internal ingress,
// min0/max1, KEDA azure-queue wake + held message scale-in
// protection. Alongside task job until cutover; flag selects.
resource taskApp 'Microsoft.App/containerApps@2025-02-02-preview' = {
  name: taskAppName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${taskIdentity.id}': {}
    }
  }
  properties: {
    managedEnvironmentId: containerEnv.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: false
        targetPort: 8080
        transport: 'auto'
      }
      secrets: concat([
        {
          name: 'githubapppem'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${githubAppPemSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'sessionsigning'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${sessionSigningSecretName}'
          identity: taskIdentity.id
        }
        {
          name: 'appinsights'
          value: appInsights.properties.ConnectionString
        }
      ], nimSelected ? [
        {
          // NIM key (issue #261): task workloads only, never
          // receiver/reconcile/sandbox.
          name: 'nvidiaapikey'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/${nimApiKeySecretName}'
          identity: taskIdentity.id
        }
      ] : [])
    }
    template: {
      containers: [
        {
          name: 'task'
          image: containerImage
          command: ['python', '-m', 'varsity.task_app']
          resources: { cpu: json(runtimeCpu), memory: runtimeMemory }
          env: concat(sharedEnv, [
            { name: 'VARSITY_GITHUB_APP_PRIVATE_KEY', secretRef: 'githubapppem' }
            { name: 'VARSITY_SESSION_SIGNING_KEY', secretRef: 'sessionsigning' }
            { name: 'VARSITY_SANDBOX_IMAGE', value: sandboxImage }
            { name: 'VARSITY_SANDBOX_APP_URL', value: 'https://${sandboxAppName}.internal.${containerEnv.properties.defaultDomain}' }
            { name: 'AZURE_CLIENT_ID', value: taskIdentity.properties.clientId }
            { name: 'PORT', value: '8080' }
            { name: 'VARSITY_WORKSPACE_PARENT', value: '/workspace' }
          ], nimSelected ? [
            { name: 'VARSITY_NVIDIA_NIM_API_KEY', secretRef: 'nvidiaapikey' }
          ] : [])
        }
      ]
      scale: {
        minReplicas: scaleMinReplicas
        maxReplicas: scaleMaxReplicas
        cooldownPeriod: scaleCooldownPeriod
        pollingInterval: scalePollingInterval
        rules: [
          {
            name: 'admission-queue'
            azureQueue: {
              queueName: admissionQueueName
              queueLength: 1
              accountName: storage.name
              identity: taskIdentity.id
            }
          }
          // No HTTP scale rule: unauthenticated /healthz//wake must
          // not let sandbox shell keep privileged task awake.
          // Queue message is sole wake/scale-in signal.
        ]
      }
    }
  }
  dependsOn: [
    modelDeployment
  ]
}

// Scale-to-zero sandbox app: FastAPI, internal ingress, min0/max1,
// cooldown 300 (keepalive 60s from task), NO identity, NO secrets,
// public key config only.
resource sandboxApp 'Microsoft.App/containerApps@2025-02-02-preview' = if (deployPythonSandbox) {
  name: sandboxAppName
  location: location
  properties: {
    managedEnvironmentId: containerEnv.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: false
        targetPort: 8080
        transport: 'auto'
      }
    }
    template: {
      containers: [
        {
          name: 'sandbox'
          image: sandboxImage
          command: ['python', '-m', 'varsity.sandbox_http']
          // sandboxCpu/sandboxMemory (default 2 vCPU / 4 GiB):
          // strict mypy peaks ~1.25 GiB RSS (measured Dec 16);
          // ACA ties 2 GiB per vCPU.
          resources: { cpu: json(sandboxCpu), memory: sandboxMemory }
          env: [
            { name: 'VARSITY_SESSION_PUBLIC_KEY', value: sessionPublicKey }
            { name: 'VARSITY_TASK_LIMIT_MINUTES', value: '${taskLimitMinutes}' }
            { name: 'VARSITY_LOG_LEVEL', value: logLevel }
            { name: 'VARSITY_LOG_LEVEL_SDK', value: logLevelSdk }
            { name: 'PORT', value: '8080' }
            { name: 'PATH', value: '/app/.venv/bin:/usr/local/bin:/usr/bin:/bin' }
            { name: 'HOME', value: '/home/varsity' }
          ]
        }
      ]
      scale: {
        minReplicas: scaleMinReplicas
        maxReplicas: scaleMaxReplicas
        cooldownPeriod: scaleCooldownPeriod
        pollingInterval: scalePollingInterval
        rules: [
          {
            name: 'http-scale'
            http: { metadata: { concurrentRequests: sandboxConcurrentRequests } }
          }
        ]
      }
    }
  }
}


// Rust toolchain sandbox app (owner Dec 25, 2026): same shape
// and isolation as sandboxApp, Rust image. Conditional: absent
// until the owner flips deployRustSandbox with a digest pin.
resource rustSandboxApp 'Microsoft.App/containerApps@2025-02-02-preview' = if (deployRustSandbox) {
  name: rustSandboxAppName
  location: location
  properties: {
    managedEnvironmentId: containerEnv.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: false
        targetPort: 8080
        transport: 'auto'
      }
    }
    template: {
      containers: [
        {
          name: 'sandbox'
          image: rustSandboxImage
          command: ['python', '-m', 'varsity.sandbox_http']
          // rustSandboxCpu/rustSandboxMemory (default 2 vCPU /
          // 4 GiB, same as sandboxApp today); cargo builds may
          // want more -- OWNER NUMBER before first Rust repo.
          resources: { cpu: json(rustSandboxCpu), memory: rustSandboxMemory }
          env: [
            { name: 'VARSITY_SESSION_PUBLIC_KEY', value: sessionPublicKey }
            { name: 'VARSITY_TASK_LIMIT_MINUTES', value: '${taskLimitMinutes}' }
            { name: 'VARSITY_LOG_LEVEL', value: logLevel }
            { name: 'VARSITY_LOG_LEVEL_SDK', value: logLevelSdk }
            { name: 'PORT', value: '8080' }
            { name: 'PATH', value: '/home/varsity/.cargo/bin:/app/.venv/bin:/usr/local/bin:/usr/bin:/bin' }
            { name: 'HOME', value: '/home/varsity' }
            { name: 'CARGO_HOME', value: '/home/varsity/.cargo' }
            { name: 'RUSTUP_HOME', value: '/home/varsity/.rustup' }
          ]
        }
      ]
      scale: {
        minReplicas: scaleMinReplicas
        maxReplicas: scaleMaxReplicas
        cooldownPeriod: scaleCooldownPeriod
        pollingInterval: scalePollingInterval
        rules: [
          {
            name: 'http-scale'
            http: { metadata: { concurrentRequests: sandboxConcurrentRequests } }
          }
        ]
      }
    }
  }
}

// Narrow job-operator custom role (issue #12), replacing
// resource-scoped Contributor (full management plane on the job)
// on receiver->task, task->sandbox, and task->itself. Actions are
// exactly what ArmJobClient calls: GET job (read), POST start
// with a template override (start/action + write -- start-with-
// override is documented as needing write; without it the first
// live start could fail), POST executions/{id}/stop
// (stop/execution/action). No delete, no listSecrets (the
// built-in Jobs Operator/Contributor wildcard grants it), no
// role-assignment or other-resource authority. Shape per
// Microsoft Learn custom-role Bicep example; action list per
// Microsoft Learn Container Apps jobs permissions.
// NOTE: bicep is incremental -- the old Contributor assignments
// stay live until the owner deletes them by hand after deploy;
// narrowing is not effective until then.
resource jobOperatorRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'varsity-job-operator')
  properties: {
    roleName: 'Varsity Job Operator (${baseName})'
    description: 'Read, start (template override), and stop executions of one Container Apps job. No delete, no listSecrets.'
    type: 'CustomRole'
    assignableScopes: [
      resourceGroup().id
    ]
    permissions: [
      {
        actions: [
          'Microsoft.App/jobs/read'
          'Microsoft.App/jobs/write'
          'Microsoft.App/jobs/start/action'
          'Microsoft.App/jobs/stop/execution/action'
        ]
        notActions: []
        dataActions: []
        notDataActions: []
      }
    ]
  }
}

// --- Role assignments ----------------------------------------------
// Receiver: its two vault secrets, the spend table, and starting
// the task job. No model access — admission never calls a model.
resource receiverWebhookSecretAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(webhookSecret.id, receiverIdentity.id, keyVaultSecretsUserRoleId)
  scope: webhookSecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: receiverIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource receiverGithubAppPemAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(githubAppPemSecret.id, receiverIdentity.id, keyVaultSecretsUserRoleId)
  scope: githubAppPemSecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: receiverIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource receiverSpendTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(spendTable.id, receiverIdentity.id, tableContributorRoleId)
  scope: spendTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributorRoleId)
    principalId: receiverIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource receiverTaskJobAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(taskJob.id, receiverIdentity.id, jobOperatorRole.name)
  scope: taskJob
  properties: {
    roleDefinitionId: jobOperatorRole.id
    principalId: receiverIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// Task job: GitHub App PEM secret, spend table, models, and
// starting itself (next-task handoff). Deliberately no webhook
// secret.
resource taskGithubAppPemAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(githubAppPemSecret.id, taskIdentity.id, keyVaultSecretsUserRoleId)
  scope: githubAppPemSecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource taskSpendTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(spendTable.id, taskIdentity.id, tableContributorRoleId)
  scope: spendTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributorRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource taskFoundryAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundry.id, taskIdentity.id, cognitiveServicesUserRoleId)
  scope: foundry
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource operatorFoundryAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(operatorPrincipalId)) {
  name: guid(foundry.id, operatorPrincipalId, cognitiveServicesUserRoleId)
  scope: foundry
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
    principalId: operatorPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource deployTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployPrincipalId)) {
  name: guid(spendTable.id, deployPrincipalId, tableContributorRoleId)
  scope: spendTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributorRoleId)
    principalId: deployPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource taskSandboxJobAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(sandboxJob.id, taskIdentity.id, jobOperatorRole.name)
  scope: sandboxJob
  properties: {
    roleDefinitionId: jobOperatorRole.id
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource taskSelfAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(taskJob.id, taskIdentity.id, jobOperatorRole.name)
  scope: taskJob
  properties: {
    roleDefinitionId: jobOperatorRole.id
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}


resource receiverQueueSenderAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(admissionQueue.id, receiverIdentity.id, queueSenderRoleId)
  scope: admissionQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueSenderRoleId)
    principalId: receiverIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}
resource taskQueueContributorAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(admissionQueue.id, taskIdentity.id, queueContributorRoleId)
  scope: admissionQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueContributorRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}
resource taskSessionSigningAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(sessionSigningSecret.id, taskIdentity.id, keyVaultSecretsUserRoleId)
  scope: sessionSigningSecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// NIM key read (issue #261): task identity only, scoped to the
// one secret, only when a selection names nvidia-nim. Receiver
// and sandbox never touch it.
resource taskNimApiKeyAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (nimSelected) {
  name: guid(nimApiKeySecret.id, taskIdentity.id, keyVaultSecretsUserRoleId)
  scope: nimApiKeySecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// --- Outputs (names/URLs only, no secrets) --------------------------

output resourceGroupName string = resourceGroup().name
output location string = location
output keyVaultName string = vault.name
output keyVaultUrl string = vault.properties.vaultUri
output logAnalyticsName string = logAnalytics.name
output appInsightsName string = appInsights.name
output containerEnvName string = containerEnv.name
output receiverAppName string = receiverApp.name
output receiverUrl string = 'https://${receiverApp.properties.configuration.ingress.fqdn}'
output taskJobName string = taskJob.name
output taskAppName string = taskApp.name
output sandboxAppName string = deployPythonSandbox ? sandboxApp.name : ''
output rustSandboxAppName string = deployRustSandbox ? rustSandboxApp.name : ''
output admissionQueueName string = admissionQueueName
output sandboxJobName string = sandboxJob.name
output reconcileJobName string = reconcileJob.name
output smokeJobName string = smokeJob.name
output storageAccountName string = storage.name
output spendTableName string = spendTableName
output spendTableUrl string = spendTableUrl
output foundryAccountName string = foundry.name
output foundryEndpoint string = foundry.properties.endpoint
output foundryProjectEndpoint string = foundryProjectEndpoint
var deployedModelNames = [for d in modelDeployments: d.name]
output modelDeploymentNames array = deployModels ? deployedModelNames : []
output githubAppPemSecretName string = githubAppPemSecretName
output receiverIdentityName string = receiverIdentity.name
output taskIdentityName string = taskIdentity.name
