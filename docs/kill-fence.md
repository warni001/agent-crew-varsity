# Kill fence (Phase 2 spike #1)

Verdict: **pass, with one irreducible race named below.** A hard job
stop after auto-merge is armed ends in `DISARMED_VERIFIED` or
`ALREADY_MERGED`, verified by reading PR state back from GitHub —
never a silent merge, never "cancelled" reported while still armed.

## Why the old disarm failed

Stopping the task job does not disarm GitHub auto-merge; GitHub merges
when requirements complete regardless of crew processes. The old
crew's disarm was a cooperative Python `finally` — a hard-killed job
never runs it (#415 merged after a kill order).

## Design

State lives outside the job: one Azure Table row per admission
(PartitionKey `fence`, RowKey = admission id), ETag CAS on every
transition. States: `ACTIVE → ARMING → ARMED`, any non-terminal →
`CANCEL_REQUESTED` → terminal `DISARMED_VERIFIED` /
`ALREADY_MERGED` / `CLOSED_UNMERGED`. A reserved `__global_stop__`
row stops all admissions and arms.

Ordering rules:

1. Ship intent (repo, PR number, head SHA) is persisted **before**
   arming. No record ⇒ never armed; a cancel record names exactly
   which PR to disarm. Nothing enforcement needs lives in job memory.
2. Kill = persist `CANCEL_REQUESTED` first, then stop the job (or
   stop first — the record survives either way). Enforcement runs in
   an external process (receiver/liveness), never the dying job.
3. Admission and arming check the fence first; the arm path re-checks
   after arming, so a cancel landing mid-arm is undone by the armer.
4. Terminal state is assigned only from a fresh PR read, never from
   the disarm call's response (lost response ≡ failed disarm until
   verified). Still armed ⇒ stays `CANCEL_REQUESTED`, reconciler
   retries; the task is not reported cancelled.
5. The reconciler also audits `DISARMED_VERIFIED` rows: GitHub has
   no arm/disarm CAS, so an arm call in flight during a cancel can
   land after the cancel terminalized. The audit disarms a late arm,
   or corrects the record to `ALREADY_MERGED` if it merged first.

## The irreducible race

Once armed, if merge requirements complete before the disarm reaches
GitHub, GitHub merges. No client fence retracts that.
`ALREADY_MERGED` is the honest terminal state — loud, distinct from
cancelled. The fence shrinks the window to exactly that race: kill
intent is durable when recorded, disarm doesn't depend on the job,
outcome is always verified and classified. If even that window is
unacceptable, unattended auto-merge stays disabled (FEATURE-MAP §2.3);
branch protection alone is not the fallback.

## Proof

`tests/test_kill_fence.py` (15 tests, fakes only): hard stop after
arm; driver dies mid-disarm, reconciler finishes; already-merged;
merge during disarm; lost disarm response; transient disarm failures;
cancel before arm; cancel of unknown admission; cancel mid-arm;
late arm caught by audit; late arm that merged corrected, not silent;
closed-unmerged; global stop; idempotent cancel; Table-store CAS.

## Not done here

- Real GitHub client (GraphQL `enablePullRequestAutoMerge` with
  `expectedHeadOid`, `disablePullRequestAutoMerge`, node-id lookup) —
  protocol only; needs the varsity GitHub App identity (Phase 2).
- Table store is fake-tested, not live-tested (same status as
  `store.py`); row pruning after PR close + retention is production
  wiring, noted in code.
- Reconciler scheduling is startup pass + signed `POST /reconcile`
  + 30-minute scheduled job (no in-process polling loop, PR #35);
  `reconcile()` itself is idempotent and tested.
- No backoff/sleep between disarm attempts; caller schedules retries.
