# Kill fence (spike #1, implemented)

> **Design record, implemented.** Spike #1 design; production wiring described at the end. Current state: [architecture.md](architecture.md).

Verdict: **pass, with one irreducible race named below.** A hard job
stop after auto-merge is armed ends in `DISARMED_VERIFIED` or
`ALREADY_MERGED`, verified by reading PR state back from GitHub —
never a silent merge, never "cancelled" reported while still armed.
The spike design below is now the production wiring (Dec 20,
2026): GraphQL arm/disarm in `varsity/github.py`, fence in
`varsity/fence.py`, operator cancel/global-stop on the receiver,
and the pipeline ship step arming through the fence. (Arm order
changed Jan 1, 2027, issue #302: ship now arms immediately after
mark-ready, and the approval poll and CI watch run as disarm
guards — the fence's disarm path is what they feed. Current
state: [architecture.md](architecture.md).)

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
unacceptable, unattended auto-merge stays disabled;
branch protection alone is not the fallback.

## Proof

`tests/test_kill_fence.py` (15 tests, fakes only): hard stop after
arm; driver dies mid-disarm, reconciler finishes; already-merged;
merge during disarm; lost disarm response; transient disarm failures;
cancel before arm; cancel of unknown admission; cancel mid-arm;
late arm caught by audit; late arm that merged corrected, not silent;
closed-unmerged; global stop; idempotent cancel; Table-store CAS.

## Implemented wiring (Dec 20, 2026)

- Real GitHub client landed: `GitHubClient.arm_auto_merge` /
  `disarm_auto_merge` run the GraphQL
  `enablePullRequestAutoMerge` (with `expectedHeadOid` pinning
  the reviewed head, merge method MERGE) and
  `disablePullRequestAutoMerge` mutations against the PR node
  id read back over REST, under the varsity GitHub App
  installation token. The fence is constructed with that client
  in `entrypoints._build_services`; terminal state still comes
  from a fresh PR read, never the mutation response.
- Ship arms only through the fence, and only with
  `VARSITY_AUTO_MERGE_ARMING=on` (template default off: ship stops
  at READY for manual merge; deployed on Dec 20, 2026, verified
  live on the receiver, task app, and jobs). With arming on, the ship step marks
  the PR ready, then **polls for a write collaborator's
  approval at the exact reviewed head** (30s cadence, bounded
  by remaining task time; an outstanding changes-requested is
  terminal and stops the poll at READY), watches CI green,
  re-verifies approval/head, and only then calls
  `fence.arm_auto_merge`. Pending approval/CI at the watch
  bound settles READY, not armed.
- Operator cancel/global-stop are wired: HMAC-signed
  `POST /cancel` / `POST /global-stop` on the receiver persist
  fence intent first, then drive disarm externally; in queue
  mode the runner's 30s cancellation poll cancels the pipeline
  coroutine (no execution to ARM-stop), in job mode the
  receiver also stops the task execution. See
  docs/settlement-receiver.md.
- Reconciler scheduling is startup pass + signed `POST /reconcile`
  + 30-minute scheduled job (no in-process polling loop, PR #35);
  `reconcile()` itself is idempotent and tested.
- Still not done: fence row pruning after PR close + retention
  (noted in `fence.py` `list_records`; rows accumulate and the
  audit sweep scans the partition), and no backoff/sleep
  between disarm attempts — caller schedules retries.
