# Agent-Crew → Pydantic AI: Feature Map

> **Status Dec 20, 2026 — historical planning document.** This map was
> written Dec 12–13, 2026 for Astra planning and is kept as that record;
> it is not a description of current behavior and its dated status lines
> below are not current. Current behavior lives in `README.md` and
> `docs/architecture.md`. Short current-state summary, verified against
> `varsity/*.py` and `infra/` in this repo (not against the live deployed
> environment):
>
> - Transport: `infra/main.bicepparam` defaults to the queue task
>   transport and HTTP sandbox transport; the task/sandbox jobs and blob
>   mailbox remain as the rollback transport.
> - Roles: planner, builder, and auditor default to Sol in code; bicep
>   wires the reviewer to Luna, and the trajectory judge uses the
>   reviewer deployment, so it runs Luna under that wiring. No role
>   defaults to Astra.
> - Money: the dollar gate is the sole cost authority, with a builder
>   200k per-request input cap as the overflow backstop (builder only).
>   Missing usage on a priced deployment charges a labeled estimate and
>   keeps the work; an unknown deployment fails closed.
> - Ship: with auto-merge arming on, the ship step polls for
>   collaborator approval at the reviewed head before arming
>   (changes-requested stops the poll; expiry returns READY).
>   `infra/main.bicepparam` defaults arming to `off` unless
>   `VARSITY_AUTO_MERGE_ARMING=on` is set at deploy time. Deployed
>   arming is on as of Dec 20, 2026, verified live on the receiver,
>   task app, and jobs; the template default remains off.
> - `StepPersistence` (§2.5) was never built.

