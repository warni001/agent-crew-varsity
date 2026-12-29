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
//     spend counters ($3 admission cap; total stop line + cutoff
//     operator-configurable via budgetUsd/cutoffAt; $190 stop
//     default, cutoff deploy config unset = unenforced —
//     enforced in code, counters durable here).
//   Separate mailbox storage account (LRS) with one private blob
//     container for the sandbox RPC mailbox. Separate from the
//     spend account, as in agent-crew: user-delegation SAS
//     minting needs account-scope blob rights, and that grant
//     must not reach the spend counters. This template creates
//     the account and container — no manual step in deploy.sh.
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
//   Foundry AIServices account + gpt-6.2-sol, gpt-6.3-astra, and
//     gpt-6-luna deployments, GlobalStandard, per-model toggles.
//     Model names, versions, and SKUs were verified in the
//     westus3 catalog (Dec 2026). deploy.sh pre-checks quota
//     warn-only, and deployModels=false deploys infra first.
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

@description('Deploy the Rust toolchain sandbox app (ca-<base>-sandbox-rust-app). Default false: creating it is an owner act (new billed app, even scale-to-zero). Flip with rustSandboxImage digest-pinned.')
param deployRustSandbox bool = false

@description('Container image for the Rust sandbox app, digest-pinned once real; placeholder until then. OWNER NUMBER.')
param rustSandboxImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('GitHub App ID for agent-crew-varsity (docs/github-app-setup.md). Owner-supplied via VARSITY_GITHUB_APP_ID; empty until the owner creates the App, in which case the entrypoints fail loud rather than run unconfigured. Not a secret.')
param githubAppId string = ''

@description('GitHub App installation ID on warni001/agent-crew-varsity. Owner-supplied via VARSITY_GITHUB_INSTALLATION_ID; empty until the owner installs the App. Not a secret.')
param githubInstallationId string = ''

@description('Auto-merge arming operator switch (issue #7). Only the exact value on enables unattended arming; default off ships to a ready PR awaiting manual merge. Enabling is a deliberate operator act.')
param autoMergeArming string = 'off'

@description('Task transport: job (rollback) or queue (scale-to-zero task app). Owner approved queue design Dec 15; default job until deploy flips it.')
param taskTransport string = 'job'
@description('Sandbox transport: mailbox (rollback) or http (FastAPI sandbox app).')
param sandboxTransport string = 'mailbox'
@description('Ed25519 public key PEM for sandbox session-create verification. Not a secret; deploy.sh derives/stores pair.')
param sessionPublicKey string = ''

@description('Total spend stop line in USD (issue #13), wired to VARSITY_BUDGET_USD on receiver and task. Absolute cap on the durable total counter, not a remaining-spend allowance. OWNER NUMBER: default 190 preserves the current stop; changing it needs the owner word on that number. Always set explicitly so a deploy cannot silently drop the stop; invalid values refuse startup in code.')
param budgetUsd string = '190'

@description('Cutoff instant, ISO 8601 with timezone (issue #13), wired to VARSITY_CUTOFF_AT on receiver and task when set. Admission refuses at/after it. Deploy config tied to credit expiry (owner, Dec 27, 2026): empty default = not enforced and the env var is omitted; setting one needs the owner word on that date. Invalid values refuse startup in code.')
param cutoffAt string = ''

@description('Reconcile schedule, 5-field cron in UTC (issue #7). OWNER NUMBER: each execution is billed compute, so the interval is a spend decision needing the owner word before it goes live. Owner decision Dec 15, 2026: every 30 minutes, the old agent-crew cadence, for cost (~1,440 runs/mo vs 8,640 at 5 minutes). Backstop cadence -- operator cancel/global-stop drive disarm synchronously, and the receiver timer still runs every minute while it is awake; this job only guarantees a pending disarm is driven when the receiver has scaled to zero.')
param reconcileCron string = '*/30 * * * *'

@description('Set false to deploy infrastructure without model deployments (use when TPM quota is not granted yet), then re-run with true.')
param deployModels bool = true

@description('Set false to skip the gpt-6.2-sol deployment only. deployModels still gates all models.')
param deploySol bool = true

