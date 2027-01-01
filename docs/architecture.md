# Architecture (current, Jan 1, 2027)

What the code and infra in this repo define. Names below match code and Azure resource names. Live-proven vs mocked-only grading for every Azure surface is in [azure-shape-audit.md](azure-shape-audit.md).

## Components

```mermaid
flowchart TB
    subgraph GH["GitHub"]
        ISS["issue in allowlisted repo, crew-task label"]
        PR["pull request"]
        WH["repo webhook per allowlisted repo, issues events"]
        ACT["Actions: ci + images + reconcile-apps workflows"]
    end
    subgraph ACA["Container Apps environment cae-varsity"]
        RX["ca-varsity-receiver<br/>scale-to-zero, external ingress, HTTP scale<br/>routes by VARSITY_REPO_CONFIGS"]
        TASK["ca-varsity-task-app<br/>scale-to-zero, queue consumer + pipeline, cooldown 300s<br/>planner/builder/reviewer/auditor Luna max"]
        SBX["ca-varsity-sandbox-app<br/>scale-to-zero, FastAPI builder tools, cooldown 300s<br/>one app per toolchain, selected by repo config"]
        SBXR["ca-varsity-sandbox-rust-app<br/>Rust toolchain sandbox, same shape"]
        REC["ca-varsity-reconcile job<br/>schedule, every 30 min"]
        SMK["ca-varsity-smoke job<br/>manual, deploy proof"]
        TASKJOB["ca-varsity-task job<br/>rollback transport, manual"]
        SBXJOB["ca-varsity-sandbox job<br/>rollback transport, manual, no identity or secrets"]
    end
    subgraph AZ["Azure services, same resource group"]
        TBL[("storage account<br/>Table VarsitySpend")]
        QUE[("same storage account<br/>Queue varsity-admissions")]
        MBX[("mailbox storage account<br/>blob container sandbox-mailbox")]
        KV["Key Vault<br/>App PEM, webhook secret, session-signing key"]
        FND["Foundry AIServices + project varsity<br/>declared: Sol, Luna, Astra; live Jan 1, 2027: Luna 250"]
        LOG["Log Analytics log-varsity<br/>no daily cap (removed Dec 31, #287/#288), 30d retention"]
        AINS["App Insights appi-varsity<br/>workspace-based"]
    end
    ISS --> WH --> RX
    RX -->|"enqueue admission"| QUE
    QUE -->|"KEDA wakes, message held"| TASK
    TASK -->|"renew and delete message"| QUE
    REC -->|"re-drive pending admissions"| QUE
    TASK -->|"HTTP RPC, signed session"| SBX
    TASK --> FND
    TASKJOB --> FND
    SMK --> FND
    RX --> TBL
    TASK --> TBL
    REC --> TBL
    SMK --> TBL
    TASKJOB --> TBL
    TASK --> MBX
    TASKJOB --> MBX
    RX --> KV
    TASK --> KV
    REC --> KV
    SMK --> KV
    TASKJOB --> KV
    TASK --> PR
    REC --> PR
    ACT -->|"merge: Job templates immediately<br/>(pending record)"| TASKJOB
    ACT -->|"merge: Job templates immediately"| SBXJOB
    ACT -->|"merge: Job templates immediately"| REC
    ACT -->|"merge: Job templates if present"| SMK
    ACT -->|"reconciler rolls apps only if idle"| RX
    ACT -->|"reconciler rolls apps only if idle"| TASK
    ACT -->|"reconciler rolls apps only if idle"| SBX
    ACT -->|"reconciler rolls apps only if idle"| SBXR
    TASK -->|"settlement repository_dispatch<br/>container-app-reconcile"| ACT
    ACA -->|"container logs"| LOG
    FND -->|"diagnostic logs"| LOG
    AINS -.->|"connection string wired to some workloads, nothing consumes it"| ACA
```

