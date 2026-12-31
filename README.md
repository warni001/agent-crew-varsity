# agent-crew-varsity

Restart of [agent-crew](https://github.com/warni001/agent-crew) on Pydantic AI + Pydantic AI Harness: deterministic pipeline, typed planner/builder/reviewer/auditor agents plus a trajectory judge, ported cost discipline. An issue tagged `crew-task` is admitted, worked in Azure Container Apps, and settled as a PR — or an honest stall with its recorded cost (including any labeled estimates, below).

Current architecture, diagrams, and runbook: [docs/architecture.md](docs/architecture.md). Azure surfaces proven live vs mocked-only: [docs/azure-shape-audit.md](docs/azure-shape-audit.md).

## Status (Dec 26, 2026)

Built, deployed, working real issues across two repos. Infra live in `rg-agent-crew-varsity` (westus3), receiver answering, repo webhooks active (issues only) on the allowlisted repos: `warni001/agent-crew-varsity`, `warni001/crowsglass`, and `warni001/drone-swarm` (Rust; multi-repo, below). Dec 25–26 batch: export archives skip generated dirs (`target`/`node_modules`/`dist`, PR #180), images layered by change frequency (PR #181), the Rust sandbox app deploys with every merge (PR #182), 429 rate-limit rejections auto-clear the unresolved-spend flag (PR #186), and app-roll event-driven deploy landed (issue #183, PR #189) — a merge never rolls a Container App under live work (Deploy, below). Luna capacity 2000 is live in Azure and declared in bicep (PR #187, merged Dec 26 during a live admission as the app-roll deferral proof: deploy updated Job templates, reconciler deferred naming the live admission, apps rolled after settlement with smoke success). Roles: planner/builder/reviewer/auditor on Luna max, trajectory judge on Astra medium, each independently configurable. Present-tense visibility is [CrowsGlass](https://github.com/warni001/crowsglass) (separate repo): live log stream with real-time costing; Log Analytics is history/completed-job accounting only. Current transport (Dec 15–16 cutover, defaults in `.env.example` / bicepparam): receiver enqueues admissions to the `varsity-admissions` queue, KEDA wakes the scale-to-zero task app (`ca-varsity-task-app`, min 0 / max 1, queue-only scale rule), and builder tools run over HTTP RPC in the scale-to-zero sandbox app (`ca-varsity-sandbox-app`, internal ingress, signed session-create, no identity/secrets). The old ARM jobs + blob mailbox remain only as the rollback path (`VARSITY_TASK_TRANSPORT=job`, `VARSITY_TRANSPORT=mailbox`). HTTP canary and queue-path proof green Dec 16; exec proven into sandbox/receiver. The task app has no HTTP wake: `/wake` answers only on an already-running replica, so operator exec happens during a queue-held run or after a manual scale-up.

First organic task, [issue #33](https://github.com/warni001/agent-crew-varsity/issues/33), ran seven attempts Dec 15 and settled stalled (reviewer rejected both cycles; recorded cost $1.2924502); its PR was hand-merged and the issue closed, no crew resume. A win is one tag, one run, one merge, no human touches; the first clean win landed Dec 16: [issue #99](https://github.com/warni001/agent-crew-varsity/issues/99) → crew [PR #100](https://github.com/warni001/agent-crew-varsity/pull/100), merged. Dec 20 brought [issue #115](https://github.com/warni001/agent-crew-varsity/issues/115) → crew [PR #116](https://github.com/warni001/agent-crew-varsity/pull/116), merged (the `tests/conftest.py` guards: `ALLOW_MODEL_REQUESTS=False`, `HarnessDeprecationWarning` as error), with the Luna reviewer and Luna trajectory judge live in the deployed wiring. The approval-poll ship step merged the same day in hand [PR #117](https://github.com/warni001/agent-crew-varsity/pull/117); arming itself is a deploy-time env flip (below), and the repo default is still off.

## Architecture

```mermaid
flowchart LR
    GH["GitHub issue, allowlisted repo<br/>crew-task label"] -->|"webhook per repo, issues events"| RX["ca-varsity-receiver<br/>admission, dedup, kill routes<br/>routes by VARSITY_REPO_CONFIGS"]
    RX -->|"enqueue admission"| Q[("Queue varsity-admissions")]
    Q -->|"KEDA wakes, message held"| TASK["ca-varsity-task-app<br/>scale-to-zero, planner / builder / reviewer / auditor Luna max<br/>trajectory judge Astra medium"]
    TASK -->|"tool RPC via HTTP, signed session<br/>sandbox app from repo config"| SBX["ca-varsity-sandbox-app / ca-varsity-sandbox-rust-app<br/>scale-to-zero, builder tools, no GH/Azure authority<br/>one app per toolchain"]
    TASK -->|"model calls"| FND["Azure Foundry<br/>gpt-6.2-sol / gpt-6-luna / gpt-6.3-astra"]
    TASK --> TBL[("Azure Table VarsitySpend<br/>spend, journal, fence, ledger")]
    RX --> TBL
    REC["ca-varsity-reconcile<br/>every 30 min, fence / settlement / admission sweep"] --> TBL
    REC --> GH
    TASK -->|"PR"| GH
    SMK["ca-varsity-smoke<br/>deploy proof"] --> FND
    SMK --> TBL
    TASK -->|"settlement repository_dispatch<br/>container-app-reconcile"| RECW["reconcile-apps workflow<br/>scripts/reconcile_apps.py"]
    RECW -->|"roll apps if idle, defer if live"| RX
```

The receiver wakes on webhook and runs one reconcile pass at startup. There is no in-process polling loop; the 30-minute scheduled reconcile job is garbage collection for the no-wake case (lost delivery, receiver scaled to zero, pending disarm).

Azure inventory as declared in `infra/main.bicep` with `infra/main.bicepparam` defaults (template, not a live read-back; detail in [docs/architecture.md](docs/architecture.md)). Resource group `rg-agent-crew-varsity`, region westus3; names below use the default `varsity` base name, with a unique suffix where global uniqueness is required.

| Component | Declared shape |
|---|---|
| Foundry | AIServices account + `varsity` project; deployments `gpt-6.2-sol`, `gpt-6.3-astra`, `gpt-6-luna`, GlobalStandard, capacity declared in bicep/bicepparam: Sol/Astra 500, Luna 2000 (PR #187; per-model toggles; env-overridable per model) |
| Container Apps | Environment `cae-varsity`. `ca-varsity-receiver`: external ingress, scale-to-zero (min 0 / max 1, HTTP scale). `ca-varsity-task-app`: internal ingress, min 0 / max 1, queue-only KEDA scale rule. `ca-varsity-sandbox-app` and `ca-varsity-sandbox-rust-app` (Rust toolchain, conditional in bicep on `deployRustSandbox`, deployed live): internal ingress, min 0 / max 1, 2 vCPU / 4 GiB, no identity, no secrets |
| Jobs | `ca-varsity-reconcile` (schedule `*/30 * * * *`), `ca-varsity-smoke` (manual, deploy proof); `ca-varsity-task` and `ca-varsity-sandbox` (manual) remain declared as the ARM-job rollback transport |
| Storage | Spend account (Standard_LRS): Table `VarsitySpend` (spend counters, journal, fence, ledger, unresolved flag) and Queue `varsity-admissions`. Separate mailbox account (Standard_LRS): private blob container `sandbox-mailbox` for checkout archives / rollback mailbox |
| Observability | Log Analytics `log-varsity`, 30-day retention, workspace uncapped since #288 (Dec 31, 2026); ingestion bills pay-as-you-go at $2.30/GB past the 5 GB/month per-account free allowance; Container Apps environment logs land here. App Insights `appi-varsity` (workspace-based) has its connection string wired into the receiver/task env, but nothing in `varsity/` consumes it — no OpenTelemetry or Azure Monitor code reads it |
| Key Vault + identities | `kv-varsity-<suffix>`, RBAC, purge protection; the template declares the vault and `deploy.sh` stores the secret values: `github-app-private-key`, `github-webhook-secret`, and `session-signing-key` (Ed25519 private key, task-only; the public key is sandbox config). User-assigned identities `id-varsity-receiver` and `id-varsity-task`; the sandbox gets none |

## How a task flows

```mermaid
sequenceDiagram
    participant O as Owner
    participant GH as GitHub
    participant RX as ca-varsity-receiver
    participant T as ca-varsity-task-app
    participant Q as Queue varsity-admissions
    participant S as ca-varsity-sandbox-app
    O->>GH: tag issue crew-task
    GH->>RX: webhook (HMAC verified, delivery deduped)
    RX->>RX: admission checks (caps, deadline, unresolved flag)
    RX->>Q: enqueue admission id
    Q->>T: KEDA wakes replica, message held whole run
    loop max 2 cycles, initial attempt plus one repair
        T->>T: plan as needed (typed Plan), then builder
        T->>S: builder tools via HTTP RPC (signed session)
        S-->>T: tool results
        T->>T: commit, sync main
        T->>S: independent test gate in a fresh sandbox
        S-->>T: test result for the exact tree
        alt test gate passes
            T->>GH: push, open or update draft PR
            T->>T: reviewer verdict pinned to head, posted to PR
        end
        Note over T,GH: test, review, or repairable ship failure returns to the loop
    end
    alt arming on
        T->>GH: mark ready, poll collaborator approval at head
        T->>GH: watch CI to green, re-verify approval
        T->>GH: fence arm auto-merge, or direct merge if already eligible
        T->>T: watch to merged or armed pending
    else arming off (default)
        T->>GH: mark ready, READY handoff for approval and manual merge
    end
    T->>GH: settlement with recorded cost including labeled estimates
    Note over T: on a stall, the auditor prescription rides settlement
```

Multi-repo: the allowlist is central config, never in-repo config (a repo-controlled file deciding test command or sandbox would be a trust-boundary hole). `VARSITY_REPO_CONFIGS` is a JSON env mapping `owner/repo` to `{test_command, sandbox_app}`; when set it is authoritative, otherwise the default is this repo only. Each admission snapshots its repo config; the receiver routes by repo, the pipeline runs that repo's test command, and sandbox HTTP routing swaps the app DNS label to the configured sandbox app — one sandbox app per toolchain, so a future Rust repo is a new sandbox app plus a config entry, not a fatter image. Onboarding a repo is an operator act: allowlist entry (bicep/env via `deploy.sh`), repo webhook, GitHub App installed on the repo, branch protection in the same shape as this repo, and muse-code-agent as collaborator so its approval counts. Onboarded: `warni001/agent-crew-varsity`, `warni001/crowsglass`, and `warni001/drone-swarm` (Rust test command, `ca-varsity-sandbox-rust-app`); cross-repo proof (admission → plan/build/review → merge in CrowsGlass) completed Dec 24, 2026.

Resume after a stall is one step: edit the issue body. The `edited` event on a stalled `crew-task` issue mints a fresh admission, and the receiver clears the `stalled` label itself (and re-reads the issue to verify) before starting. Removing the `stalled` label alone does nothing — it mints no admission and resumes nothing.

## Money and safety

- $3 admission cap across all roles under one admission identity; $190 stop line against the $200 trial credit; hard deadline 2026-12-26T20:08:36Z (15:08 EST, when credits expire). The $190 is an absolute cap on the durable total counter — it includes carryover charges already recorded against that counter, is not a remaining-spend allowance, and has no baseline offset. Carryover recorded Dec 20, 2026: ledger event `carryover-agent-crew-2026-12-20` at $110.006 ($105.446 old-crew ledger + ~$4.56 cache-write underpricing), and the counter was also raised to cover $9.780188 of manual Astra reviews already present as ledger events; total counter after: $124.9159935 against the $190 cap. No per-role output caps (`max_tokens`) exist (owner, Dec 21, 2026): reasoning tokens count against `max_tokens`, so a cap can waste the whole input spend generating nothing; the dollar gate governs.
- Missing usage on a priced deployment does not kill the run: the gate charges a labeled estimate (request-sized input bound, estimate output bound sized at the former cap values), marks the ledger row `estimated`, and keeps the work. An unknown deployment — no price row to bound with — still fails closed. Recorded cost therefore includes labeled estimates (missing-usage estimates, flagged `estimated` in the ledger; the trajectory judge charges actual usage); it is not exact provider usage for those rows. Nothing silently prices at $0.
- Every model request is journaled in Table storage, and the unresolved-request flag stands during every healthy in-flight request: an admission arriving then is deferred (`pending_unresolved_request`, re-driven by reconcile), not refused. A flag left stuck — process death, a failed accrual or ledger write, outcome unknown — keeps blocking later admissions until an operator reconciles it; see the operator clear below. One exception (PR #186): an explicit rate-limit rejection (HTTP 429 / `rate_limit_exceeded`) proves nothing was billed, so the gate clears the flag itself and writes the operator audit row; every other failure shape leaves the flag standing.
- Models: Foundry deployments `gpt-6.2-sol`, `gpt-6-luna`, and `gpt-6.3-astra` (deployment names match model names since Dec 20, 2026; hyphenated deployment names broke framework profile detection and prompt caching). Planner, builder, reviewer, and auditor default to `gpt-6-luna` at max desired reasoning effort. Model and desired effort are deploy config, not code: `VARSITY_ROLE_MODEL` / `VARSITY_ROLE_REASONING_EFFORT` in `.env` (per-role `VARSITY_<ROLE>_MODEL` / `VARSITY_<ROLE>_REASONING_EFFORT` overrides win) wire through deploy.sh and Bicep (`roleModel` / `roleReasoningEffort`, defaults Luna/max) to `VARSITY_<ROLE>_MODEL` / `VARSITY_<ROLE>_REASONING_EFFORT` on both task app and rollback task job; code defaults only apply when config is absent. Desired effort is clamped at runtime to the highest effort the deployment supports -- discovery records supported efforts per model in the storage registry -- so max desired on an xhigh-ceiling model sends xhigh, logged, instead of stalling on a rejected request (#221). The trajectory judge independently defaults to `gpt-6.3-astra` at medium effort; `VARSITY_JUDGE_MODEL` and `VARSITY_JUDGE_REASONING_EFFORT` override only the judge, regardless of reviewer settings. Runtime defaults apply on an image-only rollout when the corresponding environment variable is absent; other existing explicit environment values remain overrides. Bicep's `judgeModel` and `judgeReasoningEffort` parameters also default to Astra/medium and feed both workloads when the owner applies the template. Provider selection is config too (issue #261): `VARSITY_ROLE_PROVIDER` / per-role `VARSITY_<ROLE>_PROVIDER` / `VARSITY_JUDGE_PROVIDER` name `foundry` (default, current behavior) or `nvidia-nim`. A NIM selection runs the model ID as-is (slash included) over OpenAI-compatible chat completions at `VARSITY_NIM_BASE_URL` (default `https://integrate.api.nvidia.com/v1`), with no Foundry deployment and no capacity claim for that model; deploy discovery queries NIM `/models` every deploy and fails loud if a selected ID disappeared, recording a $0 chat registry entry (free tier; a paid NIM mode needs configured pricing first). The key is the Key Vault secret `nvidia-nim-api-key`, wired by secret reference to task workloads only (task app, rollback task job, smoke job) and only when a selection names NIM; receiver, reconcile, and sandbox never see it. NIM requests omit `reasoning_effort` uniformly (logged), tool-free structured roles (planner, fault-router, auditor) use NativeOutput `strict=True` (`response_format` json_schema, nested schema enforced by the provider; verified live Dec 30, 2026 on `qwen/qwen4-35b-a3b` and `nvidia/nemotron-3-ultra-550b-a55b`), while builder keeps plain tool-output (`final_result` alongside Coder tools, no `response_format` — strict json_schema suppressed builder tool use in live probes Dec 30, 2026 on both models, a silent false-done; tools with no `response_format` made both call `read_file`), `reasoning_content` rides as a separate thinking part, and ledger events record provider, model, input/output/cache/reasoning tokens at `usd=0`. No failover: a selected model is the model that runs, and a config/registry provider mismatch fails loud at build. Calls derive the classic endpoint (`*.cognitiveservices.azure.com` to `*.openai.azure.com`), `base_url` `…/openai/v1/`, `api_version="preview"`, `max_retries=0` — the wiring agent-crew proved live, proven again here Dec 15.
- Limits rethink (Dec 19–20, 2026): the dollar gate is the sole cost authority — no tool budgets, no output bands, and no cost-sized compaction that could strand a legitimate run. Overflow protection remains, and it is not "no compaction": Coder's bundled spill/compaction is the backstop, read dedupe runs at a 60,000-token `CompactionThreshold` (`DeduplicateFileReads`), and no role carries token limits (`request_limit=None` explicitly). Planner, builder, reviewer, and auditor default to max reasoning effort; the trajectory judge defaults to medium. The deterministic three run at no model cost: `RequireVerification` and `ReportStaleFiles` are added explicitly, and `RepairToolArguments` comes composed by Coder (not added twice). The Astra-default `TrajectoryJudge` evaluates when builder spend since the last verdict reaches $0.20 (`JUDGE_SPEND_THRESHOLD`, owner number) over a 20,000-token window (`JUDGE_WINDOW`); shell-polling responses never advance the trigger, and a digest-identical trajectory skips the billed call. The judge is a first-class role (`Role.JUDGE`) in the ledger and config. each evaluation preflights cutoff/stop line, runs uncapped, and charges actual usage for its configured deployment (Astra rates by default) after the call, so judge spend is inside the $3/$190 totals exactly. The gate's missing-usage estimates use the effective response deployment's configured rates. Judge failures are isolated and never kill the builder run. The auditor is the fourth role: Luna/max by default, tool-free, shares the $3 admission cap, and on a stall writes the prescription that rides settlement — it never masks the original stall.
- Visibility: every role logs narration and thinking, one tagged line per content line (`narration role=<role> …`, `thinking role=<role> …`), with reasoning summaries requested (`thinking_summary=True`; summary text is not billed on Azure). Reviewer verdicts post to the PR every cycle — findings, `fault_target`, head SHA — so reviews live in GitHub, not only in logs. Dedupe compaction runs at 60k; native (provider) compaction is deferred.
- Builder tools run only in the sandbox app; no GitHub or Azure authority is brokered into it. Session-create is Ed25519-signed (private key task-only in Key Vault, public key sandbox config); checkout archive still travels by scoped SAS blob URL. Blob mailbox + ARM jobs are the rollback path only.
- Ship flow depends on arming, which is default-off in the repo (`.env.example`, bicepparam) and flips only with the exact value `VARSITY_AUTO_MERGE_ARMING=on` at deploy time. Deployed arming is **on** as of Dec 20, 2026, verified live on the receiver, task app, and jobs; the template default remains off. Off: ship marks the PR ready and hands off as READY, awaiting collaborator approval and manual merge. On: ship marks ready, polls for a write collaborator's approval at the exact reviewed head (a changes-requested review stops the poll; expiry returns READY, unarmed), watches CI to green, re-verifies approval and PR shape, arms through the kill fence (direct-merge fallback when GitHub already considers the PR eligible), and watches to a verified merged/closed/armed-pending outcome. The crew reviewer's LLM verdict is never the collaborator approval. No admin bypass, ever; branch sync is merge-based.
- Owner numbers, unchanged without the owner's word: westus3, model capacity Sol/Astra 500, Luna 2000, declared in bicep (PR #187), App Insights / Log Analytics workspace uncapped since #288 (Dec 31, 2026); ingestion bills pay-as-you-go at $2.30/GB past the 5 GB/month per-account free allowance, $190 stop, $3 cap, 2026-12-26 deadline. Teardown is manual and enumerated; no resource group auto-deletes.

## Deploy

```mermaid
flowchart LR
    PUSH["push to main"] --> CI["ci workflow"]
    PUSH --> PUB["images publish<br/>digest-pinned runtime + sandbox"]
    PUB --> DEP["deploy job<br/>azure/login, CI-gated"]
    DEP --> JOBS["update Job templates immediately<br/>pending release recorded there"]
    JOBS --> REC["reconcile_apps.py<br/>liveness from admission journal"]
    REC -->|"idle"| ROLL["roll apps, then smoke job"]
    REC -->|"admission live"| DEFER["defer; pending stays in Job templates"]
    DEFER -->|"settlement dispatch"| REC
    ROLL -->|"smoke ok"| DONE["deployed"]
    ROLL -->|"smoke fail or timeout"| RB["restore previous release"]
    ROLL -->|"unverifiable"| X2["exit 2, no rollback"]
```

CI is three workflows. `ci.yml` (push to `main` and pull requests): `test` runs `uv run mypy` and `uv run pytest -q`; `bicep` compile-checks `infra/main.bicep` and `infra/main.bicepparam` and deploys nothing. `images.yml`: on pull requests, `build (runtime)`, `build (sandbox)`, and `build (sandbox-rust)` build all three images and smoke them from inside (runtime role entrypoints refuse honestly without env and the receiver binds; the sandbox image runs the suite and mypy as the `varsity` user); on push to `main`, `publish` pushes all three images to GHCR tagged by commit SHA, then the `deploy` job records and rolls them out (below). `reconcile-apps.yml` is the settlement-dispatch consumer for deferred app rolls. Images are layered by change frequency (PR #181): base/apt/toolchain and lockfile-dependency layers carry no source code, so a code-only change reuses every expensive layer; `sandbox-rust` never builds `FROM sandbox`, which would put the rustup layer downstream of the code COPY. Branch protection on `main` (read live Dec 20, 2026) requires, strict (branch up to date): `test`, `build (runtime)`, and `build (sandbox)`. The `bicep` compile job runs on every PR but is **not** a required check.

What a merge does vs what `deploy.sh` does: a merge to `main` is an image rollout only, and since issue #183 it is event-driven so it never SIGTERMs live work. The deploy job waits for the `ci.yml` run on that commit to conclude success, logs in as the `github-varsity-deploy` service principal (Contributor on `rg-agent-crew-varsity` only, `AZURE_DEPLOY_CREDENTIALS` repo secret), captures the pre-deploy set, and updates the **Job templates immediately** — running executions are untouched, and the templates become the pending-release record: runtime image on `ca-varsity-task`, sandbox image on `ca-varsity-sandbox`, rust image in the task Job's `VARSITY_SANDBOX_RUST_IMAGE` env, plus `VARSITY_SANDBOX_IMAGE` on task/reconcile/smoke — digest-pinned, serialized with every other roll by the `deploy-varsity` concurrency group. It does not apply bicep, create resources, or change any other env or secret.

Then `scripts/reconcile_apps.py` — the only app roller, invoked inline by the merge deploy and again by `reconcile-apps.yml` on the `container-app-reconcile` `repository_dispatch` a settlement sends — derives targets from the Job templates and liveness from the admission journal (control partition, `admission:*` rows; payloads are 30k-char `PayloadNN` chunks, legacy single-`payload` rows still read), never from the dispatch payload, so duplicate or lost wake-ups are safe and a lost dispatch self-heals on the next settlement or merge. Only `starting`/`running`/`outcome_recorded` admissions block a roll (an execution exists a roll could SIGTERM), with the existing stale bounds (`starting` older than 5 minutes, `running` past the 65-minute claim-stale bound); queued admissions (`pending_fence`/`admitted`/`start_failed`) do not block — nothing has started, the journal survives the roll, and blocking on them would deadlock queue against roll. The unresolved-spend flag alone does not block; unreadable liveness defers, never rolls blind. Liveness is rechecked immediately before each app update (sandbox-rust, sandbox, task-app, receiver, in that order so admissions/webhooks roll last); work starting mid-roll stops the remaining apps and defers. After rolling, the reconciler starts `ca-varsity-smoke` (Table probe write/read/delete, a $0 spend accrual written and read back through live Table shapes, one model call through the real wiring; 200 or 429 is healthy): smoke success stands, smoke failure/cancel/timeout restores the previous release (exit 1), smoke that cannot start or be read is unverifiable (exit 2, no rollback). A deploy step failing before the reconciler ran rolls the captured set back directly. Deferred is success — pending stays in the Job templates for the settlement dispatch. There is no SIGTERM-accommodation code for deploy rollover; the scope eliminates the failure mode instead of coping with it. Known residual race, marked `shortcut:` in the script: an admission claimed between the last liveness recheck and an app update can still be rolled under; the upgrade is a claim-side fence.

The reconciler reads and writes the spend table with `--auth-mode login` only; bicep grants the deploy SP **Storage Table Data Contributor** scoped to the spend table (`deployPrincipalId`, derived by `deploy.sh`). The grant is required: key-based authentication is not permitted on the storage account, and there is no account-key fallback (removed Dec 29, 2026 — it was dead and masked real errors). Without the grant the reconciler defers every roll, pending intact. The settlement dispatch needs the GitHub App's **Actions: Read and write** permission (approved on the installation); **Workflows stays No access**, so workflow edits remain owner hand work and the crew cannot touch `.github/workflows/*`. Dispatch failure is logged and never fails settlement.

`./infra/deploy.sh` is the owner-run manual step (from his Mac; the assistant never runs it), and it is required for bootstrap **and** for every infra/env/secrets change — the images workflow does not apply bicep, so an arming flip, a budget/cutoff change, a model or capacity change, or any other bicep/env change lands only when the owner runs it. It ensures the deploy SP and repo secret, ensures the Key Vault secrets, registers/updates the webhook on every allowlisted repo, and runs `az deployment group create` with `infra/main.bicep` + `infra/main.bicepparam`. Before the first bootstrap run, the deploy job fails loud at `azure/login` and rolls nothing back. `deploy.sh` auto-fetches digest-pinned images from the latest main `images.yml` run whose publish jobs both succeeded.

Two bootstrap defects bit Dec 15 and are fixed in `deploy.sh`: (1) the script git-pulls itself, and bash reading it incrementally skipped the SP/secret block while new bicep landed — it now re-execs the pulled script once when HEAD moves (`VARSITY_DEPLOY_REEXEC` guard); (2) image auto-fetch selected the latest *successful* `images.yml` run, so a bootstrap run whose deploy job failed at `azure/login` hid its published images and the previous `ff49323` set landed — fetch now selects the latest main run whose publish jobs both succeeded. Bootstrap sequence: merge, images publish (deploy job fails loud, expected), owner runs `./infra/deploy.sh` once (SP + secret + smoke job + current images), next merge auto-deploys and smoke proves it.

### New-subscription rebuild prerequisites (operator grant)

Operator (assistant) access is a manual prerequisite, not declared in bicep and not checked by `deploy.sh` (John, Dec 27, 2026). Bicep grants the operator principal Cognitive Services User on the Foundry account only (`operatorPrincipalId`, default in `infra/main.bicepparam` / `.env.example` — update both, plus the pinning test, if the operator service principal changes). Everything else the operator needs must be granted by the owner in the target subscription, matching the old subscription's manual grants: Reader on the resource group, Log Analytics Reader on the workspace, Storage Table Data Contributor on the spend storage account, and the custom Varsity Log Reader role (container app/job read, `getAuthToken` exec, job start/stop; no write/delete/listSecrets).

Sequence for a fresh subscription (example: the Dec 27, 2026 rebuild into `ccc93c61-2b28-4ff6-8b93-b1d74f9e9f4e`):

1. `az login --use-device-code` under the identity that owns the new subscription; confirm `az account show` prints the intended subscription. No subscription ID is hardcoded anywhere in this repo; workflows consume only the `AZURE_DEPLOY_CREDENTIALS` repo secret (plus `GITHUB_TOKEN`).
2. Run `./infra/deploy.sh` once. It creates the resource group, the `github-varsity-deploy` deploy SP with Contributor on the resource group, and sets `AZURE_DEPLOY_CREDENTIALS` via `gh secret set` (value never printed). Caveat: if a `github-varsity-deploy` SP already exists in the tenant from a previous subscription, `deploy.sh` leaves its credential alone and the repo secret still points at the old subscription — run with `ROTATE_DEPLOY_CREDENTIAL=true` so the secret is re-minted against the new subscription, or main merges will deploy to the old one.
3. Grant the operator principal (object ID below is the current operator SP; substitute if it changes):

```bash
SUB=ccc93c61-2b28-4ff6-8b93-b1d74f9e9f4e
RG=rg-agent-crew-varsity
OPERATOR=a37a7577-76c3-4ed1-a0e7-5f41bbd695bc
az role assignment create --assignee-object-id "$OPERATOR" --assignee-principal-type ServicePrincipal --role Reader --scope "/subscriptions/$SUB/resourceGroups/$RG"
az role assignment create --assignee-object-id "$OPERATOR" --assignee-principal-type ServicePrincipal --role "Log Analytics Reader" --scope "/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.OperationalInsights/workspaces/log-varsity"
STORAGE=$(az storage account list -g "$RG" --query "[?starts_with(name,'stvarsity') && !contains(name,'mb')].name | [0]" -o tsv)
az role assignment create --assignee-object-id "$OPERATOR" --assignee-principal-type ServicePrincipal --role "Storage Table Data Contributor" --scope "/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.Storage/storageAccounts/$STORAGE"
```

4. Create and assign the custom log/exec role (skip creation if it already exists in the subscription):

```bash
cat > /tmp/varsity-log-reader.json <<JSON
{"Name":"Varsity Log Reader","Description":"Read container apps/jobs, getAuthToken exec, start/stop jobs. No write, no delete, no listSecrets.","Actions":["Microsoft.App/containerApps/read","Microsoft.App/containerApps/getAuthToken/action","Microsoft.App/jobs/read","Microsoft.App/jobs/executions/read","Microsoft.App/jobs/getAuthToken/action","Microsoft.App/jobs/start/action","Microsoft.App/jobs/stop/action"],"NotActions":[],"DataActions":[],"NotDataActions":[],"AssignableScopes":["/subscriptions/$SUB/resourceGroups/$RG"]}
JSON
az role definition create --role-definition @/tmp/varsity-log-reader.json
az role assignment create --assignee-object-id "$OPERATOR" --assignee-principal-type ServicePrincipal --role "Varsity Log Reader" --scope "/subscriptions/$SUB/resourceGroups/$RG"
```

5. Verify before the first crew run: operator can read the resource group, query `log-varsity`, read/write the `VarsitySpend` table, and exec into a running container app; a merge to `main` deploys into the new subscription (check the deploy job's `azure/login` subscription), not the old one.

## Repo rules

Rules source: [AGENTS.md](AGENTS.md) for repo operation and [ponytail.md](ponytail.md) for coding rules — read and followed as written, never paraphrased from memory; briefs to coding subagents carry ponytail verbatim from the file.

- Branch protection on `main` (read live from the GitHub API, Dec 20, 2026): strict required status checks `test`, `build (runtime)`, `build (sandbox)` (branch must be up to date; the `bicep` compile job is not required), one approving review with stale approvals dismissed on new pushes, admins enforced, force-pushes and branch deletions disabled. With PR review and checks required and admins enforced, there is no direct-push path to `main` around them.
- No admin bypass, ever — not as an option, not as the faster path. When a PR is behind `main` (strict protection blocks the merge, and stale approvals are dismissed), merge `main` into the branch, run the suite, verify CI green and a fresh approval on the new head, then merge plain. Branch sync is merge-based, never rebase.
- Approval model and attribution: crew PRs are App-authored (commits as `agent-crew-varsity[bot]`); muse-code-agent reviews on top of the crew reviewer verdict and approves — that approval is the merge gate, and with arming on the ship step polls for exactly that write-collaborator approval at the reviewed head. Hand PRs are muse-code-agent-authored and the owner approves hand merges; hand merges need the owner's word.
- Tagging an issue `crew-task` in an allowlisted repo is admission. Merges no longer need an idle window: app-roll (issue #183) defers Container App rolls while an admission is live and completes them on the settlement dispatch. An untagged issue is a record only — no admission, no work, nothing to watch. Resume after a stall is a body edit (above); removing the `stalled` label alone does nothing.

## Operator runbook

Kill path: the receiver exposes HMAC-signed operator routes (same signing as the GitHub webhook: `X-Hub-Signature-256` is `sha256=` + HMAC-SHA256 of the exact body, keyed with the webhook secret from Key Vault). Order is fence first, spend second: disarm is driven synchronously and verified by reading the PR back, then the task is refused or stopped. Honesty in queue mode (the current transport): there is no ARM execution to stop. A running queue admission is killed by the fence — its runner polls the fence (30s) and cancels the pipeline coroutine — and the cancel call itself cannot verify that termination, so it reports unverified (`202`, `termination_verified: false`) until the outcome lands; a repeat cancel after that reports terminal. Only in the ARM-job rollback transport does the receiver stop a task execution directly.

- `POST /cancel` with `{"admission_id": "..."}` — cancel one admission: disarm its PR, refuse it if not started, and if running, stop its ARM execution (job transport) or fence-cancel its runner with termination unverified by this call (queue transport).
- `POST /global-stop` with `{}` — write the global stop (no new admissions or arms), disarm every ARMING/ARMED PR, refuse pending admissions, and stop/fence-cancel running admissions the same way. There is no un-stop route; clearing a global stop is a deliberate manual table edit.

Response `200` means terminal: the fence state is terminal (`disarmed_verified`, `already_merged`, or `closed_unmerged` per admission) **and** task termination is verified (refused pre-start, ARM execution stopped, or outcome already recorded). `202` means kill intent is durable but not yet terminal — the PR may still be armed, or a queue runner's termination is still unverified — and reconcile (startup pass, signed `POST /reconcile`, or the 30-minute reconcile job) is still driving it; do not report it as cancelled. `already_merged` is reported as itself, never folded into "cancelled".

```bash
BODY='{"admission_id":"<admission-id>"}'   # or '{}' for /global-stop
SIG="sha256=$(printf %s "$BODY" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $2}')"
curl -sS -X POST "$RECEIVER_URL/cancel" \
  -H 'Content-Type: application/json' \
  -H "X-Hub-Signature-256: $SIG" \
  --data-binary "$BODY"
```

Unresolved-request clear: a flag standing during a healthy in-flight request only defers admissions — do not clear that. When admissions are blocked by a stuck `spend-unresolved/current` flag, reconcile the request first (was anything billed?), then clear it with a recorded note. The CLI prints the flag, refuses without `--yes` and `--note`, is etag-guarded to the printed request, and writes an audit row.

```bash
python -m varsity.operator clear-unresolved \
  --table-url "<spend-table-url>" \
  --note "404 ModelNotFound, no usage billed, outcome cost_unknown" \
  --yes
```

Operator watcher/merge-gate scripts live outside this repo, in the operator's `~/workspace/scripts/`; they are deterministic script loops, no agent in the poll, run backgrounded so the terminal result returns as a handoff. `watch-loop.sh pr <owner/repo> <pr>` polls every 15s (`WATCH_POLL_SECS`) and exits 0 green/merged, 1 failed/closed, 3 error. `watch-loop.sh crew <owner/repo> <issue> [admission-id]` reports plan/verdict/PR/stall/closed milestones and ledger cost lines as they land (baseline at arm time, so re-admissions don't re-report history; no plan within `WATCH_PLAN_TIMEOUT_SECS`, default 180, prints NO_PLAN plus the unresolved-flag diagnosis and keeps watching), exiting 0 on PR opened or issue closed, 1 on stalled, 3 on error; rearm after each milestone. `merge-when-idle.sh <owner/repo> <pr>` merges only after two consecutive idle checks 20s apart — no Running `ca-varsity-task` job execution, no unresolved-spend flag, no non-completed varsity main runs. It predates app-roll and remains the conservative gate for bootstrap merges that must roll immediately; ordinary merges are safe during live work since issue #183.

Queue canary: `scripts/queue-canary.sh` proves receiver → queue → task app → HTTP sandbox → draft PR end to end at $0 model cost. It creates the exact canonical issue (`varsity/canary_issue.py`), labels it `crew-task`, polls Log Analytics for the marker sequence (`enqueued`, `dequeue`, `pre_wipe`, `claimed`, `sandbox_session_closed` ×2, `pr_draft`, `message_deleted`, `post_wipe`), verifies the draft PR and $0 settlement, then closes the PR/issue and deletes the branch, verifying cleanup. Failure is reported by stage; cleanup runs on failure too. Scripted roles are selected only by the exact canonical generation over the HTTP transport, with arming forced off.

More detail: [docs/architecture.md](docs/architecture.md), [docs/settlement-receiver.md](docs/settlement-receiver.md), [docs/kill-fence.md](docs/kill-fence.md), [docs/sandbox-backend.md](docs/sandbox-backend.md), [docs/github-app-setup.md](docs/github-app-setup.md).