@description('Set false to skip the gpt-6.3-astra deployment only. deployModels still gates all models.')
param deployAstra bool = true

@description('Set false to skip the gpt-6-luna deployment only. The task builder and reviewer still target Luna.')
param deployLuna bool = true

@description('Trajectory judge switch wired to VARSITY_JUDGE; off by default (owner D3, Dec 27, 2026), on only for A/B re-earn.')
@allowed(['on', 'off'])
param judge string = 'off'

@description('Foundry deployment for all pipeline roles (planner/builder/reviewer/auditor), wired to VARSITY_<ROLE>_MODEL. Default Luna; set VARSITY_ROLE_MODEL=deepseek-v4.1-flash-1017 for the Flash crew test (owner, Dec 28, 2026). Judge stays independent.')
param roleModel string = 'gpt-6-luna'

@description('Foundry deployment for the trajectory judge, independent of the reviewer; wired to VARSITY_JUDGE_MODEL on the task app and rollback task job.')
param judgeModel string = 'gpt-6.3-astra'

@description('Reasoning effort for the trajectory judge; wired to VARSITY_JUDGE_REASONING_EFFORT on the task app and rollback task job.')
param judgeReasoningEffort string = 'medium'

@description('GlobalStandard capacity (thousands of TPM) for gpt-6.2-sol. Owner number: 500, matching agent-crew live value (John, Dec 13).')
param solCapacity int = 500

@description('GlobalStandard capacity (thousands of TPM) for gpt-6.3-astra. Owner number: 500 (John, Dec 13).')
param astraCapacity int = 500

@description('GlobalStandard capacity (thousands of TPM) for gpt-6-luna. Owner number: 2000 (approved Dec 26, 2026).')
param lunaCapacity int = 2000

@description('Operator (assistant) service-principal object ID granted Cognitive Services User on the Foundry account only, for operator-run model reviews (John, Dec 16 2026). Empty = no assignment.')
param operatorPrincipalId string = ''

// Multi-repo allowlist (issue #163): JSON mapping owner/repo to
// RepoConfig. Authoritative when set; receiver routes by repo.
param repoConfigs string = '{"warni001/agent-crew-varsity":{"sandbox_app":"ca-varsity-sandbox-app"},"warni001/crowsglass":{"test_command":["uv","run","--with","pytest","pytest","-q"],"sandbox_app":"ca-varsity-sandbox-app"},"warni001/drone-swarm":{"test_command":["sh","-c","cargo check --message-format=short && cargo clippy --all-targets -- -D warnings && cargo test"],"sandbox_app":"ca-varsity-sandbox-rust-app"}}'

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
var admissionQueueName = 'varsity-admissions'
var spendTableName = 'VarsitySpend'
var spendTableUrl = 'https://${storageAccountName}.table.${environment().suffixes.storage}/${spendTableName}'
var mailboxStorageAccountName = 'st${replace(baseName, '-', '')}mb${take(suffix, 8)}'
var mailboxContainerName = 'sandbox-mailbox'
var githubAppPemSecretName = 'github-app-private-key'
var webhookSecretName = 'github-webhook-secret'
var sessionSigningSecretName = 'session-signing-key'

// Built-in role definition IDs.
var tableContributorRoleId = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3' // Storage Table Data Contributor
var storageBlobDataContributorRoleId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe' // Storage Blob Data Contributor
var keyVaultSecretsUserRoleId = '4633458b-17de-408a-b874-0445c86b69e6' // Key Vault Secrets User
var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908' // Cognitive Services User
var queueSenderRoleId = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a' // Storage Queue Data Message Sender
var queueProcessorRoleId = '8a0f0c08-91a1-4084-bc3d-661d67233fed' // Storage Queue Data Message Processor
var queueReaderRoleId = '19e7f393-937e-4f77-808e-94535e297925' // Storage Queue Data Reader (KEDA scaler)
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

// --- Storage: sandbox mailbox --------------------------------------

