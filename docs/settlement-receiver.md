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
admission driving, startup-pull of open `crew-task` issues (lost
deliveries still admit), and settled-admission cleanup. Mailbox
deletion needs the task identity's blob role, so a receiver-side
pass reports orphan candidates; task-mode reconcile
(`VARSITY_TASK_MODE=reconcile`) deletes recorded mailbox prefixes.

## Settlement

`varsity/settlement.py`: the outcome row is journaled first,
separately from settlement completion. Each GitHub effect
(done-note comment, stall tag add/remove, issue close) is its own
journal row, applied only if live state shows it missing, then
verified by reading GitHub back. The comment carries a hidden
marker; check-before-post by marker means a lost response or a
crash-resume never duplicates it. The close waits for the comment.
"Done" means every effect verified, not attempted.

Success settles as comment + clear `stalled` + close. Stall/failure
settles as summary comment + `stalled` tag, issue left open for
body-edit re-admission. Cost by role in the comment is exact and
unrounded.

## Task execution seam (slice B)

`varsity.pipeline.run_task(context)` is imported by task main; until
slice B lands, task main fails loud naming the missing pipeline
rather than faking a run. `AdmissionContext` carries the admission
record, journal, fence, GitHub client, settlement service, ARM
client, and env. The pipeline registers cleanup it owns and
journals its mailbox prefix / sandbox execution id
(`register_mailbox` / `register_sandbox`) so reconcile can find
orphans after a hard death. Task main claims the admission (start
attempt must match; duplicate executions exit), runs the pipeline,
journals + settles the outcome (a pipeline exception becomes a
stalled outcome, never a silent vanish), then cleans up in finally:
registered cleanups, sandbox stop, mailbox delete, installation
token revoke last.

`TaskOutcome` is the consumer-side shape from the wave-2 brief
(status, issue, PR, head SHA, cost by role, findings, stall
reason). `TaskOutcome.normalize` adapts mappings/objects with alias
fields (`pr`, `cost`, `success`, ...) so the slice B seam is one
adapter at integration, not a rewrite.

## ARM start

`ArmJobClient.start_task` copies the live task template container
and merges admission env into it, so the start override cannot drop
the PEM secretRef or shared env. `start_sandbox` accepts only a
validated `SandboxSpec` (spike #3 boundary). Stop/status follow the
old crew's ARM shape, API version 2024-03-01.
