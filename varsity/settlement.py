"""Recoverable settlement: outcome row in, verified GitHub effects out.

The invariant (FEATURE-MAP.md section 2.3): *attempt returned* is not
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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from varsity.control import (
    ControlJournal,
    EffectKind,
    EffectRecord,
    EffectStatus,
    JournalConflictError,
    SettlementRecord,
    SettlementStatus,
    desired_effects,
)
from varsity.github import Comment, Issue

__all__ = [
    "SettlementGitHub",
    "SettlementResult",
    "SettlementService",
    "render_outcome_comment",
]

_LOG = logging.getLogger(__name__)


class SettlementGitHub(Protocol):
    """The GitHub slice settlement needs; GitHubClient satisfies it."""

    async def get_issue(self, repo: str, number: int) -> Issue: ...

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]: ...

    async def create_issue_comment(self, repo: str, number: int, body: str) -> Comment: ...

    async def add_labels(self, repo: str, number: int, labels: list[str]) -> list[str]: ...

    async def remove_label(self, repo: str, number: int, label: str) -> None: ...

    async def close_issue(self, repo: str, number: int) -> Issue: ...


@dataclass(frozen=True, kw_only=True)
class SettlementResult:
    admission_id: str
    settled: bool
    verified: tuple[EffectKind, ...]
    pending: tuple[EffectKind, ...]


def _money(value: Any) -> str:
    # Exact and unrounded, per owner rule.
    return format(Decimal(str(value)).normalize(), "f")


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
            "Crew task PR is ready at the reviewed head; auto-merge "
            "arming is off, so it awaits manual merge. Not armed, "
            "not merged; the issue stays open."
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
    total = Decimal(str(outcome.get("total_cost_usd") or 0))
    lines.append("")
    if outcome.get("cost_unknown"):
        lines.append("Cost: unknown (no cost report for this admission).")
    elif cost_by_role:
        lines.append("Cost by role:")
        for role in sorted(cost_by_role):
            lines.append(f"- {role}: ${_money(cost_by_role[role])}")
        lines.append(f"- total: ${_money(total)}")
    else:
        lines.append(f"Cost total: ${_money(total)} (no per-role report).")
    lines.append("")
    lines.append(f"Admission `{outcome['admission_id']}`.")
    lines.append(marker)
    return "\n".join(lines)


class SettlementService:
    """Drives journaled outcomes to verified GitHub state. Idempotent."""

    def __init__(
        self,
        journal: ControlJournal,
        github: SettlementGitHub,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._journal = journal
        self._github = github
        self._now = now or (lambda: datetime.now(UTC))

    async def record_and_settle(
        self, outcome: Mapping[str, Any]
    ) -> SettlementResult:
        record = await self._journal.record_outcome(outcome)
        return await self.settle(record)

    async def settle(self, record: SettlementRecord) -> SettlementResult:
        """Apply+verify every effect; safe to re-run after any crash.

        Reported verified/pending are the journaled effect statuses,
        never assumed from the record's settled flag.
        """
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
        if record.status is not SettlementStatus.SETTLED:
            try:
                await self._journal.mark_settled(record)
            except JournalConflictError:
                current = await self._journal.get_outcome(record.admission_id)
                if current is None or current.status is not SettlementStatus.SETTLED:
                    raise
        return SettlementResult(
            admission_id=record.admission_id,
            settled=True,
            verified=tuple(verified),
            pending=(),
        )

    async def reconcile_all(self) -> list[SettlementResult]:
        """Retry sweep: every unsettled outcome, independently."""
        results: list[SettlementResult] = []
        for record in await self._journal.list_outcomes():
            if record.status is SettlementStatus.SETTLED:
                # A settled flag with pending effects is inconsistent;
                # repair it instead of skipping it forever.
                effects = await self._journal.list_effects(record.admission_id)
                verified = {
                    effect.kind
                    for effect in effects
                    if effect.status is EffectStatus.VERIFIED
                }
                if set(desired_effects(record.outcome)) <= verified:
                    continue
            try:
                results.append(await self.settle(record))
            except Exception:
                # One poisoned outcome must not block the sweep; its
                # effects stay journaled pending for the next pass.
                _LOG.exception("settlement reconcile failed for %s", record.admission_id)
                try:
                    pending = tuple(
                        effect.kind
                        for effect in await self._journal.list_effects(
                            record.admission_id
                        )
                        if effect.status is not EffectStatus.VERIFIED
                    )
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
        try:
            verified = await self._apply_and_verify(outcome, effect)
        except Exception as exc:
            return await self._journal.update_effect_retry(
                effect.admission_id,
                effect.kind,
                status=EffectStatus.FAILED,
                attempts=effect.attempts + 1,
                last_error=f"{type(exc).__name__}: {exc}"[:500],
            )
        if verified:
            return await self._journal.update_effect_retry(
                effect.admission_id,
                effect.kind,
                status=EffectStatus.VERIFIED,
                attempts=effect.attempts + 1,
                last_error=None,
            )
        return await self._journal.update_effect_retry(
            effect.admission_id,
            effect.kind,
            status=EffectStatus.FAILED,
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
                if await self._comment_present(outcome, effect):
                    return True
                body = render_outcome_comment(outcome, effect.marker)
                try:
                    await self._github.create_issue_comment(repo, number, body)
                except Exception:
                    # Lost response after posting looks like failure;
                    # the marker read decides, never a blind repost.
                    if await self._comment_present(outcome, effect):
                        return True
                    raise
                return await self._comment_present(outcome, effect)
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

    async def _comment_present(
        self, outcome: Mapping[str, Any], effect: EffectRecord
    ) -> bool:
        comments = await self._github.list_issue_comments(
            str(outcome["repo"]), int(outcome["issue_number"])
        )
        return any(effect.marker in comment.body for comment in comments)
