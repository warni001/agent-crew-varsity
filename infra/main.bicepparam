// Parameter file for infra/main.bicep. Values that vary per run
// come from the environment; deploy.sh exports them and sources
// no .env file. OWNER NUMBERS (his word before first deploy):
// location, model capacities, daily ingestion cap, images.

using './main.bicep'

param baseName = 'varsity'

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

param deployModels = true
param deploySol = true
param deployAstra = true

// OWNER NUMBERS: GlobalStandard capacities, thousands of TPM.
// 500 each, matching agent-crew live values (John, Dec 13). A capacity
// raised only live by CLI is reset by the next deploy run;
// export VARSITY_SOL_CAPACITY / VARSITY_ASTRA_CAPACITY to keep a
// raised value. readEnvironmentVariable returns strings, hence
// int() around string defaults.
param solCapacity = int(readEnvironmentVariable('VARSITY_SOL_CAPACITY', '500'))
param astraCapacity = int(readEnvironmentVariable('VARSITY_ASTRA_CAPACITY', '500'))

// GitHub App identity (docs/github-app-setup.md). Owner-supplied
// after creating/installing the App; not secrets. Empty until
// then — receiver/task entrypoints fail loud unconfigured rather
// than run without a GitHub identity. The PEM itself never goes
// through this file: deploy.sh stores it in Key Vault from
// VARSITY_GITHUB_APP_PEM_FILE.
param githubAppId = readEnvironmentVariable('VARSITY_GITHUB_APP_ID', '')
param githubInstallationId = readEnvironmentVariable('VARSITY_GITHUB_INSTALLATION_ID', '')

// Auto-merge arming (issue #7): default off. Only the exact
// value 'on' enables unattended arming; set
// VARSITY_AUTO_MERGE_ARMING=on deliberately to enable.
param autoMergeArming = readEnvironmentVariable('VARSITY_AUTO_MERGE_ARMING', 'off')
