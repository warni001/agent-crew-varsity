// Parameter file for infra/main.bicep. Values that vary per run
// come from the environment; deploy.sh parses .env without sourcing
// it. OWNER NUMBERS (his word before first deploy):
// location, model capacities, daily ingestion cap, images.

using './main.bicep'

param baseName = readEnvironmentVariable('BASE_NAME', 'varsity')

// OWNER NUMBER: region. Default westus3 mirrors agent-crew, where
// the model catalog was verified. deploy.sh exports
// VARSITY_LOCATION from its LOCATION so the resource group and
// the template cannot disagree.
param location = readEnvironmentVariable('VARSITY_LOCATION', 'westus3')

// OWNER NUMBER: Log Analytics + App Insights ingestion cap,
// GB/day. Default 0.1 is deliberately conservative — ingestion
// bills against the same trial credits as the models. When the
// cap trips, ingestion stops until the daily reset (traces
// included). -1 = unlimited.
param dailyIngestionCapGb = readEnvironmentVariable('VARSITY_DAILY_CAP_GB', '0.1')

// OWNER NUMBER: images. Public placeholder until Phase 2 ships
// the real public GHCR image; a re-run with these unset restores
// the placeholder, so export VARSITY_IMAGE once a real image
// exists. VARSITY_SANDBOX_IMAGE must be digest-pinned
// (<image>@sha256:<64 hex>, from the images workflow summary);
// deploy.sh refuses the tag form.
param containerImage = readEnvironmentVariable('VARSITY_IMAGE', 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest')
param sandboxImage = readEnvironmentVariable('VARSITY_SANDBOX_IMAGE', 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest')

// OWNER NUMBERS: container sizing and scale (issue #246).
// Defaults preserve the live sizes exactly (runtime 0.5/1Gi,
// sandboxes 2/4Gi, min 0/max 1, cooldown 300, polling 30,
// receiver concurrency 100, sandbox concurrency 1); a value
// changed only live is reset by the next deploy without the
// export. Any new size needs the owner word on that number.
// readEnvironmentVariable returns strings, hence int() for the
// int params.
param runtimeCpu = readEnvironmentVariable('VARSITY_RUNTIME_CPU', '0.5')
param runtimeMemory = readEnvironmentVariable('VARSITY_RUNTIME_MEMORY', '1Gi')
param sandboxCpu = readEnvironmentVariable('VARSITY_SANDBOX_CPU', '2')
param sandboxMemory = readEnvironmentVariable('VARSITY_SANDBOX_MEMORY', '4Gi')
param rustSandboxCpu = readEnvironmentVariable('VARSITY_RUST_SANDBOX_CPU', '2')
param rustSandboxMemory = readEnvironmentVariable('VARSITY_RUST_SANDBOX_MEMORY', '4Gi')
param scaleMinReplicas = int(readEnvironmentVariable('VARSITY_SCALE_MIN_REPLICAS', '0'))
param scaleMaxReplicas = int(readEnvironmentVariable('VARSITY_SCALE_MAX_REPLICAS', '1'))
param scaleCooldownPeriod = int(readEnvironmentVariable('VARSITY_SCALE_COOLDOWN_PERIOD', '300'))
param scalePollingInterval = int(readEnvironmentVariable('VARSITY_SCALE_POLLING_INTERVAL', '30'))
param receiverConcurrentRequests = readEnvironmentVariable('VARSITY_RECEIVER_CONCURRENT_REQUESTS', '100')
param sandboxConcurrentRequests = readEnvironmentVariable('VARSITY_SANDBOX_CONCURRENT_REQUESTS', '1')

param deployModels = true
// Model defaults have one home (varsity/agents.py, issue
// #241): deploy.sh exports the resolved selection, and empty
// here falls through to the bicep var fallback -- no default
// copy in this file.
param roleModel = readEnvironmentVariable('VARSITY_ROLE_MODEL', '')
param plannerModel = readEnvironmentVariable('VARSITY_PLANNER_MODEL', '')
param builderModel = readEnvironmentVariable('VARSITY_BUILDER_MODEL', '')
param reviewerModel = readEnvironmentVariable('VARSITY_REVIEWER_MODEL', '')
param auditorModel = readEnvironmentVariable('VARSITY_AUDITOR_MODEL', '')
param judgeModel = readEnvironmentVariable('VARSITY_JUDGE_MODEL', '')

// Provider selection (issue #261): foundry default preserves
// current behavior; nvidia-nim per role/judge runs that model
// ID over NIM chat with no Foundry deployment for it. The NIM
// key itself never goes through this file: bicep wires the Key
// Vault secret nvidia-nim-api-key by reference to task
// workloads only, and only when a selection names NIM.
param roleProvider = readEnvironmentVariable('VARSITY_ROLE_PROVIDER', 'foundry')
param plannerProvider = readEnvironmentVariable('VARSITY_PLANNER_PROVIDER', '')
param builderProvider = readEnvironmentVariable('VARSITY_BUILDER_PROVIDER', '')
param reviewerProvider = readEnvironmentVariable('VARSITY_REVIEWER_PROVIDER', '')
param auditorProvider = readEnvironmentVariable('VARSITY_AUDITOR_PROVIDER', '')
param judgeProvider = readEnvironmentVariable('VARSITY_JUDGE_PROVIDER', 'foundry')
param nimBaseUrl = readEnvironmentVariable('VARSITY_NIM_BASE_URL', 'https://integrate.api.nvidia.com/v1')

// Desired reasoning effort is deploy config (issue #221):
// role default max, judge default medium, per-role overrides
// empty = role value. Runtime clamps desired to each
// deployment's discovered supported efforts.
param roleReasoningEffort = readEnvironmentVariable('VARSITY_ROLE_REASONING_EFFORT', 'max')
param plannerReasoningEffort = readEnvironmentVariable('VARSITY_PLANNER_REASONING_EFFORT', '')
param builderReasoningEffort = readEnvironmentVariable('VARSITY_BUILDER_REASONING_EFFORT', '')
param reviewerReasoningEffort = readEnvironmentVariable('VARSITY_REVIEWER_REASONING_EFFORT', '')
param auditorReasoningEffort = readEnvironmentVariable('VARSITY_AUDITOR_REASONING_EFFORT', '')
param judge = readEnvironmentVariable('VARSITY_JUDGE', 'off')
param judgeReasoningEffort = readEnvironmentVariable('VARSITY_JUDGE_REASONING_EFFORT', 'medium')
// Judge trigger tuning (issue #240); defaults preserve today
// (0.20 / 20000 / 1). Runtime validates positive, fails loud.
param judgeSpendThresholdUsd = readEnvironmentVariable('VARSITY_JUDGE_SPEND_THRESHOLD_USD', '0.20')
param judgeWindowTokens = readEnvironmentVariable('VARSITY_JUDGE_WINDOW_TOKENS', '20000')
param judgeEvery = readEnvironmentVariable('VARSITY_JUDGE_EVERY', '1')

// Harness tuning (issue #244): defaults preserve the live
// builder/role values exactly; override in .env to tune.
param builderCompactionTokens = readEnvironmentVariable('VARSITY_BUILDER_COMPACTION_TOKENS', '60000')
param builderLoopWindow = readEnvironmentVariable('VARSITY_BUILDER_LOOP_WINDOW', '25')
param builderLoopRepeatedCallThreshold = readEnvironmentVariable('VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD', '3')
param builderLoopRepeatedResultThreshold = readEnvironmentVariable('VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD', '2')
param builderLoopAlternatingCallsThreshold = readEnvironmentVariable('VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD', '2')
param builderLoopRepeatedTextThreshold = readEnvironmentVariable('VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD', '2')
param builderLoopRepeatedParallelCallThreshold = readEnvironmentVariable('VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD', '3')
param builderWrapUpMarginSeconds = readEnvironmentVariable('VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS', '180')
param builderAutonomy = readEnvironmentVariable('VARSITY_BUILDER_AUTONOMY', 'max')
param builderCaching = readEnvironmentVariable('VARSITY_BUILDER_CACHING', 'on')
param builderWarnOnCacheBusts = readEnvironmentVariable('VARSITY_BUILDER_WARN_ON_CACHE_BUSTS', 'off')
param roleToolRetries = readEnvironmentVariable('VARSITY_ROLE_TOOL_RETRIES', '1')
param roleOutputRetries = readEnvironmentVariable('VARSITY_ROLE_OUTPUT_RETRIES', '1')
param connectionRetryMaxAttempts = readEnvironmentVariable('VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS', '3')
param connectionRetryInitialDelaySeconds = readEnvironmentVariable('VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS', '0.1')
param connectionRetryMaxDelaySeconds = readEnvironmentVariable('VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS', '0.1')

// OWNER NUMBERS: GlobalStandard capacities, thousands of TPM.
// Sol and Astra default to 500; Luna is 2000 (approved Dec 26,
// 2026). Live-only portal changes are reset on the next deploy;
// set the corresponding capacity variable to override. readEnvironmentVariable
// returns strings, hence int() around string defaults.

// GitHub App identity (docs/github-app-setup.md). Owner-supplied
// after creating/installing the App; not secrets. Empty until
// then — defaults are this repo's App/installation (not secrets);
// a deploy without the env exported must not wipe them to empty
// (Dec 15 2026 cutover did exactly that, canary refused). The PEM itself never goes
// through this file: deploy.sh stores it in Key Vault from
// VARSITY_GITHUB_APP_PEM_FILE.
param githubAppId = readEnvironmentVariable('VARSITY_GITHUB_APP_ID', '6222842')
param githubInstallationId = readEnvironmentVariable('VARSITY_GITHUB_INSTALLATION_ID', '193013079')

// Auto-merge arming (issue #7): default off. Only the exact
// value 'on' enables unattended arming; set
// VARSITY_AUTO_MERGE_ARMING=on deliberately to enable.
param autoMergeArming = readEnvironmentVariable('VARSITY_AUTO_MERGE_ARMING', 'off')

// OWNER NUMBER: total stop line (issue #13). Default preserves
// the $190 stop, always wired explicitly to receiver and task
// env — in code, unset means not enforced, so omitting it here
// would silently drop the stop on deploy. Cutoff is deploy
// config tied to credit expiry (owner, Dec 27, 2026): export
// VARSITY_CUTOFF_AT to enforce one; unset = not enforced, and
// the env var is omitted entirely rather than set blank. Owner
// word on any new number first; a value changed only live is
// reset by the next deploy run without the export. The budget
// is an absolute cap on the durable total counter, not a
// remaining-spend allowance. Invalid values refuse startup.
param budgetUsd = readEnvironmentVariable('VARSITY_BUDGET_USD', '190')

// OWNER NUMBER: per-admission cap (issue #207). Required, no
// default: export VARSITY_TASK_CAP_USD (deploy.sh loads it from
// .env) or the receiver/task refuse startup naming it. Owner
// word on any new number first.
param taskCapUsd = readEnvironmentVariable('VARSITY_TASK_CAP_USD', '')
param cutoffAt = readEnvironmentVariable('VARSITY_CUTOFF_AT', '')

// Repo allowlist (issue #242): JSON mapping owner/repo to
// RepoConfig (test_command, sandbox_app), set in .env as
// VARSITY_REPO_CONFIGS; .env.example shows the current shape.
// Empty = main.bicep derived default (same onboarded repos,
// sandbox apps from BASE_NAME), so an unset .env cannot drop a
// repo. Central config only, never in-repo config.
param repoConfigs = readEnvironmentVariable('VARSITY_REPO_CONFIGS', '')
// OWNER NUMBER: task time limit, whole minutes (issue #243).
// Default preserves today's 59; hang/liveness safety only, not
// spend enforcement. Dependent bounds derive from it.
param taskLimitMinutes = int(readEnvironmentVariable('VARSITY_TASK_LIMIT_MINUTES', '59'))
// Missing-usage estimate conservatism (issue #245): defaults
// preserve current estimate sizes; bounds size labeled
// estimates only, never max_tokens.
param estimateOutputBaseTokens = readEnvironmentVariable('VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS', '16384')
param estimateInputMultiplier = readEnvironmentVariable('VARSITY_ESTIMATE_INPUT_MULTIPLIER', '2')
param estimateInputSlackTokens = readEnvironmentVariable('VARSITY_ESTIMATE_INPUT_SLACK_TOKENS', '1024')

param taskTransport = readEnvironmentVariable('VARSITY_TASK_TRANSPORT', 'queue')
param sessionPublicKey = readEnvironmentVariable('VARSITY_SESSION_PUBLIC_KEY', '')

// Operator assistant SP object ID (not a secret; script-copied live
// from az ad sp show). Grants Cognitive Services User on Foundry
// only for operator reviews; env overrides the default.
param operatorPrincipalId = readEnvironmentVariable('VARSITY_OPERATOR_PRINCIPAL_ID', '')

param deployPrincipalId = readEnvironmentVariable('VARSITY_DEPLOY_PRINCIPAL_ID', '')

// Log verbosity (issue #248): defaults preserve current live
// INFO root / WARNING chatty-SDK loggers. Set in .env and
// redeploy to change; invalid levels refuse the deploy/startup.
param logLevel = readEnvironmentVariable('VARSITY_LOG_LEVEL', 'INFO')
param logLevelSdk = readEnvironmentVariable('VARSITY_LOG_LEVEL_SDK', 'WARNING')

// OWNER NUMBER: reconcile cadence (issue #248 wiring only).
// Default preserves the owner Dec 15, 2026 every-30-minutes
// decision; each execution is billed compute, so changing
// VARSITY_RECONCILE_CRON in .env needs the owner word on the
// new interval before it goes live.
param reconcileCron = readEnvironmentVariable('VARSITY_RECONCILE_CRON', '*/30 * * * *')