// Separate account from the spend counters, following the proven
// agent-crew pattern. Reason is scope, not tidiness: minting
// user-delegation SAS for the sandbox worker requires blob data
// rights at account scope (the delegation-key operation lives on
// the account, above any container), so a container-scoped grant
// alone cannot mint. Account scope on the spend account would
// hand the task identity blob rights over the money path's
// account; account scope here reaches only this mailbox. The
// account holds nothing else — no ledger, no secrets. Shared-key
// access off: the task identity reaches it via Entra ID and the
// sandbox worker only ever sees single-blob, direction-scoped,
// short-TTL SAS URLs minted by the task (slice D). Declared
// here so the owner's deploy.sh run creates it; no manual step.
resource mailboxStorage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: mailboxStorageAccountName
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

resource mailboxContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  name: '${mailboxStorage.name}/default/${mailboxContainerName}'
  properties: {
    publicAccess: 'None'
  }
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

// gpt-6.2-sol, GlobalStandard, version 2026-11-17 (mirrors the
// agent-crew template, verified in the westus3 catalog Dec 2026).
resource solDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deploySol) {
  parent: foundry
  name: 'gpt-6.2-sol'
  sku: {
    name: 'GlobalStandard'
    capacity: solCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.2-sol'
      version: '2026-11-17'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    foundryProject
  ]
}

// gpt-6.3-astra, GlobalStandard, version 2026-12-11 (westus3 catalog verified Dec 16, 2026; same price as 6.2 per owner). Chained
// after Sol, not parallel: the Cognitive Services RP takes one
// write at a time per account and parallel PUTs race into
// RequestConflict (the failure deploy.sh tolerates as a safety
// net). Note the chain means deploySol=false + deployAstra=true
// still orders Astra after the (skipped) Sol deployment.
resource astraDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deployAstra) {
  parent: foundry
  name: 'gpt-6.3-astra'
  sku: {
    name: 'GlobalStandard'
    capacity: astraCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.3-astra'
      version: '2026-12-11'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    solDeployment
  ]
}