- **Receiver** (`ca-varsity-receiver`): webhook wake only, plus one reconcile pass at startup (`_startup_reconcile` in `varsity/entrypoints.py`) so lost deliveries still admit. No in-process polling loop — the 60s loop was killed in PR #35. Also serves HMAC-signed operator routes `/cancel`, `/global-stop`, `/reconcile`.
- **Reconcile job** (`ca-varsity-reconcile`, 30-minute schedule): garbage collection for the no-wake case — fence reconcile, settlement retry, pending admissions, startup-pull of open `crew-task` issues when the receiver never woke.
- **Task app** (`ca-varsity-task-app`): scale-to-zero (min 0 / max 1, internal ingress, queue-only KEDA scale rule — no HTTP wake; `/wake` answers only on a running replica, operator exec during a queue-held run or after manual scale-up). Deterministic pipeline (`varsity/pipeline.py`, below). One admission identity keys the $3 cap across all roles. The `ca-varsity-task` job remains as rollback (`VARSITY_TASK_TRANSPORT=job`).
- **Sandbox app** (`ca-varsity-sandbox-app`): scale-to-zero FastAPI (`varsity/sandbox_http.py`), builder tools only, isolated; Ed25519-signed session-create, bearer session, WebSocket-streamed shell (no polling loop), keepalive, wipe-verify on close; no identity/secrets, no GitHub or Azure authority brokered in ([spike-3-builder-isolation.md](spike-3-builder-isolation.md), [sandbox-backend.md](sandbox-backend.md)). The `ca-varsity-sandbox` job + blob mailbox remain as rollback (`VARSITY_TRANSPORT=mailbox`).
- **Smoke job** (`ca-varsity-smoke`): deploy proof, started by the app-roll reconciler after a roll; outside task budgets.
- **Rust sandbox app** (`ca-varsity-sandbox-rust-app`): same shape as the sandbox app with the Rust toolchain image; conditional in bicep on `deployRustSandbox` (owner flip with a digest-pinned `rustSandboxImage`, `DEPLOY_RUST_SANDBOX=true` in deploy.sh), deployed live, and rolled by every merge deploy through the reconciler (PR #182). `warni001/drone-swarm` routes to it.
- **Key Vault** holds three secrets, referenced by name in `infra/main.bicep`: the GitHub App private key (`github-app-private-key`), the webhook secret (`github-webhook-secret`, receiver only), and the Ed25519 sandbox session-signing key (`session-signing-key`, task side only — the sandbox app gets only the public key as plain config).

### Azure inventory (as defined in `infra/main.bicep`)

Defaults below are the bicep/bicepparam/deploy.sh defaults; this is the defined shape, not a live read-back. Everything lands in resource group `rg-agent-crew-varsity` in `westus3` (both overridable in deploy.sh; bicep takes `location` from the resource group, and the parameter file defaults it to westus3). Names with a suffix derive it from `uniqueString(resourceGroup().id)`.

| Resource | Defined shape |
|---|---|
| Container Apps environment | `cae-varsity`; container logs to the Log Analytics workspace |
| Receiver app | `ca-varsity-receiver`, external ingress on 8080, min 0 / max 1 replicas, HTTP scale rule at 100 concurrent requests, no explicit cooldown in bicep, 0.5 vCPU / 1 GiB, receiver managed identity |
| Task app | `ca-varsity-task-app`, internal ingress, min 0 / max 1, cooldown 300s, KEDA azure-queue rule only (queueLength 1, pollingInterval 30s, no HTTP rule), 0.5 vCPU / 1 GiB, task managed identity |
| Sandbox app | `ca-varsity-sandbox-app`, internal ingress, min 0 / max 1, cooldown 300s, HTTP scale rule at 1 concurrent request, 2 vCPU / 4 GiB, no identity, no secrets, session public key as plain config |
| Rust sandbox app | `ca-varsity-sandbox-rust-app`, conditional on `deployRustSandbox` (default false in bicep; owner flips via deploy.sh `DEPLOY_RUST_SANDBOX=true` with digest-pinned `rustSandboxImage`), same scale/ingress/identity shape as the sandbox app, Rust toolchain image |
| Jobs | `ca-varsity-reconcile` (schedule `*/30 * * * *`, 600s replica timeout), `ca-varsity-smoke` (manual, 600s), rollback `ca-varsity-task` (manual, task identity/secrets) and `ca-varsity-sandbox` (manual, 2 vCPU / 4 GiB, no identity/secrets/env); all replicaRetryLimit 0 |
| Foundry | AIServices account `foundry-varsity-<suffix>` (S0) plus project `varsity`; bicep/bicepparam declare GlobalStandard deployments `gpt-6.2-sol`, `gpt-6-luna`, `gpt-6.3-astra` at capacity Sol/Astra 500, Luna 2000 (PR #187; thousands of TPM; per-model env override `VARSITY_<MODEL>_CAPACITY`), each individually toggleable in bicep, diagnostic logs (Audit, RequestResponse, AzureOpenAIRequestUsage) to the workspace. Declared is not live: live readback Jan 1, 2027 on the Dec 27, 2026 subscription found `gpt-6-luna` at capacity 250 (the subscription's GlobalStandard Luna quota is 250) plus `gpt-5.4-mini` (200), `Kimi-K3-1-Pro` (100) and `deepseek-v4.1-flash-1017` (20); no Sol or Astra deployment exists on this account. The Dec 20, 2026 readback that matched the declared inventory was the previous subscription |
| Spend storage | Storage account `stvarsity<suffix>` (Standard_LRS, Hot, shared-key access off) holding Table `VarsitySpend` and Queue `varsity-admissions` |
| Mailbox storage | Separate account `stvarsitymb<suffix>` (Standard_LRS, shared-key access off) holding private blob container `sandbox-mailbox`, kept apart so account-scope blob rights for SAS minting never reach the spend account |
| Key Vault | `kv-varsity-<suffix>`, standard SKU, RBAC authorization, purge protection; bicep references three existing secrets — `github-app-private-key`, `github-webhook-secret`, `session-signing-key` — and creates none of them; deploy.sh ensures all three |
| Identities and grants | User-assigned `id-varsity-receiver` and `id-varsity-task`; secret-scoped Key Vault access, table/queue data roles, Foundry access for the task identity, and a narrow custom job-operator role (read/start/stop one job, no delete, no listSecrets) for receiver-to-task and task-to-sandbox/self |
| Log Analytics | `log-varsity`, PerGB2018, 30-day retention; the 0.1 GB/day cap was removed Dec 31 (#287/#288). Ingestion is unmonitored; usage beyond the 5 GB/month free tier is billed at $2.30/GB. Receives container logs from the environment and Foundry diagnostic logs |
| App Insights | `appi-varsity`, workspace-based on `log-varsity`; its connection string is wired as `APPLICATIONINSIGHTS_CONNECTION_STRING` (secretRef) into the receiver, task app, and task/reconcile/smoke jobs via shared env — and nothing in `varsity/` reads it. Logging is stdout only (`varsity/logsetup.py`); App Insights currently collects nothing from the code |

### Queue consumer

The receiver enqueues only `{admission_id, generation, start_attempt}` (`varsity/task_queue.py`); the task app reads the admission from the journal. Admissions are serialized: the consumer runs one admission at a time (max 1 replica, queue-length-1 KEDA rule, crew-slot claim in the journal; the execution claim is slot-bound -- admission CAS and slot-row rewrite commit in one transaction, so a slot stolen while an execution was slow to claim makes that claim fail instead of double-running), and queued admissions wait as durable journal state (`pending_fence`/`admitted`/`start_failed`) until claimed. Journal payloads are stored as 30k-char `PayloadNN` chunks and read back joined (`varsity/control.py`); legacy single-`payload` rows still read. The consumer wipe-verifies its work roots before claiming and after the run, and holds the message for the whole run so KEDA counting visible + invisible messages keeps exactly one replica up: visibility timeout 600s, renewed every 240s, consumer poll 30s when idle. The message is deleted only on a terminal disposition — `settled` or `settlement_pending` (settlement journaled, reconcile drives any pending effects), `cancelled`, `refused`, or a claim-lost/already-terminal delivery (`duplicate_execution`, `already_settled`, `unknown_admission`, `generation_mismatch`); any other outcome leaves it for redelivery/reconcile, and renewal is stopped and awaited before the delete so the pop receipt cannot rotate under it. While the pipeline runs, a fence monitor polls durable cancellation every 30s (`_CANCELLATION_POLL_SECONDS` in `varsity/admission.py`) and cancels the pipeline coroutine on an operator cancel, on top of the pipeline's own fence checks before each stage; a fence-cancelled run settles as a `refused` outcome with recorded-subtotal cost, reported as disposition `cancelled` once settled.

### Pipeline

Fixed order, no router (`varsity/pipeline.py`): budget/fence admission → plan → sandbox build → explicit-stage commit → sync base → independent test gate in a fresh sandbox → push + draft PR → review pinned to the reviewed head → bounded fault routing → ship. The independent gate runs the repository's configured test command in a fresh sandbox; its default is `uv run pytest -q -n auto` (`pytest -n auto`, parallel workers). The draft PR is opened only after the test gate passes for that head, and review happens against that draft at the exact head. Repair is bounded at `MAX_CYCLES = 2` — the initial attempt plus one repair, no round 3: a test-gate failure, a reviewer rejection (routed by `fault_target` to plan or build), or builder-repairable ship blockers (CI red, merge conflict) each send the PR back to draft and run one more cycle; a second failure stalls. Builder claims are never evidence: git decides changed paths, the pipeline reruns the suite, and ship requires the tested tree to be the reviewed tree. On a stall, the auditor role gets the deterministic evidence and may return a typed prescription (test, plan, or implementation) recorded on the outcome and settlement comment; it never masks the stall and may return null. Any stall with a workspace — builder/test-gate stalls, stage exceptions (planner, builder, reviewer, ship-adjacent second stalls), and budget refusals — pushes the workspace tree as a WIP commit to `stall/<issue>-<admission-short>` and records the branch link, failing exception, builder report, and test-gate tail in the settlement comment; a builder exception exports the sandbox tree into the workspace before the session closes so the wipe cannot destroy it, and evidence-capture or auditor failures are findings, never masks for the original stall. Stall branches are inspection only, never merged, and are deleted when the issue closes.

Ship marks the PR ready, then splits on `VARSITY_AUTO_MERGE_ARMING`. Off (the bicep/bicepparam default; deployed arming is on as of Dec 20, 2026, verified live on the receiver, task app, and jobs): delivery is a collaborator-approval/manual-merge handoff, outcome `ready` — not armed, not merged, issue left open. On: ship arms auto-merge through the kill fence immediately after mark-ready (issue #302, PR #307 — arming while approval is still outstanding, because GitHub refuses to arm a PR that is already CLEAN), with a direct-merge fallback, pinned to the head and only after re-verification, when GitHub rejects the arm because the PR is already eligible. The approval poll and CI watch then run as disarm guards, not gates: a write collaborator's approval must land at the exact reviewed head (an outstanding changes-requested from a write collaborator is a terminal blocker, not something to wait out; the reviewer LLM's verdict is never this approval) and CI must reach green at that head, or the fence disarms. Pending approval/CI when the watch bound expires disarms and reports `ready`; armed but merge not yet verified is `armed`; only a re-read merged PR is `merged`.

### Harness capability stack and limits

The dollar gate is the sole cost authority (`varsity/agents.py`, `varsity/gate.py`): $3 per admission shared across roles, $190 total stop, hard deadline — no token proxies, tool budgets, output bands, or cost-sized compaction that can strand a legitimate run mid-flight and waste everything already spent on it. No role carries token limits (`request_limit=None` explicitly, so no request-count cap either); planner, builder, reviewer, and auditor use max reasoning effort by default. Tooling never enforces spending; the dollar gate alone does. The former output-cap values survive only as missing-usage estimate sizing (`MISSING_USAGE_OUTPUT_BOUND`), never sent to the model.

Every role carries the spend-gate capability. The builder additionally carries, in `build_builder_agent`:

- No budget-reporting capability: the gate enforces silently (removed Dec 25, 2026); roles do not think about budget, the deterministic gate does.
- The trajectory judge was removed Dec 31, 2026 (issue #280, PR #286): the role, its config, and its spend trigger are gone from the code. `Role.JUDGE` survives only as a legacy ledger enum so spend rows written before the removal keep parsing; no run uses it.
- Builder repository reads: `tree` lists the workspace paths in one call, and `read_files` reads multiple files in one call; use these bulk-read tools for discovery and multi-file reads. `read_file` remains for a single file or a range.
- Deterministic, no model cost: `RequireVerification`, `ReportStaleFiles`, and `RepairToolArguments` (already composed by `Coder`, pinned by test, not added twice).
- Overflow/repetition backstops, not cost limits: `DeduplicateFileReads` past a 60,000-token compaction threshold (exact-repeat reads only; shell `cat` bypasses it, a named gap), `DetectLoops` nudges inside `Coder`, and `Coder`'s bundled spill/compaction — compaction exists as the overflow backstop; it is not sized to cost.
- Narration/thinking: every role logs model text and thinking parts, one tagged line per content line (`narration role=<role> …`, `thinking role=<role> …`); reasoning summaries are requested (`thinking_summary=True`, summary text unbilled on Azure). Reviewer verdicts post to the PR each cycle (findings, `fault_target`, head SHA).
- Observability: `ReportContextUsage` with context-usage logging, and `WarnOnCacheBusts` (warn off). `Coder` also composes `RepoContext` and `WrapUpAtLimits`; sub-agents are off, autonomy max, and its workspace is only ever the remote sandbox.

## Admission and spend state

Outcome status (`TaskStatus` in `varsity/models.py`) and settlement disposition are separate axes: `ready`/`armed`/`merged`/`already_merged`/`closed_unmerged`/`stalled`/`refused` is what the pipeline concluded, while `settled` vs `settlement_pending` is whether settlement's GitHub effects are verified yet. `cancelled` is a disposition, not a status — its outcome is `refused`.

```mermaid
stateDiagram-v2
    state "Deferred, unresolved flag" as Deferred
    state "READY, ready not armed" as READY
    state "ARMED, armed merge unverified" as ARMED
    state "MERGED, merge verified" as MERGED
    state "already_merged" as AlreadyMerged
    state "closed_unmerged" as ClosedUnmerged
    state "settlement_pending" as SettlementPending
    [*] --> Admitted: webhook or reconcile pull
    Admitted --> Refused: deadline, total stop, global stop, or cancel
    Admitted --> Deferred: unresolved flag standing, not refused
    Deferred --> Admitted: flag clears, reconcile re-drives
    Admitted --> Running: queue message, KEDA wake
    Running --> READY: ship handoff or approval and CI pending
    Running --> ARMED: fence-armed, merge not yet verified
    Running --> MERGED: merged PR verified on re-read
    Running --> AlreadyMerged: cancel raced the arm, already merged
    Running --> ClosedUnmerged: PR closed without merging
    Running --> Stalled: stage failure or second stall, stalled label
    Running --> Cancelled: fence monitor cancels pipeline
    Running --> SettlementPending: outcome journaled, effects pending
    SettlementPending --> Settled: reconcile retry verifies effects
    Stalled --> Admitted: body edit only, receiver clears stalled label
```

Money rules: $3 admission cap, $190 stop line, hard deadline 2027-01-26T20:34:00Z (`VARSITY_CUTOFF_AT`, the current subscription's credit expiry), bound with money; missing usage on a priced deployment charges a labeled estimate and keeps the work, so a reported cost is the recorded total including any labeled estimates, not an exact figure; unknown deployment fails closed. Where an unresolved request may have billed without a ledger entry, cost is reported unknown with the recorded subtotal labeled as a subtotal. Spend counters live in Table `VarsitySpend`; Azure Table returns INT64 columns as `EntityProperty`, unwrapped by `entity_int()` in `varsity/store.py` (the Dec 15 build-stage stall; regression-tested past Int32).

An unresolved model request writes the `spend-unresolved/current` flag. An explicit rate-limit rejection (HTTP 429 / `rate_limit_exceeded`, PR #186) is the one failure shape that proves nothing was billed: the gate clears the flag itself and writes the operator audit row. Every other failure leaves the flag standing. The flag is a record, not a block (owner D4, Dec 28, 2026): admissions and later requests proceed with it standing, logged as unreconciled accounting; missing usage still charges a labeled estimate, and an ambiguous failure surfaces as `cost_unknown` in the outcome. A stuck flag is cleared by `python -m varsity.operator clear-unresolved` (`--yes` + `--note` required, etag-guarded, audit row written in the same transaction); clearing reconciles the record, it does not resurrect the run that left the flag. Malformed spend-ledger rows (missing/non-string payload, invalid JSON, invalid schema) are counted and logged with their RowKey, never raised: the count threads through the cost report into the outcome, and settlement labels the total a floor when it is nonzero.

Model wiring (`varsity/agents.py`, `infra/main.bicep`): planner, builder, reviewer, and auditor default to `gpt-6-luna` at max desired reasoning effort, and actuals remain charged for the deployment and usage recorded by each call. Model and desired effort are deploy config: `VARSITY_ROLE_MODEL` / `VARSITY_ROLE_REASONING_EFFORT` in `.env` (per-role overrides win) wire through deploy.sh's allowlist and Bicep's `roleModel` / `roleReasoningEffort` parameters (defaults Luna/max) to `VARSITY_<ROLE>_MODEL` / `VARSITY_<ROLE>_REASONING_EFFORT` on both the task app and rollback task job; code defaults apply only when config is absent. Desired effort is not sent blindly: discovery records each deployment's supported reasoning efforts in the storage registry (Foundry publishes no effort capability, verified live Dec 30, 2026, so discovery derives the set from the installed pydantic-ai OpenAI profile, conservatively for models the profile does not know), deploy resolution backfills entries predating the field, and runtime clamps desired to the highest supported effort at or below it, logging the clamp; unknown capability or no supported effort at or below desired fails loud at agent build (#221). An explicit planner environment value already present on a workload still wins after an image-only rollout until it is removed; the rollout changes images, not environment. Environment values override code defaults. An image-only rollout uses code defaults wherever those variables are unset, while a retained explicit environment value remains in effect until changed or removed. Deployment names match model names (`gpt-6.2-sol`, `gpt-6-luna`, `gpt-6.3-astra`) since the Dec 20, 2026 rename; the earlier hyphenated deployment names (`gpt-6-2-sol`, `gpt-6-3-astra`) broke Pydantic AI Azure profile detection, silently disabling prompt-cache breakpoints, reasoning support, and stable-instructions handling for Sol. `_classic_endpoint()` derives `*.openai.azure.com` from the Foundry `*.cognitiveservices.azure.com` endpoint; client uses `base_url` `…/openai/v1/`, `api_version="preview"`, `max_retries=0`. Proven live Dec 15: planner call $0.050744 recorded.

## Sandbox HTTP RPC (current; mailbox is rollback)

```mermaid
sequenceDiagram
    participant T as ca-varsity-task-app
    participant S as ca-varsity-sandbox-app
    T->>S: POST /sessions (Ed25519-signed, checkout archive inline, sha256 in signature)
    S->>S: release expired session, wipe-verify, extract checkout, 409 if busy
    T->>S: POST /sessions/{id}/rpc (bearer session token; includes tree/read_many)
    T->>S: POST /sessions/{id}/shell
    T->>S: WebSocket /sessions/{id}/shell/{shell_id}/stream (output + controls; result frame completes)
    T->>S: one-shot GET shell status only to recover if stream breaks
    T->>S: keepalive every 60s
    T->>S: DELETE /sessions/{id} (kill shells, wipe-verify, release)
```

Shell output and control use the WebSocket stream; the shell does not use a polling loop. The status GET is a one-shot recovery fetch if the stream breaks. The builder-session shell fence keeps full-suite pytest in the independent test gate and allows targeted tests. When `env -S`'s split-string grammar cannot be modeled safely (for example, escapes, comments, or option-like split strings), the fence refuses an invocation whose possible interpretation is the full suite rather than guessing that it is targeted.

Session TTL is 3,600s from creation (`SESSION_TTL_SECONDS` in `varsity/sandbox_http.py`), fixed, not sliding: the 60s keepalive proves liveness (three consecutive failures latch the transport unavailable) but does not extend the TTL. Past the TTL, RPC/keepalive/shell calls get 410; cleanup is not on a timer — an expired session is released by an explicit DELETE (accepted even when expired) or by the next session-create, which terminates, joins, and wipe-verifies the stale session before reusing the workspace, and refuses with 503 rather than reuse it if that cleanup fails. Session close is fail-closed: shutdown is atomic with shell process registration, and the workspace is released only after every shell thread has actually stopped — otherwise close returns 503 and the session stays busy. HTTP canary (builder tool steps over RPC + shell, draft PR, cleanup) green live Dec 16; exec proven into the sandbox app. Design: [scale-to-zero-apps-design.md](scale-to-zero-apps-design.md).

## CI, deploy, and rollback

Three workflows:

- **`ci.yml`** (pull requests and push to main) — job `test` (uv sync, `uv run mypy`, `uv run pytest -q`) and job `bicep` (compile gate: `az bicep build` on `infra/main.bicep` and `az bicep build-params` on `infra/main.bicepparam`, output discarded).
- **`images.yml`** — on pull requests, job `build` matrix-builds the `runtime`, `sandbox`, and `sandbox-rust` Docker targets and runs each image from inside (default-entrypoint refusal, plus in-image suite/mypy and tool checks); read-only token, no push, no secrets. On push to main, job `publish` pushes all three images to GHCR tagged by commit SHA only (never `:latest`) and job `deploy` (below) records and rolls them out. Images are layered by change frequency (PR #181): base/apt/toolchain layers and lockfile-dependency layers carry no source code — ranked base < apt/toolchain < lockfile deps < config/docs < source, most volatile last — so a code-only change reuses every expensive layer in all three targets. `sandbox-rust` never builds `FROM sandbox`; that put the rustup layer downstream of the code COPY and reinstalled the toolchain on every code change.
- **`reconcile-apps.yml`** — `repository_dispatch` type `container-app-reconcile` only. The settlement dispatch is a wake-up, not state; the workflow runs the same reconciler as the merge deploy, serialized in the same `deploy-varsity` concurrency group.

Required checks under branch protection are `test`, `build (runtime)`, and `build (sandbox)`, with strict up-to-date branches; the `bicep` compile job and `build (sandbox-rust)` are **not** required checks, so a bicep break does not block a merge. It does block the deploy: the deploy job waits for the whole `ci.yml` run for the commit to conclude success, bicep job included, and deploys nothing on red or missing CI.

A merge to main therefore deploys images and only images — event-driven since issue #183, so a merge never rolls a Container App under live work and never SIGTERMs an admission. It changes no bicep, env, secrets, or role assignments. Those belong to the owner-run `./infra/deploy.sh` (Mac only, assistant never runs it): resource group, the `github-varsity-deploy` deploy service principal (Contributor on the resource group only) and its `AZURE_DEPLOY_CREDENTIALS` repo secret, the three Key Vault secrets, the bicep deployment itself (which is what creates the smoke job and the scale-to-zero apps), repo webhook registration, and the deploy SP's Storage Table Data Contributor grant on the spend table (bicep, below). Until deploy.sh has run once, the deploy job fails loud at `azure/login`, nothing rolled back.

```mermaid
sequenceDiagram
    participant M as merge to main
    participant CI as ci workflow
    participant IMG as images workflow
    participant AZ as Azure (deploy SP)
    participant REC as reconcile_apps.py
    participant SMK as ca-varsity-smoke
    M->>CI: test job (mypy, pytest) and bicep compile job
    M->>IMG: publish runtime, sandbox, sandbox-rust to GHCR, SHA-tagged
    IMG->>CI: wait for ci success on same commit, bicep job included
    IMG->>AZ: azure/login (AZURE_DEPLOY_CREDENTIALS)
    IMG->>AZ: capture previous set (rollback_watch.py --capture-previous)
    IMG->>AZ: update Job templates immediately (pending record)
    IMG->>REC: reconcile (inline)
    REC->>AZ: read pending targets from Job templates
    REC->>AZ: read admission journal liveness
    alt admission live (starting/running/outcome_recorded)
        REC-->>IMG: DEFERRED, exit 0, pending stays in Job templates
        Note over IMG,REC: settlement repository_dispatch re-runs the reconciler
    else idle
        REC->>AZ: roll sandbox-rust, sandbox, task-app, receiver
        REC->>SMK: start smoke execution
        alt smoke succeeds
            REC-->>IMG: deployed, exit 0
        else smoke fails, cancelled, or times out
            REC->>AZ: restore previous release, exit 1
        else smoke cannot start or be read
            REC-->>IMG: unverifiable, exit 2, no rollback
        end
    end
```

Deploy mechanics worth knowing: updates are digest-pinned (`image@sha256:...` resolved from the SHA tags). The pre-deploy set is captured before anything moves (receiver revision plus every workload image and sandbox/rust env the updates touch, `scripts/rollback_watch.py --capture-previous`); a deploy step failing after capture but before the reconciler ran restores that captured set directly, and a reconciler that ran owns its own smoke/rollback outcome. Job templates update immediately — running executions are untouched — and are the pending-release record: runtime image on `ca-varsity-task`, sandbox image on `ca-varsity-sandbox`, rust image in the task Job's `VARSITY_SANDBOX_RUST_IMAGE` env, `VARSITY_SANDBOX_IMAGE` on task/reconcile/smoke. The smoke Job update is optional-if-present (explicit ResourceNotFound warns and skips; any other read error fails the step).

`scripts/reconcile_apps.py` is the only app roller. It derives targets from the Job templates and liveness from the admission journal (control partition, `admission:*` rows, `PayloadNN` chunks reassembled; legacy single-`payload` rows still read), never from a dispatch payload, so duplicate or lost wake-ups are safe: a lost dispatch self-heals on the next settlement or merge, and no polling process exists. Only `starting`/`running`/`outcome_recorded` block a roll — an execution exists a roll could SIGTERM — except `starting` older than 5 minutes and `running` past the 65-minute claim-stale bound, the same bounds admission uses to presume a start/claim dead. Queued statuses (`pending_fence`/`admitted`/`start_failed`) do not block: nothing has started, the journal survives the roll and the new consumer drives them, and counting queued work as live deadlocks the queue against the roll. The unresolved-spend flag alone does not block, and unreadable liveness defers — never roll blind. Liveness is rechecked immediately before each app update, in sandbox-rust, sandbox, task-app, receiver order (admissions and webhooks roll last); work starting mid-roll stops the remaining apps and defers. Each update is read-back-verified; the receiver rolls by new revision suffix, the task app also gets `VARSITY_SANDBOX_IMAGE` set to the sandbox target. After rolling, the reconciler starts `ca-varsity-smoke` and polls up to 600s: success stands (exit 0), failure/cancel/timeout restores the previous release — apps and Jobs derived from the previous app images, receiver by reactivating its previous revision — and exits 1, and cannot-start/cannot-read is unverifiable, exit 2, no rollback. Already-current is a no-op. There is no SIGTERM-accommodation code for deploy rollover; the scope eliminates the failure mode. Residual race, marked `shortcut:` in the script: an admission claimed between the last liveness recheck and an app update can still be rolled under; upgrade to a claim-side fence if that race ever bites.

Table access is `--auth-mode login` only. Bicep grants the deploy SP **Storage Table Data Contributor** scoped to the spend table only (`deployPrincipalId`, derived by `deploy.sh`); the grant is required, not an optimization: key-based authentication is not permitted on the storage account, and the dead account-key fallback was removed Dec 29, 2026 after it masked a real manifest-write failure. Without the grant every roll defers with pending intact — safe, but stuck.

The settlement dispatch (`container-app-reconcile`, event type only, existing GitHub App installation-token path) is sent best-effort after durable settlement, for both the queue and rollback-Job task paths; failure is logged (`repository_dispatch` stage) and never fails settlement. It requires the GitHub App's **Actions: Read and write** permission, approved on the installation ([github-app-setup.md](github-app-setup.md)). **Workflows stays No access** — Actions write does not let the crew edit `.github/workflows/*`; workflow changes are owner hand work.

`deploy.sh` auto-fetches digest-pinned images from the latest main `images.yml` run whose publish jobs both succeeded — not merely the latest successful run, since a bootstrap run's deploy-job failure concludes the run failure and would hide its published images (Dec 15). It also re-execs itself once if its self-pull moves HEAD, because bash reads a running script incrementally and a mid-run replacement skipped the SP/secret block that same bootstrap. First-bootstrap order: merge, publish (deploy fails loud), owner `deploy.sh` once (twice on a true first bootstrap, while the vault and its secrets come into existence), next merge auto-deploys with smoke proof.

Approval and merge model: arming default-off in template (deployed on), manual merge, no admin bypass, branch sync merge-based. Crew PRs reviewed on top of the crew reviewer verdict, approved by muse-code-agent; hand PRs authored by muse-code-agent, approved by the owner. With arming on, ship arms at mark-ready and the approval poll and CI watch run as disarm guards (issue #302); with arming off it hands off at `ready` instead. The repo's `delete_branch_on_merge` is on (verified Jan 1, 2027): merged PRs shed their head branches automatically; branches from unmerged closures and `stall/*` evidence branches are swept by hand.

## Multi-repo

The allowlist is central config: `VARSITY_REPO_CONFIGS`, a JSON env mapping `owner/repo` to `{test_command, sandbox_app}`, authoritative when set; unset means this repo only. Repo keys must be `owner/repo` and sandbox names valid DNS labels, both validated at load — malformed config fails loud at startup, never after admission. Each admission snapshots its repo config; the receiver routes by repo, reconcile sweeps every configured repo, the pipeline runs the repo's test command, and sandbox HTTP routing (`route_sandbox_app`) swaps the first DNS label to the configured sandbox app. One sandbox app per toolchain: the Rust sandbox app (`ca-varsity-sandbox-rust-app`, cargo registry/std pre-warmed in its image) is live and `warni001/drone-swarm` routes to it with a cargo check/clippy/test command. Tree archives in both directions skip generated dirs — `.venv`, `__pycache__`, `.mypy_cache`, `.pytest_cache`, `.pydantic-ai-harness`, `target`, `node_modules`, `dist` (PR #180) — absence on import is not a deletion, and a tracked file under one of those names is archive-excluded too. No in-repo config file — repo-controlled test commands are a trust-boundary hole; onboarding is an operator act (allowlist entry via `deploy.sh`, repo webhook, GitHub App installed, branch protection, an approver who is not the PR author — owner approval suffices; muse-code-agent collaborator is our optional arrangement). Onboarded: `warni001/agent-crew-varsity`, `warni001/crowsglass` (cross-repo proof Dec 24, 2026), `warni001/drone-swarm`. Present-tense visibility: [CrowsGlass](https://github.com/warni001/crowsglass), separate repo — live stream costing, Log Analytics for history only.

## Status

As of Dec 26, 2026: Dec 25–26 batch landed — export skip dirs (PR #180), docker layering by change frequency (PR #181), Rust sandbox app deployed with every merge (PR #182), 429 auto-clear of the unresolved flag (PR #186), app-roll event-driven deploy (issue #183, PR #189: Job-template pending record, reconciler, settlement dispatch; no SIGTERM accommodation). Luna capacity 2000 live and declared in bicep (PR #187, merged Dec 26 during a live crowsglass admission; reconciler deferred naming the admission, apps rolled to the merge commit after settlement, smoke succeeded — app-roll deferral and dispatch roll both proven live; the settlement dispatch itself was fired manually that once because the settling admission ran pre-roll code). Earlier, Dec 25, 2026: multi-repo live (above), judge on the $0.20 spend trigger, narration/thinking logging all roles, reviewer verdicts posted to PRs, dedupe compaction at 60k (native deferred). Earlier state, Dec 20, 2026, the deployed wiring had queue task transport and HTTP sandbox transport (`infra/main.bicepparam` defaults, job/mailbox retained as rollback), Luna builder, reviewer, and trajectory judge with Sol planner/auditor. Issue #143 moved the auditor code default to Luna/max and set the judge default to Astra/medium; issue #145 moves the planner code default to Luna/max. This is a code-default change, not a live environment read-back: image-only rollout uses the new default only when the corresponding environment variables are absent. Any explicit planner environment setting on an existing workload continues to override until the owner removes it; Bicep stock configuration declares no planner variables. Bicep supplies configurable judge model and effort settings to both the task app and rollback task job when the owner applies the template. The deterministic capability stack and charged judge, approval-poll ship with arming default-off in template and deployed on Dec 20, 2026 (verified live), and estimate-instead-of-kill for missing usage remain unchanged. [Issue #33](https://github.com/warni001/agent-crew-varsity/issues/33), the first organic task, settled stalled after seven attempts Dec 15 (recorded cost $1.2924502) and was hand-merged/closed with no crew resume. Scale-to-zero queue+HTTP transport cut over Dec 15–16, HTTP canary green. Owner numbers: westus3, capacity Sol/Astra 500, Luna 2000 declared (PR #187), 0.1 GB/day log cap, $190 stop, $3 cap, 2026-12-26 deadline; teardown manual/enumerated, no resource-group auto-delete.

As of Jan 1, 2027: the system was rebuilt Dec 27, 2026 on a new subscription/tenant (suffix `44xi4kak`, $200 credits to Jan 26, 2027, 20:34 UTC, converted to pay-as-you-go). The model process was rebuilt Dec 30 (discovery, storage registry, catalog matching, effort clamp; PRs #233/#237/#238/#239) and all settings moved out of code into config (issues #240–#248). The NVIDIA NIM provider landed Dec 30 (issue #261) and roles briefly ran on it at $0; on Dec 31 the gpt-6-luna quota appeared on the new subscription, all four roles flipped to `foundry/gpt-6-luna`, and they remain there. The trajectory judge was killed Dec 31 (issue #280, PR #286); the reviewer returns a typed verdict (PR #296). Streaming is provider-gated: all roles stream on Foundry, NIM stays non-streamed (PR #292's reversal stands for NIM). The Log Analytics daily cap was removed Dec 31 (#287/#288). Speed work Jan 1: the test gate defaults to `pytest -q -n auto` (#309), the sandbox shell is WebSocket-streamed with `tree`/`read_files` bulk reads surfaced as builder tools (#311, #315), and the sandbox fence refuses `env -S` strings it cannot model (#318). The NIM base URL requires https for non-loopback hosts (#300, PR #301). A timed benchmark run (#321) settled in 12m30s at $0.02093066 with mechanism overhead in the read/search phase measured in milliseconds. The repo carries zero open PRs at the Jan 1 sweep; stale branches were swept the same day.

Rust (Dec 25–26, 2026): `sandbox-rust` image target (rustup stable + clippy/rustfmt, registry/std pre-warm) publishes beside `sandbox`; bicep `rustSandboxApp` (`ca-varsity-sandbox-rust-app`) is conditional on `deployRustSandbox` (default false; owner flips with a digest-pinned `rustSandboxImage` via deploy.sh `DEPLOY_RUST_SANDBOX=true`), deployed live, and rolled by every merge through the reconciler (PR #182). `warni001/drone-swarm` is onboarded against it. Owner numbers still open: cargo build CPU/memory (mirrors Python 2 vCPU/4 GiB for now), per-repo dependency pre-warm.

## Rebuild on fresh credits

This rebuild path was exercised Dec 27, 2026: the current subscription's credits expire Jan 26, 2027, 20:34 UTC (`VARSITY_CUTOFF_AT`, the in-code hard deadline) with a hard stop. Nothing in the running system is hand-built outside declaration: bicep + code + CI rebuild it on a fresh subscription/credits. Declaration inventory:

- `infra/main.bicep` + `infra/main.bicepparam`: every Azure resource above — Container Apps environment, receiver/task/sandbox/rust-sandbox apps, reconcile/smoke/rollback jobs, Foundry account/project/model deployments with capacities, spend + mailbox storage, Key Vault references, managed identities and role grants, Log Analytics/App Insights. Per-run values come from environment variables with declared defaults (region westus3, capacities, $190 budget, cutoff, transports, arming off by default); Log Analytics has no daily ingestion cap (removed Dec 31, #287/#288), and usage beyond its 5 GB/month free tier is billed at $2.30/GB and is unmonitored. A value changed only live is reset by the next deploy run unless exported.
- `infra/deploy.sh` (owner-run, Mac): resource group, deploy SP + `AZURE_DEPLOY_CREDENTIALS` repo secret, Key Vault secret values (GitHub App PEM from `VARSITY_GITHUB_APP_PEM_FILE`, webhook secret, session-signing key), bicep deployment, repo webhooks on every allowlisted repo, deploy-principal derivation for the bicep Storage Table Data Contributor grant on the spend table, digest-pinned image auto-fetch from successful images runs on main. Prereqs: `az login` on the intended subscription, `gh` authenticated, bicep CLI, openssl.
- GitHub side: the GitHub App ([github-app-setup.md](github-app-setup.md) — Contents/Pull requests/Issues/Actions read-write, Metadata read-only, **Workflows No access**, Actions permission update approved on the installation), App installed on every allowlisted repo, branch protection on `main` (strict required `test`, `build (runtime)`, `build (sandbox)`; one approving review, stale dismissal, admins enforced), an approver who is not the PR author (owner approval suffices; muse-code-agent as write collaborator is our optional arrangement), GHCR packages public (no registry credentials wired).
- Images: `images.yml` publish on push to main (runtime/sandbox/sandbox-rust, SHA-tagged, digest-pinned at deploy). First-bootstrap order: merge (publish succeeds, deploy fails loud at `azure/login`), owner `deploy.sh` (twice on a true first bootstrap), next merge auto-deploys and smoke proves it. Set a new `VARSITY_CUTOFF_AT` / `VARSITY_BUDGET_USD` only on the owner's word — both are owner numbers. Note the declared Luna capacity (2000, PR #187) exceeds the current subscription's GlobalStandard Luna quota (250); the live deployment runs at 250.
- Not rebuilt by declaration: Table contents (spend counters, journal, ledger, fence) start empty on a fresh spend account — the $190 counter's carryover is recorded state, not template; Key Vault secret values are owner-supplied; teardown of the old subscription is manual and enumerated (soft-deleted Cognitive Services hold names 48h, purge per-location; a purge-protected Key Vault is recovered, not purged).

## Operator watcher scripts (outside this repo)

Deterministic script loops in the operator's `~/workspace/scripts/`, no agent in the poll, run backgrounded so the terminal result returns as a handoff; milestones are exits, never a log file to tail. `watch-loop.sh pr <owner/repo> <pr>`: 15s poll (`WATCH_POLL_SECS`), exit 0 green/merged, 1 failed/closed, 3 error. `watch-loop.sh crew <owner/repo> <issue> [admission-id]`: plan/verdict/PR/stall/closed milestones plus ledger cost lines, baseline at arm time so re-admissions don't re-report history, NO_PLAN + unresolved-flag diagnosis after `WATCH_PLAN_TIMEOUT_SECS` (default 180) while keeping watch; exit 0 PR opened or issue closed, 1 stalled, 3 error; rearm after each milestone. `merge-when-idle.sh <owner/repo> <pr>`: merges only after two consecutive idle checks 20s apart (no Running `ca-varsity-task` execution, no unresolved flag, no non-completed varsity main runs) — the pre-app-roll gate, still used for bootstrap merges that must roll immediately; ordinary merges are safe during live work since issue #183.
