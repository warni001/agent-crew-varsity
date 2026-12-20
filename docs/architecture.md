# Architecture (current, Dec 16, 2026)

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
        TASK["ca-varsity-task-app<br/>scale-to-zero, queue consumer + pipeline"]
        SBX["ca-varsity-sandbox-app<br/>scale-to-zero, FastAPI builder tools"]
        REC["ca-varsity-reconcile<br/>VARSITY_TASK_MODE=reconcile, every 30 min"]
        SMK["ca-varsity-smoke<br/>VARSITY_TASK_MODE=smoke, manual"]
    end
    subgraph AZ["Azure services"]
        TBL[("Table VarsitySpend<br/>spend, journal, fence, ledger")]
        BLOB[("Queue varsity-admissions<br/>task wake + scale-in signal")]
        KV["Key Vault<br/>App PEM, webhook secret"]
        FND["Foundry AIServices<br/>gpt-6.2-sol, gpt-6.3-astra"]
        LOG["App Insights / Log Analytics<br/>0.1 GB/day cap"]
    end
    ISS --> WH --> RX
    RX -->|"enqueue admission"| BLOB
    BLOB -->|"KEDA wakes, message held"| TASK
    TASK -->|"HTTP RPC, signed session"| SBX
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
- **Task app** (`ca-varsity-task-app`): scale-to-zero (min 0 / max 1, internal ingress, queue-only KEDA scale rule — no HTTP wake; `/wake` answers only on a running replica, operator exec during a queue-held run or after manual scale-up). Deterministic pipeline (`varsity/pipeline.py`) — planner, builder, reviewer, fault-target routing, branch sync before test gate and review, settlement. One admission identity keys the $3 cap across all roles. The `ca-varsity-task` job remains as rollback (`VARSITY_TASK_TRANSPORT=job`).
- **Sandbox app** (`ca-varsity-sandbox-app`): scale-to-zero FastAPI (`varsity/sandbox_http.py`), builder tools only, isolated; Ed25519-signed session-create, bearer session, async shell start/poll, keepalive, wipe-verify on close; no identity/secrets, no GitHub or Azure authority brokered in ([spike-3-builder-isolation.md](spike-3-builder-isolation.md), [sandbox-backend.md](sandbox-backend.md)). The `ca-varsity-sandbox` job + blob mailbox remain as rollback (`VARSITY_TRANSPORT=mailbox`).
- **Smoke job** (`ca-varsity-smoke`): deploy proof, started by the rollback watch; outside task budgets.

## Admission and spend state

```mermaid
stateDiagram-v2
    [*] --> Admitted: webhook or reconcile pull
    Admitted --> Refused: cap, deadline, global stop, or unresolved flag
    Admitted --> Running: queue message, KEDA wake
    Running --> SettledPR: PR opened, exact cost posted
    Running --> Stalled: stage failure, stalled label, exact cost
    Running --> Unresolved: model request outcome unknown
    Unresolved --> Blocked: admissions refused
    Blocked --> Admitted: operator clear-unresolved with note
    Stalled --> Admitted: remove stalled label AND edit issue body
```

Money rules: $3 admission cap, $190 stop line, hard deadline 2026-12-26, bound with money (no `max_tokens` cap), missing usage on a priced deployment charges a labeled estimate and keeps the work; unknown deployment fails closed. Spend counters live in Table `VarsitySpend`; Azure Table returns INT64 columns as `EntityProperty`, unwrapped by `entity_int()` in `varsity/store.py` (the Dec 15 build-stage stall; regression-tested past Int32). An unresolved model request writes the `spend-unresolved/current` flag and blocks later admissions until reconciled and cleared via `python -m varsity.operator clear-unresolved` (`--yes` + `--note` required, etag-guarded, audit row written).

Model wiring (`varsity/agents.py`): deployment names match model names (`gpt-6.2-sol`, `gpt-6.3-astra`) since the Dec 20, 2026 rename; the earlier hyphenated deployment names (`gpt-6-2-sol`, `gpt-6-3-astra`) broke Pydantic AI Azure profile detection, silently disabling prompt-cache breakpoints, reasoning support, and stable-instructions handling for Sol. `_classic_endpoint()` derives `*.openai.azure.com` from the Foundry `*.cognitiveservices.azure.com` endpoint; client uses `base_url` `…/openai/v1/`, `api_version="preview"`, `max_retries=0`. Proven live Dec 15: planner call $0.050744 exact.

## Sandbox HTTP RPC (current; mailbox is rollback)

```mermaid
sequenceDiagram
    participant T as ca-varsity-task-app
    participant S as ca-varsity-sandbox-app
    T->>S: POST /sessions (Ed25519-signed, checkout SAS URL)
    S->>S: wipe-verify, extract checkout, 409 if busy
    T->>S: POST /sessions/{id}/rpc (bearer session token)
    T->>S: POST /sessions/{id}/shell, poll result
    T->>S: keepalive every 60s
    T->>S: DELETE /sessions/{id} (kill shells, wipe-verify, release)
```

Session close is fail-closed: shutdown is atomic with shell process registration, and the workspace is released only after every shell thread has actually stopped — otherwise close returns 503 and the session stays busy. HTTP canary (builder tool steps over RPC + shell, draft PR, cleanup) green live Dec 16; exec proven into the sandbox app. Design: [scale-to-zero-apps-design.md](scale-to-zero-apps-design.md).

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
    IMG->>AZ: update receiver + task/sandbox apps + reconcile/smoke jobs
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

[Issue #33](https://github.com/warni001/agent-crew-varsity/issues/33), the first organic task, settled stalled after seven attempts Dec 15 (exact cost $1.2924502) and was hand-merged/closed with no crew resume. Scale-to-zero queue+HTTP transport cut over Dec 15–16, HTTP canary green. Next: a small scoped crew task on the new transport, stage visibility proven live. Owner numbers: westus3, capacity 500 each, 0.1 GB/day log cap, $190 stop, $3 cap, 2026-12-26 deadline; teardown manual/enumerated, no resource-group auto-delete.
