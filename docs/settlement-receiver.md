# Receiver + recoverable settlement (Phase 2, wave 2 slice C)

Offline-built, fake-tested. No live Azure/GitHub/model calls made.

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
(`varsity/control.py`, one Table partition, CAS versions), then the
kill fence is consulted, then the task job starts. A 202 means
recorded and due to run. Duplicate deliveries dedupe on delivery
id; same generation already active dedupes on the issue pointer; a
new generation while one is active defers to the startup-pull
reconcile instead of double-running. A failed Job start leaves the
admission `start_failed` for liveness, never a rejection.

The receiver timer (and signed `POST /reconcile`) runs one liveness
pass per minute: fence reconcile, settlement retry sweep, pending
admission driving, and startup-pull of open `crew-task` issues
(lost deliveries still admit). Stages are isolated -- one raising
stage is logged and later stages still run. A fresh `STARTING`
admission is never re-driven (its ARM start is in flight; driving
it mints a second execution); only a stale one is retried.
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

Effects are keyed on the pipeline outcome status. Merged and
already-merged settle as comment + clear `stalled` + close.
Armed settles as comment + clear `stalled` and the issue stays
open -- armed is not merged. Closed-unmerged, stalled, and refused
settle as summary comment + `stalled` tag, issue left open for
body-edit re-admission. Cost by role in the comment is exact and
unrounded; unknown cost is stated as unknown, never omitted or
shown as $0. Failed effects retry on a capped backoff
(shortcut: no dead-letter; upgrade to an operator alert past an
attempt threshold). Reported verified/pending are the journaled
effect statuses, never assumed.

## Task execution seam (slice B)

Task main constructs the pipeline exactly as slice B's
`run_task(admission, pipeline)` expects: `Admission` from the
journaled record, `Pipeline` with the GitHub client, spend gate
(Table store + ledger + price table), kill fence, role agents
(`AgentConfig.from_env`), local workspace factory (installation
token provider), and remote sandbox factory (blob service,
mailbox container, digest-pinned `VARSITY_SANDBOX_IMAGE`, ARM
starter). The starter wrapper records every sandbox execution id
so cleanup stops them; `ArmJobClient.start_sandbox` accepts only
a validated `SandboxSpec`. Imports are typed and direct -- no
dynamic import, no cast.

Integration seam, stated plainly: `varsity.agents`,
`varsity.pipeline`, and `varsity.models.Admission`/`TaskOutcome`
land with the pipeline branch, which this branch cannot import
yet. pyproject carries a temporary mypy `ignore_missing_imports`
override for the two absent modules, and `Admission` is imported
from `varsity.pipeline` until integration moves it to
`varsity.models` and deletes the override. Infra must supply
`VARSITY_SANDBOX_IMAGE` (digest-pinned) in the task job env; it
is in `TASK_REQUIRED_ENV`, so an unconfigured task fails loud
naming it. Until the pipeline branch merges, task main fails loud
naming the missing pipeline rather than faking a run.

The outcome is `varsity.models.TaskOutcome` -- one definition, in
slice B. Settlement journals its exact JSON payload; there is no
consumer-side copy and no alias adapter (`success`/`pr`/`cost`
shapes are rejected loud at the journal boundary). Statuses are
`armed`, `merged`, `already_merged`, `closed_unmerged`,
`stalled`, `refused`, each settled by its own effect set (above).

Task main claims the admission by CAS transition on the journal
row (start attempt must match; a second execution sharing the
attempt cannot also run the pipeline or spend; a claim older than
the task limit may be reclaimed), runs the pipeline, journals +
settles the outcome (a pipeline exception or identity mismatch
becomes a stalled outcome in the exact payload shape, never a
silent vanish), then cleans up in finally: sandbox executions
stopped, installation token revoked last. Receiver/task services
also revoke their minted token on close.

## ARM start

`ArmJobClient.start_task` copies the live task template container
and merges admission env into it, so the start override cannot drop
the PEM secretRef or shared env. The start attempt is claimed by
CAS before the ARM call, and only that attempt may mark itself
failed or fill the execution name. `start_sandbox` accepts only a
validated `SandboxSpec` (spike #3 boundary) and is wired as the
pipeline sandbox factory's starter. Stop follows the old crew's
ARM shape, API version 2024-03-01.
