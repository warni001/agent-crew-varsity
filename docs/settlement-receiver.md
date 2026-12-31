# Receiver + recoverable settlement

Built and deployed (receiver live Dec 14, 2026). Multi-repo since Dec 24, 2026: admission is gated on the `VARSITY_REPO_CONFIGS` allowlist (central JSON env, authoritative when set, this repo only by default); each admission snapshots its repo config (test command, sandbox app), reconcile sweeps every configured repo, and deferred admissions re-drive via reconcile only. Current architecture: [architecture.md](architecture.md). First organic task (issue #33) ran Dec 15: admission, journal, fence, and settlement paths are live-proven; see docs/azure-shape-audit.md for what is still mocked-only.

## Admission

`varsity/admission.py` `ReceiverService` verifies the webhook HMAC
(`VARSITY_WEBHOOK_SECRET`, sha256), accepts issues events only, and
verifies the issue live through the GitHub App client before
journaling anything. Label-as-admission: `crew-task` admits,
`stalled` blocks. Resume is explicit re-admission by body edit --
one action, not the old two-step ritual: an `edited` event with a
body change on a stalled crew-task issue mints a fresh admission and
the receiver clears the hold tag (verified by read) before starting.

Admission != delivery: the delivery row, admission row, and issue
pointer commit atomically in the control journal
(`varsity/control.py`, one Table partition, CAS versions), then
each drive re-checks live hold labels, consults the kill fence,
and runs the spend gate (`gate.check_admission`: $190 total stop,
cutoff, unresolved-request flag) **before** any start — a
deadline/total-stop block refuses terminally, a temporarily
unresolved accounting flag defers to reconcile, and nothing
starts unchecked. Only then is a start attempt CAS-claimed
(`STARTING`) and the crew-wide single-runner slot claimed
(`claim_crew_slot`: one task at a time; busy reverts the attempt
to `ADMITTED` for reconcile to re-drive, re-checking the gate).
Default transport is now the queue (`VARSITY_TASK_TRANSPORT=queue`
in `infra/main.bicepparam`/`infra/deploy.sh`): the starter
enqueues `{admission_id, generation, start_attempt}` to `varsity-admissions`
and the admission stays `STARTING` — enqueue is not a claim —
until the scale-to-zero task app's consumer dequeues it and
CAS-claims it in `run_admission` (below). A stale `STARTING`
row (5 minutes, `_STARTING_STALE_AFTER`) is re-driven /
re-enqueued by reconcile; duplicate messages lose the claim and
are deleted. The ARM task-job start is the rollback transport
(`VARSITY_TASK_TRANSPORT=job`). A 202 means recorded and due to
run. Duplicate deliveries dedupe on delivery id; same generation
already active dedupes on the issue pointer; a new generation
while one is active defers to the startup-pull reconcile instead
of double-running. A failed enqueue/Job start leaves the
admission `start_failed` for liveness, never a rejection.

One liveness pass runs at receiver startup, on signed
`POST /reconcile`, and from the 30-minute scheduled reconcile job
(ca-varsity-reconcile, garbage collection for the no-wake case).
There is no in-process polling loop (killed in PR #35). Each pass: fence reconcile, settlement retry sweep, pending
admission driving, and startup-pull of open `crew-task` issues
(lost deliveries still admit). Stages are isolated -- one raising
stage is logged and later stages still run. A fresh `STARTING`
admission is never re-driven (its start/enqueue is in flight;
driving it mints a second execution/message); only a stale one
(5 minutes) is retried. The queue consumer is single-runner by
construction: it dequeues one message at a time, wipes and
verifies workspace roots before claiming, renews the message
visibility (600s timeout, renewed every 240s) for the whole run
so KEDA holds exactly one replica, and deletes the message only
after settlement is journaled (or the claim was lost / the
admission is already terminal).
shortcut: mailbox blobs orphaned by a hard task death are not
swept (the pipeline deletes its mailbox on every finally path; SAS
expiry bounds access to orphans); upgrade to a prefix sweep if
orphan storage ever matters. Webhook bodies are capped at 1 MiB
and read with a socket timeout before HMAC verification.

## Settlement

`varsity/settlement.py`: the outcome row is journaled first,
separately from settlement completion. Each GitHub effect
(done-note comment, stall tag add/remove, issue close) is its own
journal row, applied only if live state shows it missing, then
verified by reading GitHub back. The comment carries a hidden
marker; check-before-post by marker means a lost response or a
crash-resume never duplicates it. The close waits for the comment.
"Done" means every effect verified, not attempted.

Effects are keyed on the pipeline outcome status
(`control.desired_effects`). Merged and already-merged settle as
comment + clear `stalled` + close. Armed, ready, **and
verified-draft** settle as comment + clear `stalled` and the
issue stays open -- armed is not merged, ready (PR ready at
the reviewed head, pending collaborator approval/CI/manual
merge) is neither merged nor stalled, and verified-draft
(PR verified draft at the reviewed head, never marked ready)
is neither armed nor merged. Closed-unmerged, stalled, and refused settle as summary
comment + `stalled` tag, issue left open for body-edit
re-admission. Cost by role in the comment is unrounded, but it
is not always exact: a missing-usage response on a priced
deployment (and the trajectory-judge charge) is accrued as a
bounded **estimate** — request-sized input bound plus role
estimate output bound — with the ledger row labelled `estimated`, and the
work is kept (owner decision, Dec 20, 2026; `varsity/gate.py`).
An unknown deployment still fails loud and blocks. Where cost
is genuinely unknown, the comment says so and labels any
recorded figures a subtotal, never the exact total, never
omitted or shown as $0. Failed effects retry on a capped backoff
(shortcut: no dead-letter; upgrade to an operator alert past an
attempt threshold). Reported verified/pending are the journaled
effect statuses, never assumed.

## Task execution seam

Task main (queue consumer in the task app by default; task job
on rollback) constructs the pipeline for
`run_admission(...)`: the journaled `AdmissionRecord`, `Pipeline`
with the GitHub client, spend gate (Table store + ledger + price
table), kill fence, role agents (`AgentConfig.from_env`), local
workspace factory (installation token provider), and remote
sandbox factory (blob service, mailbox container, digest-pinned
`VARSITY_SANDBOX_IMAGE`, ARM starter for the rollback job, and
`VARSITY_TRANSPORT=http` + `VARSITY_SANDBOX_APP_URL` + session
signing key for the default HTTP sandbox app — see
docs/sandbox-backend.md). The starter wrapper records every
rollback sandbox execution id; session close stops its execution
(issue #12) or DELETEs the HTTP session, and task-end cleanup
stops any remainder; `ArmJobClient.start_sandbox` accepts only
a validated `SandboxSpec`. Imports are typed and direct -- no
dynamic import, no cast.

Integration landed: `varsity.agents`, `varsity.pipeline`, and `varsity.models.Admission`/`TaskOutcome` are on main and imported directly. Infra supplies `VARSITY_SANDBOX_IMAGE` (digest-pinned) in the task env; it is in `TASK_REQUIRED_ENV`, so an unconfigured task fails loud naming it.

The outcome is `varsity.models.TaskOutcome` -- one definition. Settlement journals its exact JSON payload; there is no
consumer-side copy and no alias adapter (`success`/`pr`/`cost`
shapes are rejected loud at the journal boundary). Statuses are
`ready`, `verified_draft`, `armed`, `merged`, `already_merged`,
`closed_unmerged`, `stalled`, `refused`, each settled by its own
effect set (above).

The runner claims the admission by CAS transition on the journal
row: start attempt must match and `claim_id` must still be null,
so a second execution/message sharing the attempt cannot also
run the pipeline or spend. **A claimed `RUNNING` admission is
never taken over, however stale** — there is no claim reclaim.
A `RUNNING` row with no outcome past the 65-minute claim window
(`CLAIM_STALE_AFTER` in `varsity/control.py`: 59-minute task
limit plus margin) is presumed dead and the settlement sweep
settles it as stalled (operator hold, cost unknown) for explicit
body-edit re-admission, never replayed — replay could
double-spend or double-push. (`RUNNING` with `claim_id` null is
the job-mode row the receiver marked before the task claimed
itself; claiming that row is the one claim.) The runner then
runs the pipeline, journals + settles the outcome (a pipeline
exception or identity mismatch becomes a stalled outcome in the
exact payload shape, never a silent vanish), then cleans up in
finally: sandbox executions stopped / sessions closed,
installation token revoked last. Receiver/task services also
revoke their minted token on close.

## Operator cancel / global stop

Wired in code (issue #7): HMAC-signed `POST /cancel`
(`{"admission_id": "..."}`) and `POST /global-stop` (`{}`) on
the receiver, signed like `/reconcile` with the webhook secret.
Fence intent is persisted first, then enforcement runs outside
the dying task: disarm is driven and verified by PR read-back
(docs/kill-fence.md). In job mode the receiver also ARM-stops
the task execution; in queue mode there is no execution to
stop — the runner polls durable cancellation every 30s and
cancels the pipeline coroutine, settling a refused outcome
(cost unknown, recorded subtotal shown), and the cancel result
reports termination unverified (202) rather than claiming
terminal. 200 means terminal (disarmed verified / already
merged / closed); 202 means kill intent is durable and
reconcile is still driving it. Admission and arming both check
the fence, so a cancel/global-stop landing after admission
refuses the start, not merely the eventual arm.

## Start: queue (default) and ARM job (rollback)

Queue: `QueueTaskStarter.start_task` enqueues only
`{admission_id, generation, start_attempt}` (retried a few times; failure is
`start_failed`, never a rejection) and returns `queue:<id>`;
the admission stays `STARTING` until the consumer claims it
(above). Rollback ARM: `ArmJobClient.start_task` copies the
live task template container and merges admission env into it,
so the start override cannot drop the PEM secretRef or shared
env. Either way the start attempt is claimed by CAS before the
start call, and only that attempt may mark itself failed or
fill the execution name. `start_sandbox` accepts only a
validated `SandboxSpec` (spike #3 boundary) and is wired as the
pipeline sandbox factory's rollback starter. Stop follows the
old crew's ARM shape, API version 2024-03-01.