**Date:** 2026-12-12 · **Source system:** `warni001/agent-crew` at `e7e8d28` (main, verified live) · **Target:** Pydantic AI + Pydantic AI Harness (MIT, Python)
**Status:** Plan approved by owner Dec 12 ("I'm good with the plan"), amended through two review rounds plus post-review decisions Dec 12–13. Repo created: public [`warni001/agent-crew-varsity`](https://github.com/warni001/agent-crew-varsity) on `main`, seeded with README + this document as `FEATURE-MAP.md`. Phase 0+1 built by hand Dec 13 night; Phase 2 pipeline built Dec 14 and integrated at `94c21d1` (207 passed, 15 skipped, mypy strict); [PR #1](https://github.com/warni001/agent-crew-varsity/pull/1) merged Dec 14, main at `84196f0`, CI + images publish green, both GHCR packages pull anonymously. Branch protection is on (strict `test`/`build (runtime)`/`build (sandbox)`, 1 approval with stale-dismissal, enforce admins, no force pushes or deletions) — direct pushes to main are blocked, hand work included. First `deploy.sh` run (Dec 14 ~01:15 EST) created the vault and stored the webhook secret, but the receiver/task apps failed to provision because the `github-token` secret was not in the vault. Owner created the GitHub App Dec 14 evening (App ID 6222842, installation 193013079, repo-only) and re-ran `deploy.sh` with the `84196f0` images: infra fully landed, receiver live, repo webhook active (issues only). Approval model settled Dec 14: crew PRs are App-authored and reviewed/approved by muse-code-agent (write collaborator); hand PRs are authored muse-code-agent and approved by the owner. Owner numbers confirmed Dec 13–14: region westus3, model capacity 500 each, App Insights/Log Analytics cap 0.1 GB/day.

**Status update Dec 15, 2026.** Astra whole-repo review (Dec 14) findings filed Critical #3–#7, High #8–#11, Mediums #12, plus #13 (configurable budget stop/cutoff); fix waves 1–4, #19/#20, and the mediums all merged, zero open issues before #33. First organic task [issue #33](https://github.com/warni001/agent-crew-varsity/issues/33): attempt 1 stalled on Foundry endpoint form (404, cost unknown, unresolved flag blocked admissions); endpoint wiring fixed to agent-crew's proven shape (classic endpoint derivation, `/openai/v1/`, `api_version="preview"`, `max_retries=0`, PR #36) and receiver 60s polling loop killed (PR #35; webhook wake + startup pass + 30-minute reconcile garbage collection). Attempt 2 proved spike #2 provider fidelity live (planner $0.050744 exact), then build stage died on Azure Table `EntityProperty` INT64 shape. Deploy machine then built and merged Dec 15 (main `377cea6`): CI auto-deploy with rollback watch (PR #37), smoke job + operator unresolved-clear (PR #38), shape fix + docs/azure-shape-audit.md (PR #39) — copied from agent-crew's proven deploy/smoke/rollback, not reinvented. Bootstrap is one owner `deploy.sh` run (SP, repo secret, smoke job); Dec 15 bootstrap exposed two deploy.sh defects since fixed: self-pull mid-run skipping blocks (now re-exec once on HEAD move) and image auto-fetch hiding a failed-deploy run's published images (now selects by publish-job success). #33 resumes after the deploy machine is proven end to end. Current architecture: docs/architecture.md.

**Review amendments (2026-12-12).** A third-party reviewer (Copilot, against this repo's code) reviewed the first draft; the owner approved incorporating the findings. Verdict: *amend first, then spike* — not a full rebuild yet. What changed and why:

- **Budget semantics corrected (§2.2, §3):** `window='run'` is per `Agent.run()`, not per task — the original sketch gave each role its own $3. The cap is now keyed to one stable issue-admission identity across all roles; count-only budgets omit the ceiling (`usd=0` means exhausted). $190 is explicitly a stop line, not a hard maximum, and the current fail-open is missing usage priced $0 — not unknown-model pricing, which the first draft misstated.
- **Kill fence promoted to spike #1 (§2.3, §5):** job stop does not disarm GitHub auto-merge; the current disarm is a Python `finally` (cooperative cancellation only). Cancellation must be durable and externally enforced, or unattended auto-merge stays off.
- **Builder isolation restored (§2.4, §6):** `LocalWorkspace` shell is unrestricted; env scrubbing is not a boundary. The separate sandbox job is not dropped until credential separation is proven.
- **Checkpointing honesty (§2.5):** push-always fails if the job dies before pushing; unpushed-edit loss must be an explicit acceptance or durable workspace checkpoints added. Custom `StepStore` deferred until crash losses are measured.
- **Typed plan minimalism (§2.1.1):** validators must not rebuild the plan gate as `ModelRetry` loops; type only what later code acts on. API name corrected to `output_type=`; versions to be pinned exactly.
- **Reviewer repair routing (§2.3, §4):** builder-only repair was already disproven in current code (`fault_target='plan'` routes to planner); the "open question" framing is removed.
- **Branch sync ordering (§2.3, §4):** sync before final test + review, or rerun both after any sync.
- **Settlement recoverable state + test-pollution invariant (§2.3, §2.4).**
- **Phasing (§7):** phase 1 is cost features only (price table, usage normalization, shared spend gate); webhook/settlement/shipping/preservation/infra rebuilds are sequenced after spike results. Cheapest experiment specified in §5.

**Round-two review (2026-12-12, same reviewer).** Approved Phase 0 offline testing; held live model calls and Phase 2 on two spend blockers: (1) post-response caps permit overspend — proposed conservative pre-reservation of worst-case exposure for both $3 and $190; (2) a failed post-call write or missing usage can leave the next admission undercounting — proposed a durable reservation kept, with admissions blocked until reconciled. **Owner decision, recorded as decided (§2.2, §3):** $190 stays a stop line, not never-incur-above; pre-reservation declined — the $10 cushion between the $190 stop and the $200 credit absorbs the one-crossing-call overshoot, so reservation would protect the number, not the money. The accounting-failure concern is adopted without reservation machinery: Table writes are retried on transient failure, and a write that ultimately fails (or missing usage) fails loud and blocks admissions until reconciled. Phase 0 is approved and extended with concurrent-admission and ambiguous-write cases (§5).

**Post-review decisions (Dec 12–13).** Owner approved the plan and created the repo (public, `main`, README + `FEATURE-MAP.md`). Infrastructure: **new resource group, new everything**, all created via a new `deploy.sh` in the varsity repo using the same bicep+script technique as agent-crew; the owner runs it from his Mac, the assistant never runs `deploy.sh`. **Teardown is not automated** — enumerated, deleted individually by hand on the owner's word; no auto-delete of the resource group; soft-deleted Cognitive Services and purge-protected Key Vault handled explicitly (§2.4). Build direction: clean and right, really leverage Pydantic validation + Pydantic AI/Harness — typed interfaces everywhere downstream code checks, prose only for human judgment, external payloads (Azure/GitHub) parsed into models at the boundary (§2.6). mypy with the Pydantic plugin, strict from day one; CI runs mypy + pytest from the first commit (§2.6). Observability via OpenTelemetry to Application Insights, tail-based retention because stall debugging is ex post facto (§2.6). Phase 0/1 were then built by hand the same night and Phase 2 on Dec 14 (see Status); Tier 2 durable execution is **not planned** — checkpoints are welcome, but no paid always-running scheduler; Azure Durable Task Consumption priced at $0.003/action (~$0.15–$0.60/task estimated) and left out unless crash losses are measured. Tier 1 step persistence + push-always git is the recovery story.

---

## 1. Background (for a reader with no prior context)

**What agent-crew is.** A self-built autonomous coding crew running in Azure Container Apps. It watches GitHub issues in its own repository; an issue tagged `crew-task` is picked up and worked end-to-end by four LLM role agents — planner, builder, reviewer, merger — plus two tool-free diagnostic turns (auditor, stall diagnosis). The builder edits code in an isolated sandbox job, opens a draft PR, the reviewer signs off (or requests changes) at a pinned head SHA, and deterministic workflow code arms GitHub auto-merge or merges directly. The system was built largely by the crew itself and by hand, over roughly three weeks (Nov 20 – Dec 12, 2026), and reached ~1,505 passing tests.

**Why a restart is on the table.** Measured performance: completion rate rose from a 12.8% baseline to ~38.7–41.7% after a routing redesign, but stalled runs cost more than finished ones ($1.37 vs $0.81 average; $105.446 total spend). A stall analysis of 114 incidents attributes failures by layer (inferred, ±20%): settlement/merger semantics ~33%, builder ~20%, planner ~12%, gate-shape ~10%, routing/loop ~8%, tool/grant ~5%, sandbox ~5%, model ~5%, spend cap 2%. The most recent trial merged its PR only after hand intervention, a defect fix in the test suite, and an in-flight run ignoring a kill order. The owner's assessment: "a loss somewhat salvaged, not a win." The question is whether the accumulated machinery is an asset or the problem.

**Constraints (hard).**

- **No real money.** The only funding is a $200 Azure trial credit (a partner's subscription). No subscriptions, no Enterprise tiers, no always-on database (Postgres/Redis) that bills by the hour. Anything requiring payment outside the trial credit is disqualified — this already eliminated Claude models in Azure Foundry (marketplace billing; trial credits don't cover it), Copilot subscriptions, and LiteLLM proxy budgets (per-model budgets are Enterprise-only; virtual keys need Postgres).
- **Spend caps are the owner's numbers:** $3.00 per task, $190 global stop against the $200 credit, and a hard deadline shutdown 2026-12-26T20:08:36Z when credits expire. No number that can spend, delete, or shut anything down goes live without the owner's explicit word on that number.
- **Models are credit-driven, not preference-driven.** Current deployments on the Foundry account: `gpt-6.2-sol` (all roles by default), `gpt-6.3-astra`, `gpt-6-luna`, `gpt-5-4-mini`, `deepseek-v4`. *(Dec 20, 2026 correction: that was the old account inventory. Varsity's bicep deploys only Sol, Astra, and Luna; planner/builder/auditor default to Sol, bicep wires the reviewer — and with it the trajectory judge — to Luna, and no role defaults to Astra.)* GPT-6.2's documented reception is poor (unparsable output, blocker concealment); the owner would not choose it with real money. Any design must be model-agnostic enough to swap when funding changes.
- **Attribution:** crew work is authored under a dedicated GitHub identity (`foundry-agent-crew`); the owner does not claim ownership of crew-authored work. Hand work uses separate identities.
- **No admin bypass, ever.** Branch protection is respected; branch sync is merge-based.

**Why Pydantic AI + Harness is the candidate.** The owner is familiar with Pydantic. Pydantic AI is a typed agent framework (structured output validated against Pydantic models, tools as typed functions, dependency injection, model-agnostic providers including Azure OpenAI). Pydantic AI Harness is its capability library: a ready-made `Coder` coding agent composed from replaceable capabilities (filesystem, shell, repo context, sub-agents, context management, loop detection), plus `SpendLimits` — dollar budgets over run/day/month/total windows with pluggable counter storage. Both are MIT and run in-process; no hosted runtime, no subscription. The fit hypothesis: the crew's hard-won parts (cost discipline, deterministic gates, settlement skepticism) port as *design*, while the layers that generated half the stalls (router, plan gate, transcript-inferred settlement) are dropped by topology rather than fixed again.

**How to read the buckets.**

| Bucket | Meaning |
|---|---|
| **PORT** | Code or design moves essentially as-is. |
| **MAP** | Clean equivalent exists in Pydantic AI / Harness; adopt it, delete ours. |
| **REBUILD** | No equivalent; rewrite as deterministic code the owner controls. Smaller than what it replaces. |
| **DROP** | Do not carry. Stall family, dead knob, or machinery whose cost exceeded its value. |

Facts below are verified against the live repository at `e7e8d28` unless marked *(inference)*.

---

## 2. Feature map

### 2.1 Roles and agent loop

| Crew feature (source) | Bucket | Pydantic equivalent / rebuild sketch | Notes / risks |
|---|---|---|---|
| Builder role + custom file/edit/search tools (`crew/tools.py`, 2,086 lines; `remote_tools()` via sandbox RPC) | **MAP** | Harness `Coder` capability: `FileSystem` (read/write/edit/list/grep, workspace-scoped, `.git`/`.env`/secrets read-only), persistent `Shell`, `RepoContext`, context clearing, JSON argument repair, loop detection | Directly addresses builder layer (~20% of stalls: patch-apply failures, compaction). Shell is unrestricted by default and **not confined to the workspace** — file-tool scoping does not confine shell commands. Isolation boundary is §2.4's open problem, not solved by adopting `Coder`. |
| Planner role + plan format (Behavior Gherkin + Files list) | **MAP** (typed agent; gate dropped) | Planner = Pydantic agent with `output_type=Plan` (see §2.1.1). Gherkin scenarios and acceptance criteria are validated fields, not prose; enforcement is the schema, repair via `ModelRetry` in-run. Plan is typed input to the builder, never a gate that can stall settlement | Plan-gate family: five-plus fixes; rejections migrated from format to content; planner does not repair named defects across replans (verified Dec 6–7, still true Dec 11). The failure was enforcement living outside the model call — prose plan + regex gate + lost rejection reasons. Structured output moves enforcement into the schema: the model cannot return a plan that isn't shaped right, and defects are named back to it in the same run. |
| Plan gate (Gherkin parser, executability checks, rejection recording; `orchestration.py` `_behavior_problem`, `_plan_executability_problem`) | **DROP** (replaced by minimal schema validation) | Only hard deterministic checks for security/scope boundaries survive as validators; plan-quality predicates do not move into the schema (see §2.1.1) | See above. `plan_incomplete` never settles a task itself; it surfaces inside loop/cap stalls. Moving the current gate predicates (`orchestration.py:286,518,610,672`) into validators changes the retry mechanism, not the failure mode — the gate as a stall-capable stage must actually die, not relocate. |
| Reviewer role, structured verdict, sign-off pinned to head SHA (`record_sign_off`, `check_review_sign_off`) | **MAP** + **REBUILD** | Reviewer = Pydantic agent with `output_type=Verdict` (validated structured output replaces prose parsing), run in a read-only workspace so no shell/edit tools are even offered. Head-SHA pinning and sign-off persistence stay deterministic code | Structured output kills a class of parse failures. Read-only workspace narrows the toolset by construction — stronger than today's tool allowlist. |
| Merger role (reports delivery status; workflow actually merges) | **DROP** | Deterministic ship step reports its own outcome | An LLM narrating what deterministic code did is pure settlement-semantics risk (~33% layer). The merger skill's own constraint — "never report armed as merged" — exists because it happened. |
| Auditor turn (test vs plan vs implementation prescription, JSON-only) | **MAP** | Typed agent, `output_type=Prescription \| None`, tool-free, evidence assembled by deterministic code | Clean fit; validation retry replaces hand-rolled JSON parsing (`_parse_audit_reply`). Keep the "return null unless evidence supports a verdict" contract as a typed `None`. |
| Stall diagnosis turn (`diagnose_stall`, JSON-only, null-biased) | **MAP** | Same pattern as auditor | Keep only if stall-fix filing (below) is kept. |
| Router (`crew/router.py`, state→agent transition table) | **DROP** | Deterministic pipeline calls agents in fixed order; entry state (open PR? findings?) read by code, not routed by table | Thin routing was the one fix with measured before/after — but it renamed loops into named stalls. In a fixed pipeline there is nothing to route. Routing/loop ~8%. |
| Delegation messages, curated reviewer handoff, transcript chaining (`chain_only_agent_responses`, session handling) | **DROP** | Each agent run gets explicit typed inputs; message history passed only where wanted | A whole category of orphan-tool-result and chain-corruption workarounds exists because transcripts were the interface between roles. Typed inputs delete the category. |
| Sub-agent delegation | **MAP** (off by default) | `Coder` bundles `SubAgents` (`delegate_task`); Harness instructs GPT models not to delegate unprompted (measured behavior). Recommend `sub_agents=False` initially | Delegation multiplies cost; crew never had it and didn't miss it. Revisit only with per-delegate budgets. |
| Role skills/prompts (`skills/*/SKILL.md`, Ponytail checklist injection) | **PORT** (content) | Planner/builder/reviewer/auditor instructions become agent `instructions=`; repo `AGENTS.md` loads via `RepoContext`; Harness also supports `SKILL.md` procedures natively | Merger skill dies with its role; planner skill content becomes the `Plan` schema + instructions. Ponytail rules port as instructions text. |
| Reasoning-effort knobs per role, model-per-role config | **PORT** | Per-agent model string + model settings | Keep the env-knob shape; deployment names, not model names. |
| Manager model knob, max-rounds knob (both documented unused) | **DROP** | — | Dead knobs retained for compatibility; a restart is when they die. |

### 2.1.1 The typed plan — minimalism constraint

The planner survives; the prose plan and its gate do not. But the reviewer's warning is the design constraint here: **validators must not rebuild the plan gate as `ModelRetry` loops.** The current gate requires Gherkin structure, a minimum scenario count, a negative scenario, and concrete Then values (`orchestration.py:286`), and validates file declarations, read/list evidence, paths, and executable commands (`orchestration.py:518,610,672`). Moving those predicates into schema validators changes the retry mechanism, not the failure mode — structural validation does not establish that the plan is correct.

Principle, narrowed: **type only data that later code must act on.** Everything else stays prose.

Typed (later code acts on it):
- `files_touched: list[FileChange]` — `path` + `change_kind` enum (create/modify/delete). The pipeline stages named paths and checks protected-path rules against this list; that is a security/scope boundary, so a hard deterministic check is appropriate. Path existence is checked by pipeline code against the repo tree, not as a universal model-retry acceptance condition.
- `acceptance_criteria: list[str]` — a small set of observable criteria the reviewer judges the diff against. Non-empty; no digit/backtick/concreteness predicates.
- `scenarios` (Given/When/Then) may be carried as structured text for the reviewer, but **no universal acceptance conditions**: no required negative scenario, no executable-When predicate, no minimum count. Those were gate predicates; they do not return as validators.

Prose (judgment a human or reviewer reads): `approach`, rationale, risk explanation, uncertainty, out-of-scope notes. Mechanically interpreting `out_of_scope` prose against a diff, live-validating issue references, or validating expected symbols are all gate-rebuilding and are explicitly out.

Hard deterministic checks remain where they belong: security and scope boundaries enforced by pipeline code (protected paths, explicit staging, clean tree — §2.3), not by asking the model to retry until its plan satisfies a predicate.

The builder receives the typed fields plus prose as input; the reviewer receives criteria plus diff. Validation failure on the typed fields returns as `ModelRetry` naming the defect, bounded by the agent's retry limit — and that bound matters: an unbounded schema-repair loop is the plan gate with better error messages.

API note: current Pydantic AI uses `output_type=Plan`, not the older `result_type=`. Pin exact compatible `pydantic-ai` / `pydantic-ai-harness` versions before writing any of this; Harness is 0.x and examples rot between minors.

### 2.2 Costing, caps, ledger

| Crew feature (source) | Bucket | Equivalent / sketch | Notes / risks |
|---|---|---|---|
| Price table `crew/model_prices.json` (per-deployment input/cached/cache-write/output rates, context-tiered rows) | **PORT** | Becomes the `price=` callable for `SpendLimits` | The owner's costing beats framework defaults: per-role + per-model, cache-aware. See §3. |
| Price refresh from Azure retail catalog (`crew/prices.py`, `scripts/refresh-model-prices.py`) | **PORT** | Unchanged; feeds the same JSON | Verified working; no Pydantic equivalent needed. |
| Spend tracking middleware (`crew/clients.py` `_SpendMiddleware`, `CountingChatClient`; `crew/spend.py` `SpendTracker`) | **MAP** | `SpendLimits` capability hooks every model request; `UsageLimits(cost_limit=…)` per run | Deletes client-wrapping. Risk: coverage of *internal* calls (compaction, sub-agents, provider retries) must be verified — spike #2. |
| Per-task cap $3.00 + per-task time limit 59 min (`task_limits`, `TaskLimitExceeded`) | **MAP** + **REBUILD** | Cap keyed to **one stable issue-admission identity** across every role, repair, audit, and diagnosis: scoped persistent counter (e.g. `Budget(usd=3, window='total', scope=lambda ctx: ctx.deps.admission_id)`), **not** `window='run'` — Harness mints a `run` counter per `Agent.run()`, so planner/builder/reviewer as separate runs would each get a fresh $3 and scope does not turn that into a shared task budget. Time limit stays a deterministic deadline check / run timeout. `WrapUpAtLimits` turns the last allowed request into a final answer instead of losing work | Cap stalls were only 2% — the cap works. Current crew leak to not reproduce: stall diagnosis starts a fresh `task_limits` context (`main.py:406`) vs the main attempt (`main.py:494`), so diagnosis spend escapes the task cap today. Required test: spend across multiple role runs under one admission ID shares the $3 cap. |
| Global stop $190 of $200 (`crew/credit.py` `STOP_FRACTION=0.95`, `should_stop`) | **MAP** | `Budget(usd=190, window='total')` — counter never expires | **$190 is a stop line, not a hard maximum — owner decision, Dec 12.** Post-response accounting: the call that crosses the threshold completes; concurrent runs can each pass before any records (Harness documents the same overshoot). The reviewer proposed conservative pre-reservation of worst-case exposure; the owner declined. Priced: Sol at $2/M input, $10/M output, worst-case single call ≈ $0.56 (200k uncached input + 16k output cap), so stop-line overshoot is roughly one crossing call — ~$0.56 on Sol, a few dollars on Astra long-context ($16/M input). The $10 cushion between the $190 stop and the $200 credit absorbs that many times over; pre-reservation would protect the number $190 itself, not the money. Note: the current crew sets no max output tokens (`clients.py`/`roles.py`), so worst-case exposure is unbounded today — if reservation is ever adopted, the output cap is an owner number, and retries multiply the exposure. **Dec 20, 2026 correction:** in varsity the unresolved-request flag serializes gate-routed billable requests crew-wide, so concurrent runs do not each pass unrecorded; role output caps exist (builder 32,768), and only the builder has a 200k per-request input cap, bounding a builder call at $0.82768 worst case (200k cache-write input × $2.5/M + 32,768 × $10/M Sol rates; $0.72768 if the input is uncached at $2/M). See §3. |
| Hard deadline 2026-12-26T20:08:36Z | **PORT** | Deterministic check before admitting work and before each agent run; refuse, don't start | No framework equivalent; trivial code. |
| Ledger: Azure Table events (spend rows with `by_role`, settled, heartbeat, shell audit, call counts) (`crew/ledger.py` `TableLedger`) | **PORT** (storage) + **REBUILD** (schema) | Same Table storage account; spend counters live in the `SpendLimits` store (§3); event rows slimmed to what settlement/reporting actually reads | Today's ledger doubles as settlement state — that coupling is part of the 33% layer. New schema: counters + append-only outcome rows, nothing inferred. |
| JSONL ledger fallback (`crew-ledger.jsonl`, local dev) | **DROP** | In-memory store for local runs | The JSONL file caused the #415 test-pollution stall (tracked into a preserved branch, ship gate refused a passing builder). Harness files are gitignored by design; don't reintroduce a repo-root state file. |
| Call counting (model/tool calls per role) | **MAP** | Usage objects on run results; OpenTelemetry traces to Application Insights (§2.6) | Keep counts in outcome rows for cost forensics. |
| Fail-open pricing — open decision #453 | **REBUILD** (close it) | Missing usage charges a labeled estimate on priced deployments (Dec 20, 2026); unknown deployment fails closed; `on_unpriced='raise'` + owner price callable | **Corrected by review:** the current fail-open is *missing usage data* priced at $0 (`crew/spend.py` `price_usd`: "None usage costs $0"), and missing cache-write details silently fall back to ordinary input pricing. Unknown-model pricing is *not* fail-open today — `deployment_prices` fetches catalog rates and raises if none exist. The new system must never price absent usage at $0 (since Dec 20, 2026: a labeled conservative estimate on priced deployments, fail loud on unknown deployment), and every billable path must be inside the gate: the deploy smoke call currently uses an untracked plain client (`clients.py:344`) — reserve/account for it or explicitly exclude it from what $190 bounds. Streaming rule, stated explicitly: current task calls reject streaming while task limits are active and the middleware skips stream accounting; the new system either rejects streaming under budgets or proves stream usage is recorded — no silent third option. Provider-level retry attempts remain unproven from the current wrapper and must be counted or bounded. |

### 2.3 GitHub integration and settlement

| Crew feature (source) | Bucket | Equivalent / sketch | Notes / risks |
|---|---|---|---|
| Issue discovery/polling, `crew-task` label, hold semantics (`stalled` label + body-edit requeue) | **REBUILD** (slim) | Poll or webhook → admit one task; state read from GitHub + outcome rows | Keep label-as-admission. The two-step resume ritual (remove label AND edit body, because ledger generation keying) is settlement-state complexity — design resume as explicit re-admission instead. |
| Webhook receiver + HMAC + dispatcher dedup (`crew/receiver.py`, `webhook.py`, `dispatch.py` TableStore) | **PORT** | Same shape: verify signature, dedup delivery, start job | Worked; wake-on-delivery was verified live after a cold-start miss. Keep admission ≠ delivery distinction in reporting. |
| Dedup / generation keying (`task_generation`, settled markers, report markers in `feedback.py`, 835 lines) | **REBUILD** (minimal) | One idempotency key per (issue, admission); outcome row written once | `feedback.py` is where settlement semantics accreted. Rewrite from the invariant: *attempt returned* ≠ *issue settled*; settlement is a deterministic function of PR state + outcome row. |
| Settlement (close issue, post summary, tag stalled, file stall-fix issues) | **REBUILD** | Deterministic, with **recoverable settlement state**: attempt outcome recorded separately from settlement completion; each GitHub side effect (comment, close, label) persisted and reconciled independently; "done" means required effects verified against live GitHub state | Largest stall layer (~33%). An outcome row cannot atomically commit with a GitHub comment or issue closure: crash after recording outcome but before closing must remain retryable; lost response after posting must not duplicate comments. `StepPersistence` does not journal deterministic GitHub calls made outside agent tools — journal them in pipeline code. Stall-fix auto-filing: keep only the diagnosis→issue path if it demonstrably files real defects; otherwise drop. |
| Ship step: arm auto-merge pinned to approved head, direct-merge fallback when already eligible, CI wait (`_ship_once`, `_watch_auto_merge`, `merge_pr`) | **PORT** (design) / **REBUILD** (code) | Same algorithm, fresh code: verify approval at head → arm auto-merge → watch → report armed vs merged distinctly | This logic encodes real GitHub behavior learned the hard way (PR #307 killed `pr_blocked`). Port the algorithm and its tests' scenarios, not the code. |
| Branch sync before merge (merge main into task branch; no rebase, no admin bypass) | **PORT** | Deterministic git step in pipeline, **ordered before the final test gate and review** | Owner rule, decided #452. Ordering is load-bearing: sync changes the tree and head SHA, invalidating test proof and reviewer sign-off obtained before it (tested-tree fingerprint includes the merge base, `tools.py:1657,1665`; ship requires approval for the current head, `tools.py:1116`). Sync first, then test and review the resulting head; if sync must happen later, rerun the suite and re-approve the new head before merging. |
| Tested-tree gate (fingerprint of tree that passed tests must match shipped tree) | **REBUILD** | Pipeline runs full suite itself before opening/updating PR; records tree hash in outcome row | Mechanical gate replaces builder-reported test success. Builder claims are not evidence. |
| Ship gate (protected/ignored files in commit history refused) | **REBUILD** (narrower) | Pipeline stages explicitly (`git add` named paths), checks `git status` clean, refuses protected paths | The gate was correct in #415; the failure was pollution + preservation interaction. Explicit staging prevents the class. |
| Preservation/resume of builder work (checkpoint branch push, `_preserve_builder_work`, sandbox `_preserve_work`) | **REBUILD** (simpler) | Workspace branch pushed by pipeline at defined boundaries; resume = new admission on same branch with findings attached | Preservation created poisoned-branch resume (requeue died on its own tracked ledger file; #414 still open). Push-at-boundaries + explicit re-admission removes the special state — but pushing only helps if the job survives long enough to push (§2.5). Current preservation is an explicit RPC (`sandbox.py:118`; worker snapshots/pushes only on request, `sandbox_worker.py:94,171`); a worker dying mid-tool before the push loses its edits. Either durable workspace checkpoints at defined boundaries, or explicitly accept losing unpushed edits and resume from the last pushed head — state which, in the design, before implementation. |
| Reviewer findings loop (repair PR, re-review, replan-after-repair) | **REBUILD** (bounded) | Fixed loop in pipeline with **structured fault routing preserved**: reviewer verdict carries `fault_target`; `plan` routes back to the planner, `build` routes to the builder, both paths hard-bounded (owner's rule: second stall = hand-fix, no round 3) | Builder-only repair is already disproven by this repo: current code routes `fault_target='plan'` to the planner (`orchestration.py:2787`, `tools.py:971`), pinned by acceptance test (`test_router_transitions_acceptance.py:398`). Findings that invalidate scope, files, or approach cannot be repaired by the builder alone. Preserve the plan-vs-build distinction as typed data; never infer it from reviewer prose. |
| Verify-only tasks ("Verify PR #n"), entry-state routing (#454) | **REBUILD** | Pipeline entry reads PR state; if open PR exists, skip builder, go to review | Keep the capability; drop the router table that implemented it. |
| Blocked-by reconciliation (`reconcile_blocked_tasks`, native blockers) | **PORT** if used; else **DROP** | — | Verify actual usage before carrying; *(inference)* low value at current task volume. |
| Heartbeat/liveness job, smoke job | **PORT** | Same Container Apps jobs, slimmer | Cheap insurance; keep. |
| Kill/cancel semantics | **REBUILD** (Critical; spike #1) | **Durable, externally enforced cancellation fence**: stop admission → disarm GitHub auto-merge → verify disarmed → define the irreversible already-merged case. Cancellation state persisted outside the job so it survives the job | Job stop + branch protection does **not** disarm auto-merge: GitHub can merge after the task job has stopped. Current disarm is a Python `finally` (`orchestration.py:1926`; arm at `tools.py:1129`) — cooperative cancellation while the process is alive; a hard-killed job may never run it. The #415 in-flight run ignored a kill/delete order and merged; this is a live failure mode, not a hypothetical. Required test: hard job stop after auto-merge is armed. **If the fence spike fails, unattended auto-merge stays disabled** — branch protection alone is not the fallback. |

### 2.4 Execution environment and infra

| Crew feature (source) | Bucket | Equivalent / sketch | Notes / risks |
|---|---|---|---|
| Sandbox worker job (separate Container Apps Job, blob mailbox RPC, token dropping, protected-path checks) (`crew/sandbox.py`, `sandbox_worker.py`) | **PORT** (boundary) / **REBUILD** (mechanism) | Keep untrusted shell execution in a separate, unprivileged builder environment away from pipeline credentials and identity; narrow credential broker if the builder needs any credential at all | **Corrected by review:** the first draft proposed `Coder` + `LocalWorkspace` in the task job with env scrubbing. Harness is explicit that the local shell is unrestricted and not confined to the workspace; scrubbing a child process's environment is not equivalent to separating builder execution from pipeline credentials. Current crew launches a separate sandbox job (`sandbox.py:203`) and removes token variables from the worker process itself (`sandbox_worker.py:21,238`) because they had appeared in the builder environment. Do not drop that boundary until the new execution model proves the builder cannot access pipeline files, credentials, or identity. The RPC mailbox mechanism may be replaced; the separation may not. |
| Builder shell allowlist/policy (`build_builder_shell_policy`, script denial) | **DROP** (mostly) | Unrestricted shell in container; protected paths read-only via `FileSystem`; network egress is the real control | Allowlists match first token only; `git`/`python` spawn anything — guardrail against accidents, not a boundary (Harness docs say the same). Crew's shell-audit ledger rows: keep command logging via tracing if cheap. |
| Model clients: classic Azure OpenAI endpoint (Entra ID) + LiteLLM `azure_ai/` route for Foundry inference (`crew/clients.py`) | **MAP** + verify | Pydantic AI Azure provider; deployment name as model | Must verify: Foundry deployment-name handling, tool calling, cache-token usage fields, reasoning-effort settings. LiteLLM dependency likely drops entirely. Spike item #1. |
| Container Apps: receiver app, task job, sandbox job, liveness job, smoke job; bicep; `deploy.sh` | **REBUILD** (new everything) | **New resource group, new everything** (owner decision Dec 12): receiver app + task job + builder sandbox job + liveness, all created via a **new `deploy.sh` in the varsity repo** using the same bicep+script technique as agent-crew | Sandbox job stays until builder credential isolation is proven another way (§2.4 row 1). `deploy.sh` runs as the owner from his Mac; the assistant never runs it. Serialize deployments. **Teardown is not automated**: resources are enumerated and deleted individually by hand on the owner's word; no auto-delete of the resource group, ever; soft-deleted Cognitive Services (name held 48h, purge per-location) and purge-protected Key Vault (recover, not purge) handled explicitly. One new RG does make the footprint enumerable — it does not make deletion automatic. |
| Key Vault secrets, managed identity role assignments, GitHub App identity | **PORT** (pattern) | Same pattern, new resources in the new RG | Attribution model unchanged. |
| CI (`.github/workflows/ci.yml`, crew-image build) | **REBUILD** | New workflow in varsity repo: **mypy (strict, Pydantic plugin) + pytest from the first commit** (§2.6) | Pin dependencies exactly (supply-chain lesson already encoded in `requirements.txt`). |
| Test suite (~1,505 tests, BDD features) | **REBUILD** (selective) | Port scenario-level tests for ship/settlement/costing; unit-test new pipeline with `TestModel`/`FunctionModel` (no live LLM) | The suite's value is encoded GitHub/Azure behavior. Behavior-first assertions; no brittle string tests. **Test-pollution invariant, explicit:** tests create no files in the checkout — ledgers, checkpoints, caches, and temporary repos live outside the worktree. An ignored artifact or a clean `git status` does not prove this (the #415/#499 lesson: pollution hid behind exactly that). |

### 2.5 Checkpointing and resume

> **Dec 20, 2026: never built.** Neither tier below exists in
> `varsity/` — no `StepPersistence`, no custom `StepStore`, no Durable
> Task. This section is the deferred design record, not shipped
> behavior; resume today is re-admission from pushed git state.

Added 2026-12-12 after the owner's question — the first draft of this map omitted it, and it is the direct replacement for the preservation state machine dropped in §2.3/§6. Two tiers exist; they solve different problems and only the first fits the no-real-money constraint by default.

| Tier | Bucket | What it gives | Limits / risks |
|---|---|---|---|
| **Tier 1: Harness `StepPersistence`** | **MAP** + **REBUILD** (store) | Snapshots message history at every settled step and on failure; append-only step-event trail; tool-effect ledger (`started`/`completed`/`failed` per tool call, so after a crash a `started` record with no terminal update reads as `unknown_after_crash` — the side effect may or may not have happened). Resume is `continue_run` → new `Agent.run(message_history=...)`, in the same or another process | Snapshots hold message history only: capability state and workspace files are **not** covered, and there is no resume from mid-step. Bundled stores are memory/files/SQLite/MongoDB/Postgres or your own — under the constraints above that means a custom Azure Table `StepStore`, whose interface size is unverified (deferred, §5 item 9). A file/SQLite store inside the task container dies with the container, so it does not checkpoint anything that matters |
| **Tier 2: Azure Durable Task** (`AzureDurableTaskDurability`, announced 2026-11-16) | **NOT PLANNED** (owner, Dec 13–14) | Model requests, function-tool calls, and MCP calls become checkpointed Durable Task activities; recovery replays recorded results instead of re-spending tokens, including mid-step | Durable Task Scheduler is a paid Azure service drawing on the same $200. Consumption SKU priced Dec 13: $0.003/action, no idle fee (Dedicated ~$500/month is the always-running option the owner rejected); estimated $0.15–$0.60/task. Owner: checkpoints welcome, no paid always-running scheduler — not planned, revisit only if crash losses are measured. At-least-once activity execution, not exactly-once side effects; side-effecting tools still need idempotency keys (`run_id` + `tool_call_id`) |

**Decomposition (the point for a reviewer to attack).** Checkpointing splits three ways, and no single tier covers all three:

1. **Workspace state** → git. Branch pushed always (§2.3); resume is re-admission on that branch. Neither tier checkpoints files.
2. **Conversation state** → `StepPersistence` snapshots in Table storage, alongside the spend counters (§3).
3. **"Did that side effect happen?"** → the tool-effect ledger, checked before re-running anything with external effects. This is the question settlement previously guessed at from transcripts (§6); here it is a recorded fact or an explicit `unknown_after_crash`.

Recommendation: Tier 1 only, and **defer the custom `StepStore` until crash losses are measured** — do not invest in checkpointing infrastructure before knowing whether losing in-flight workspace changes is unacceptable. State the crash points explicitly in the design: edits made before a crash and before a push are lost, resume is from the last pushed head, unless durable workspace checkpoints at defined boundaries are added. `unknown_after_crash` records uncertainty; it does not restore files or make an external side effect safe to repeat. Deterministic GitHub side effects are journaled separately (§2.3), not via Harness tool effects. Tier 2 is not planned (owner decision above); whether its mid-step recovery is worth the metered price is revisited only if Tier 1's crash losses are measured.

### 2.6 Build direction, typing, observability

Owner direction (Dec 12–13): *"I want this done clean and right, really leverage pydantic validation and pydantic ai + harness."* Concretely:

- **Typed interfaces everywhere downstream code checks.** Anything pipeline code or a reviewer must check becomes a Pydantic model; prose survives only where a human reads it for judgment (§2.1.1 is the plan instance of this rule). External payloads — Azure SDK responses, GitHub webhooks/API responses — are parsed into models at the boundary and typed from there in; untyped dicts do not propagate. The old crew reinvented validation badly (plan gates, prose parsing, transcript chaining, settlement inferred from text) because model outputs were strings; varsity starts from the schema so that machinery never gets written.
- **mypy, strict from day one.** Pydantic's mypy plugin (understands `BaseModel` construction, field types, validators) plus `Agent[Deps, Output]` generics make the typed flow checkable end to end: planner returns `Plan`, builder consumes `Plan`, reviewer returns `Verdict`, a mismatch is a type error at build time instead of a stall at runtime. Rationale: the old codebase had load-bearing `Any` everywhere because its interfaces were prose and JSON blobs — types had nothing to attach to. Varsity inverts that; remaining `Any` lives at the edges (Azure/GitHub payloads, parsed at the boundary). Caveat: Harness is 0.x and its own typing quality is unproven, so expect `Any` leakage at the library boundary — strict on varsity's own code, pragmatic ignores at that boundary. Strict on a clean repo is nearly free; retrofitting it later is not. **CI runs mypy + pytest from the first commit.**
- **Observability: OpenTelemetry → Application Insights.** Pydantic AI emits OTel traces for every run, model request, and tool call; export via the Azure Monitor OpenTelemetry distro (`configure_azure_monitor()`, connection string) into App Insights in the new resource group, alongside the rest of the Azure telemetry. Spend events, step events, and the tool-effect ledger make the audit trail a byproduct rather than a subsystem. Typed inspectable state (`Plan`, `Verdict`, spend records — dumpable, diffable, replayable) plus deterministic pipeline stages with typed inputs localizes failures to a stage with its inputs attached, instead of reconstructing events from transcript chains.
- **Ingestion is a cost number.** App Insights ingestion bills against the same trial credits, and agent-loop trace volume is not trivial (every tool call is a span). Verbosity is adjustable at every layer — sampling rate, per-logger levels, span processors filtering by attribute — owner-confirmed default Dec 13–14: 0.1 GB/day workspace cap in westus3, left as-is knowing the first 5 GB/month of Analytics Logs ingestion is free — the cap is a runaway-loop ceiling, not a bill estimate.
- **Tail-based retention, because stall debugging is ex post facto.** A run's interest is only known after it stalls, so head sampling (keep 10% of everything) discards exactly the traces needed. Buffer spans and decide at trace end: keep 100% of traces that error, stall, or exceed a duration/cost threshold; sample boring successes hard (the ledger already summarizes those). Ingestion cost then scales with failures — the number the system exists to drive down.

---

## 3. Costing port design

The costing mechanism is the part that ports most cleanly — it was the crew's standout strength (real-time per-role ledger; cache reads dominate input tokens, so headline-cheaper models can cost more).

**Price callable.** `SpendLimits` accepts a `price=` callable; back it with `model_prices.json` unchanged:

- Key by deployment name (`gpt-6.2-sol`, …), rates per million tokens: input / cached-input / cache-write / output, with context-tiered rows where they exist (e.g. `gpt-6-luna` short/long context split at 272,000 tokens).
- Price from the response's usage object, including cache-read and cache-write token fields. *(Verify field names on the Azure provider — spike.)*
- **`on_unpriced='raise'`; missing usage charges an estimate, unknown deployment fails closed** (owner decision, Dec 20, 2026, superseding the Dec 12 fail-closed-on-missing-usage rule). Default registry pricing with `on_unpriced='zero'` means a deployment name the registry doesn't know spends uncounted and the USD budget never trips. Unknown deployment = failed run, loudly, admissions blocked. Missing usage on a deployment with a price row is different: the spend already happened and the rates are known, so killing the run only throws away paid-for work. The gate charges a conservative estimate -- request-sized input bound (twice the context estimate) at the uncached input rate plus the role's output cap at the output rate; cache tokens without a cached rate price at the uncached input rate -- labels the ledger row `estimated`, logs loud, and keeps the response and the run. Accrual and ledger carry the same estimated number, so the $3/$190 totals never silently undercount. This closes open decision #453 in the safe direction.
- Amounts as `Decimal`; store counters as integer billionths of a dollar (the bundled stores' approach — float accumulation error doesn't average out when an agent repeats near-identical requests).

**Budgets.**

```python
SpendLimits(
    budgets=[
        # Per-task cap: scoped persistent counter keyed to the admission ID.
        # NOT window='run' — that mints a counter per Agent.run(), so each
        # role would get its own $3.
        Budget(usd=Decimal('3'),   window='total', scope=lambda ctx: ctx.deps.admission_id, name='task'),
        Budget(usd=Decimal('190'), window='total'),                  # global stop line
        # Per-role counter, count-only: omit the ceiling. usd=0 means
        # exhausted and blocks calls; it is not "unlimited".
        Budget(window='total', scope=lambda ctx: ctx.deps.role, name='role'),
    ],
    store=AzureTableSpendStore(...),
    price=price_from_model_prices_json,
    on_unpriced='raise',
)
```

Per-role counters with no ceiling preserve today's `by_role` ledger visibility. Scope functions read admission ID / role from run dependencies. The admission identity is minted once when the issue is admitted and carried through planner, builder, reviewer, every repair loop, auditor, and stall diagnosis — the current crew's diagnosis leak (fresh `task_limits` at `main.py:406`) is the counterexample. Required contract test (Phase 0, §5): separate planner/builder/reviewer runs under one admission ID share the $3 cap; a count-only role budget never blocks; a seeded $190 total refuses before the model is invoked; concurrent admissions cannot both pass a spent budget unrecorded; an ambiguous store-write failure fails loud and blocks later admissions rather than undercounting, and a missing-usage response on a priced deployment charges a labeled estimate and keeps the work (Dec 20, 2026); cache-token pricing cases price correctly.

**Table store.** Implement the `BatchSpendStore` protocol — two async methods, `get_many(keys)` and `add_many(entries)` — against existing Azure Table storage (no Redis/Postgres, no new always-on cost):

- One table, one PartitionKey for counters + dedup markers, so one Entity Group Transaction (≤100 entities) applies a response atomically: counters + markers = 2 × budgets, far under the cap.
- Counter entity: `usd_billionths` (Int64), tokens, requests, unpriced count, `expires_at`. Dedup marker per (key, token), ~1h retention.
- `add_many`: read, compute, submit EGT with `If-Match` ETags. ETag conflict → re-read/recompute, bounded retries, then raise (fail loud, never under-count silently). Marker-insert conflict → replay; return current totals.
- No native TTL: `expires_at` + opportunistic sweep; `total`-window entries never expire — the $190 counter is permanent.
- Store errors fail safe: read error refuses the request. Write path: record the usage returned by the response, price it, write it to the Table; admission queries the total. Table writes are retried on transient failure — tenacity in Python (Polly is .NET and is not used); the Azure SDK's built-in retry policy may suffice and should be checked before adding a dependency. If a write ultimately fails: fail loud and block all later admissions until reconciled — the next admission must never proceed on a known-wrong total. Missing usage on a priced deployment instead charges a labeled conservative estimate and keeps the work (owner decision, Dec 20, 2026); unknown deployment still fails loud and blocks. This is the round-two accounting fix, adopted without pre-reservation: retry covers the transient case, which is nearly all of it; the residual is process death between response and write, and even then the next admission sees a blocked state rather than an undercount. Azure usage/billing APIs are lagged reconciliation only, not admission control.

**Deadline and admission.** Deterministic checks outside the framework: before admitting a task and before each agent run, refuse if past 2026-12-26T20:08:36Z or if the total counter ≥ $190. `SpendLimits` is the in-run brake; admission control is the gate.

**Honest guarantee — owner decision, Dec 12; mechanics corrected Dec 20, 2026.** The gate is post-hoc, same as today: the crossing request completes. But concurrent gate-routed runs do **not** each pass before any records — the durable unresolved-request flag is created before a billable request is issued and a second billable request while one stands conflicts and refuses, so gate-routed billable requests serialize crew-wide. (Two named exceptions: the trajectory judge pre-charges a bounded estimate instead of taking the flag, because it evaluates concurrently with the builder; the deploy smoke call is small deploy overhead outside the gate.) $3/$190 are stop lines that bound overshoot to roughly one crossing gate-routed response plus that pre-charged judge estimate; they are not hard maxima and do not eliminate overshoot. No candidate framework offers a true pre-call dollar guarantee. Round-two review proposed conservative pre-reservation of worst-case exposure (including retries, reconciled afterward, refuse if exposure cannot be bounded) to make $190 never-incur-above. **Declined by the owner, priced:** at Sol rates in `varsity/model_prices.json` ($2/M input, $10/M output), the builder's worst-case single call is $0.82768 (200k per-request input cap all cache-write × $2.5/M + 32,768 output cap × $10/M; uncached input at $2/M would be $0.72768); overshoot under stop-line semantics is that one crossing call, and the $10 cushion between the $190 stop and the $200 credit absorbs it many times over. Only the builder has the 200k input cap — planner, reviewer, and auditor have output caps but no per-request input cap, so no equivalent input bound is claimed for them. Pre-reservation protects the number, not the money, at the cost of reservation machinery and admissions halting on any ambiguous write. What *is* adopted from round two is the accounting-failure rule above — retry Table writes (tenacity / Azure SDK policy), fail loud and block admissions on ultimate write failure (missing usage on a priced deployment charges a labeled estimate instead, Dec 20, 2026) — because repeated silent undercounting is the one path where overshoot is not bounded by one call.

---

## 4. Proposed topology

> **Dec 20, 2026: superseded in part.** The diagram is the Dec 12–13
> proposal, kept as drawn. Since then: `infra/main.bicepparam` defaults
> to queue task transport and an HTTP sandbox app (jobs + blob mailbox
> are the rollback transport), the auditor role and Luna trajectory
> judge exist and are not shown, the reviewer is wired to Luna, the
> ship step polls for collaborator approval when arming is on, and the
> `StepPersistence` box was never built.

Deterministic pipeline; LLMs only inside bounded boxes with typed inputs/outputs. Every arrow that isn't an agent run is plain code.

```mermaid
flowchart TD
    GH[GitHub issue<br/>tagged crew-task] -->|webhook, HMAC verified| RX[Receiver<br/>Container App]
    RX -->|dedup delivery,<br/>admission checks| ADMIT{Admit?<br/>deadline · $190 total ·<br/>one task at a time}
    ADMIT -->|no| STOP[Refuse / leave tagged<br/>report reason]
    ADMIT -->|yes| JOB[Task job<br/>Container Apps Job, one container]

    subgraph JOBBOX[Deterministic pipeline - owner code]
        direction TB
        PREP[Prepare: clone, branch crew/task-N<br/>read entry state: open PR? findings?]
        PLAN[Planner agent<br/>output_type = Plan<br/>typed input: issue + repo tree]
        BUILD[Builder agent<br/>Coder capability, separate sandbox job<br/>typed input: Plan + findings]
        SYNC[Branch sync: merge main into branch<br/>BEFORE final test + review]
        GATE{Mechanical gates<br/>full test suite · clean tree<br/>explicit staging · protected paths}
        PR[Open / update draft PR<br/>push branch at boundary]
        REVIEW[Reviewer agent<br/>read-only workspace<br/>typed input: Plan criteria + diff<br/>output_type = Verdict + fault_target @ head SHA]
        SHIP[Ship: verify approval at current head<br/>arm auto-merge · watch CI<br/>report armed vs merged · kill fence armed]
        SETTLE[Settle: outcome ≠ settlement completion<br/>persist/reconcile each GitHub side effect<br/>done = required effects verified live]
        PREP --> PLAN --> BUILD --> SYNC --> GATE --> PR --> REVIEW
        REVIEW -->|fault_target=build, attempts left| BUILD
        REVIEW -->|fault_target=plan, attempts left| PLAN
        REVIEW -->|approved| SHIP --> SETTLE
        GATE -->|fail, attempts left| BUILD
        GATE -->|fail, no attempts| SETTLE
        REVIEW -->|findings, no attempts| SETTLE
    end

    JOB --> PREP
    SETTLE --> GH2[GitHub: PR merged /<br/>issue closed or stalled]

    subgraph COST[Costing - every model request]
        SPEND[SpendLimits<br/>$3 per admission ID · $190 total stop line · count-only role counters<br/>price = model_prices.json, on_unpriced=raise]
        TABLE[(Azure Table<br/>counters + dedup markers<br/>outcome rows)]
        SPEND <--> TABLE
    end

    PLAN -.-> SPEND
    BUILD -.-> SPEND
    REVIEW -.-> SPEND
    ADMIT -.->|read total| TABLE

    subgraph CKPT[Checkpointing - Tier 1 only, §2.5]
        STEP[StepPersistence<br/>message-history snapshots<br/>step events · tool-effect ledger]
    end

    PLAN -.-> STEP
    BUILD -.-> STEP
    REVIEW -.-> STEP
    STEP <--> TABLE
```

Reading notes:

- **Three agent boxes only** (planner, builder, reviewer), plus optional tool-free auditor/diagnosis turns invoked by pipeline code on failure — not shown, they hang off the settle path. The planner is a typed agent (§2.1.1), not a gate: its output is data the builder and reviewer consume, and validation failure repairs in-run via `ModelRetry`. Verify-only entry (open PR at admission, §2.3) skips planner and builder and goes straight to review.
- **Attempt bound is code**, not loop detection: e.g. planner runs ≤ 2 per admission (initial + one plan-fault replan; schema repair is in-run, bounded by the agent's retry limit), builder runs ≤ 2, reviews ≤ 2 (owner's second-stall rule), then settle as stalled for hand-fix. Reviewer findings route by structured `fault_target`: plan faults back to the planner, build faults to the builder — preserving the distinction current code already implements (`orchestration.py:2787`). This is not an open question; builder-only repair is disproven.
- **Branch sync precedes the final test gate and review** (diagram order is load-bearing): sync moves the head, and test proof plus sign-off must attach to the head that ships. Any later sync reruns both.
- **Branch pushed at defined boundaries**, before review: work is not trapped in a dead container, and resume is re-admission, not a state machine. Edits after the last push and before a crash are lost unless durable workspace checkpoints are added — explicit acceptance required (§2.5).
- **Settlement reads live GitHub state** at settle time and reconciles each side effect independently; it does not trust anything an agent said, and "done" means effects verified, not attempted.

---

## 5. Open questions / spike list (ordered by kill-risk)

> **Dec 20, 2026: historical list, no longer open as written.** Items
> 1–6 and 8 were built, proven, or settled in the Dec 13–20 build
> (kill fence, provider fidelity, sandbox isolation, Table store,
> pinned versions); item 7's spike-budget question was overtaken by
> building the pipeline inside the credit window; item 9
> (`StepPersistence` checkpoint store) was never built and remains
> deferred. Kept as the planning record.

Reordered per review: kill fencing, provider/spend coverage, and builder isolation first. The provider/spend proof is the route-level go/no-go — if the target deployment's usage cannot be priced reliably and every role cannot share one enforced budget, this route does not satisfy the credit constraint, full stop.

**Cheapest experiment first (zero cost, offline) — Phase 0, approved Dec 12:** a contract test against the exact pinned `pydantic-ai`/`pydantic-ai-harness` versions, fake model + fake spend store. Separate planner/builder/reviewer calls under one admission ID; verify the shared $3 cap across role runs, a count-only role budget that never blocks, and a seeded $190 total refusing *before* the fake model is invoked. Extended per round-two review: concurrent admissions (two admissions racing a near-spent budget cannot both proceed unrecorded), an ambiguous store-write failure (write ultimately fails after the model answered → fail loud, later admissions blocked, no silent undercount), missing-usage (must charge a labeled estimate, not price $0 or kill the run; Dec 20, 2026), and cache-token pricing cases. Passing justifies a narrow spike; Azure provider fidelity remains a no-go gate before any live task. Live model calls and Phase 2 remain held until the spend-coverage spike (item 2) passes — the round-two blockers are resolved by owner decision (§3), not by reservation machinery.

1. **Kill fencing.** Hard job stop after auto-merge is armed: does anything merge afterward? Design the durable fence (stop admission → disarm → verify disarmed → already-merged case) and test it. If it fails, unattended auto-merge stays disabled; branch protection alone is not the fallback.
2. **Azure provider fidelity + complete spend coverage.** Pydantic AI against `gpt-6.2-sol` deployment: tool calling reliability, cache-read/cache-write usage fields present and correct, reasoning-effort settings, deployment-name-as-model handling. Plus coverage: does `SpendLimits` hook *every* model request — sub-agents, compaction/summarization, retries (including provider-level), fallback models? An unhooked internal call is uncounted spend. Streaming rule enforced (reject under budgets, or prove recording). If cache tokens aren't reported, costing silently degrades — the exact failure the ledger exists to prevent.
3. **Builder credential isolation.** Prove the builder shell cannot access pipeline files, credentials, or identity in the proposed execution model. Until proven, the separate sandbox job stays (§2.4). Env scrubbing alone does not pass this spike.
4. **Table store under concurrency.** ETag retry behavior with admission/role/total counters in one partition; replay dedup correctness. Test against a fake Table client first (the money path gets tests before it gets traffic).
5. **Builder quality on GPT-6.2-Sol.** One real issue end-to-end inside the $3 cap; compare cost/outcome against crew averages ($0.81 finished / $1.37 stalled). Harness instructions are tuned with model-profile flags for GPT behavior — verify that holds on 6.2, not just 6.1. `Coder` in Container Apps rides along: ripgrep availability, shell persistence, `.pydantic-ai-harness/` hygiene, container limits vs full-suite runtime.
6. **Reviewer without shell.** Read-only workspace means no running tests in review. Is diff+CI evidence enough, or does the reviewer need a bounded test-run tool?
7. **Timeline fit.** Credits expire Dec 26. A spike that doesn't produce a working pipeline before then spends the remaining ~$84.55 headroom (to the $190 stop) on evaluation. Decide the spike budget explicitly, in advance.
8. **Harness 0.x churn.** Breaking minors with migration guidance. Pin exactly (see cheapest experiment); budget upgrade time or freeze for the credit window.
9. **Checkpoint store — deferred.** Only after crash losses are measured (§2.5): size of the `StepStore` protocol, snapshot volume vs Table entity limits, `unknown_after_crash` handling. Azure Durable Task (Tier 2) pricing only if Tier 1 losses justify asking.

Owner decisions outstanding (not spikes): unpushed-edit loss acceptance (§2.5); spike budget (item 7). ($190 semantics decided Dec 12: stop line, pre-reservation declined — §3.)

## 6. What is deliberately dropped, and why

Tied to the stall data (114 incidents; layer shares inferred ±20%):

- **Plan gate as a stage, and its predicates** (gate-shape ~10%; planner ~12% was largely gate interaction). Five-plus gate fixes moved rejections from format to content; the planner cannot repair named defects across replans. A gate the model can't satisfy is a stall generator — including relocated into schema validators (§2.1.1). The planner itself is kept as a typed agent with minimal typed fields; plan-quality predicates are dropped, not moved.
- **Router / transition table** (routing/loop ~8%). Thin routing helped once, measurably — then loop detection became the largest recent stall family, renaming loops rather than preventing them. A fixed pipeline has nothing to route.
- **Merger agent + transcript-inferred settlement** (settlement/merger ~33%, the largest layer). An LLM reporting delivery status, settlement inferred from transcripts, generation-keyed dedup, two-step resume rituals — this is where the novel failures kept appearing. Settlement becomes a deterministic function of live PR state.
- **Preservation state machine.** Preservation created poisoned-branch resume: a requeue died in 42 seconds on its own preserved ledger file. Push-at-boundaries + re-admission deletes the state, at the explicitly accepted cost of unpushed edits on crash (§2.5) — or durable workspace checkpoints are added; not silently assumed away.
- **Sandbox RPC mailbox mechanism + shell allowlist** (sandbox ~5%, tool/grant ~5%). The mailbox mechanism may be replaced and allowlists were accident guardrails, not security — but the **separation** (untrusted shell away from pipeline credentials/identity) is kept until proven otherwise (§2.4, spike #3). Env scrubbing is not the boundary.
- **JSONL ledger, dead config knobs, LiteLLM route.** Repo-root state files pollute working trees; unused knobs are lies in the config surface; the LiteLLM library route exists only because the old framework needed it.
- **Sweep-sized tasks.** Owner rule from Dec 12: no sweeps. Task scoping stays human.

What is *not* dropped: the costing mechanism and price table, the $3/$190/deadline numbers, ship algorithm (head-pinned approval, armed-vs-merged honesty), merge-based branch sync, no-admin-bypass, attribution identities, webhook admission/dedup, and the behavior-first test discipline. Those were the parts that worked.

---

## 7. Phasing (amend first, then spike)

Review verdict, adopted: this map as first drafted rebuilt webhook admission, settlement, shipping, preservation, and infrastructure alongside the cost port — well beyond "port only the cost features." Phases are now explicit; nothing in a later phase starts on the strength of an earlier phase's optimism.

- **Phase 0 — offline contract test** (§5, cheapest experiment). Zero cost. Pins versions, proves budget semantics — including the round-two extensions: concurrent admissions, ambiguous store-write failure, missing-usage and cache-token cases. Approved Dec 12; **built Dec 13 night** with Phase 1. No live model calls in Phase 0; Azure provider fidelity (spike #2) remains unproven — owner declined dedicated live-call spend, so the first organic $3 task proves it or not.
- **Phase 1 — cost features only. Built Dec 13 night** (admission-scoped $3 cap, $190 stop line, fail-closed pricing (missing usage: labeled estimate since Dec 20, 2026), Azure Retail Prices refresh fail-loud, per-role/per-model/per-admission spend ledger; Table stores fake-tested, not live-tested). Price table + refresh, usage normalization (fail closed on missing usage), shared spend gate keyed to admission identity, Table-backed store with transient-failure retries (tenacity / Azure SDK policy) and fail-loud admission blocking on ultimate write failure. $190 is a stop line by owner decision; no pre-reservation machinery. This is the port the owner actually asked for; it must stand alone and be measurable against the current ledger.
- **Phase 2 — spike-gated pipeline. Built Dec 14** (deterministic planner/builder/reviewer pipeline, fault-target routing, settlement/receiver; integrated at `94c21d1`, merged to main via PR #1 at `84196f0` with branch protection on). Spike #2 (provider fidelity) held — no dedicated spend; first organic $3 task is the proof. Infrastructure is authored (`infra/deploy.sh` + bicep, westus3, capacity 500 each, 0.1 GB/day cap) and fully landed Dec 14 evening after the owner created the GitHub App and re-ran `deploy.sh` (§2.4): receiver live, repo webhook active. Approval model: App-authored crew PRs reviewed by muse-code-agent; hand PRs authored muse-code-agent, owner-approved.
- **Phase 3 — sequenced rebuilds.** Webhook/admission slimming, preservation replacement, checkpointing (`StepStore`) — each only after the phase before it produced measured results, and checkpointing only after crash losses are measured. Teardown of the new resource group, whenever it comes, is manual and enumerated (§2.4) — never automated.
- **Dec 15, 2026 — deploy machine + first organic task.** Spike #2 answered live by issue #33 attempt 2 (planner $0.050744 exact); both stalls were infra shapes (endpoint form, Table `EntityProperty`), since fixed. Auto-deploy/rollback/smoke/operator-clear merged (PRs #37–#39, main `377cea6`); end-to-end proof pending the next main merge after bootstrap `deploy.sh`, then #33 resumes. Status lines above this entry predate the Astra fix waves and Dec 15. *(Dec 20, 2026: the Dec 15 status update at top is likewise historical, not current — see the Dec 20 status block at the top of this document.)*

What is *not* phased away: the hard constraints in §1 apply to every phase, and the Dec 26 credit deadline bounds all of it.

## Sources

- Crew code at `e7e8d28`: `crew/` (orchestration 2,945 lines; tools 2,086; feedback 835; spend, ledger, prices, clients, dispatch, sandbox, receiver, webhook, router, roles, config, credit, codes, jobs), `skills/*/SKILL.md`, `infra/main.bicep`, `requirements.txt`.
- Stall analysis: `workspace/research_notes/stall-analysis/report.md` (114 incidents, Nov 20 – Dec 12, 2026).
- Coder deep dive: `workspace/research_notes/pydantic-coder-deepdive/report.md` (pydantic.dev docs read live 2026-12-12).
- SpendLimits Table store note: `workspace/proactivity/azure-table-spend-store-note.md` (interface verified against pydantic.dev/docs/ai/harness/spend/, 2026-12-12).
- Second-opinion review (Copilot, 2026-12-12): general + specific findings against crew code at `e7e8d28` and Pydantic docs; incorporated per the Review amendments note at top. Line references to crew code are as cited in that review and spot-verified live.
- Checkpointing (§2.5): pydantic.dev/docs/ai/harness/step-persistence/ and pydantic.dev/docs/ai/harness/azure-durable-task/, read 2026-12-12; Azure Durable Task announcement 2026-11-16 (Microsoft Tech Community). Durable Task Scheduler Consumption pricing checked Dec 13 ($0.003/action); Tier 2 not planned.
