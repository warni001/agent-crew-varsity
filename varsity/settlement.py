"""Recoverable settlement: outcome row in, verified GitHub effects out.

The invariant: *attempt returned* is not
*issue settled*. The outcome is journaled first, separately from
settlement completion; each GitHub side effect (done-note comment,
stall tag, close) is its own journal row, applied and then verified
by reading live GitHub state. A crash after the outcome but before
the close stays retryable; a lost response after posting does not
duplicate the comment, because every effect checks live state --
for the comment, a hidden marker -- before it acts. "Done" means
effects verified, not attempted.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from varsity.control import (
    CLAIM_STALE_AFTER,
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    EffectKind,
    EffectRecord,
    EffectStatus,
    JournalConflictError,
    SettlementRecord,
    SettlementStatus,
    desired_effects,
    validate_outcome_aggregate,
)
from varsity.failures import log_failure
from varsity.github import GitHubEffects
from varsity.logsetup import admission_log_context
from varsity.models import (
    EVIDENCE_ERROR_MAX_CHARS,
    EVIDENCE_REPORT_MAX_CHARS,
    EVIDENCE_TEST_OUTPUT_MAX_CHARS,
    TaskOutcome,
    TaskStatus,
    bound_evidence,
)

__all__ = [
    "SettlementResult",
    "SettlementService",
    "render_outcome_comment",
]

_LOG = logging.getLogger(__name__)

# shortcut: a comment-effect claim older than this may be taken
# over (the post is one 30s-timeout GitHub request, never retried);
# upgrade to a heartbeat if comment posting ever grows multi-step.
_COMMENT_CLAIM_STALE_AFTER = timedelta(minutes=5)


@dataclass(frozen=True, kw_only=True)
class SettlementResult:
    admission_id: str
    settled: bool
    verified: tuple[EffectKind, ...]
    pending: tuple[EffectKind, ...]


def _money(value: Any) -> str:
    # Exact and unrounded, per owner rule.
    return format(Decimal(str(value)).normalize(), "f")


def _render_pr_metrics_comment(outcome: Mapping[str, Any]) -> str:
    """Render metrics from the journaled outcome, without recomputing them."""
    admission_id = str(outcome["admission_id"])
    lines = [
        "Run metrics",
        "",
        f"- Status: `{outcome['status']}`",
    ]
    total = _money(outcome.get("total_cost_usd") or 0)
    if outcome.get("cost_unknown"):
        lines.append(f"- Total cost: unknown (recorded subtotal ${total})")
    else:
        lines.append(f"- Total cost: ${total}")

    cost_by_role = outcome.get("cost_by_role") or {}
    estimated_by_role = outcome.get("estimated_by_role") or {}
    lines.append("- Cost by role:")
    if cost_by_role:
        for role in sorted(cost_by_role):
            estimated = "true" if estimated_by_role.get(role, False) else "false"
            lines.append(
                f"  - {role}: ${_money(cost_by_role[role])} "
                f"(estimated: {estimated})"
            )
    else:
        lines.append("  - none recorded")

    phase_durations = outcome.get("phase_durations_ms") or {}
    lines.append("- Phase durations:")
    if phase_durations:
        lines.extend(
            f"  - {phase}: {duration} ms"
            for phase, duration in sorted(phase_durations.items())
        )
    else:
        lines.append("  - none recorded")
    lines.extend(
        [
            "",
            f"<!-- varsity-settlement:{admission_id}:metrics -->",
        ]
    )
    return "\n".join(lines)


def render_outcome_comment(outcome: Mapping[str, Any], marker: str) -> str:
    """The final done-note (or stall summary) for one admission.

    ``outcome`` is the exact varsity.models.TaskOutcome payload.
    Armed is reported as armed, never as merged; unknown cost is
    stated as unknown, never silently omitted or shown as $0.
    """
    status = str(outcome["status"])
    lines: list[str] = []
    if status == "merged":
        lines.append("Crew task merged.")
    elif status == "already_merged":
        lines.append(
            "Crew task already merged before the kill fence could "
            "disarm it; reported loudly, not as a win."
        )
    elif status == "ready":
        lines.append(
            "Crew task PR is ready at the reviewed head, pending "
            "delivery: awaiting collaborator approval, CI, or "
            "manual merge (see findings). Not armed, not merged; "
            "the issue stays open for revisit."
        )
    elif status == "verified_draft":
        lines.append(
            "Crew task PR is a verified draft at the reviewed "
            "head (see findings). Not armed, not merged; the "
            "issue stays open for revisit."
        )
    elif status == "armed":
        lines.append(
            "Crew task armed for auto-merge at the reviewed head; "
            "the issue stays open until the merge is verified."
        )
    elif status == "closed_unmerged":
        lines.append("Crew task PR closed unmerged; tagged `stalled`.")
    elif status == "refused":
        lines.append("Crew task refused before running; tagged `stalled`.")
    else:
        lines.append("Crew task stalled; tagged `stalled` for explicit re-admission.")
    if outcome.get("pr_number") is not None:
        pr = f"PR #{outcome['pr_number']}"
        if outcome.get("pr_url"):
            pr = f"[PR #{outcome['pr_number'] }]({outcome['pr_url']})"
        if outcome.get("head_sha"):
            pr += f" at `{outcome['head_sha']}`"
        lines.append("")
        lines.append(pr + ".")
    if outcome.get("stall_reason"):
        lines.append("")
        lines.append(f"Stall reason: {outcome['stall_reason']}")
    if outcome.get("findings"):
        lines.append("")
        lines.append("Findings:")
        lines.extend(f"- {finding}" for finding in outcome["findings"])
    if outcome.get("evidence_branch") or outcome.get("evidence_report") or outcome.get("evidence_test_output") or outcome.get("evidence_error"):
        lines.append("")
        lines.append("Stall evidence:")
        branch = outcome.get("evidence_branch")
        if branch:
            lines.append(
                f"- WIP branch [`{branch}`]"
                f"(https://github.com/{outcome['repo']}/tree/{branch}) "
                "-- inspection only, never merge; "
                "delete when the issue closes."
            )
        if outcome.get("evidence_error"):
            error = bound_evidence(
                str(outcome["evidence_error"]), EVIDENCE_ERROR_MAX_CHARS
            ).replace("```", "``\u200b`")
            lines.append("- Failure:")
            lines.append("```")
            lines.append(error)
            lines.append("```")
        if outcome.get("evidence_report"):
            report = bound_evidence(
                str(outcome["evidence_report"]), EVIDENCE_REPORT_MAX_CHARS
            ).replace("```", "``\u200b`")
            lines.append("- Builder report:")
            lines.append("```")
            lines.append(report)
            lines.append("```")
        if outcome.get("evidence_test_output"):
            tail = bound_evidence(
                str(outcome["evidence_test_output"]),
                EVIDENCE_TEST_OUTPUT_MAX_CHARS,
                tail=True,
            ).replace("```", "``\u200b`")
            lines.append("- Test gate output (tail):")
            lines.append("```")
            lines.append(tail)
            lines.append("```")
    prescription = outcome.get("prescription")
    if isinstance(prescription, Mapping):
        lines.append("")
        lines.append(
            f"Auditor prescription ({prescription.get('target')}): "
            f"{prescription.get('prescribed_change')}"
        )
        if prescription.get("rationale"):
            lines.append(f"Rationale: {prescription['rationale']}")
    if outcome.get("fence_state"):
        lines.append("")
        lines.append(f"Fence state: `{outcome['fence_state']}`.")
    cost_by_role = outcome.get("cost_by_role") or {}
    # Absent in old journaled outcomes: renders unmarked (#126).
    estimated_by_role = outcome.get("estimated_by_role") or {}

    def _role_line(role: str) -> str:
        marker = (
            " (includes estimated spend)" if estimated_by_role.get(role) else ""
        )
        return f"- {role}: ${_money(cost_by_role[role])}{marker}"

    total = Decimal(str(outcome.get("total_cost_usd") or 0))
    # Absent in old journaled outcomes: renders unmarked.
    malformed = outcome.get("malformed_events") or 0
    floor_note = (
        f" (floor; {malformed} malformed ledger "
        f"row{'s' if malformed != 1 else ''} skipped)"
        if malformed
        else ""
    )
    lines.append("")
    if outcome.get("cost_unknown") and (cost_by_role or total):
        # Recorded entries are a subtotal (issue #82): show them,
        # labelled, never as the exact total.
        if cost_by_role:
            lines.append("Cost by role (recorded subtotal):")
            for role in sorted(cost_by_role):
                lines.append(_role_line(role))
        lines.append(
            f"Cost: unknown; recorded subtotal ${_money(total)}{floor_note} "
            "excludes any unresolved request that may have billed."
        )
    elif outcome.get("cost_unknown"):
        lines.append("Cost: unknown (no cost report for this admission).")
    elif cost_by_role:
        lines.append("Cost by role:")
        for role in sorted(cost_by_role):
            lines.append(_role_line(role))
        lines.append(f"- total: ${_money(total)}{floor_note}")
    else:
        lines.append(
            f"Cost total: ${_money(total)}{floor_note} (no per-role report)."
        )
    lines.append("")
    lines.append(f"Admission `{outcome['admission_id']}`.")
    lines.append(marker)
    return "\n".join(lines)


class SettlementService:
    """Drives journaled outcomes to verified GitHub state. Idempotent."""

    def __init__(
        self,
        journal: ControlJournal,
        github: GitHubEffects,
        *,
        now: Callable[[], datetime] | None = None,
        auto_reconcile_unresolved: (
            Callable[[], Awaitable[None]] | None
        ) = None,
    ) -> None:
        self._journal = journal
        self._github = github
        self._now = now or (lambda: datetime.now(UTC))
        self._auto_reconcile_unresolved = auto_reconcile_unresolved

    async def record_and_settle(
        self,
        outcome: Mapping[str, Any],
        *,
        admission_condition: Callable[[AdmissionRecord], bool] | None = None,
    ) -> SettlementResult:
        record = await self._journal.record_outcome(
            outcome, admission_condition=admission_condition
        )
        return await self.settle(record)

    async def settle(self, record: SettlementRecord) -> SettlementResult:
        # Every line this settlement emits carries admission=<id>
        # (issue #326).
        with admission_log_context(record.admission_id):
            return await self._settle(record)

    async def _settle(self, record: SettlementRecord) -> SettlementResult:
        """Apply+verify every effect; safe to re-run after any crash.

        Reported verified/pending are the journaled effect statuses,
        never assumed from the record's settled flag.
        """
        # Aggregate validation before settlement trusts the row
        # (#229): a doctored/mismatched total stalls loud here;
        # reconcile_all isolates it per-record.
        validate_outcome_aggregate(record.outcome)
        effects = await self._journal.ensure_effects(record.outcome)
        verified: list[EffectKind] = []
        pending: list[EffectKind] = []
        comment_verified = False
        for effect in effects:
            # The done-note lands before the close, always: closing
            # first would bury the summary the close is reporting.
            if effect.kind is EffectKind.CLOSE_ISSUE and not comment_verified:
                pending.append(effect.kind)
                continue
            effect = await self._drive_effect(record.outcome, effect)
            if effect.status is EffectStatus.VERIFIED:
                verified.append(effect.kind)
                if effect.kind is EffectKind.COMMENT:
                    comment_verified = True
            else:
                pending.append(effect.kind)
        if pending:
            _LOG.warning(
                "settlement %s incomplete; pending %s",
                record.admission_id,
                [kind.value for kind in pending],
            )
            return SettlementResult(
                admission_id=record.admission_id,
                settled=False,
                verified=tuple(verified),
                pending=tuple(pending),
            )
        # Always, even if this record snapshot already reads
        # settled: mark_settled is idempotent and repairs an
        # admission a crash left behind the outcome row.
        await self._journal.mark_settled(record)
        if self._auto_reconcile_unresolved is not None:
            # Issue #285: a settled admission may leave a dead
            # spend-unresolved flag behind (its own, or an older
            # dead admission's). Reconcile best-effort: a failure
            # here never unsettles this record -- the flag stays
            # standing and the operator path remains available.
            try:
                await self._auto_reconcile_unresolved()
            except Exception as exc:
                _LOG.warning(
                    "unresolved auto-reconcile failed after settling "
                    "%s: %s: %s",
                    record.admission_id,
                    type(exc).__name__,
                    exc,
                )
        return SettlementResult(
            admission_id=record.admission_id,
            settled=True,
            verified=tuple(verified),
            pending=(),
        )

    async def reconcile_all(self) -> list[SettlementResult]:
        """Retry sweep: every unsettled outcome, independently.

        Also drives admissions a hard-killed task left RUNNING with
        no outcome at all: past the claim-stale window the attempt
        is presumed dead and settled as an operator hold (stalled
        outcome, cost unknown) rather than replayed -- replay could
        double-spend or double-push, and nothing proves it safe.
        """
        results: list[SettlementResult] = []
        outcomes = await self._journal.list_outcomes()
        # One grouped effect scan for every settled record, not a
        # list_effects (partition scan) per record (issue #12).
        effects_by_admission = (
            await self._journal.list_all_effects()
            if any(r.status is SettlementStatus.SETTLED for r in outcomes)
            else {}
        )
        for record in outcomes:
            with admission_log_context(record.admission_id):
                if record.status is SettlementStatus.SETTLED:
                    # A settled flag with pending effects is inconsistent;
                    # repair it instead of skipping it forever.
                    effects = effects_by_admission.get(record.admission_id, [])
                    verified = {
                        effect.kind
                        for effect in effects
                        if effect.status is EffectStatus.VERIFIED
                    }
                    if set(desired_effects(record.outcome)) <= verified:
                        # Effects verified but admission left behind by
                        # a crash between the old two final writes:
                        # repair the disagreement, don't skip it forever.
                        admission = await self._journal.get_admission(
                            record.admission_id
                        )
                        if (
                            admission is not None
                            and admission.status is not AdmissionStatus.SETTLED
                        ):
                            try:
                                await self._journal.mark_settled(record)
                            except Exception as _exc:
                                # Repair failure must not block the sweep;
                                # next pass retries the disagreement.
                                log_failure(
                                    "settlement_repair",
                                    _exc,
                                    admission_id=record.admission_id,
                                )
                                results.append(
                                    SettlementResult(
                                        admission_id=record.admission_id,
                                        settled=False,
                                        verified=tuple(
                                            desired_effects(record.outcome)
                                        ),
                                        pending=(),
                                    )
                                )
                            else:
                                results.append(
                                    SettlementResult(
                                        admission_id=record.admission_id,
                                        settled=True,
                                        verified=tuple(
                                            desired_effects(record.outcome)
                                        ),
                                        pending=(),
                                    )
                                )
                        continue
                try:
                    results.append(await self.settle(record))
                except Exception as _exc:
                    # One poisoned outcome must not block the sweep; its
                    # effects stay journaled pending for the next pass.
                    log_failure(
                        "settlement_reconcile", _exc, admission_id=record.admission_id
                    )
                    try:
                        effects = await self._journal.list_effects(
                            record.admission_id
                        )
                        pending = tuple(
                            effect.kind
                            for effect in effects
                            if effect.status is not EffectStatus.VERIFIED
                        )
                        if not effects:
                            # Settle failed before effects were ensured
                            # (e.g. aggregate validation, #229): the
                            # whole desired set is still pending.
                            pending = tuple(desired_effects(record.outcome))
                    except Exception:
                        _LOG.exception(
                            "settlement effect list failed for %s", record.admission_id
                        )
                        pending = tuple(
                            kind for kind in desired_effects(record.outcome)
                        )
                    results.append(
                        SettlementResult(
                            admission_id=record.admission_id,
                            settled=False,
                            verified=(),
                            pending=pending,
                        )
                    )
        results.extend(await self._settle_dead_running())
        return results

    def _is_dead_running(self, admission: AdmissionRecord) -> bool:
        if admission.status is not AdmissionStatus.RUNNING:
            return False
        since = admission.claimed_at or admission.updated_at
        return self._now() - since >= CLAIM_STALE_AFTER

    async def _settle_dead_running(self) -> list[SettlementResult]:
        results: list[SettlementResult] = []
        for admission in await self._journal.list_admissions():
            with admission_log_context(admission.admission_id):
                if not self._is_dead_running(admission):
                    continue
                if await self._journal.get_outcome(admission.admission_id) is not None:
                    continue  # outcome sweep above owns it
                outcome = TaskOutcome(
                    status=TaskStatus.STALLED,
                    admission_id=admission.admission_id,
                    repo=admission.repo,
                    issue_number=admission.issue_number,
                    task_branch=f"crew/task-{admission.issue_number}",
                    cost_unknown=True,
                    stall_reason=(
                        "task execution died without journaling an outcome "
                        f"(RUNNING past the {CLAIM_STALE_AFTER} claim window); "
                        "held for explicit re-admission, not replayed"
                    ),
                ).model_dump(mode="json")
                try:
                    # Condition re-checked on the fresh row inside
                    # record_outcome: a task that recorded (or refreshed
                    # its claim) in the meantime is left alone.
                    record = await self._journal.record_outcome(
                        outcome, admission_condition=self._is_dead_running
                    )
                    results.append(await self.settle(record))
                except JournalConflictError:
                    _LOG.warning(
                        "dead-RUNNING sweep lost admission %s to a live writer",
                        admission.admission_id,
                    )
                except Exception:
                    _LOG.exception(
                        "dead-RUNNING settlement failed for %s",
                        admission.admission_id,
                    )
                    results.append(
                        SettlementResult(
                            admission_id=admission.admission_id,
                            settled=False,
                            verified=(),
                            pending=tuple(desired_effects(outcome)),
                        )
                    )
        return results

    async def _drive_effect(
        self, outcome: Mapping[str, Any], effect: EffectRecord
    ) -> EffectRecord:
        if effect.status is EffectStatus.VERIFIED:
            return effect
        if effect.status is EffectStatus.FAILED and effect.attempts:
            # shortcut: failed effects retry on a capped backoff
            # (1, 2, 4, ... 30 minutes) forever, no dead-letter;
            # upgrade to an operator alert if an effect's attempts
            # pass a threshold a human should see.
            delay = timedelta(minutes=min(30, 2 ** (effect.attempts - 1)))
            if self._now() - effect.updated_at < delay:
                return effect
        if effect.kind is EffectKind.COMMENT:
            # The comment post is the one non-idempotent effect:
            # claim it by CAS before check-then-post, or two
            # concurrent drivers both pass the marker check and
            # duplicate the done-note. The loser reports pending;
            # the next pass verifies by marker. Label/close effects
            # are idempotent and need no claim.
            claimed = await self._journal.claim_effect(
                effect.admission_id,
                effect.kind,
                uuid.uuid4().hex,
                now=self._now(),
                stale_after=_COMMENT_CLAIM_STALE_AFTER,
            )
            if claimed is None:
                current = await self._journal.get_effect(
                    effect.admission_id, effect.kind
                )
                return current if current is not None else effect
            effect = claimed
        try:
            verified = await self._apply_and_verify(outcome, effect)
        except Exception as exc:
            return await self._journal.update_effect_retry(
                effect.admission_id,
                effect.kind,
                status=EffectStatus.FAILED,
                claim_id=None,
                claimed_at=None,
                attempts=effect.attempts + 1,
                last_error=f"{type(exc).__name__}: {exc}"[:500],
            )
        if verified:
            return await self._journal.update_effect_retry(
                effect.admission_id,
                effect.kind,
                status=EffectStatus.VERIFIED,
                claim_id=None,
                claimed_at=None,
                attempts=effect.attempts + 1,
                last_error=None,
            )
        return await self._journal.update_effect_retry(
            effect.admission_id,
            effect.kind,
            status=EffectStatus.FAILED,
            claim_id=None,
            claimed_at=None,
            attempts=effect.attempts + 1,
            last_error="effect not visible on GitHub after applying",
        )

    async def _apply_and_verify(
        self, outcome: Mapping[str, Any], effect: EffectRecord
    ) -> bool:
        """Check live state, act only if needed, verify by reading."""
        repo, number = str(outcome["repo"]), int(outcome["issue_number"])
        match effect.kind:
            case EffectKind.COMMENT:
                if not await self._comment_present(outcome, effect):
                    body = render_outcome_comment(outcome, effect.marker)
                    try:
                        await self._github.create_issue_comment(repo, number, body)
                    except Exception:
                        # Lost response after posting looks like failure;
                        # the marker read decides, never a blind repost.
                        if not await self._comment_present(outcome, effect):
                            raise
                    if not await self._comment_present(outcome, effect):
                        return False
                await self._post_pr_metrics_comment(outcome)
                return True
            case EffectKind.ADD_STALLED:
                issue = await self._github.get_issue(repo, number)
                if "stalled" not in issue.labels:
                    await self._github.add_labels(repo, number, ["stalled"])
                    issue = await self._github.get_issue(repo, number)
                return "stalled" in issue.labels
            case EffectKind.REMOVE_STALLED:
                issue = await self._github.get_issue(repo, number)
                if "stalled" in issue.labels:
                    await self._github.remove_label(repo, number, "stalled")
                    issue = await self._github.get_issue(repo, number)
                return "stalled" not in issue.labels
            case EffectKind.CLOSE_ISSUE:
                issue = await self._github.get_issue(repo, number)
                if issue.state != "closed":
                    await self._github.close_issue(repo, number)
                    issue = await self._github.get_issue(repo, number)
                return issue.state == "closed"

    async def _post_pr_metrics_comment(self, outcome: Mapping[str, Any]) -> None:
        # shortcut: this is one best-effort view attempt, not a journaled
        # retry; add its own settlement effect if automatic retries become
        # necessary.
        pr_number = outcome.get("pr_number")
        if (
            not isinstance(pr_number, int)
            or isinstance(pr_number, bool)
            or pr_number <= 0
        ):
            return
        admission_id = str(outcome["admission_id"])
        marker = f"<!-- varsity-settlement:{admission_id}:metrics -->"
        try:
            comments = await self._github.list_issue_comments(
                str(outcome["repo"]), pr_number
            )
            if any(marker in comment.body for comment in comments):
                return
            await self._github.create_issue_comment(
                str(outcome["repo"]),
                pr_number,
                _render_pr_metrics_comment(outcome),
            )
        except Exception as exc:
            # This comment is a view of the journaled outcome, not a
            # settlement effect: posting trouble must never undo it.
            log_failure(
                "settlement_pr_metrics_comment", exc, admission_id=admission_id
            )

    async def _comment_present(
        self, outcome: Mapping[str, Any], effect: EffectRecord
    ) -> bool:
        comments = await self._github.list_issue_comments(
            str(outcome["repo"]), int(outcome["issue_number"])
        )
        return any(effect.marker in comment.body for comment in comments)
