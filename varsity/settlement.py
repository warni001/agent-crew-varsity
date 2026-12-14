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
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from varsity.control import (
    ControlJournal,
    EffectKind,
    EffectRecord,
    EffectStatus,
    SettlementRecord,
    SettlementStatus,
    TaskOutcome,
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


def _money(value: Decimal) -> str:
    # Exact and unrounded, per owner rule.
    return format(value.normalize(), "f")


def render_outcome_comment(outcome: TaskOutcome, marker: str) -> str:
    """The final done-note (or stall summary) for one admission."""
    lines: list[str] = []
    if outcome.status.success:
        lines.append(f"Crew task {outcome.status.value}.")
    elif outcome.status.value == "stalled":
        lines.append("Crew task stalled; tagged `stalled` for explicit re-admission.")
    else:
        lines.append(f"Crew task {outcome.status.value}; tagged `stalled`.")
    if outcome.summary:
        lines.append("")
        lines.append(outcome.summary)
    if outcome.pr_number is not None:
        pr = f"PR #{outcome.pr_number}"
        if outcome.head_sha:
            pr += f" at `{outcome.head_sha}`"
        lines.append("")
        lines.append(pr + ".")
    if outcome.stall_reason:
        lines.append("")
        lines.append(f"Stall reason: {outcome.stall_reason}")
    if outcome.findings:
        lines.append("")
        lines.append("Findings:")
        lines.extend(f"- {finding}" for finding in outcome.findings)
    if outcome.cost_by_role:
        lines.append("")
        lines.append("Cost by role:")
        for role in sorted(outcome.cost_by_role):
            lines.append(f"- {role}: ${_money(outcome.cost_by_role[role])}")
        total = sum(outcome.cost_by_role.values(), Decimal(0))
        lines.append(f"- total: ${_money(total)}")
    lines.append("")
    lines.append(f"Admission `{outcome.admission_id}`.")
    lines.append(marker)
    return "\n".join(lines)


class SettlementService:
    """Drives journaled outcomes to verified GitHub state. Idempotent."""

    def __init__(self, journal: ControlJournal, github: SettlementGitHub) -> None:
        self._journal = journal
        self._github = github

    async def record_and_settle(self, outcome: TaskOutcome) -> SettlementResult:
        record = await self._journal.record_outcome(outcome)
        return await self.settle(record)

    async def settle(self, record: SettlementRecord) -> SettlementResult:
        """Apply+verify every effect; safe to re-run after any crash."""
        if record.status is SettlementStatus.SETTLED:
            effects = await self._journal.ensure_effects(record.outcome)
            return SettlementResult(
                admission_id=record.admission_id,
                settled=True,
                verified=tuple(e.kind for e in effects),
                pending=(),
            )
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
        await self._journal.mark_settled(record)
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
                continue
            try:
                results.append(await self.settle(record))
            except Exception:
                # One poisoned outcome must not block the sweep; its
                # effects stay journaled pending for the next pass.
                _LOG.exception("settlement reconcile failed for %s", record.admission_id)
                results.append(
                    SettlementResult(
                        admission_id=record.admission_id,
                        settled=False,
                        verified=(),
                        pending=tuple(
                            effect.kind
                            for effect in await self._journal.list_effects(
                                record.admission_id
                            )
                        ),
                    )
                )
        return results

    async def _drive_effect(
        self, outcome: TaskOutcome, effect: EffectRecord
    ) -> EffectRecord:
        if effect.status is EffectStatus.VERIFIED:
            return effect
        try:
            verified = await self._apply_and_verify(outcome, effect)
        except Exception as exc:
            return await self._journal.update_effect(
                effect,
                status=EffectStatus.FAILED,
                attempts=effect.attempts + 1,
                last_error=f"{type(exc).__name__}: {exc}"[:500],
            )
        if verified:
            return await self._journal.update_effect(
                effect,
                status=EffectStatus.VERIFIED,
                attempts=effect.attempts + 1,
                last_error=None,
            )
        return await self._journal.update_effect(
            effect,
            status=EffectStatus.FAILED,
            attempts=effect.attempts + 1,
            last_error="effect not visible on GitHub after applying",
        )

    async def _apply_and_verify(
        self, outcome: TaskOutcome, effect: EffectRecord
    ) -> bool:
        """Check live state, act only if needed, verify by reading."""
        repo, number = outcome.repo, outcome.issue_number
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
        self, outcome: TaskOutcome, effect: EffectRecord
    ) -> bool:
        comments = await self._github.list_issue_comments(
            outcome.repo, outcome.issue_number
        )
        return any(effect.marker in comment.body for comment in comments)
