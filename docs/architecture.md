# Architecture (current, Dec 15, 2026)

What is actually built and deployed, as opposed to [FEATURE-MAP.md](../FEATURE-MAP.md), which is the design history. Names below match code and Azure resource names. Live-proven vs mocked-only grading for every Azure surface is in [azure-shape-audit.md](azure-shape-audit.md).

## Components

```mermaid
flowchart TB
    subgraph GH["GitHub"]
        ISS["issue, crew-task label"]
        PR["pull request"]
        WH["repo webhook, issues events"]
        ACT["Actions: ci + images workflows"]
    end
    subgraph ACA["Azure Container Apps, rg-agent-crew-varsity, westus3"]
        RX["ca-varsity-receiver<br/>varsity/entrypoints.py receiver_main"]
        TASK["ca-varsity-task<br/>VARSITY_TASK_MODE unset: pipeline"]
        SBX["ca-varsity-sandbox<br/>sandbox_main, builder tools"]
        REC["ca-varsity-reconcile<br/>VARSITY_TASK_MODE=reconcile, every 30 min"]
        SMK["ca-varsity-smoke<br/>VARSITY_TASK_MODE=smoke, manual"]
    end
    subgraph AZ["Azure services"]
        TBL[("Table VarsitySpend<br/>spend, journal, fence, ledger")]
        BLOB[("Blob mailbox<br/>sandbox tool RPC")]
        KV["Key Vault<br/>App PEM, webhook secret"]
        FND["Foundry AIServices<br/>gpt-6-2-sol, gpt-6-2-astra"]
        LOG["App Insights / Log Analytics<br/>0.1 GB/day cap"]
    end
    ISS --> WH --> RX
    RX -->|"ARM job start"| TASK
    TASK -->|"request/response blobs"| BLOB
    SBX --> BLOB
    TASK --> FND
    SMK --> FND
    RX --> TBL
    TASK --> TBL
    REC --> TBL
    SMK --> TBL
    RX --> KV
    TASK --> KV
    TASK --> PR
    ACT -->|"deploy job updates"| RX
    ACT -->|"deploy job updates"| TASK
    ACA --> LOG
```

- **Receiver** (`ca-varsity-receiver`): webhook wake only, plus one reconcile pass at startup (`_startup_reconcile` in `varsity/entrypoints.py`) so lost deliveries still admit. No in-process polling loop — the 60s loop was killed in PR #35. Also serves HMAC-signed operator routes `/cancel`, `/global-stop`, `/reconcile`.
- **Reconcile job** (`ca-varsity-reconcile`, 30-minute schedule): garbage collection for the no-wake case — fence reconcile, settlement retry, pending admissions, startup-pull of open `crew-task` issues when the receiver never woke.
- **Task job** (`ca-varsity-task`): deterministic pipeline (`varsity/pipeline.py`) — planner, builder, reviewer, fault-target routing, branch sync before test gate and review, settlement. One admission identity keys the $3 cap across all roles.
- **Sandbox job** (`ca-varsity-sandbox`): builder tools only, isolated; no GitHub or Azure authority brokered in ([spike-3-builder-isolation.md](spike-3-builder-isolation.md), [sandbox-backend.md](sandbox-backend.md)).
- **Smoke job** (`ca-varsity-smoke`): deploy proof, started by the rollback watch; outside task budgets.

## Admission and spend state

```mermaid
stateDiagram-v2
    [*] --> Admitted: webhook or reconcile pull
    Admitted --> Refused: cap, deadline, global stop, or unresolved flag
    Admitted --> Running: ARM job start
    Running --> SettledPR: PR opened, exact cost posted
    Running --> Stalled: stage failure, stalled label, exact cost
    Running --> Unresolved: model request outcome unknown
    Unresolved --> Blocked: admissions refused
    Blocked --> Admitted: operator clear-unresolved with note
    Stalled --> Admitted: remove stalled label AND edit issue body
```

