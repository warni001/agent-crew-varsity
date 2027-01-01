# Plan: inverted crew — loops in the box, authority behind the broker

Written Jan 1, 2027, from the design exploration in report.md
(same folder). Status: PLAN ONLY. Nothing filed, nothing built.
Owner decisions marked [DECISION]; estimates are estimates, with
the deploy cycle (owner-run deploy.sh) as the known slow loop.

## End state

Three postures, no fourth:

- **Loop box** (per-admission job + sandbox): planner, builder
  and reviewer loops live with their tools and the workspace.
  Holds exactly two things: a spend-only inference credential
  (direct model access; the dollar gate governs it) and — if the
  [DECISION] below lands yes — a narrowly scoped right to append
  usage events (tokens only) to the ledger.
- **Orchestrator**: admission, scheduling, gate, settlement,
  ledger. State and decisions, no GitHub/Azure authority. It
  requests privileged acts from the broker like any caller.
- **Broker**: the only holder of GitHub and Azure credentials.
  No model, no untrusted content. Typed operations only, policy
  enforced at the mouth: the existing ship protocol (apply_export,
  push, push_stall_evidence, create_pull_request,
  mark_pull_request_ready, merge_pull_request, list_reviews,
  get_pull_request) plus session/control ops. Authenticated
  callers, using the signing pattern session-create already has.

A run is **one admission, one job**: the receiver admits and
launches a Container Apps Job that executes the run as a chain of
**durable, idempotent steps** (state in storage, not in a living
process) and exits. The always-on surface shrinks to the receiver.

The **reviewer differs in kind**: a different provider/model from
the builder, via the registry — a config change, not a build.

## Explicitly NOT brokered

- **Inference.** The loop calls the model directly with a
  spend-only credential. Brokered inference was considered and
  rejected in-plan: it puts a new streaming proxy in front of
  every model call, against this codebase's documented wound
  (a post-delta stream error is unrecoverable). Blast radius of
  the exception is money, already gated.
- **Storage ledger write — [DECISION, currently "maybe"].** If
  yes: the loop appends usage events reporting TOKENS ONLY;
  pricing is derived on the trusted side from the registry, so
  the loop cannot invent a price or a settled row; counts are
  reconciled against provider usage at settlement; missing usage
  is estimated worst-case (existing settled rule). If no: usage
  events stream to the orchestrator, which appends — one extra
  hop, zero credentials in the box. Either form keeps the dollar
  gate fed per call, not per settlement.

## Sequence (prerequisite first; every slice leaves a working crew)

0. **Reviewer by kind.** Point the reviewer at a different
   provider/model in config; verify a live typed verdict on the
   new pairing. Config-only. ~Hours. Independent of everything.
1. **Broker extraction (GitHub/ship).** github.py moves behind a
   small service exposing the existing typed protocol; the task
   app becomes a broker client; the GitHub App credential moves
   to the broker; signing auth mirrors session-create. Bicep adds
   the app and re-points grants. ~1 hand day of code; elapsed
   time dominated by deploy cycles.
2. **Job-per-admission.** Receiver shrinks to admit-and-launch;
   the pipeline runs inside a per-admission job and exits. Do
   this BEFORE moving the loops, so the loops land in their
   final home once, not twice. ~1–2 days.
3. **Steps, not a pipeline.** Decompose the job's run into
   durable idempotent steps with storage-held state. Progressive
   — steps can be peeled off the monolith one at a time; each
   peel is its own slice. ~1–3 days spread across slices.
4. **Loops move, by role, in quick succession.** Builder first
   (its tools are already sandbox-side), then planner, then
   reviewer. The two-home state is a corridor: schedule these
   back to back. Includes the usage-append path per the
   [DECISION], and the inference credential scoping into the
   job. ~2–4 days total.
5. **Deletions.** Remove agent hosting from the task app; remove
   the harness's built-in shell from the builder's toolset (the
   1s file-poll path the #321 trace caught — one shell only);
   collapse the sandbox RPC surface to session/export/control;
   delete boundary-mocking tests that no longer mock anything.
   Expected net: package ~1,000–2,000 lines smaller (5–10%),
   one shell, one boundary, one credential holder.

Total estimate: ~5–9 focused days end to end, deploy-bound.
Scheduling constraint: Azure credits expire Jan 26, 2027,
20:34 UTC — crew-run slices burn credits, hand work does not;
sequence crew-dependent verification before the deadline or
accept paying real money after it.

## Risks named upfront

- **Stalls are the tax this system actually pays.** Every new
  boundary is a new place to stall. Mitigation is structural:
  steps are idempotent and re-runnable, state is in storage, and
  each slice ships behind the existing watcher/ledger discipline
  with the #321 run (12m30s, $0.02093066) as the baseline a slice
  must not regress beyond noise.
- **Broker accretion.** The broker stays small by rule: a new op
  requires the same scrutiny as a new credential. If it grows a
  model or a parser, the design has failed at its one job.
- **Skew during rolls.** Two images (later three) roll from one
  commit; the fence judges once, sandbox-side, for everyone —
  semantics have a single home by construction.

## Success measures

- A crew run whose task-side logs contain no agent thinking and
  no tool dispatch; the full trace lives in the job/sandbox.
- `grep` for the GitHub credential finds it in exactly one
  deployable.
- Wall clock and cost per run at or better than the #321
  baseline, mechanism overhead (per-op latencies in the trace)
  not regressed.
- One shell in the builder's toolset; one boundary for every
  privileged act; stalls attributable to a named step on a named
  side of the door.

## The completely different option (noted, not planned)

**GitHub as the state machine.** Delete the pipeline's private
state and run steps as Actions workflows: labels as state, PRs
and checks as the record, the ledger kept only for money. It is
the only alternative that removes a failure CLASS — every
disagreement between our state and GitHub's, which is most of
the stall ledger — instead of relocating it. Costs: Actions
latency and minutes, loss of the sandbox as it stands, less
runtime control. Recorded here so the choice is on paper: if
the stall tax ever exceeds the refactor tax, this is the spike
to run. (Per owner's doctrine: the platform is always alive and
waiting for free; never poll what can push.)

## Status update (Jan 1, 2027, owner decision)

Reviewed the same day by gpt-6.3-astra against the documented
current state (full review: research notes, varsity-inverted-builder/
astra-review.md; grade C+). The owner adopted Astra's alternative
as the starting point instead of this plan:

**Journaled Pipeline with a GitHub Effects Boundary** — keep the
current topology (queue transport, credential-free sandbox, gated
direct inference in the task runtime); extract GitHub effects as a
typed in-process interface first (no new app, no credential
migration); make ship and settlement recoverable with durable
intent records and a fact-driven ship reconciliation; the broker
becomes a separate service only after the interface and recovery
semantics are proven. Astra's sequence: slice 0 baseline and
known-waste removal (redundant harness shell, phase timings,
stall classification), slice 1 reviewer experiment, slice 2
effects extraction, slice 3 ship/settlement recovery, slice 4
selective checkpoints.

This plan is retained as the considered alternative: its broker
end-state remains the direction the effects boundary can grow
into, and its two named weaknesses (direct inference demotes the
dollar gate from authorization to accounting; the loop box makes
the sandbox less isolated than today's credential-free guarantee)
stand as constraints on any future version of it.
