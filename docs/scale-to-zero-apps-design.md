# Scale-to-zero Container Apps for task + sandbox — design

> **Historical record.** Design as written Dec 15, 2026, implemented and cut over; the outcome table below records what landed. Current state: [architecture.md](architecture.md). Do not read this file as present tense.

Status (Dec 20, 2026): **design written Dec 15, 2026; implemented
and cut over.** The body below is the design as written (against
`main` at `4b7c2be`, after the owner chose to design both apps,
not sandbox-only, so Muse can `az containerapp exec` in and be
the roles for testing) and stays as history — where it says
"design only / proposed / today", read the outcome table here
for current reality. Current-state docs:
docs/sandbox-backend.md, docs/settlement-receiver.md.

## Implemented outcome (Dec 20, 2026)

| Design item | Outcome in code/infra |
|---|---|
| Task wake/handoff (§3.1, §4, §5.1) | Implemented: receiver enqueues `{admission_id, generation, start_attempt}` to `varsity-admissions`; KEDA `azure-queue` rule (pollingInterval 30s, queueLength 1) wakes the internal-ingress task app (min 0 / max 1, cooldown 300s, 0.5 CPU / 1 GiB); message held (visibility 600s, renewed every 240s) for the whole run, deleted after settlement is journaled. Admission stays `STARTING` until the consumer CAS-claims it. |
| Task HTTP scale rule (§11 #6) | **Not implemented, deliberately:** no HTTP rule on the task app, so unauthenticated `/healthz`/`/wake` cannot hold the privileged task awake; the queue message is the sole wake/scale-in signal. |
| Sandbox HTTP session/RPC (§3.2, §5.1, §6) | Implemented: internal-ingress FastAPI sandbox app (min 0 / max 1, cooldown 300s, HTTP `concurrentRequests 1`), Ed25519-signed session-create (300s signature expiry, 180s client timeout), bearer RPC (120s timeout), async shell start/poll (2s poll, 1800s shell cap), keepalive every 60s (3 failures latch unavailable), absolute session TTL 3600s, checkout still via single-blob SAS. No identity, no secrets, public key only. |
| Sandbox sizing (§11 #14) | **Changed:** 2 vCPU / 4 GiB, not the proposed carried 0.5 / 1 GiB — strict mypy peaks ~1.25 GiB RSS (measured Dec 16) and 1 GiB OOM-killed it. Task app stayed 0.5 / 1 GiB. |
| Isolation (§6) | Implemented: one session/admission at a time, wipe-and-verify before claim/session reuse, refuse on doubt; test gate runs in a separate fresh sandbox session. |
| Migration (§12) | Phases 1–3 done: both apps landed alongside the jobs behind flags, and the flags now default to the apps (`VARSITY_TASK_TRANSPORT=queue`, `VARSITY_TRANSPORT=http` in `infra/main.bicepparam`/`infra/deploy.sh`). Phase 4 not done: task/sandbox jobs and blob-mailbox RPC remain deployed in code/infra as the rollback transport; retiring them still needs its own owner word per resource. |
| Termination grace (§11 #20) | Still not set in bicep (platform default unverified); the queue consumer's SIGTERM path journals a claim-conditional stall within a 20s stop grace in code. |
| Money/deadline numbers (§11 #33–34) | Unchanged: $3 admission cap, $190 stop, 2026-12-26 cutoff, capacity 500 each, westus3, 0.1 GB/day log cap. |

Current shape this replaces, per `infra/main.bicep` and
`docs/architecture.md`: receiver is already a scale-to-zero Container
App (`minReplicas 0`, `maxReplicas 1`, HTTP rule
`concurrentRequests 100`, external ingress, 0.5 CPU / 1Gi). Task and
sandbox are manual Container Apps Jobs (`replicaRetryLimit 0`; task
`replicaTimeout 86400`, sandbox `replicaTimeout 3600`; both
0.5 CPU / 1Gi, parallelism 1). Reconcile (30-minute schedule) and smoke
(manual) are also jobs. The pipeline (`varsity/pipeline.py`) runs
planner → builder (sandbox tools over a blob mailbox) → reviewer, with
auditor on stalls, under a 59-minute per-task limit
(`_TASK_TIMEOUT_SECONDS = 59 * 60`), a 1800-second test-gate timeout,
the $3 admission cap, the $190 stop, and the 2026-12-26 cutoff. Those
money and deadline numbers are owner numbers already; this design does
not change them and does not re-approve them.

Ponytail frame: stop at the first rung that fully works. The receiver
already proves the app pattern in this repo; the old crew
(`agent-crew`) proves the same receiver-app + task-job + sandbox-job
split. This design reuses the journal, the CAS admission claim, the
kill fence, settlement, the sandbox worker, and the canary. It adds
exactly the machinery jobs gave us for free and apps do not: a wake
signal, scale-in protection, per-task isolation on a warm replica, and
an async shell. Anything beyond that is building for later and is
named as rejected where it comes up.

## 1. What exec buys, and what it does not

- Jobs have no exec. Microsoft Q&A states Container Apps Jobs don't
  support exec/SSH into the running container [jobs-no-exec]. Apps do:
  `az containerapp exec` opens a console in a named revision / replica
  / container [container-console].
- Exec needs a **running replica**. An app scaled to zero has nothing
  to connect to until something wakes it. "Exec in whenever" therefore
  means "exec in while a run is live, or wake it first" — the wake
  path in §4 is part of the design, not a detail.
- Exec is gated by `microsoft.app/containerapps/getauthtoken/action`,
  the developer-API token for log stream, exec, and port forward
  [permissions-compute]. It is a shell inside the workload. On the
  sandbox app (no identity, no secrets, §7) that shell is comparatively
  harmless. On the task app it sits next to the GitHub App PEM secret
  reference, the managed-identity endpoint, and the spend-table
  identity. That asymmetry is the main security cost of doing both
  apps, and §7/§8 price it honestly.
- The canary already drives the real builder agent through all 12 tool
  steps live, with no model spend. Exec's unique value is the failure
  nobody scripted, in the actual environment at the actual moment.
  This design is justified only if that is the bottleneck; it is not
  a general upgrade to the lifecycle, which jobs handle better.

## 2. Architecture

Receiver, reconcile, and smoke do not change. Task and sandbox become
internal-ingress apps in the same environment. Internal ingress means
the app FQDN is reachable only from other apps in the same environment
[ingress]; neither app is exposed to the public internet, and neither
may be added as a target in an environment HTTP route configuration,
which would re-expose it [rule-based-routing].

> **Diagram status (Dec 20, 2026): superseded in detail, shape
> implemented.** Node corrections vs `infra/main.bicep`: the apps
> are `ca-varsity-task-app` / `ca-varsity-sandbox-app` (the
> `ca-varsity-task` / `ca-varsity-sandbox` names are the rollback
> jobs, still deployed and not shown); Foundry also carries
> `gpt-6-luna` (reviewer) alongside Sol/Astra, capacity 500
> each; the queue and session-signing key are no longer NEW;
> the blob mailbox carries the checkout archive in HTTP mode
> but full tool RPC on the mailbox/job rollback; sandbox is
> 2 vCPU / 4 GiB; App Insights connection string is wired into
> env but consumed by nothing (Log Analytics 0.1 GB/day cap is
> the ingestion bound). Current-state diagrams live in the
> living docs; this one stays as design history.

```mermaid
flowchart TB
    subgraph GH["GitHub"]
        ISS["issue, crew-task label"]
        PR["pull request"]
        WH["repo webhook, issues events"]
    end
    subgraph ACA["Azure Container Apps, rg-agent-crew-varsity, westus3"]
        RX["ca-varsity-receiver (app, unchanged)<br/>external ingress, min 0 / max 1"]
        TASK["ca-varsity-task (app, was job)<br/>internal ingress, min 0 / max 1<br/>planner / builder-driver / reviewer / auditor"]
        SBX["ca-varsity-sandbox (app, was job)<br/>internal ingress, min 0 / max 1<br/>builder tools, NO identity, NO secrets"]
        REC["ca-varsity-reconcile (job, unchanged)<br/>every 30 min"]
        SMK["ca-varsity-smoke (job, unchanged)"]
    end
    subgraph AZ["Azure services"]
        TBL[("Table VarsitySpend<br/>spend, journal, fence, ledger")]
        Q[("Queue varsity-admissions<br/>NEW: wake + scale-in signal")]
        BLOB[("Blob mailbox<br/>checkout archive only, see §6")]
        KV["Key Vault<br/>App PEM, webhook secret,<br/>session-signing private key (NEW)"]
        FND["Foundry AIServices<br/>gpt-6.2-sol, gpt-6.3-astra"]
        LOG["App Insights / Log Analytics<br/>0.1 GB/day cap"]
    end
    MUSE["Muse (operator)<br/>az containerapp exec"]
    ISS --> WH --> RX
    RX -->|"enqueue admission_id"| Q
    Q -->|"KEDA azure-queue scaler wakes"| TASK
    TASK -->|"signed session create, RPC, keepalive"| SBX
    TASK -->|"checkout archive via SAS"| BLOB
    SBX --> BLOB
    TASK --> FND
    RX --> TBL
    TASK --> TBL
    REC --> TBL
    SMK --> TBL
    RX --> KV
    TASK --> KV
    TASK --> PR
    MUSE -.->|"getauthtoken, running replica only"| TASK
    MUSE -.->|"getauthtoken, running replica only"| SBX
    ACA --> LOG
```

Decisions embedded in the diagram, each argued below:

1. **Task wake is a queue, not an HTTP handoff.** The receiver enqueues
   the admission id; a KEDA `azure-queue` scale rule wakes the task
   app; the message stays in the queue (visibility renewed) for the
   whole run, which is also the scale-in protection (§5). One
   mechanism does wake, handoff, and keep-alive. This is the
   convention-first rung: queue-driven scale-to-zero is the platform's
   native pattern for long background work [scaling].
2. **Sandbox wake is an HTTP session-create from the task app**, with
   direct internal HTTP RPC replacing the blob mailbox for tool calls,
   and an async shell protocol for commands over the 240-second
   ingress cap (§6). The mailbox survives only as the checkout-archive
   channel, where its scoped-SAS shape already works.
3. **Both apps: `minReplicas 0`, `maxReplicas 1`, concurrency 1
   enforced in app code.** The HTTP `concurrentRequests` value is a
   scale-out threshold, not a concurrency cap [scaling]; with
   `maxReplicas 1` there is at most one replica, and an in-app lock
   plus refusal (§6) is what actually serializes work.

Rejected at this rung: external ingress on task/sandbox (attack
surface for no benefit; exec does not use ingress), Dapr (nothing here
needs it), a second environment for the sandbox (real isolation, real
cost and deploy surface; revisit only if §7's auth story fails its
spike), premium ingress (dedicated D4+ workload profile, real money,
filtered out by standing rule; see §6), dynamic sessions custom
container pools (dedicated plan, same filter).

## 3. Wake and handoff

### 3.1 Task

> **Diagram status (Dec 20, 2026): implemented as drawn, with
> two additions** — before enqueue the receiver drive also
> re-checks hold labels, the kill fence, and the spend gate,
> and claims the crew-wide single-runner slot; the admission
> stays `STARTING` between enqueue and the consumer's CAS
> claim (enqueue is not a claim), and a stale `STARTING` row is
> re-enqueued by reconcile. See docs/settlement-receiver.md.

```mermaid
sequenceDiagram
    participant GH as GitHub webhook
    participant RX as receiver app
    participant TBL as Table journal
    participant Q as Queue varsity-admissions
    participant KEDA as KEDA scaler
    participant TASK as task app replica
    GH->>RX: issues delivery (HMAC verified)
    RX->>TBL: journal delivery + admission + issue pointer (atomic, as today)
    RX->>Q: enqueue {admission_id, generation, start_attempt}
    RX-->>GH: 202 (recorded and due to run)
    KEDA->>Q: poll depth (pollingInterval)
    KEDA->>TASK: scale 0 to 1
    TASK->>Q: dequeue, start visibility renewal
    TASK->>TBL: CAS claim admission (existing claim, start attempt must match)
    alt claim won
        TASK->>TASK: run pipeline as background task
        TASK->>TBL: journal outcome, settle (as today)
        TASK->>Q: delete message
    else claim lost / duplicate
        TASK->>Q: delete message, run nothing, spend nothing
    end
    Note over TASK: no message, no requests: cooldown, then scale to zero
```

- The 202 contract is unchanged: admission is journaled before any
  start attempt, a 202 means recorded and due to run, and a failed
  enqueue leaves the admission for reconcile to drive, exactly as a
  failed job start does today (`start_failed` becomes
  enqueue-failed/pending; the reconcile pass re-enqueues pending
  admissions whose queue message is absent or stale).
- The queue message carries **only** `admission_id` and generation.
  No issue body, no secrets, no env override. The task app reads the
  admission from the journal, as task main does today from
  `VARSITY_ADMISSION_ID`. This deletes the ARM template-override path
  (`ArmJobClient.start_task` copying the live template and merging
  env) — one less place a start request can drop the PEM secretRef.
- Cold start latency is enqueue → KEDA poll → replica start → claim.
  Polling interval and replica start time are owner numbers / spike
  measurements in §11; today's job start has the same replica-start
  cost without the poll.
- Reconcile stays the garbage collector for the no-wake case: pending
  admissions with no live queue message get re-enqueued; a message
  whose admission is already settled gets deleted by whoever dequeues
  it (claim-lost path above).

### 3.2 Sandbox

The task app, when the pipeline reaches the builder stage, POSTs a
signed session-create to the sandbox app's internal FQDN. That request
is the wake: HTTP ingress scales 0 → 1 and the request waits for the
replica. Session-create therefore has a client timeout under the
240-second ingress cap but long enough for cold start (§11; cold-start
time is a spike measurement, not a guess). The response is `201` with
a session id, or `409` if the replica is busy (§6). Tool RPCs then go
to `/sessions/{id}/rpc` with a per-session bearer token (§7).

### 3.3 Operator wake (for exec testing)

**Implemented outcome (Dec 16, 2026): neither candidate below was
built.** The task app's scale rules are queue-only (an unauthenticated
HTTP wake must not hold the privileged app awake), so `POST /wake`
does not wake it from zero — it only answers/logs on an
already-running replica. Operator exec happens during a queue-held
run or after a manual scale-up. The sandbox app still wakes on
session-create HTTP ingress. The candidates below are design history.

Exec needs a running replica when no run is live. Two candidate wake
paths, ranked, first one spiked before any build:

1. **ARM start action.** Grant Muse
   `Microsoft.App/containerApps/start/action` (plus read and
   getauthtoken, §7) scoped to the two apps, and spike whether
   `start` on a scaled-to-zero (not stopped) app brings a replica up.
   Start/stop is app lifecycle control [permissions-compute]; whether
   it forces a replica at `minReplicas 0` is **unverified** — it may
   only un-stop a stopped app, in which case this path is dead and we
   say so.
2. **Receiver operator wake route.** `POST /operator/wake {app}` on
   the receiver, which POSTs `/wake` to the target's internal FQDN;
   the target serves `/healthz` and idles until cooldown. This
   definitely wakes (it is an ordinary internal request), but the
   existing operator routes authenticate by HMAC with the webhook
   secret, which Muse must not hold. This path needs a separate
   operator credential Muse can present without holding a production
   secret — an unsolved piece, listed in §13. Do not reuse the
   webhook secret for it.

Either way, the exec window is the cooldown period after the last
request (§5), renewable by another wake/keepalive. A wake with no
admission/session runs no pipeline, spends no model money, and must
be visibly distinct in logs from a real run (`wake: operator`, no
admission id).

## 4. The 202 background pattern (task app)

The task app is a server that mostly does background work:

- `GET /healthz` — liveness/readiness, no auth, no state. Must not
  report ready before config validation passes (today's fail-loud
  required-env check moves to server startup; an unconfigured replica
  refuses to serve rather than looking alive, same as the placeholder
  image behaviour in bicep today).
- `POST /wake` — operator wake (§3.3), no work started.
- Queue consumer loop — dequeue, CAS-claim, run
  `run_admission(...)` as an asyncio background task, settle, delete
  message. One admission at a time: while a pipeline is running the
  consumer does not dequeue a second message (it stays visible to
  KEDA, holding the replica; §5). A second admission waits in queue
  or, if dequeued by a racing replica during a revision rollover,
  loses the CAS claim and deletes its message without spending.
- The pipeline itself does not change. Planner, builder, reviewer,
  auditor, fence checks, settlement, stage-visibility comments: same
  code, same journal. The only seam that moves is how `run_admission`
  gets invoked (queue consumer instead of `task_main` reading env)
  and how the sandbox session is started (§6).
- Shutdown: on SIGTERM (scale-in, revision rollover, platform
  maintenance) the app stops dequeuing, journals a stall for any
  in-flight admission if it can, and exits within
  `terminationGracePeriodSeconds` (§11). It cannot finish a
  59-minute pipeline in a grace period; §9 covers what that means.
  The kill fence already assumes the task process can die hard and
  enforcement lives outside it — that assumption carries over
  unchanged, and is the reason this design is survivable at all.

There is no HTTP endpoint that accepts an admission directly. The
queue is the only handoff, so there is no receiver→task HMAC to
design, rotate, or leak into the sandbox's reach (§7). Rejected
alternative: receiver POSTs `/admissions/{id}/run` and the app 202s —
simpler to picture, but then wake, keep-alive, and duplicate
suppression are three separate mechanisms (held request, retry logic,
CAS) instead of one queue doing all three, and the endpoint is
reachable from the sandbox shell, so it needs auth the queue path
does not.


## 5. Scale-in protection, ranked

The core lifecycle problem: HTTP scaling sees no concurrent requests
during a long background run, so without protection the replica is
removed mid-run after the cooldown (default 300 seconds
[scaling][bicep-scale]). Jobs gave this free via `replicaTimeout`;
apps make it ours. Options, ranked against the owner's constraints
(scale to zero cost, no new authority in the sandbox, simplicity):

### 5.1 Rank 1 — KEDA queue depth (task) + keepalive requests (sandbox)

- **Task:** the admission message remains in the queue for the whole
  run — dequeued with a visibility timeout, renewed while running,
  deleted only after settlement is journaled. The `azure-queue`
  scaler counts visible + invisible messages
  (`queueLengthStrategy: all` [keda-azure-queue]) with
  `queueLength: 1`, so one in-flight admission holds exactly one
  replica, and an empty queue scales to zero after cooldown. The
  signal is real work, not a synthetic request. Scaler auth is the
  task identity (already assigned to the app) with Storage Queue Data
  Reader on the queue [keda-auth]; no connection string anywhere.
- **Sandbox:** KEDA queue scaling would need a scaler identity or a
  connection-string secret attached to the sandbox app. An identity
  attached to the app is mintable from the builder shell via the
  identity endpoint, which breaks the spike-#3 invariant (no Azure
  authority in the sandbox, `varsity/isolation.py`). A connection
  string is a storage-account key sitting in app config. Both are
  rejected for the sandbox. Instead the task app, which is already
  held awake by its queue message, sends the sandbox a keepalive
  request on an interval well under the cooldown (§11) for as long as
  the session is open. Tool RPCs also count as requests; keepalive
  only covers model-thinking gaps. One mechanism, already-paid-for
  replica doing the holding.
- Costs: one queue, visibility-renewal code, scaler RBAC. Failure
  mode is legible: if renewal dies, the message reappears, a second
  replica may start (capped at `maxReplicas 1`, so in practice the
  same replica re-dequeues or the message waits), and the CAS claim
  refuses a double run (§9).

### 5.2 Rank 2 — Held request

A request held open for the run's duration, renewed in chunks under
the 240-second ingress cap [ingress]: e.g. the task app holds a
request to itself via its internal FQDN, or the receiver holds a
request to the task app and re-issues it. Ranked below KEDA because:
self-request hairpin through ingress counting toward the HTTP scaler
is **unverified** and must be spiked; a receiver-held request requires
the receiver replica to stay awake for the whole run (its own scaler
sees no inbound requests while it holds an outbound one), so the
problem recurses; and a held request is a synthetic signal that can
lie (process alive, pipeline deadlocked, request still held). It is
the fallback if the queue scaler fails its spike, and it is
essentially what sandbox keepalive (§5.1) does with short requests
instead of held ones — short keepalives are preferred there because a
failed keepalive is a loud, immediate signal to the task app.

### 5.3 Rank 3 — Cooldown longer than the run

Set `cooldownPeriod` above the maximum run (task limit 59 minutes
plus settlement margin) so scale-in cannot trigger until after any
run must have ended. Dead simple, no code. Ranked third because:
every wake bills the full cooldown at the active rate (a replica
above its minimum is not idle-rate eligible [billing]; §10 prices
this), the maximum accepted `cooldownPeriod` value is **unverified**
(the ARM schema documents the default, 300, not a cap
[bicep-scale]), and it protects against scale-in only — revision
rollover and platform maintenance still SIGTERM the replica. It is a
reasonable belt to KEDA's braces at a shorter value, and the exec
window (§3.3) is a side benefit, but as the sole mechanism it pays
rent on every run to avoid building the queue.

### 5.4 Rank 4 — `minReplicas 1`

Simplest and most robust lifecycle; kills scale-to-zero. The replica
bills around the clock at the idle rate when quiet [billing] — §10
prices it per app per month before the free grant. Rejected as the
design, listed because it is the honest price of not building §5.1,
and because it is the emergency lever if scale-in ever eats a run in
production: flip min to 1, stop the bleeding, then decide. That flip
is an owner number change, not an operator improvisation.

Also considered and rejected: CPU/memory scale rules (cannot scale to
zero; a replica must exist to measure [scaling]), cron warm windows
(no schedule to warm for; admissions are event-driven).

## 6. Isolation: fresh state, concurrency 1, wipe or refuse

A job execution is one task, one container, gone after. An app
replica can be handed a second task while warm, and warm reuse
carries filesystem and process residue between crew runs — exactly
what the sandbox boundary exists to prevent. `maxReplicas 1` plus
`concurrentRequests 1` does **not** give fresh-replica-per-task;
nothing in the platform promises that. The guarantee has to be
fresh *state*, enforced in app code, or single-use replicas. Ranked:

1. **Wipe, verify, refuse on doubt (recommended).** Before claiming
   work, the app wipes its work areas (`/workspace`, `$HOME`, temp
   dirs it owns), verifies they are empty, and refuses the
   admission/session (`503` / message left for reconcile) if the
   wipe or verification fails. After work ends, wipe again. A dirty
   replica never silently serves the next task; it stalls loud,
   which is the existing failure grammar. Process state is reset by
   constructing fresh pipeline/session objects per admission, as
   `task_main` does per execution today; no module-level mutable
   state may carry across admissions (a test asserts this for the
   consumer loop).
2. **Single-use replica.** After each task/session the app refuses
   new work until the platform replaces the replica (scale to zero
   and cold start). Strongest isolation, worst latency: every run
   pays cooldown + cold start, and forcing replacement needs a
   stop/start grant or a long cooldown wait. Available as a
   tightening if wipe-verify ever proves insufficient; not the
   starting point.
3. **Fresh replica per task via `maxReplicas > 1` + affinity.**
   Rejected: affinity is a routing hint, not an isolation guarantee,
   and parallel replicas break the one-admission-at-a-time spend and
   fence assumptions the journal is built on.

Concurrency rules, both apps:

- One admission (task) / one session (sandbox) at a time, enforced by
  an in-app lock. A second session-create gets `409` with the current
  session's admission id; a second queue message waits (task) — it is
  never run concurrently and never dropped.
- The builder shell is unrestricted inside the sandbox container, as
  today. It can kill the worker process, fill the disk, or squat the
  workspace. All of those are own-session denial of service, already
  possible today; the design requirement is only that none of them
  reach the *next* session or the task app's authority (§7). Wipe-
  verify-refuse plus session tokens scoped to one session is that
  requirement. Ephemeral storage at 0.5 vCPU is 2 GiB [storage]; a
  builder that fills it stalls its own session, and the wipe must
  handle a full disk by refusing, not by half-cleaning.
- Exec sessions leave residue too. An operator who execs in and
  leaves files in `/workspace` gets the same wipe as a builder. The
  wipe does not distinguish; that is the point.

### Async shell (sandbox)

Direct HTTP RPC inherits the 240-second ingress request timeout
[ingress]. File ops and short commands fit; shell commands do not —
pytest/mypy runs already brushed long timeouts in the canary, and the
test gate allows 1800 seconds. So `run` becomes start/poll:

- `POST /sessions/{id}/shell` `{command, timeout}` → `202 {shell_id}`.
  The worker runs the existing `_collect_output` machinery
  (`varsity/sandbox_worker.py`) in a background thread/process with
  the same output caps (1 MiB per stream) and kill-tree on timeout.
- `GET /sessions/{id}/shell/{shell_id}` → `running` with partial
  output tail, or terminal `{exit_code, stdout, stderr}` /
  timeout / output-limit, mirroring today's `RpcError` shapes so the
  pipeline-side backend (`RemoteSandboxBackend`) changes transport,
  not semantics.
- Poll interval, partial-output size, and shell timeout caps are
  owner numbers (§11). Polling also serves as keepalive traffic
  (§5.1) while a long command runs.
- Cancellation: `DELETE /sessions/{id}/shell/{shell_id}` kills the
  process tree. Today, cancelling a mailbox run abandons polling
  while the command runs to its timeout (a named shortcut in
  `varsity/sandbox.py`); async shell fixes that properly instead of
  porting the shortcut.
- Premium ingress would raise the idle timeout to 4–30 minutes
  [premium-ingress] and might let a held shell request survive, but
  it needs a dedicated D4+ workload profile — real money, filtered
  out. Async shell is the consumption-plan answer. Whether the
  240-second cap is idle-time or total-request-time is not documented
  clearly enough to build on; design assumes total.

Transport alternative considered: keep the blob mailbox for RPC and
use the app only as an exec-able host that polls it, woken by a ping.
That reuses a proven-ish transport and needs no async shell, but the
wake ping must deliver per-session SAS URLs to a warm replica (today
they arrive via job-start env override, which apps do not have),
polling latency stays in every tool call, and the mailbox's
user-delegation SAS is still mocked-only live
(`docs/sandbox-backend.md`). Direct HTTP is the smaller total
surface once session auth (§7) exists; mailbox-keep is the fallback
if HTTP body limits (checkout archive, export tree; today capped at
16 MiB per RPC message) fail their spike. Archive transfer keeps
using scoped SAS blob URLs either way — large bytes do not belong in
RPC bodies.

## 7. Identity and secrets boundary

Unchanged invariants: sandbox gets **no identity, no secrets, no
vault/model access**; builder tools never run in-process with the
pipeline; no GitHub or Azure authority is brokered into the sandbox
(`AGENTS.md`, spike #3). What changes is who can reach whom over
internal ingress, and what a shell in each app can touch.

| Principal | Identity / secrets | Can reach | Must never reach |
|---|---|---|---|
| Receiver app | receiver identity; PEM + webhook secret refs | Table, queue (send), Key Vault secrets, GitHub | sandbox session-create signing key |
| Task app | task identity; PEM secret ref; session-signing private key ref | Table, queue (process + scaler read), mailbox blobs, Foundry, GitHub, sandbox internal FQDN | webhook secret |
| Sandbox app | **none**; session-signing **public** key only (not a secret) | mailbox blobs via scoped SAS, public internet egress (as today) | Table, queue, Key Vault, Foundry, GitHub authority, task-app endpoints that act |
| Muse (operator) | Azure RBAC grants below | exec shell in task + sandbox replicas | `listSecrets`, app write, role assignment |

The sandbox shell can resolve and call the task app's internal FQDN —
internal ingress is a network boundary, not authentication, and every
app in the environment can reach every other app's internal FQDN
[ingress]. So every task-app endpoint that acts must authenticate,
and the design gives it almost no endpoints: `/healthz` and `/wake`
act on nothing. There is no admission endpoint to forge (§4). The
queue is the handoff, and the sandbox has no queue identity.

Sandbox session-create authentication: any secret stored in the
sandbox process is builder-readable — same uid, `/proc` environ
access, demonstrated in spike #3 (`varsity/isolation.py`). So the
sandbox cannot hold an HMAC secret. Instead:

- Session-create is **signed** by the task app with an Ed25519
  private key held as a Key Vault secret reference on the task app
  only. The sandbox app carries the public key as plain config.
  `cryptography` is already a pinned dependency (GitHub App JWT), so
  no new dependency. Signature covers admission id, session id,
  expiry, and the checkout-archive SAS reference; replay after expiry
  or with a consumed session id is refused.
- Per-session RPC uses a bearer token minted by the task app at
  session-create; the sandbox stores only its hash, in memory, never
  in env. The builder shell shares the container but the token is
  not in any environ or file for it to read; extracting it from
  worker memory is beyond the demonstrated same-uid `/proc` environ
  leak, and even if extracted it authorizes only its own session's
  tools, which the builder already has. It cannot create the next
  session (no signing key) or act on the task app (no such endpoint).
- A forged session-create from the builder shell fails signature
  verification. A squatted `409` (builder keeping its own session
  open) is own-session DoS, bounded by the session TTL (§9).

Muse's exec grant, scoped per app, custom role, exact action list to
be verified live before granting (§13): read the app, read revisions,
read replicas, and `microsoft.app/containerapps/getauthtoken/action`
[permissions-compute]. Explicitly **not** granted: `listSecrets`
(built-in Container Apps Contributor/Operator wildcard it in — do not
use those roles), app write/update, start/stop (unless §3.3 rank 1 is
chosen and spiked), role assignments, anything on the receiver,
reconcile, or smoke. The Activity Log records getauthtoken calls
(caller + app), not what was typed in the session; exec discipline is
therefore procedural, §8. Current grants (log reader, job start/stop)
are unchanged by this design; the exec grant is a new, separate owner
decision.

Task-app exec is the sharp edge: that shell can read the PEM secret
reference's materialized env, mint GitHub App installation tokens,
call Foundry as the task identity, and write the spend table. That
is precisely the authority the pipeline has, now reachable
interactively. Mitigations are scope (grant only to Muse, only on
these two apps), audit (Activity Log token requests), and procedure
(§8: never print env, never hand-edit journal/settlement, model calls
only through an admission so spend is capped and ledgered). There is
no technical mitigation that keeps exec useful and removes that
authority; if that trade is unacceptable, the honest fallback is
sandbox-only exec, which the owner has already considered and set
aside for this design.


## 8. Exec testing: being each role

Common preamble for every workflow: wake the app if no run is live
(§3.3), list replicas, exec into the named replica/container, confirm
image digest and admission/session id from logs before touching
anything, and remember the cooldown clock — re-wake rather than
fighting scale-in mid-investigation. Commands are shown as shapes;
exact flags per [container-console].

```bash
az containerapp replica list --name <app> --resource-group rg-agent-crew-varsity
az containerapp exec --name <app> --resource-group rg-agent-crew-varsity \
  --revision <revision> --replica <replica> --container <container>
```

- **Planner (task app).** Inspect the journaled admission and issue
  comments the planner would see; run the planner agent one-shot
  against that input and compare its typed `Plan` to the one the
  pipeline posted. Model spend rule: a planner call is real money —
  it runs under an admission (canary admission or the live one) so
  the $3 cap and ledger apply, never as a bare API call from the
  shell. Prompt/ponytail text is read from the image, verifying what
  actually shipped, not what the repo says should have shipped.
- **Builder (sandbox app).** `cd /workspace` — the real root, the
  attempt-7 failure class — and run the builder's exact tool steps by
  hand: read/write files, `uv sync --frozen`, pytest, mypy, git
  status/diff. Verify PATH, `sys.executable`, tool presence from
  inside, which is the lesson of attempts 3–6. Scripted form remains
  the canary; exec is for the unscripted failure. Nothing done by
  hand in `/workspace` is evidence; git decides changed paths when
  the pipeline exports the tree, and hand edits during a live session
  invalidate that session's result — say so in the issue if it
  happens.
- **Reviewer (task app).** Reconstruct the diff-in-prompt the
  reviewer judged (capped at 120k chars today), run the reviewer
  agent against it under the admission, compare verdicts. The
  reviewer LLM's verdict is never the collaborator approval; exec
  testing does not change the approval model.
- **Auditor (task app).** Feed the deterministic stall evidence to
  the auditor agent and check its prescription against the journal,
  fence state, and settlement rows. Read-only against Table; any
  correction goes through operator commands with their existing
  guards (`clear-unresolved` etag + note), never hand-edited rows.
- **Pipeline operator (task app).** Tail structured logs, check
  queue depth/visibility, fence state, and stage visibility where
  humans look (issue comments, crew PR). Cancel/global-stop still go
  through the receiver's signed operator routes and the fence —
  never by killing the replica from the exec shell, which is the
  #415 lesson: stopping the process does not disarm auto-merge.

Hard rules for exec sessions, all roles: never print environment or
secret material (redaction exists in logs; a shell `env` bypasses
it); never mint tokens by hand; never edit journal, fence, spend, or
settlement state directly; a live run's replica is production —
prefer waking an idle replica for experiments, and if the experiment
needs a live failure, read first, write nothing, and state in the
issue what was touched.

## 9. Timeouts, retry, duplicate admission

Jobs provided `replicaTimeout` + `replicaRetryLimit 0`: a hard
platform bound, no silent re-runs against the spend counters. Apps
provide neither. Equivalents, all in code, all owner numbers (§11):

| Job semantic today | App equivalent |
|---|---|
| Task `replicaTimeout 86400` (platform max; code caps trip first) | Pipeline 59-minute limit (unchanged) + consumer watchdog: admission exceeding limit + settlement margin is journaled stalled, pipeline cancelled, message deleted. Replica stays up idle; it is not killed. |
| Sandbox `replicaTimeout 3600` | Session TTL: session exceeding TTL is terminated, workspace wiped, next session refused until wipe verifies. |
| `replicaRetryLimit 0` | No platform retry exists to disable. Retry is only where code puts it, below. |
| Execution stop (cancel) | Fence `CANCEL_REQUESTED` first (unchanged), then consumer cancels the pipeline task; sandbox session terminated via `DELETE /sessions/{id}`. No ARM execution to stop; if the replica is wedged, operator stop/start of the app is the blunt instrument and needs a grant this design does not assume. |
| SIGTERM grace (jobs: execution ends) | `terminationGracePeriodSeconds` on the template: stop dequeuing, journal stall if possible, exit. Default and maximum values are **unverified** for this API version (§13); do not copy numbers from secondary sources into bicep. |

Retry rules:

- **Enqueue (receiver):** retry with backoff on transient failure;
  on final failure the admission stays pending for reconcile, as a
  failed job start does today. Enqueue is not admission; the journal
  already committed.
- **Queue redelivery:** visibility expiry redelivers. Duplicate
  delivery is expected and harmless: the CAS admission claim (start
  attempt must match) lets exactly one runner spend; losers delete
  the message and run nothing. Same generation already active dedupes
  on the issue pointer, as today. A message for a settled/refused
  admission is deleted on dequeue.
- **Visibility renewal:** renew at an interval safely under the
  visibility timeout for the whole run including settlement; renewal
  failure is logged loud and the fence/journal remain the truth if a
  second runner appears — it loses the claim.
- **Session-create (task → sandbox):** idempotency key = session id
  in the signed payload. Retry on timeout/503 with the same key: if
  the first attempt actually created the session, the retry returns
  that session, not a second one. `409` busy is not retried blindly;
  it means a live session exists and the pipeline stalls loud with
  the holder's admission id.
- **RPC:** file reads/stat/list are idempotent and may retry once on
  transport failure. Writes/removes retry only with the same request
  id and content hash check. Shell start is **never** auto-retried —
  a timed-out start may have run; poll by shell id or stall.
- **Keepalive:** a failed keepalive is a session-health signal, not
  a retry loop: N consecutive failures (§11) stall the builder stage
  loud rather than discovering scale-in at export time.

Duplicate admission summary: delivery dedupe (delivery id), issue
pointer dedupe (generation), CAS claim (runner), session idempotency
(sandbox), settlement check-before-post by marker — five existing or
specified guards, each at the layer that owns the fact. Admission
still does not equal delivery, and a 202 still means recorded and
due to run, not running.

## 10. Cost: idle and running

Consumption plan: per-second vCPU/GiB allocation plus HTTP requests;
no usage charges at zero replicas; idle rate only for replicas at a
minimum above zero, quiet, under CPU/network thresholds; free grant
per subscription per month of 180,000 vCPU-seconds, 360,000
GiB-seconds, 2 million requests [billing][pricing]. List prices
below are from the pricing page as fetched; **westus3 rates and this
subscription's remaining credit/grant are unverified** — the exact
Azure credit balance is unreadable with current permissions, and
credits expire 2026-12-26. Treat dollars as shape, not budget.

At the current size, 0.5 vCPU / 1 GiB, active rate
($0.000024/vCPU-s + $0.000003/GiB-s list):

- Running replica: 3600 × (0.5 × 0.000024 + 0.000003) =
  **$0.054/hour** per app, before free grant. Same family as jobs
  today; a run costs what it costs now, plus cooldown tail.
- Cooldown tail per wake at 300 s: 300 × 0.000015 = **$0.0045** per
  app per wake, billed active (above minimum). Rank-3 long cooldown
  (§5.3) at, say, 3900 s would bill ≈ $0.0585 of tail per wake —
  more than an hour of running — which is why it ranks third.
- Idle at zero: **$0**. That is the design's resting state.
- `minReplicas 1` idle: 3600 × (0.5 × 0.000003 + 0.000003) =
  $0.0162/hour ≈ **$11.83/month** per app at 730 h, before free
  grant; two apps ≈ $23.65/month. The free grant covers 100
  replica-hours/month at this size (180,000 / 0.5 vCPU-s;
  360,000 / 1 GiB-s), shared across the whole subscription including
  receiver and jobs — it does not make min-1 free, it makes the
  first slice of everything free.
- Requests: internal RPC/keepalive/poll traffic is not external
  ingress requests; whether internal requests count toward the
  request meter is **unverified** (§13). At $0.40/million list, even
  aggressive polling is cents; the risk is not money, it is waking
  replicas unintentionally.
- Queue storage/transactions and extra log ingestion (keepalive and
  poll logs against the 0.1 GB/day cap) are real but small;
  keepalive/poll success logs must be sampled or suppressed by
  design, or the log cap becomes the cost that bites — it trades
  against stall-debugging traces, per the bicep comment.

Cost is not the fork. Lifecycle and isolation are; §5 and §6 are
where this design spends its complexity budget.

## 11. Every number needing owner approval

Proposed values are proposals. "Carried" means the number exists
today and this design keeps it — keeping it in a new resource shape
still needs the owner's word before it goes live. Nothing here is
approved by being written down.

| # | Number | Proposed | Today | Why / risk |
|---|---|---|---|---|
| 1 | Task `minReplicas` | 0 | job (n/a) | Scale-to-zero premise; min 1 priced in §10 |
| 2 | Task `maxReplicas` | 1 | parallelism 1 | One admission at a time; spend/fence assume it |
| 3 | Sandbox `minReplicas` | 0 | job (n/a) | Same premise |
| 4 | Sandbox `maxReplicas` | 1 | parallelism 1 | One session at a time |
| 5 | Receiver min/max | 0 / 1 carried | 0 / 1 | Unchanged, restated for completeness |
| 6 | Task HTTP `concurrentRequests` | 1 | receiver 100 | Threshold only; max 1 + in-app lock enforce concurrency |
| 7 | Sandbox HTTP `concurrentRequests` | 1 | — | Same |
| 8 | `cooldownPeriod` both apps | 300 s (platform default) | — | Exec window + tail cost $0.0045/wake; longer = §5.3 |
| 9 | KEDA `pollingInterval` (task queue) | 30 s (default) | — | Wake latency vs queue poll cost |
| 10 | Queue `queueLength` target | 1 | — | One message holds one replica |
| 11 | Queue visibility timeout | 600 s | — | Must exceed renewal interval with margin |
| 12 | Visibility renewal interval | 240 s | — | Failure → redelivery → CAS refusal path |
| 13 | Task CPU / memory | 0.5 / 1Gi carried | 0.5 / 1Gi | Consumption pairs memory = 2× vCPU [containers]; resize is a spend decision |
| 14 | Sandbox CPU / memory | 0.5 / 1Gi carried | 0.5 / 1Gi | Builder pytest/mypy speed vs cost; ephemeral disk 2 GiB at this size |
| 15 | Per-task pipeline limit | 59 min carried | 59 min | Owner per-task limit, unchanged |
| 16 | Test-gate timeout | 1800 s carried | 1800 s | Unchanged |
| 17 | Task watchdog margin past limit | 10 min | — | Settlement grace before journaling stall |
| 18 | Sandbox session TTL (`replicaTimeout` equivalent) | 3600 s carried | job 3600 s | Bounds squatted/wedged sessions |
| 19 | Task `replicaTimeout` equivalent | 59 min + #17, in code | job 86400 s | No platform bound exists; code is the bound |
| 20 | `terminationGracePeriodSeconds` both | TBD after spike | — | Default/max unverified; SIGTERM behaviour §9 |
| 21 | Session-create client timeout | 180 s | — | Under 240 s ingress cap; must exceed cold start (spike) |
| 22 | Short RPC client timeout | 120 s | mailbox poll | Under ingress cap with margin |
| 23 | Async shell poll interval | 2 s | mailbox 1 s poll | Latency vs request/log volume |
| 24 | Shell command timeout cap | 1800 s | test gate 1800 s | Builder shell may not outlive test gate bound |
| 25 | Keepalive interval (task → sandbox) | 60 s | — | Well under 300 s cooldown; log suppression required |
| 26 | Keepalive failures before stall | 3 consecutive | — | Loud stall vs transient blip |
| 27 | Operator wake exec window | = cooldown, 300 s | — | Renewable; longer window = longer cooldown = tail cost |
| 28 | Session-create signature expiry | 300 s | — | Replay window |
| 29 | RPC message / archive cap | 16 MiB carried | 16 MiB | HTTP body limit at ingress unverified (§13) |
| 30 | Shell output cap per stream | 1 MiB carried | 1 MiB | Unchanged |
| 31 | Reconcile cadence | 30 min carried | 30 min | Owner number, unchanged; gains queue duties |
| 32 | Log cap | 0.1 GB/day carried | 0.1 GB/day | Keepalive/poll logging must fit inside it |
| 33 | Admission cap / stop / cutoff | $3 / $190 / 2026-12-26 carried | same | Owner money numbers; not changed, not re-approved here |
| 34 | Model capacity, region | 500 each, westus3 carried | same | Owner numbers; untouched |
| 35 | Spike budget (throwaway apps, §12 phase 0) | TBD, owner word | — | Any live Azure spike spends credit; no number proposed here |


## 12. Migration, phased and reversible

Each phase is independently revertible; jobs stay deployed and
startable until the final phase, which needs its own owner word.
Deploy/rollback machinery (images workflow, smoke-gated rollback,
`deploy.sh` bootstrap) retargets per phase; bicep parity tests and
`docs/azure-shape-audit.md` update in the same PR as each infra
change, per repo convention. No phase merges without the owner's
word; no admin bypass; branch sync merge-based.

- **Phase 0 — Spikes, no production change.** Throwaway apps in the
  existing environment (or a scratch resource group) to verify §13's
  unverified list: cold-start time, queue scaler wake + invisible
  message holding, keepalive holding, self-request hairpin (only if
  rank-2 fallback is wanted), start-action wake, exec into internal-
  ingress app at zero after wake, HTTP body limits, termination
  grace behaviour, exact exec RBAC actions. Spike spend needs an
  owner number (§11 #35). Exit criteria: each unverified item is
  verified, refuted, or the design section depending on it is
  rewritten. Load-bearing claims get tested before they are
  architected on.
- **Phase 1 — Sandbox app alongside sandbox job.** Bicep adds
  `ca-varsity-sandbox` app (internal, min 0/max 1, no identity, no
  secrets, public key config); pipeline gains HTTP transport behind
  a config flag, defaulting to mailbox/job. Canary runs against the
  app transport (scripted builder, no model spend) plus a live
  >240 s shell command proving async shell. Rollback: flag back to
  job; app scales to zero and costs nothing idle.
- **Phase 2 — Task app alongside task job.** Bicep adds queue,
  `ca-varsity-task` app, scaler RBAC; receiver gains enqueue path
  behind a config flag, defaulting to job start. One admission at a
  time across both paths — the flag is global, never per-admission,
  so journal/fence/spend see exactly one runner shape at a time.
  Canary + one organic task through the app path. Rollback: flag
  back to job start; queue drains via claim-lost deletions.
- **Phase 3 — Cutover.** Flags default to apps; jobs remain deployed
  but unstarted for an owner-set bake period. Exec grant (§7) is
  applied only here, scoped per app, after the exact action list is
  verified — not during phases 1–2, when canary and logs suffice.
- **Phase 4 — Retire jobs.** Enumerated, manual, owner word per
  resource: delete task/sandbox jobs, remove job-operator role
  assignments that no longer have a target, remove mailbox RPC code
  if HTTP transport has fully replaced it (archive SAS stays).
  Teardown is never automated and no resource group auto-deletes,
  per standing rule. Reconcile and smoke jobs are not retired by
  this design.

What does not migrate: receiver, reconcile, smoke, Table journal,
fence, settlement, Foundry deployments, Key Vault, log cap, approval
model. If a phase needs to touch one of those, it is a new design
decision, not a migration detail.

## 13. Risks and open questions

Risks, worst first:

1. **Task-app exec authority.** Interactive shell next to PEM,
   identity endpoint, spend table (§7). Procedural mitigations only.
   If this is unacceptable, sandbox-only exec is the fallback and
   this design's task half should not build.
2. **Scale-in or rollover kills a live run.** KEDA/keepalive protect
   against idle scale-in, not revision rollover, platform
   maintenance, or a wedged renewal. Consequence is a journaled
   stall + fence enforcement, not silent loss — but a run that would
   have succeeded under a job may stall under an app. Deploy during
   a live run becomes a thing to avoid or fence-aware.
3. **Warm-replica residue.** Wipe-verify-refuse is code, and code
   has bugs; a residue leak between sessions breaks the isolation
   story silently. Mitigation: wipe verification is tested with
   planted residue, refusal is loud, single-use mode (§6 rank 2)
   exists as a tightening.
4. **Sandbox reaching task app.** Internal ingress is reachable from
   the builder shell; safety rests on the task app having no acting
   endpoints and the queue being the only handoff. Any future
   task-app endpoint must authenticate assuming the sandbox is the
   caller. This constraint belongs in `AGENTS.md` if built.
5. **Duplicate spend.** Every duplicate path funnels to the CAS
   claim; if that claim has a hole, queue redelivery finds it more
   often than job starts did. Claim tests get redelivery-shaped
   cases in phase 2.
6. **Log cap exhaustion.** Keepalive/poll/queue logging against
   0.1 GB/day can blind stall debugging. Suppression/sampling is a
   phase-1 requirement, not polish.
7. **Credit expiry.** Credits expire 2026-12-26 with hard shutdown
   in code; a multi-phase migration that straddles expiry may be
   designing for a subscription that stops. Sequencing against the
   cutoff is an owner call.

Open questions / unverified — spike or owner decision required,
nothing here is assumed:

- Does ARM `start` wake a scaled-to-zero app, or only un-stop a
  stopped one? (§3.3 rank 1)
- Exact RBAC action set for `az containerapp exec` + replica list,
  verified live; does getauthtoken alone suffice with read actions?
- Cold-start time for both images in westus3; does session-create
  fit comfortably under 240 s?
- Does the `azure-queue` scaler count invisible messages under
  `queueLengthStrategy: all` in Container Apps specifically (KEDA
  documents the strategy; ACA wiring is the spike)?
- Scaler identity mechanics: rule `identity` property shape in bicep
  at API 2024-03-01, and Storage Queue Data Reader sufficiency.
- HTTP ingress body-size limit for archive/export payloads; is
  16 MiB carried cap legal over internal ingress?
- Is the 240 s ingress timeout idle or total? Design assumes total.
- `terminationGracePeriodSeconds` default, maximum, and SIGTERM
  delivery to background tasks at this API version; managed-identity
  sidecar behaviour during shutdown (token minting after SIGTERM is
  reported to fail in Q&A — settlement-on-shutdown must not depend
  on fresh tokens).
- Maximum `cooldownPeriod` accepted; whether cooldown applies as
  documented when rules are queue-based rather than HTTP.
- Internal request metering: do internal RPC/keepalive requests
  count toward the request meter/free grant?
- westus3 consumption list prices and this subscription's remaining
  free grant/credit (unreadable with current permissions).
- Operator wake credential if §3.3 rank 2 is needed: what can Muse
  present that is not a production secret?
- Does exec work into an internal-ingress app with no external
  ingress at all, in this environment, with the scoped grant?
- Premium ingress availability/cost in this subscription — filtered
  out as real money regardless; listed so nobody re-proposes it as
  the async-shell fix.

## 14. Sources

Azure claims above trace to these; anything not traceable is marked
unverified inline.

- [ingress] Ingress in Azure Container Apps — internal vs external,
  240-second request timeout:
  https://learn.microsoft.com/ro-ro/azure/container-apps/ingress
- [ingress-env] Configure ingress in an environment — premium idle
  timeout settings:
  https://learn.microsoft.com/en-us/azure/container-apps/ingress-environment-configuration
- [premium-ingress] Use premium ingress — dedicated workload profile,
  request idle timeout 4–30 min:
  https://learn.microsoft.com/en-us/azure/container-apps/premium-ingress
- [rule-based-routing] HTTP route configs can expose internal apps:
  https://learn.microsoft.com/en-us/azure/container-apps/rule-based-routing
- [scaling] Scaling in Azure Container Apps — limits, HTTP rule
  15-second window, `concurrentRequests` default 10:
  https://learn.microsoft.com/azure/container-apps/scale-app
- [bicep-scale] `Microsoft.App/containerApps` bicep reference —
  `cooldownPeriod` default 300, `pollingInterval` default 30:
  https://learn.microsoft.com/en-us/azure/templates/microsoft.app/containerapps?pivots=deployment-language-bicep
- [keda-azure-queue] KEDA Azure Storage Queue scaler — `queueLength`,
  `queueLengthStrategy`, activation:
  https://keda.sh/docs/2.21/scalers/azure-storage-queue/
- [keda-auth] Custom scale rule managed-identity auth (training
  module; exact bicep shape still to spike):
  https://learn.microsoft.com/hr-hr/training/modules/scale-containers-azure-container-apps/3-event-driven-scaling-keda?ns-enrollment-id=learn.wwl.deploy-manage-apps-azure-container-apps&ns-enrollment-type=learningpath
- [container-console] Connect to a container console — exec by
  revision/replica/container:
  https://learn.microsoft.com/en-us/azure/container-apps/container-console
- [jobs-no-exec] Jobs don't support exec/SSH (Microsoft Q&A):
  https://learn.microsoft.com/en-us/answers/questions/5884512/how-to-login-to-azure-container-job-image-to-see-t
- [permissions-compute] Azure permissions for Compute —
  getauthtoken, start/stop actions:
  https://learn.microsoft.com/en-us/AZURE/role-based-access-control/permissions/compute
- [billing] Billing in Azure Container Apps — free grant, idle
  eligibility, zero-replica charges:
  https://learn.microsoft.com/en-us/azure/container-apps/billing
- [pricing] Container Apps pricing — consumption list prices:
  https://azure.microsoft.com/en-in/pricing/details/container-apps/
- [containers] Containers in Azure Container Apps — consumption
  CPU/memory pairs:
  https://docs.azure.cn/en-us/container-apps/containers
- [storage] Storage mounts — ephemeral storage by vCPU:
  https://docs.azure.cn/en-us/container-apps/storage-mounts

Repo sources: `infra/main.bicep`, `docs/architecture.md`,
`docs/sandbox-backend.md`, `docs/settlement-receiver.md`,
`docs/kill-fence.md`, `varsity/pipeline.py`, `varsity/sandbox.py`,
`varsity/sandbox_worker.py`, `varsity/admission.py`,
`varsity/entrypoints.py`, `varsity/isolation.py`, `varsity/canary.py`,
`AGENTS.md`, `ponytail.md` — all at `main` `4b7c2be`. Old-crew
examples: `agent-crew/infra/main.bicep` (receiver app min 0/max 1,
task/sandbox jobs), `agent-crew/ponytail.md`.

shortcut: this document designs both apps because the owner chose
that shape to evaluate; it does not argue the shape beats staying on
jobs + canary, and §1/§13 keep that fork visible. Upgrade path if
exec proves not to be the bottleneck: build nothing, keep the
canary, spend the next crew dollar on new work.

Skipped: any infra, code, deploy, or Azure change; live verification
of every §13 item. Not checked: westus3 pricing, cold-start times,
scaler behaviour, exec RBAC action set, start-action wake. Risk:
design rests on documented platform behaviour that phase-0 spikes
must confirm before build; numbers in §11 are proposals awaiting
owner word, and building on them without that word would repeat the
invented-defaults failure this repo has already paid for once.