Money rules: $3 admission cap, $190 stop line, hard deadline 2026-12-26, bound with money (no `max_tokens` cap), missing usage fails closed. Spend counters live in Table `VarsitySpend`; Azure Table returns INT64 columns as `EntityProperty`, unwrapped by `entity_int()` in `varsity/store.py` (the Dec 15 build-stage stall; regression-tested past Int32). An unresolved model request writes the `spend-unresolved/current` flag and blocks later admissions until reconciled and cleared via `python -m varsity.operator clear-unresolved` (`--yes` + `--note` required, etag-guarded, audit row written).

Model wiring (`varsity/agents.py`): deployment names are hyphenated (`gpt-6-2-sol`, `gpt-6-2-astra`), model names dotted (`gpt-6.2-sol`). `_classic_endpoint()` derives `*.openai.azure.com` from the Foundry `*.cognitiveservices.azure.com` endpoint; client uses `base_url` `…/openai/v1/`, `api_version="preview"`, `max_retries=0`. Proven live Dec 15: planner call $0.050744 exact.

## Sandbox mailbox

```mermaid
sequenceDiagram
    participant T as ca-varsity-task
    participant B as Blob mailbox
    participant S as ca-varsity-sandbox
    T->>B: write tool request blob (request id)
    T->>S: start sandbox execution with SAS-scoped access
    S->>B: poll, read request
    S->>S: run builder tool in isolated workspace
    S->>B: write response blob
    T->>B: read response, delete mailbox on finally paths
```

Honesty note: the mailbox SAS is user-delegation based and mocked-only — agent-crew proved account-key SAS live, delegation has no live proof anywhere yet. First sandbox start is its test. See the watch list in [azure-shape-audit.md](azure-shape-audit.md).

## Deploy and rollback

```mermaid
sequenceDiagram
    participant M as push to main
    participant CI as ci workflow
    participant IMG as images workflow
    participant AZ as Azure (deploy SP)
    participant SMK as ca-varsity-smoke
    M->>CI: test, build runtime, build sandbox, bicep
    M->>IMG: publish digest-pinned runtime + sandbox
    IMG->>CI: wait for CI success on same commit
    IMG->>AZ: azure/login (AZURE_DEPLOY_CREDENTIALS)
    IMG->>AZ: record last good revision
    IMG->>AZ: update receiver + task/sandbox/reconcile/smoke jobs
    IMG->>SMK: rollback watch starts smoke
    SMK->>SMK: Table probe, $0 accrual read-back, one model call
    alt smoke succeeds (200 or 429)
        IMG->>IMG: deployed, report revision
    else smoke fails or times out
        IMG->>AZ: roll back, deactivate new revision, exit 1
    else unverifiable
        IMG->>IMG: exit 2, no rollback
    end
```

Bootstrap: one owner-run `./infra/deploy.sh` (Mac only, assistant never runs it) creates the `github-varsity-deploy` SP (Contributor on the resource group only), sets `AZURE_DEPLOY_CREDENTIALS`, and creates `ca-varsity-smoke`. Before that, the deploy job fails loud at `azure/login`, nothing rolled back. `deploy.sh` auto-fetches digest-pinned images from the latest main `images.yml` run whose publish jobs both succeeded — not merely the latest successful run, since a bootstrap run's deploy-job failure concludes the run failure and would hide its published images (Dec 15). It also re-execs itself once if its self-pull moves HEAD, because bash reads a running script incrementally and a mid-run replacement skipped the SP/secret block that same bootstrap. Sequence: merge, publish (deploy fails loud), owner `deploy.sh` once, next merge auto-deploys with smoke proof.

Approval and merge model: arming default-off, manual merge, no admin bypass, branch sync merge-based. Crew PRs reviewed on top of the crew reviewer verdict, approved by muse-code-agent; hand PRs authored by muse-code-agent, approved by the owner.

## Status and next thing

[Issue #33](https://github.com/warni001/agent-crew-varsity/issues/33) is the first organic task: attempt 1 endpoint 404 (unresolved flag), attempt 2 planner proven then `EntityProperty` shape stall. Next, in order: prove the deploy machine end to end on the next main merge, then resume #33 (remove `stalled` + edit body). Owner numbers: westus3, capacity 500 each, 0.1 GB/day log cap, $190 stop, $3 cap, 2026-12-26 deadline; teardown manual/enumerated, no resource-group auto-delete.
