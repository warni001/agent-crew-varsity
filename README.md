# agent-crew-varsity

Restart of [agent-crew](https://github.com/warni001/agent-crew) on Pydantic AI + Pydantic AI Harness: deterministic pipeline, typed planner/builder/reviewer agents, ported cost discipline. An issue tagged `crew-task` is admitted, worked in Azure Container Apps, and settled as a PR — or an honest stall with exact cost.

Design history: [FEATURE-MAP.md](FEATURE-MAP.md). Current architecture, diagrams, and runbook: [docs/architecture.md](docs/architecture.md). Azure surfaces proven live vs mocked-only: [docs/azure-shape-audit.md](docs/azure-shape-audit.md).

## Status (Dec 15, 2026)

Built, deployed, not yet trusted to run unattended. Phase 0/1 cost gate and Phase 2 pipeline merged; Astra-review fix waves 1–4 plus mediums merged; infra live in `rg-agent-crew-varsity` (westus3), receiver answering, repo webhook active (issues only). Deploy machine merged Dec 15 (auto-deploy + rollback watch + smoke job + operator clear + Azure shape fix); its first full end-to-end proof is the next merge to `main` after the owner's bootstrap `deploy.sh` run.

First organic task, [issue #33](https://github.com/warni001/agent-crew-varsity/issues/33), stalled twice on infra shapes, not crew work: attempt 1 hit a 404 from the wrong Foundry endpoint form (cost unknown, unresolved-request flag blocked later admissions); attempt 2 proved provider fidelity live — planner $0.050744 exact, `cost_unknown: false` — then the build stage died reading Azure Table INT64 values (`EntityProperty`, fixed since). It resumes after the deploy machine is proven. A win is one tag, one run, one merge, no human touches; that has not happened yet.

## Architecture

```mermaid
flowchart LR
    GH["GitHub issue<br/>crew-task label"] -->|"webhook, issues events"| RX["ca-varsity-receiver<br/>admission, dedup, kill routes"]
    RX -->|"ARM job start"| TASK["ca-varsity-task<br/>planner / builder / reviewer"]
    TASK -->|"tool RPC via blob mailbox"| SBX["ca-varsity-sandbox<br/>builder tools, no GH/Azure authority"]
    TASK -->|"model calls"| FND["Azure Foundry<br/>gpt-6-2-sol / gpt-6-2-astra"]
    TASK --> TBL[("Azure Table VarsitySpend<br/>spend, journal, fence, ledger")]
    RX --> TBL
    REC["ca-varsity-reconcile<br/>every 30 min, garbage collection"] --> TBL
    TASK -->|"PR"| GH
    SMK["ca-varsity-smoke<br/>deploy proof"] --> FND
    SMK --> TBL
```

The receiver wakes on webhook and runs one reconcile pass at startup. There is no in-process polling loop; the 30-minute scheduled reconcile job is garbage collection for the no-wake case (lost delivery, receiver scaled to zero, pending disarm).

## How a task flows

```mermaid
sequenceDiagram
    participant O as Owner
    participant GH as GitHub
    participant RX as ca-varsity-receiver
    participant T as ca-varsity-task
    participant S as ca-varsity-sandbox
    O->>GH: tag issue crew-task
    GH->>RX: webhook (HMAC verified, delivery deduped)
    RX->>RX: admission checks (caps, deadline, unresolved flag)
    RX->>T: start job execution
    T->>T: planner (typed Plan)
    T->>S: builder tools via blob mailbox
    S-->>T: tool results
    T->>T: sync main, test gate, reviewer verdict
    T->>GH: open PR, settle issue with exact cost
    Note over GH: manual merge; arming default-off
```

Resume after a stall takes both steps: remove the `stalled` label **and** edit the issue body (the edit is what re-queues; label removal alone does not).

## Money and safety

- $3 admission cap across all roles under one admission identity; $190 stop line against the $200 trial credit; hard deadline 2026-12-26 (credits expire ~15:30 EST). Spend is bounded with money, not a `max_tokens` cap. Missing usage fails closed.
- Every model request is journaled in Table storage. An unresolved request (outcome unknown) blocks later admissions until an operator reconciles it — see the operator clear below. Nothing silently prices at $0.
- Models: Foundry deployments `gpt-6-2-sol` / `gpt-6-2-astra` (hyphenated deployment names; dotted model names `gpt-6.2-sol`). Calls derive the classic endpoint (`*.cognitiveservices.azure.com` to `*.openai.azure.com`), `base_url` `…/openai/v1/`, `api_version="preview"`, `max_retries=0` — the wiring agent-crew proved live, proven again here Dec 15.
- Builder tools run only in the sandbox job; no GitHub or Azure authority is brokered into it. The blob mailbox uses user-delegation SAS, which is mocked-only and unproven live — the first sandbox start is its test ([docs/azure-shape-audit.md](docs/azure-shape-audit.md)).
- Arming is default-off (`VARSITY_AUTO_MERGE_ARMING=on` at deploy time to change it); merges are manual. No admin bypass, ever; branch sync is merge-based. Crew PRs are reviewed on top of the crew reviewer verdict and approved by muse-code-agent; hand PRs are authored by muse-code-agent and approved by the owner.
- Owner numbers, unchanged without the owner's word: westus3, model capacity 500 each, App Insights / Log Analytics cap 0.1 GB/day, $190 stop, $3 cap, 2026-12-26 deadline. Teardown is manual and enumerated; no resource group auto-deletes.

## Deploy

```mermaid
flowchart LR
    PUSH["push to main"] --> CI["ci workflow"]
    PUSH --> PUB["images publish<br/>digest-pinned runtime + sandbox"]
    PUB --> DEP["deploy job<br/>azure/login, CI-gated"]
    DEP --> UPD["update receiver + task / sandbox /<br/>reconcile / smoke jobs"]
    UPD --> WATCH["rollback watch<br/>starts ca-varsity-smoke"]
    WATCH -->|"smoke ok"| DONE["deployed"]
    WATCH -->|"smoke fail or timeout"| RB["roll back, deactivate<br/>new revision"]
    WATCH -->|"unverifiable"| X2["exit 2, no rollback"]
```

A push to `main` deploys itself: CI-gated, serialized, digest-pinned. The deploy job logs in as the `github-varsity-deploy` service principal (Contributor on `rg-agent-crew-varsity` only, `AZURE_DEPLOY_CREDENTIALS` repo secret), updates the receiver and all jobs including the `VARSITY_SANDBOX_IMAGE` env, then the rollback watch starts `ca-varsity-smoke`: Table probe write/read/delete, a $0 spend accrual written and read back through live Table shapes, and one model call through the real wiring (200 or 429 is healthy). Smoke failure or timeout rolls back and deactivates the new revision; an unverifiable result exits 2 without rolling back. Smoke runs outside task budgets and writes no issue/PR state.

Bootstrap is the one manual step: the owner runs `./infra/deploy.sh` once from his Mac (the assistant never runs it) to create the deploy SP, set the repo secret, and create the smoke job. Before that run, the deploy job fails loud at `azure/login` and rolls nothing back. `deploy.sh` auto-fetches digest-pinned images from the latest main `images.yml` run whose publish jobs both succeeded.

Two bootstrap defects bit Dec 15 and are fixed in `deploy.sh`: (1) the script git-pulls itself, and bash reading it incrementally skipped the SP/secret block while new bicep landed — it now re-execs the pulled script once when HEAD moves (`VARSITY_DEPLOY_REEXEC` guard); (2) image auto-fetch selected the latest *successful* `images.yml` run, so a bootstrap run whose deploy job failed at `azure/login` hid its published images and the previous `ff49323` set landed — fetch now selects the latest main run whose publish jobs both succeeded. Bootstrap sequence: merge, images publish (deploy job fails loud, expected), owner runs `./infra/deploy.sh` once (SP + secret + smoke job + current images), next merge auto-deploys and smoke proves it.

## Operator runbook

Kill path: the receiver exposes HMAC-signed operator routes (same signing as the GitHub webhook: `X-Hub-Signature-256` is `sha256=` + HMAC-SHA256 of the exact body, keyed with the webhook secret from Key Vault). Disarm is driven synchronously and verified by reading the PR back; the task execution is then stopped.

- `POST /cancel` with `{"admission_id": "..."}` — cancel one admission: disarm its PR, refuse it if not started, stop its task execution if running.
- `POST /global-stop` with `{}` — write the global stop (no new admissions or arms), disarm every ARMING/ARMED PR, refuse pending admissions, stop running task executions. There is no un-stop route; clearing a global stop is a deliberate manual table edit.

Response `200` means terminal (`disarmed_verified`, `already_merged`, or `closed_unmerged` per admission). `202` means kill intent is durable but not yet terminal — the PR may still be armed and reconcile (startup pass, signed `POST /reconcile`, or the 30-minute reconcile job) is still driving it; do not report it as cancelled. `already_merged` is reported as itself, never folded into "cancelled".

```bash
BODY='{"admission_id":"<admission-id>"}'   # or '{}' for /global-stop
SIG="sha256=$(printf %s "$BODY" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $2}')"
curl -sS -X POST "$RECEIVER_URL/cancel" \
  -H 'Content-Type: application/json' \
  -H "X-Hub-Signature-256: $SIG" \
  --data-binary "$BODY"
```

Unresolved-request clear: when admissions are blocked by a stuck `spend-unresolved/current` flag, reconcile the request first (was anything billed?), then clear it with a recorded note. The CLI prints the flag, refuses without `--yes` and `--note`, is etag-guarded to the printed request, and writes an audit row.

```bash
python -m varsity.operator clear-unresolved \
  --table-url "<spend-table-url>" \
  --note "404 ModelNotFound, no usage billed, outcome cost_unknown" \
  --yes
```

More detail: [docs/architecture.md](docs/architecture.md), [docs/settlement-receiver.md](docs/settlement-receiver.md), [docs/kill-fence.md](docs/kill-fence.md), [docs/sandbox-backend.md](docs/sandbox-backend.md), [docs/github-app-setup.md](docs/github-app-setup.md).