// gpt-6-luna, GlobalStandard (westus3 catalog verified Dec 16, 2026).
// Serialize after Astra. ARM drops dependencies on skipped deployments,
// so also wait for Sol and the project if a predecessor is disabled.
resource lunaDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deployLuna) {
  parent: foundry
  name: 'gpt-6-luna'
  sku: {
    name: 'GlobalStandard'
    capacity: lunaCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6-luna'
      version: '2026-09-22'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    astraDeployment
    solDeployment
    foundryProject
  ]
}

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
    name: 'VARSITY_SANDBOX_JOB_NAME'
    value: sandboxJobName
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
    name: 'VARSITY_TASK_TRANSPORT'
    value: taskTransport
  }
  {
    name: 'VARSITY_ADMISSION_QUEUE_URL'
    value: '${storage.properties.primaryEndpoints.queue}${admissionQueueName}'
  }
  {
    name: 'VARSITY_TRANSPORT'
    value: sandboxTransport
  }
  {
    name: 'VARSITY_REPO_CONFIGS'
    value: repoConfigs
  }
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
            cpu: json('0.5')
            memory: '1Gi'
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
        minReplicas: 0
        maxReplicas: 1
        rules: [
          {
            name: 'http-scale'
            http: {
              metadata: {
                concurrentRequests: '100'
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
      replicaTimeout: 86400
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
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(sharedEnv, [
            {
              // App private key; minting happens in code. No
              // static GITHUB_TOKEN/GH_TOKEN is wired anywhere.
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              // Sandbox mailbox location (not secret), task only:
              // BlobMailbox.create runs as the task identity. The
              // receiver must never touch the mailbox, so these
              // names are not in sharedEnv.
              name: 'VARSITY_MAILBOX_BLOB_URL'
              value: mailboxStorage.properties.primaryEndpoints.blob
            }
            {
              name: 'VARSITY_MAILBOX_CONTAINER'
              value: mailboxContainerName
            }
            {
              // Digest-pinned sandbox image the task starts per
              // execution; same value as the sandbox job template.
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
              name: 'VARSITY_PLANNER_MODEL'
              value: roleModel
            }
            {
              name: 'VARSITY_BUILDER_MODEL'
              value: roleModel
            }
            {
              name: 'VARSITY_REVIEWER_MODEL'
              value: roleModel
            }
            {
              name: 'VARSITY_AUDITOR_MODEL'
              value: roleModel
            }
            {
              name: 'VARSITY_JUDGE'
              value: judge
            }
            {
              name: 'VARSITY_JUDGE_MODEL'
              value: judgeModel
            }
            {
              name: 'VARSITY_JUDGE_REASONING_EFFORT'
              value: judgeReasoningEffort
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: taskIdentity.properties.clientId
            }
          ])
        }
      ]
    }
  }
  dependsOn: [
    lunaDeployment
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
      replicaTimeout: 600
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
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(sharedEnv, [
            {
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              name: 'VARSITY_MAILBOX_BLOB_URL'
              value: mailboxStorage.properties.primaryEndpoints.blob
            }
            {
              name: 'VARSITY_MAILBOX_CONTAINER'
              value: mailboxContainerName
            }
            {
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
      replicaTimeout: 600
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
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(sharedEnv, [
            {
              name: 'VARSITY_GITHUB_APP_PRIVATE_KEY'
              secretRef: 'githubapppem'
            }
            {
              name: 'VARSITY_MAILBOX_BLOB_URL'
              value: mailboxStorage.properties.primaryEndpoints.blob
            }
            {
              name: 'VARSITY_MAILBOX_CONTAINER'
              value: mailboxContainerName
            }
            {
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
          ])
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
      replicaTimeout: 3600
    }
    template: {
      containers: [
        {
          name: 'sandbox'
          image: sandboxImage
          // Template default must not do work if started by
          // hand. Wave-2 pipeline code starts executions with an
          // explicit per-execution command override, validated
          // by varsity.isolation.validate_sandbox_spec (digest-
          // pinned image, allowlisted env, no identity/secrets).
          // No identity, secrets, or env are declared here and
          // none may be added (spike #3).
          command: [
            'false'
          ]
          // 2 vCPU / 4 GiB (owner, Dec 16): strict mypy peaks
          // ~1.25 GiB RSS measured; 1 GiB OOM-killed it. ACA ties
          // 2 GiB per vCPU. Keep in sync with sandboxApp and
          // varsity/admission.py start_sandbox.
          resources: {
            cpu: json('2')
            memory: '4Gi'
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
          command: ['python', '-m', 'varsity.task_app']
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat(sharedEnv, [
            { name: 'VARSITY_GITHUB_APP_PRIVATE_KEY', secretRef: 'githubapppem' }
            { name: 'VARSITY_SESSION_SIGNING_KEY', secretRef: 'sessionsigning' }
            { name: 'VARSITY_MAILBOX_BLOB_URL', value: mailboxStorage.properties.primaryEndpoints.blob }
            { name: 'VARSITY_MAILBOX_CONTAINER', value: mailboxContainerName }
            { name: 'VARSITY_SANDBOX_IMAGE', value: sandboxImage }
            { name: 'VARSITY_SANDBOX_APP_URL', value: 'https://${sandboxAppName}.internal.${containerEnv.properties.defaultDomain}' }
            { name: 'VARSITY_PLANNER_MODEL', value: roleModel }
            { name: 'VARSITY_BUILDER_MODEL', value: roleModel }
            { name: 'VARSITY_REVIEWER_MODEL', value: roleModel }
            { name: 'VARSITY_AUDITOR_MODEL', value: roleModel }
            { name: 'VARSITY_JUDGE', value: judge }
            { name: 'VARSITY_JUDGE_MODEL', value: judgeModel }
            { name: 'VARSITY_JUDGE_REASONING_EFFORT', value: judgeReasoningEffort }
            { name: 'AZURE_CLIENT_ID', value: taskIdentity.properties.clientId }
            { name: 'PORT', value: '8080' }
            { name: 'VARSITY_WORKSPACE_PARENT', value: '/workspace' }
          ])
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        cooldownPeriod: 300
        pollingInterval: 30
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
    lunaDeployment
  ]
}

// Scale-to-zero sandbox app: FastAPI, internal ingress, min0/max1,
// cooldown 300 (keepalive 60s from task), NO identity, NO secrets,
// public key config only.
resource sandboxApp 'Microsoft.App/containerApps@2025-02-02-preview' = {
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
          // 2 vCPU / 4 GiB: strict mypy peaks ~1.25 GiB RSS
          // (measured Dec 16); ACA ties 2 GiB per vCPU.
          resources: { cpu: json('2'), memory: '4Gi' }
          env: [
            { name: 'VARSITY_SANDBOX_MODE', value: 'app' }
            { name: 'VARSITY_SESSION_PUBLIC_KEY', value: sessionPublicKey }
            { name: 'PORT', value: '8080' }
            { name: 'PATH', value: '/app/.venv/bin:/usr/local/bin:/usr/bin:/bin' }
            { name: 'HOME', value: '/home/varsity' }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        cooldownPeriod: 300
        pollingInterval: 30
        rules: [
          {
            name: 'http-scale'
            http: { metadata: { concurrentRequests: '1' } }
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
          // Same 2 vCPU / 4 GiB as sandboxApp; cargo builds may
          // want more -- OWNER NUMBER before first Rust repo.
          resources: { cpu: json('2'), memory: '4Gi' }
          env: [
            { name: 'VARSITY_SANDBOX_MODE', value: 'app' }
            { name: 'VARSITY_SESSION_PUBLIC_KEY', value: sessionPublicKey }
            { name: 'PORT', value: '8080' }
            { name: 'PATH', value: '/home/varsity/.cargo/bin:/app/.venv/bin:/usr/local/bin:/usr/bin:/bin' }
            { name: 'HOME', value: '/home/varsity' }
            { name: 'CARGO_HOME', value: '/home/varsity/.cargo' }
            { name: 'RUSTUP_HOME', value: '/home/varsity/.rustup' }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        cooldownPeriod: 300
        pollingInterval: 30
        rules: [
          {
            name: 'http-scale'
            http: { metadata: { concurrentRequests: '1' } }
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

// Task job: GitHub App PEM secret, spend table, sandbox mailbox,
// models, starting the sandbox job, and starting itself
// (next-task handoff). Deliberately no webhook secret. The
// receiver gets no mailbox grant: BlobMailbox.create runs as the
// task identity only, and admission never touches the mailbox.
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

// Account scope, not container scope: user-delegation SAS
// minting (get_user_delegation_key in slice D) is an account-
// level operation, so a container-scoped grant cannot mint.
// Narrow in effect because this account contains only the
// mailbox container — no spend table, nothing else to reach.
// Same shape agent-crew proved live.
resource taskMailboxAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(mailboxStorage.id, taskIdentity.id, storageBlobDataContributorRoleId)
  scope: mailboxStorage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageBlobDataContributorRoleId)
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
resource taskQueueSenderAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(admissionQueue.id, taskIdentity.id, queueSenderRoleId)
  scope: admissionQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueSenderRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}
resource taskQueueProcessorAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(admissionQueue.id, taskIdentity.id, queueProcessorRoleId)
  scope: admissionQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueProcessorRoleId)
    principalId: taskIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}
resource taskQueueReaderAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(admissionQueue.id, taskIdentity.id, queueReaderRoleId)
  scope: admissionQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueReaderRoleId)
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
output sandboxAppName string = sandboxApp.name
output rustSandboxAppName string = deployRustSandbox ? rustSandboxApp.name : ''
output admissionQueueName string = admissionQueueName
output sandboxJobName string = sandboxJob.name
output reconcileJobName string = reconcileJob.name
output smokeJobName string = smokeJob.name
output storageAccountName string = storage.name
output spendTableName string = spendTableName
output spendTableUrl string = spendTableUrl
output mailboxStorageAccountName string = mailboxStorage.name
output mailboxContainerName string = mailboxContainerName
output mailboxBlobUrl string = mailboxStorage.properties.primaryEndpoints.blob
output foundryAccountName string = foundry.name
output foundryEndpoint string = foundry.properties.endpoint
output foundryProjectEndpoint string = foundryProjectEndpoint
output solDeploymentName string = deployModels && deploySol ? 'gpt-6.2-sol' : ''
output astraDeploymentName string = deployModels && deployAstra ? 'gpt-6.3-astra' : ''
output lunaDeploymentName string = deployModels && deployLuna ? 'gpt-6-luna' : ''
output githubAppPemSecretName string = githubAppPemSecretName
output receiverIdentityName string = receiverIdentity.name
output taskIdentityName string = taskIdentity.name
