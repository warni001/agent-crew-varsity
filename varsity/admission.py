"""Receiver admission, ARM job start, reconcile, and task execution.

Admission != delivery (old crew lesson, ported): a 202 means the
delivery is journaled and due to run, not that a Job started. GitHub
does not redeliver a failed delivery, so the journal commit comes
first and the Job start after; a failed start leaves the admission
for the liveness reconcile, never turns it into a rejection.

Label-as-admission: ``crew-task`` admits, ``stalled`` blocks. Resume
is explicit re-admission by body edit -- one action, not the old
two-step ritual (remove label AND edit body): an edited event on a
stalled crew-task issue mints a fresh admission and the receiver
clears the hold tag before starting. Same generation already active
is a duplicate; a new generation while one is active is deferred to
the startup-pull reconcile rather than double-run.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from varsity.canary_issue import format_marker
from varsity.control import (
    ACTIVE_ADMISSION_STATUSES,
    CLAIM_STALE_AFTER,
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    JournalConflictError,
    generation_digest,
    validate_outcome_payload,
)
from varsity.failures import log_failure
from varsity.fence import AdmissionRefusedError, CancelOutcome, KillFence
from varsity.gate import (
    AdmissionsBlockedError,
    AdmissionsTemporarilyBlockedError,
    SpendGate,
)
from varsity.github import Issue
from varsity.isolation import SandboxSpec, validate_sandbox_spec
from varsity.models import RepoConfig, TaskOutcome, TaskStatus
from varsity.settlement import SettlementService

__all__ = [
    "AdmissionContext",
    "ArmJobClient",
    "ExecutionStopper",
    "OperatorCancelResult",
    "OperatorGlobalStopResult",
    "ReceiverService",
    "ReconcileSummary",
    "Reconciler",
    "TaskRunResult",
    "TaskStarter",
    "TASK_APP_ROLLOVER_REASON",
    "WebhookResult",
    "journal_stall",
    "run_admission",
    "verify_signature",
]

_LOG = logging.getLogger(__name__)
_ARM_API_VERSION = "2024-03-01"
_ARM_SCOPE = "https://management.azure.com/.default"
_ADMISSION_ACTIONS = frozenset({"opened", "labeled", "edited", "reopened"})
# shortcut: a STARTING admission younger than this is assumed to have
# an ARM start in flight and is never re-driven; older than this the
# start is presumed lost and liveness may claim a fresh attempt.
# Upgrade to ARM execution lookup if starts routinely run longer.
_STARTING_STALE_AFTER = timedelta(minutes=5)
# shortcut: the queue runner polls durable cancellation at the
# crew's existing 30s poll convention (ship/queue polls); a cancel
# landing mid-model-call stops the next stage at once via the
# pipeline fence checks and the coroutine within one poll.
# Upgrade to a push signal if 30s of extra spend ever matters.
_CANCELLATION_POLL_SECONDS = 30.0
# Task-app SIGTERM is infrastructure churn, not a pipeline failure.
# Keep this exact marker shared with the shutdown handler.
TASK_APP_ROLLOVER_REASON = "task app SIGTERM (scale-in/rollover) mid-run"


def _slot_stealable(holder: AdmissionRecord | None, now: datetime) -> bool:
    """Crew slot may move unless the holder may still spend.

    Fresh STARTING (ARM call in flight) and RUNNING within the
    claim-stale bound block. Everything else -- settled, refused,
    outcome recorded (spend done; settlement is GitHub effects),
    start failed, stale starting/running, or a holder row that is
    gone -- frees the slot. A pre-start holder (ADMITTED after a
    slot-busy revert) is stealable because its next drive claims
    the slot again before ARM, so stealing cannot double-run it.
    """
    if holder is None:
        return True
    if holder.status is AdmissionStatus.STARTING:
        return now - holder.updated_at >= _STARTING_STALE_AFTER
    if holder.status is AdmissionStatus.RUNNING:
        since = holder.claimed_at or holder.updated_at
        return now - since >= CLAIM_STALE_AFTER
    return True


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    if not secret or not signature:
        return False
    expected = (
        "sha256=" + hmac.digest(secret.encode(), body, hashlib.sha256).hex()
    )
    return hmac.compare_digest(expected, signature)


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Label(_Payload):
    name: str


class _IssuePayload(_Payload):
    number: int
    title: str = ""
    body: str | None = ""
    state: str
    labels: list[_Label] = Field(default_factory=list)


class _Repository(_Payload):
    full_name: str


class _Changes(_Payload):
    body: dict[str, Any] | None = None


class _WebhookPayload(_Payload):
    action: str
    issue: _IssuePayload
    repository: _Repository
    label: _Label | None = None
    changes: _Changes | None = None


@dataclass(frozen=True, kw_only=True)
class WebhookResult:
    status: HTTPStatus
    disposition: str
    admission_id: str | None = None


class ReceiverGitHub(Protocol):
    async def get_issue(self, repo: str, number: int) -> Issue: ...

    async def list_issues(
        self, repo: str, *, label: str, state: str = "open"
    ) -> list[Issue]: ...

    async def remove_label(self, repo: str, number: int, label: str) -> None: ...


class TaskStarter(Protocol):
    async def start_task(self, admission: AdmissionRecord) -> str:
        """Start one task execution; return the ARM execution name."""
        ...


class ExecutionStopper(Protocol):
    async def stop_execution(self, job_name: str, execution_id: str) -> None:
        """Terminate one running job execution (ARM Jobs stop)."""
        ...


@dataclass(frozen=True, kw_only=True)
class OperatorCancelResult:
    admission_id: str
    fence_state: str
    # Terminal means BOTH the PR disarm is verified (fence) and
    # task termination is verified (stopped, refused pre-start, or
    # already outcome-recorded). Fence alone is not terminal: a
    # queue admission keeps spending until its runner sees the
    # fence and cancels the coroutine (issue #77).
    terminal: bool
    execution_stopped: bool
    termination_verified: bool = False
    stop_error: str | None = None


@dataclass(frozen=True, kw_only=True)
class OperatorGlobalStopResult:
    outcomes: tuple[CancelOutcome, ...]
    executions_stopped: int
    stop_errors: tuple[str, ...] = ()

    @property
    def terminal(self) -> bool:
        return all(outcome.terminal for outcome in self.outcomes) and not (
            self.stop_errors
        )


class ReceiverService:
    """Webhook admission + pending-start driving. Fake-tested offline."""

    def __init__(
        self,
        journal: ControlJournal,
        fence: KillFence,
        github: ReceiverGitHub,
        starter: TaskStarter,
        *,
        gate: SpendGate,
        webhook_secret: str,
        repo: str | None = None,
        repo_configs: Mapping[str, RepoConfig] | None = None,
        stopper: ExecutionStopper | None = None,
        task_job_name: str = "",
        defer_running_to_claim: bool = False,
        id_factory: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._journal = journal
        self._fence = fence
        self._github = github
        self._starter = starter
        self._gate = gate
        if repo_configs is None:
            if repo is None:
                raise ValueError("repo or repo_configs is required")
            self._repo_configs = {
                repo: RepoConfig(sandbox_app="ca-varsity-sandbox-app")
            }
        else:
            if not repo_configs:
                raise ValueError("repo_configs must not be empty")
            self._repo_configs = dict(repo_configs)
        if repo is not None and repo not in self._repo_configs:
            raise ValueError("repo must be present in repo_configs")
        self._default_repo = repo or (
            next(iter(self._repo_configs)) if len(self._repo_configs) == 1 else None
        )
        self._secret = webhook_secret
        self._stopper = stopper
        self._task_job_name = task_job_name
        self._defer_running_to_claim = defer_running_to_claim
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))

    async def handle_delivery(
        self, body: bytes, *, signature: str, event: str, delivery_id: str
    ) -> WebhookResult:
        if not self._secret:
            return WebhookResult(
                status=HTTPStatus.SERVICE_UNAVAILABLE, disposition="unconfigured"
            )
        if not verify_signature(self._secret, body, signature):
            _LOG.warning("GitHub webhook signature rejected")
            return WebhookResult(status=HTTPStatus.FORBIDDEN, disposition="bad_signature")
        if event == "ping":
            return WebhookResult(status=HTTPStatus.NO_CONTENT, disposition="ping")
        if event != "issues":
            return WebhookResult(
                status=HTTPStatus.UNPROCESSABLE_ENTITY, disposition="wrong_event"
            )
        try:
            uuid.UUID(delivery_id)
            payload = _WebhookPayload.model_validate(json.loads(body))
        except Exception:
            return WebhookResult(status=HTTPStatus.BAD_REQUEST, disposition="malformed")
        repo = payload.repository.full_name
        if repo not in self._repo_configs:
            return WebhookResult(status=HTTPStatus.FORBIDDEN, disposition="wrong_repo")
        if payload.action not in _ADMISSION_ACTIONS:
            return WebhookResult(status=HTTPStatus.NO_CONTENT, disposition="ignored")
        if payload.action == "labeled" and (
            payload.label is None or payload.label.name != "crew-task"
        ):
            return WebhookResult(status=HTTPStatus.NO_CONTENT, disposition="ignored")
        if payload.action == "edited" and (
            payload.changes is None or payload.changes.body is None
        ):
            # Title/label edits are not the explicit resume signal.
            return WebhookResult(status=HTTPStatus.NO_CONTENT, disposition="ignored")
        try:
            issue = await self._github.get_issue(repo, payload.issue.number)
        except Exception:
            # Nothing journaled yet, so a redelivery/pull can retry.
            _LOG.exception("webhook issue verification failed")
            return WebhookResult(
                status=HTTPStatus.SERVICE_UNAVAILABLE, disposition="verify_failed"
            )
        return await self.admit_issue(
            issue, delivery_id=delivery_id, trigger=payload.action, repo=repo
        )

    # -- operator kill path (issue #7) -----------------------------------
    # Authentication is the receiver route's HMAC check; these methods
    # assume an authenticated operator. Order matters: fence intent
    # and disarm first (the irreversible merge is the hazard), job
    # stop second (spend). A nonterminal fence outcome means the PR
    # may still be armed; reconcile keeps driving it and the result
    # says so instead of reporting "cancelled".

    async def cancel_admission(self, admission_id: str) -> OperatorCancelResult:
        """Cancel one admission: disarm its PR, refuse/stop its task."""
        outcome = await self._fence.request_cancel(admission_id)
        stopped, verified, error = await self._stop_admission(
            admission_id, reason="operator cancel"
        )
        return OperatorCancelResult(
            admission_id=admission_id,
            fence_state=outcome.state.value,
            terminal=outcome.terminal and verified,
            execution_stopped=stopped,
            termination_verified=verified,
            stop_error=error,
        )

    async def global_stop(self) -> OperatorGlobalStopResult:
        """Global stop: fence disarms everything, then tasks stop."""
        outcomes = await self._fence.request_global_stop()
        stopped = 0
        errors: list[str] = []
        for admission in await self._journal.list_admissions():
            was_stopped, _verified, error = await self._stop_admission(
                admission.admission_id, reason="global stop"
            )
            stopped += 1 if was_stopped else 0
            if error is not None:
                errors.append(f"{admission.admission_id}: {error}")
        return OperatorGlobalStopResult(
            outcomes=tuple(outcomes),
            executions_stopped=stopped,
            stop_errors=tuple(errors),
        )

    async def _stop_admission(
        self, admission_id: str, *, reason: str
    ) -> tuple[bool, bool, str | None]:
        """Refuse a not-yet-started admission; stop a running execution.

        Returns (execution_stopped, termination_verified, error).
        Termination is verified only when nothing can still spend
        or publish for this admission: refused before start, ARM
        execution stopped, or an outcome already recorded. A queue
        admission (no ARM execution to stop) is NOT verified here:
        its runner monitors the fence and cancels the coroutine,
        and a repeat cancel after the outcome lands reports
        terminal. Reporting fence-terminal alone was issue #77.

        shortcut: a STARTING admission whose ARM start is still in
        flight has no execution name yet, so there is nothing to
        stop; the fence already blocks its arm, and repeating the
        cancel once the execution is journaled stops the spend.
        Upgrade to ARM execution listing if that window ever matters.
        Sandbox executions are not journaled, so a hard-stopped task's
        sandbox runs to its replica timeout; it holds no secrets.
        """
        admission = await self._journal.get_admission(admission_id)
        if admission is None:
            return False, True, None
        if admission.status in (
            AdmissionStatus.PENDING_FENCE,
            AdmissionStatus.ADMITTED,
            AdmissionStatus.START_FAILED,
        ):
            await self._refuse(admission_id, reason)
            # _refuse only transitions a not-yet-started row; if it
            # moved to STARTING/RUNNING under us, termination is
            # not verified by this call.
            current = await self._journal.get_admission(admission_id)
            if current is not None and current.status in (
                AdmissionStatus.STARTING,
                AdmissionStatus.RUNNING,
            ):
                return (
                    False,
                    False,
                    "admission started during cancel; "
                    "termination not verified",
                )
            return False, True, None
        if admission.status in (
            AdmissionStatus.OUTCOME_RECORDED,
            AdmissionStatus.SETTLED,
            AdmissionStatus.REFUSED,
        ):
            return False, True, None
        # STARTING / RUNNING from here: something may still spend.
        if not admission.execution_id:
            return (
                False,
                False,
                "execution not yet journaled; termination not verified",
            )
        if self._stopper is None or not self._task_job_name:
            return (
                False,
                False,
                "execution stopper not configured (queue admission: "
                "runner cancels on fence poll; termination not "
                "verified by this call)",
            )
        try:
            await self._stopper.stop_execution(
                self._task_job_name, admission.execution_id
            )
        except Exception as exc:
            _LOG.exception("could not stop execution for %s", admission_id)
            return False, False, f"{type(exc).__name__}: {exc}"
        return True, True, None

    async def admit_issue(
        self,
        issue: Issue,
        *,
        delivery_id: str,
        trigger: str,
        repo: str | None = None,
    ) -> WebhookResult:
        """Journal one admission for a verified, configured issue."""
        repo = repo or self._default_repo
        if repo is None:
            raise ValueError("repo is required when multiple repositories are configured")
        repo_config = self._repo_configs.get(repo)
        if repo_config is None:
            raise ValueError(f"repo {repo!r} is not configured")
        generation = generation_digest(issue.title, issue.body)
        existing_delivery = await self._journal.get_delivery(delivery_id)
        if existing_delivery is not None:
            return WebhookResult(
                status=HTTPStatus.ACCEPTED,
                disposition="duplicate_delivery",
                admission_id=existing_delivery.admission_id,
            )
        if issue.state != "open" or "crew-task" not in issue.labels:
            await self._record_quietly(
                repo, delivery_id, issue, generation, "ignored", None
            )
            return WebhookResult(status=HTTPStatus.NO_CONTENT, disposition="ignored")
        if "stalled" in issue.labels and trigger != "edited":
            await self._record_quietly(
                repo, delivery_id, issue, generation, "blocked_stalled", None
            )
            return WebhookResult(
                status=HTTPStatus.ACCEPTED, disposition="blocked_stalled"
            )
        issue_state = await self._journal.get_issue_state(repo, issue.number)
        if issue_state is not None and issue_state.current_admission_id is not None:
            current = await self._journal.get_admission(
                issue_state.current_admission_id
            )
            if current is not None and current.status in ACTIVE_ADMISSION_STATUSES:
                disposition = (
                    "duplicate_active"
                    if current.generation == generation
                    else "deferred_active"
                )
                # A synthetic pull delivery is not a real delivery:
                # finalizing it for a deferred generation consumes
                # that generation forever, because the next pull
                # mints the same deterministic id and dedups
                # against it (issue #88). Leave it unrecorded so
                # the pull after the active admission settles
                # admits the new generation. A real webhook
                # delivery is still recorded (its dedup is real;
                # the pull remains the eligibility path).
                if not (disposition == "deferred_active" and trigger == "pull"):
                    await self._record_quietly(
                        repo,
                        delivery_id,
                        issue,
                        generation,
                        disposition,
                        current.admission_id,
                    )
                return WebhookResult(
                    status=HTTPStatus.ACCEPTED,
                    disposition=disposition,
                    admission_id=current.admission_id,
                )
            if (
                trigger == "pull"
                and current is not None
                and current.generation == generation
            ):
                # The pull is a guarantee against lost deliveries, not
                # an explicit resume signal: same generation already
                # settled/stalled stays settled until a human edits.
                return WebhookResult(
                    status=HTTPStatus.ACCEPTED,
                    disposition="duplicate_settled",
                    admission_id=current.admission_id,
                )
        admission = AdmissionRecord(
            admission_id=self._id_factory(),
            repo=repo,
            issue_number=issue.number,
            delivery_id=delivery_id,
            generation=generation,
            trigger=trigger,
            repo_config=repo_config,
        )
        delivery = DeliveryRecord(
            delivery_id=delivery_id,
            repo=repo,
            issue_number=issue.number,
            generation=generation,
            disposition="admitted",
            admission_id=admission.admission_id,
        )
        try:
            admission = await self._journal.claim_admission(
                admission, delivery, expected_issue=issue_state
            )
        except JournalConflictError:
            raced = await self._journal.get_delivery(delivery_id)
            if raced is not None:
                return WebhookResult(
                    status=HTTPStatus.ACCEPTED,
                    disposition="duplicate_delivery",
                    admission_id=raced.admission_id,
                )
            state = await self._journal.get_issue_state(repo, issue.number)
            return WebhookResult(
                status=HTTPStatus.ACCEPTED,
                disposition="duplicate_active",
                admission_id=state.current_admission_id if state else None,
            )
        disposition = await self.drive_admission(admission)
        return WebhookResult(
            status=HTTPStatus.ACCEPTED,
            disposition=disposition,
            admission_id=admission.admission_id,
        )

    def _starting_is_fresh(self, admission: AdmissionRecord) -> bool:
        return (
            admission.status is AdmissionStatus.STARTING
            and self._now() - admission.updated_at < _STARTING_STALE_AFTER
        )

    async def _refuse(self, admission_id: str, reason: str) -> None:
        # Only a not-yet-started admission can be refused; a row that
        # moved to STARTING/RUNNING under us is left alone.
        now = self._now()
        await self._journal.transition_admission(
            admission_id,
            lambda current: current.status
            in (
                AdmissionStatus.PENDING_FENCE,
                AdmissionStatus.ADMITTED,
                AdmissionStatus.START_FAILED,
            )
            or (
                current.status is AdmissionStatus.STARTING
                and now - current.updated_at >= _STARTING_STALE_AFTER
            ),
            status=AdmissionStatus.REFUSED,
            refusal_reason=reason,
        )

    async def drive_admission(self, admission: AdmissionRecord) -> str:
        """Fence-check and start one journaled admission. Idempotent."""
        current = await self._journal.get_admission(admission.admission_id)
        if current is None:
            return "unknown_admission"
        admission = current
        if admission.status in (
            AdmissionStatus.RUNNING,
            AdmissionStatus.OUTCOME_RECORDED,
            AdmissionStatus.SETTLED,
            AdmissionStatus.REFUSED,
        ):
            return admission.status.value
        if self._starting_is_fresh(admission):
            # An ARM start is in flight; re-driving here is how a
            # second execution (and second spend) gets minted.
            return "starting"
        # Hold semantics are re-checked live: a stall tag landing
        # after the webhook still blocks; an edited-trigger admission
        # is the explicit resume and clears the tag itself.
        try:
            issue = await self._github.get_issue(admission.repo, admission.issue_number)
        except Exception:
            _LOG.exception("admission %s hold check failed", admission.admission_id)
            return "pending_verify"
        if issue.state != "open" or "crew-task" not in issue.labels:
            await self._refuse(
                admission.admission_id,
                "issue closed or crew-task label removed",
            )
            return "refused"
        if "stalled" in issue.labels:
            if admission.trigger != "edited":
                await self._refuse(admission.admission_id, "stalled label blocks admission")
                return "blocked_stalled"
            try:
                await self._github.remove_label(
                    admission.repo, admission.issue_number, "stalled"
                )
                issue = await self._github.get_issue(
                    admission.repo, admission.issue_number
                )
            except Exception:
                _LOG.exception("admission %s unstall failed", admission.admission_id)
                return "pending_unstall"
            if "stalled" in issue.labels:
                return "pending_unstall"
        if admission.status in (
            AdmissionStatus.PENDING_FENCE,
            AdmissionStatus.ADMITTED,
            AdmissionStatus.START_FAILED,
        ):
            # Fence is re-checked on every pre-start drive, not only
            # the first: an operator cancel or global stop landing
            # after admission must refuse the start, not merely the
            # eventual arm (issue #7). admit() is idempotent for an
            # ACTIVE record and refuses a cancelled/stopped one.
            try:
                await self._fence.admit(admission.admission_id)
            except AdmissionRefusedError as exc:
                await self._refuse(admission.admission_id, str(exc))
                return "refused"
            except Exception:
                _LOG.exception("admission %s fence check failed", admission.admission_id)
                return "pending_fence"
        if admission.status is AdmissionStatus.PENDING_FENCE:
            moved = await self._journal.transition_admission(
                admission.admission_id,
                lambda current: current.status is AdmissionStatus.PENDING_FENCE,
                status=AdmissionStatus.ADMITTED,
            )
            if moved is not None:
                admission = moved
            else:
                current = await self._journal.get_admission(admission.admission_id)
                if current is None:
                    return "unknown_admission"
                admission = current
                if admission.status in (
                    AdmissionStatus.RUNNING,
                    AdmissionStatus.OUTCOME_RECORDED,
                    AdmissionStatus.SETTLED,
                    AdmissionStatus.REFUSED,
                ):
                    return admission.status.value
                if self._starting_is_fresh(admission):
                    return "starting"
        # Spend/deadline gate before ARM start (issue #8: deadline, $190 total,
        # one task at a time). Deadline/total-stop blocked is terminal for
        # this admission, same as a fence refusal. A temporary
        # accounting block (unresolved flag standing during a
        # healthy model request, issue #78) is NOT a refusal:
        # leave the admission pending for reconcile, never start
        # unchecked and never terminally refuse unrelated work.
        # A store failure likewise defers, fail-closed.
        try:
            await self._gate.check_admission(now=self._now())
        except AdmissionsTemporarilyBlockedError:
            _LOG.info(
                "admission %s deferred: accounting temporarily "
                "unresolved; reconcile re-drives",
                admission.admission_id,
            )
            return "pending_unresolved_request"
        except AdmissionsBlockedError as exc:
            await self._refuse(admission.admission_id, str(exc))
            return "refused"
        except Exception:
            _LOG.exception(
                "admission %s spend check failed", admission.admission_id
            )
            return "pending_spend_check"
        return await self._start(admission)

    async def _start(self, admission: AdmissionRecord) -> str:
        """Claim one start attempt by CAS, then call ARM exactly once."""
        attempt = uuid.uuid4().hex
        now = self._now()
        claimed = await self._journal.transition_admission(
            admission.admission_id,
            lambda current: current.status
            in (AdmissionStatus.ADMITTED, AdmissionStatus.START_FAILED)
            or (
                current.status is AdmissionStatus.STARTING
                and now - current.updated_at >= _STARTING_STALE_AFTER
            ),
            status=AdmissionStatus.STARTING,
            start_attempt=attempt,
            execution_id=None,
            claim_id=None,
            claimed_at=None,
        )
        if claimed is None:
            return "duplicate_start"
        # One task at a time, crew-wide (issue #8): claim the
        # durable slot before ARM. Claiming after the STARTING
        # CAS means the holder is always STARTING/RUNNING/terminal,
        # never a pre-start row another drive could steal under.
        # Busy or unclaimable reverts this attempt to ADMITTED;
        # reconcile re-drives it (and re-checks the spend gate)
        # once the holder settles.
        try:
            slot = await self._journal.claim_crew_slot(
                admission.admission_id,
                can_steal=lambda holder: _slot_stealable(holder, now),
            )
        except Exception:
            _LOG.exception(
                "admission %s crew slot claim failed", admission.admission_id
            )
            slot = False
            disposition = "pending_crew_slot"
        else:
            disposition = "deferred_crew_busy"
        if not slot:
            reverted = await self._journal.transition_admission(
                admission.admission_id,
                lambda current: current.status is AdmissionStatus.STARTING
                and current.start_attempt == attempt,
                status=AdmissionStatus.ADMITTED,
                start_attempt=None,
            )
            return disposition if reverted is not None else "duplicate_start"
        try:
            execution_id = await self._starter.start_task(claimed)
        except Exception:
            _LOG.exception("admission %s task start failed", admission.admission_id)
            # Only this attempt may mark itself failed; a task that
            # claimed itself running in the meantime keeps its row.
            await self._journal.transition_admission(
                admission.admission_id,
                lambda current: current.status is AdmissionStatus.STARTING
                and current.start_attempt == attempt
                and current.claim_id is None,
                status=AdmissionStatus.START_FAILED,
            )
            return "start_failed"
        if self._defer_running_to_claim:
            # Queue start (scale-to-zero task app): enqueue is not a
            # claim. The admission stays STARTING until the consumer
            # CAS-claims it in run_admission; marking RUNNING here
            # would strand an unclaimed admission where reconcile
            # never re-drives it. A stale STARTING row is re-driven
            # (re-enqueued) by reconcile, and duplicate messages
            # lose the claim and are deleted.
            _LOG.info(
                "%s",
                format_marker(
                    "enqueued",
                    admission=admission.admission_id,
                    issue=f"{admission.repo}#{admission.issue_number}",
                    execution=execution_id,
                ),
            )
            return "enqueued"
        # The task may already have claimed itself running; only fill
        # the execution name if this attempt still owns the row.
        await self._journal.transition_admission(
            admission.admission_id,
            lambda current: current.status is AdmissionStatus.STARTING
            and current.start_attempt == attempt,
            status=AdmissionStatus.RUNNING,
            execution_id=execution_id,
        )
        return "started"

    async def reconcile_pending(self) -> list[str]:
        """Drive every admission that has not reached the task job.

        Fresh STARTING rows are skipped: their ARM start is in
        flight, and driving them is the double-start race.
        """
        dispositions: list[str] = []
        for admission in await self._journal.list_admissions():
            if admission.status in (
                AdmissionStatus.PENDING_FENCE,
                AdmissionStatus.ADMITTED,
                AdmissionStatus.START_FAILED,
            ) or (
                admission.status is AdmissionStatus.STARTING
                and not self._starting_is_fresh(admission)
            ):
                dispositions.append(await self.drive_admission(admission))
        return dispositions

    async def pull_open_issues(self) -> list[WebhookResult]:
        """Startup/liveness pull: lost deliveries still admit.

        A delivery to a cold receiver can be lost (GitHub disconnects
        before the container wakes); the webhook is the wake-up, this
        pull is the guarantee. Synthetic delivery ids are keyed by
        generation so the same text pulls once.
        """
        results: list[WebhookResult] = []
        for repo, repo_config in self._repo_configs.items():
            for issue in await self._github.list_issues(repo, label="crew-task"):
                generation = generation_digest(issue.title, issue.body)
                delivery_id = f"pull:{repo}#{issue.number}:{generation}"
                results.append(
                    await self.admit_issue(
                        issue, delivery_id=delivery_id, trigger="pull", repo=repo
                    )
                )
        return results

    async def _record_quietly(
        self,
        repo: str,
        delivery_id: str,
        issue: Issue,
        generation: str,
        disposition: str,
        admission_id: str | None,
    ) -> None:
        try:
            await self._journal.record_delivery(
                DeliveryRecord(
                    delivery_id=delivery_id,
                    repo=repo,
                    issue_number=issue.number,
                    generation=generation,
                    disposition=disposition,
                    admission_id=admission_id,
                )
            )
        except JournalConflictError:
            pass  # already recorded; dedup already achieved


# -- ARM Container Apps Jobs ----------------------------------------------


class ArmError(RuntimeError):
    """The ARM Jobs API could not start/stop/report an execution."""


# (method, url, json_body, headers) -> parsed JSON body
ArmTransport = Callable[
    [str, str, Mapping[str, Any] | None, Mapping[str, str]], dict[str, Any]
]


def _urllib_arm_transport(
    method: str,
    url: str,
    body: Mapping[str, Any] | None,
    headers: Mapping[str, str],
) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, method=method, data=data)
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise ArmError(f"ARM {method} failed: {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ArmError(f"ARM {method} unreachable: {exc.reason}") from exc
    if not isinstance(payload, dict):
        raise ArmError(f"ARM {method} returned a non-object body")
    return payload


def _default_arm_token() -> str:
    from azure.identity import DefaultAzureCredential

    return str(DefaultAzureCredential().get_token(_ARM_SCOPE).token)


class ArmJobClient:
    """Start/stop Container Apps Job executions via ARM (old crew shape)."""

    def __init__(
        self,
        *,
        subscription_id: str,
        resource_group: str,
        task_job_name: str,
        sandbox_job_name: str,
        token_provider: Callable[[], str] | None = None,
        transport: ArmTransport | None = None,
    ) -> None:
        self._subscription_id = subscription_id
        self._resource_group = resource_group
        self._task_job_name = task_job_name
        self._sandbox_job_name = sandbox_job_name
        self._token_provider = token_provider or _default_arm_token
        self._transport = transport or _urllib_arm_transport

    def _job_url(self, job_name: str, suffix: str = "") -> str:
        return (
            "https://management.azure.com/subscriptions/"
            f"{self._subscription_id}/resourceGroups/{self._resource_group}"
            f"/providers/Microsoft.App/jobs/{job_name}{suffix}"
            f"?api-version={_ARM_API_VERSION}"
        )

    async def _request(
        self, method: str, url: str, body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        def call() -> dict[str, Any]:
            headers = {
                "Authorization": f"Bearer {self._token_provider()}",
                "Content-Type": "application/json",
            }
            return self._transport(method, url, body, headers)

        return await asyncio.to_thread(call)

    async def start_task(self, admission: AdmissionRecord) -> str:
        """Start the task job with admission identity injected as env.

        The live template container is copied and env merged, so the
        override cannot silently drop the PEM secretRef or shared
        env the bicep wired.
        """
        job = await self._request("GET", self._job_url(self._task_job_name))
        containers = (
            job.get("properties", {}).get("template", {}).get("containers", [])
        )
        container = next(
            (dict(c) for c in containers if c.get("name") == "task"), None
        )
        if container is None:
            raise ArmError(f"task job {self._task_job_name} has no 'task' container")
        env = {
            str(item["name"]): item
            for item in container.get("env", [])
            if isinstance(item, Mapping) and "name" in item
        }
        for name, value in {
            "VARSITY_ADMISSION_ID": admission.admission_id,
            "VARSITY_REPO": admission.repo,
            "VARSITY_ISSUE_NUMBER": str(admission.issue_number),
            "VARSITY_GENERATION": admission.generation,
            "VARSITY_START_ATTEMPT": admission.start_attempt or "",
            "VARSITY_TASK_MODE": "run",
        }.items():
            env[name] = {"name": name, "value": value}
        container["env"] = list(env.values())
        return await self._start(self._task_job_name, {"containers": [container]})

    async def start_sandbox(self, spec: SandboxSpec) -> str:
        """Start the sandbox job from a validated spec, nothing else."""
        validate_sandbox_spec(spec)
        container = {
            "name": "sandbox",
            "image": spec.image,
            "command": list(spec.command),
            "env": [
                {"name": name, "value": value} for name, value in spec.env.items()
            ],
            # 2 vCPU / 4 GiB (owner, Dec 16): strict mypy peaks
            # ~1.25 GiB RSS measured; 1 GiB OOM-killed it. ACA
            # ties 2 GiB per vCPU. Sync: infra/main.bicep sandbox.
            "resources": {"cpu": 2, "memory": "4Gi"},
        }
        return await self._start(self._sandbox_job_name, {"containers": [container]})

    async def _start(self, job_name: str, template: Mapping[str, Any]) -> str:
        body = await self._request(
            "POST", self._job_url(job_name, "/start"), template
        )
        name = body.get("name")
        if not isinstance(name, str) or not name:
            raise ArmError("job start accepted but returned no execution name")
        return name

    async def stop_execution(self, job_name: str, execution_id: str) -> None:
        await self._request(
            "POST", self._job_url(job_name, f"/executions/{execution_id}/stop")
        )

    async def execution_status(self, job_name: str, execution_id: str) -> str:
        """Execution status string, agent-crew crew/jobs.py:76 shape:
        GET executions/{id}, properties.status. Raises ArmError when
        unreadable -- never guess death from elapsed time."""
        body = await self._request(
            "GET", self._job_url(job_name, f"/executions/{execution_id}")
        )
        status = body.get("properties", {}).get("status")
        if not isinstance(status, str) or not status:
            raise ArmError(f"execution {execution_id} returned no status")
        return status


# -- reconcile -------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ReconcileSummary:
    fence_outcomes: int
    settlements_pending: int
    admissions_driven: int
    pulled: int


class Reconciler:
    """One liveness pass: fence, settlement, admissions, pull.

    Idempotent and safe to run from receiver startup or a task-mode
    reconcile execution. Stages are isolated: one raising stage is
    logged and the later stages still run, so a poisoned settlement
    cannot block admission starts.

    shortcut: mailbox blobs orphaned by a hard task death are not
    swept here (the pipeline deletes its mailbox on every finally
    path; SAS expiry bounds access to orphans); upgrade to a
    prefix sweep if orphan storage ever matters.
    """

    def __init__(
        self,
        fence: KillFence,
        settlement: SettlementService,
        receiver: ReceiverService,
    ) -> None:
        self._fence = fence
        self._settlement = settlement
        self._receiver = receiver

    async def reconcile_once(self, *, pull: bool = True) -> ReconcileSummary:
        fence_outcomes = 0
        try:
            fence_outcomes = len(await self._fence.reconcile())
        except Exception as exc:
            log_failure("reconcile_fence", exc)
        settlements_pending = 0
        try:
            settlements = await self._settlement.reconcile_all()
            settlements_pending = sum(
                1 for result in settlements if not result.settled
            )
        except Exception as exc:
            log_failure("reconcile_settlement", exc)
        admissions_driven = 0
        try:
            admissions_driven = len(await self._receiver.reconcile_pending())
        except Exception as exc:
            log_failure("reconcile_admissions", exc)
        pulled = 0
        if pull:
            try:
                pulled = len(await self._receiver.pull_open_issues())
            except Exception as exc:
                log_failure("reconcile_pull", exc)
        return ReconcileSummary(
            fence_outcomes=fence_outcomes,
            settlements_pending=settlements_pending,
            admissions_driven=admissions_driven,
            pulled=pulled,
        )


# -- task execution --------------------------------------------------------


@dataclass
class AdmissionContext:
    """Everything one task execution carries.

    The pipeline itself is constructed by task main (entrypoints)
    and injected into run_admission as a runner taking the journaled
    AdmissionRecord and returning varsity.models.TaskOutcome.
    ``sandbox_executions`` is filled by task main's ARM starter
    wrapper so cleanup can stop every sandbox this execution
    started; the pipeline registers nothing.
    """

    admission: AdmissionRecord
    journal: ControlJournal
    github: Any
    settlement: SettlementService
    arm: ArmJobClient | None
    # When wired (queue runner, issue #77), run_admission monitors
    # durable cancellation and cancels the pipeline coroutine;
    # without it, cancellation relies on the pipeline fence checks
    # before each stage and any external execution stop.
    fence: KillFence | None = None
    sandbox_executions: list[str] = field(default_factory=list)
    # Ledger rollup for this admission (issue #94): cancelled and
    # stalled outcomes report the recorded subtotal under
    # cost_unknown instead of hiding known spend. Wired from the
    # same SpendGate the pipeline uses; None keeps the old
    # unknown/no-subtotal outcome.
    cost_report: Callable[[str], Awaitable[Any]] | None = None

    @property
    def admission_id(self) -> str:
        return self.admission.admission_id


@dataclass(frozen=True, kw_only=True)
class TaskRunResult:
    code: int
    disposition: str
    admission_id: str


# Returns varsity.models.TaskOutcome (or its exact JSON payload in
# tests). No alias adaptation: anything else is a pipeline failure.
PipelineRunner = Callable[[AdmissionRecord], Awaitable[Any]]


def _outcome_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return validate_outcome_payload(raw)
    model_dump = getattr(raw, "model_dump", None)
    if callable(model_dump):
        return validate_outcome_payload(model_dump(mode="json"))
    raise TypeError(f"pipeline returned {type(raw).__name__}, not a TaskOutcome")


def _stalled_outcome(
    admission: AdmissionRecord,
    reason: str,
    *,
    total_cost_usd: Decimal = Decimal(0),
    cost_by_role: dict[str, Decimal] | None = None,
    estimated_by_role: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Exact models.TaskOutcome payload for a pipeline that crashed.

    Built as the model itself, never a hand-copied field dict: the
    hand copy omitted ``cost_unknown`` and every crash settlement
    died in validate_outcome_payload (issue #11). Cost is unknown,
    not zero -- a crashed pipeline may have spent before dying.
    """
    return TaskOutcome(
        status=TaskStatus.STALLED,
        admission_id=admission.admission_id,
        repo=admission.repo,
        issue_number=admission.issue_number,
        task_branch=f"crew/task-{admission.issue_number}",
        cost_unknown=True,
        total_cost_usd=total_cost_usd,
        cost_by_role=cost_by_role or {},
        estimated_by_role=estimated_by_role or {},
        stall_reason=reason[:1000],
    ).model_dump(mode="json")


def _cancelled_outcome(
    admission: AdmissionRecord,
    *,
    total_cost_usd: Decimal = Decimal(0),
    cost_by_role: dict[str, Decimal] | None = None,
    estimated_by_role: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """REFUSED outcome for a pipeline cancelled by operator fence.

    Cost stays unknown -- cancellation can land mid-model-request,
    whose billing is exactly what the unresolved flag is still
    holding (issue #82) -- but the recorded subtotal rides along,
    labelled, instead of hiding known spend (issue #94).
    """
    return TaskOutcome(
        status=TaskStatus.REFUSED,
        admission_id=admission.admission_id,
        repo=admission.repo,
        issue_number=admission.issue_number,
        task_branch=f"crew/task-{admission.issue_number}",
        cost_unknown=True,
        total_cost_usd=total_cost_usd,
        cost_by_role=cost_by_role or {},
        estimated_by_role=estimated_by_role or {},
        stall_reason="operator cancellation; pipeline terminated by fence monitor",
    ).model_dump(mode="json")


async def _recorded_subtotal(
    context: AdmissionContext,
) -> tuple[Decimal, dict[str, Decimal], dict[str, bool]]:
    """Ledger subtotal for this admission; (0, {}, {}) when unreadable.

    Enrichment only (issue #94): a report-read failure or a
    missing admission entry keeps the unknown/no-subtotal outcome
    and logs -- cancellation/stall settlement must not die
    because accounting enrichment failed.
    """
    if context.cost_report is None:
        return Decimal(0), {}, {}
    try:
        report = await context.cost_report(context.admission_id)
        admission_cost = report.by_admission.get(context.admission_id)
        if admission_cost is None:
            return Decimal(0), {}, {}
        return (
            admission_cost.usd,
            {
                role: bucket.usd
                for role, bucket in sorted(admission_cost.by_role.items())
            },
            {
                role: bucket.estimated
                for role, bucket in sorted(admission_cost.by_role.items())
            },
        )
    except Exception:
        _LOG.exception(
            "cost subtotal unreadable for %s; reporting unknown only",
            context.admission_id,
        )
        return Decimal(0), {}, {}


async def _dispatch_reconciliation_after_settlement(
    dispatch: Callable[[], Awaitable[None]] | None,
    admission_id: str,
) -> None:
    """Best-effort wake-up after the durable settlement has completed."""
    if dispatch is None:
        return
    try:
        await dispatch()
    except Exception as exc:
        # Dispatch is a reconciliation wake-up, never part of the
        # settlement transaction. A failed delivery must not turn a
        # durable settlement into a task failure or receiver error.
        log_failure("repository_dispatch", exc, admission_id=admission_id)


async def run_admission(
    context: AdmissionContext,
    pipeline_runner: PipelineRunner,
    *,
    start_attempt: str,
    execution_id: str | None,
    sandbox_job_name: str | None = None,
    now: Callable[[], datetime] | None = None,
    on_claim: Callable[[str], None] | None = None,
    cancel_poll_seconds: float = _CANCELLATION_POLL_SECONDS,
    dispatch_reconciliation: Callable[[], Awaitable[None]] | None = None,
) -> TaskRunResult:
    """Claim, run, settle, clean up. One admission, end to end.

    The claim is a CAS transition on the admission row: two
    executions sharing a start attempt cannot both run the pipeline
    (and cannot both spend). A claimed RUNNING admission is never
    taken over, however stale: expiry without an outcome is the
    settlement sweep's operator hold, not a replay (issue #81).
    ``on_claim`` fires synchronously with the exact claim ID the
    moment the CAS lands, so the queue consumer's SIGTERM path can
    account for this runner's claim only (issue #80). A successful
    settlement optionally sends a best-effort reconciliation wake-up.
    """
    clock = now or (lambda: datetime.now(UTC))
    admission = await context.journal.get_admission(context.admission_id)
    if admission is None:
        return TaskRunResult(
            code=2, disposition="unknown_admission", admission_id=context.admission_id
        )
    context.admission = admission
    if admission.status is AdmissionStatus.SETTLED:
        return TaskRunResult(
            code=0, disposition="already_settled", admission_id=admission.admission_id
        )
    if admission.start_attempt != start_attempt:
        # A retry superseded this execution; only one claim wins.
        return TaskRunResult(
            code=0, disposition="duplicate_execution", admission_id=admission.admission_id
        )
    existing_outcome = await context.journal.get_outcome(admission.admission_id)
    if existing_outcome is not None:
        try:
            result = await context.settlement.settle(existing_outcome)
            if result.settled:
                await _dispatch_reconciliation_after_settlement(
                    dispatch_reconciliation, admission.admission_id
                )
        finally:
            await _cleanup(context, sandbox_job_name)
        return TaskRunResult(
            code=0 if result.settled else 1,
            disposition="settled" if result.settled else "settlement_pending",
            admission_id=admission.admission_id,
        )
    claimed_at = clock()
    claimed = await context.journal.transition_admission(
        admission.admission_id,
        # Only an unclaimed admission may be claimed. RUNNING with
        # a claim_id is a live or dead execution, never a takeover
        # candidate: stale no-outcome RUNNING routes to the
        # settlement dead-running hold for explicit re-admission,
        # and a delayed queue redelivery must not replay model
        # work or GitHub side effects (issue #81). RUNNING with
        # claim_id None is the job-mode row the receiver marked
        # before the task claimed itself; that claim is this one.
        lambda current: current.start_attempt == start_attempt
        and current.status
        in (
            AdmissionStatus.STARTING,
            AdmissionStatus.RUNNING,
            AdmissionStatus.START_FAILED,
        )
        and current.claim_id is None,
        status=AdmissionStatus.RUNNING,
        execution_id=execution_id or admission.execution_id,
        claim_id=uuid.uuid4().hex,
        claimed_at=claimed_at,
    )
    if claimed is None:
        # Lost the claim; if the winner already journaled an
        # outcome, settling it is idempotent and safe.
        existing_outcome = await context.journal.get_outcome(admission.admission_id)
        if existing_outcome is not None:
            result = await context.settlement.settle(existing_outcome)
            if result.settled:
                await _dispatch_reconciliation_after_settlement(
                    dispatch_reconciliation, admission.admission_id
                )
            return TaskRunResult(
                code=0 if result.settled else 1,
                disposition="settled" if result.settled else "settlement_pending",
                admission_id=admission.admission_id,
            )
        return TaskRunResult(
            code=0,
            disposition="duplicate_execution",
            admission_id=admission.admission_id,
        )
    context.admission = claimed
    _LOG.info(
        "%s",
        format_marker(
            "claimed",
            admission=claimed.admission_id,
            issue=f"{claimed.repo}#{claimed.issue_number}",
            execution=claimed.execution_id,
        ),
    )
    if on_claim is not None and claimed.claim_id is not None:
        on_claim(claimed.claim_id)
    code = 1
    disposition = "failed"
    cancelled_by_fence = False
    try:
        try:
            async def _run_pipeline() -> Any:
                return await pipeline_runner(claimed)

            pipeline_task: asyncio.Task[Any] = asyncio.create_task(
                _run_pipeline()
            )
            monitor: asyncio.Task[None] | None = None
            if context.fence is not None:
                fence = context.fence

                async def _watch_cancellation() -> None:
                    nonlocal cancelled_by_fence
                    while True:
                        await asyncio.sleep(cancel_poll_seconds)
                        try:
                            requested = await fence.cancellation_requested(
                                admission.admission_id
                            )
                        except Exception:
                            # A fence read failure is not a cancel;
                            # stage checks fail closed on their own
                            # reads. Keep monitoring.
                            _LOG.exception(
                                "cancellation monitor read failed for %s",
                                admission.admission_id,
                            )
                            continue
                        if requested:
                            cancelled_by_fence = True
                            _LOG.warning(
                                "operator cancellation for %s; "
                                "cancelling pipeline coroutine",
                                admission.admission_id,
                            )
                            pipeline_task.cancel()
                            return

                monitor = asyncio.create_task(_watch_cancellation())
            try:
                raw_outcome = await pipeline_task
            except asyncio.CancelledError:
                if not cancelled_by_fence:
                    raise  # outer shutdown (SIGTERM), not operator cancel
                total, by_role, estimated = await _recorded_subtotal(context)
                outcome = _cancelled_outcome(
                    admission,
                    total_cost_usd=total,
                    cost_by_role=by_role,
                    estimated_by_role=estimated,
                )
            else:
                outcome = _outcome_payload(raw_outcome)
            finally:
                if monitor is not None:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
            if (
                outcome["admission_id"] != admission.admission_id
                or outcome["repo"] != admission.repo
                or outcome["issue_number"] != admission.issue_number
            ):
                raise ValueError(
                    "pipeline outcome identity does not match the "
                    f"journaled admission ({outcome['admission_id']!r} "
                    f"{outcome['repo']}#{outcome['issue_number']})"
                )
        except Exception as exc:
            # Attempt returned (badly) is still an outcome: journal it
            # and let settlement tag the hold. Never vanish silently.
            _LOG.exception("pipeline failed for %s", admission.admission_id)
            total, by_role, estimated = await _recorded_subtotal(context)
            outcome = _stalled_outcome(
                admission,
                f"{type(exc).__name__}: {exc}",
                total_cost_usd=total,
                cost_by_role=by_role,
                estimated_by_role=estimated,
            )
        result = await context.settlement.record_and_settle(outcome)
        if result.settled:
            await _dispatch_reconciliation_after_settlement(
                dispatch_reconciliation, admission.admission_id
            )
        if cancelled_by_fence and result.settled:
            disposition = "cancelled"
        else:
            disposition = "settled" if result.settled else "settlement_pending"
        code = 0 if result.settled else 1
    finally:
        await _cleanup(context, sandbox_job_name)
    return TaskRunResult(
        code=code, disposition=disposition, admission_id=admission.admission_id
    )


async def _cleanup(
    context: AdmissionContext,
    sandbox_job_name: str | None,
) -> None:
    """Finally-block cleanup; token revoke last, expiry is the bound."""
    if context.arm is not None and sandbox_job_name:
        for execution_id in context.sandbox_executions:
            try:
                await context.arm.stop_execution(sandbox_job_name, execution_id)
            except Exception:
                _LOG.exception(
                    "could not stop sandbox %s for %s",
                    execution_id,
                    context.admission_id,
                )
    revoke = getattr(context.github, "revoke_token", None)
    if revoke is not None:
        try:
            await revoke()
        except Exception:
            _LOG.exception("could not revoke installation token; expiry is the bound")


async def journal_stall(
    context: AdmissionContext, reason: str, *, claim_id: str
) -> bool:
    """Best-effort stall outcome for this runner's exact claim.

    SIGTERM path of the scale-to-zero task app (design section 4),
    called only after the runner is cancelled and awaited (issue
    #80). The known Container Apps scale-in/rollover reason is
    infrastructure churn, not a task failure, so it is logged but
    not written as a stalled outcome. Other failures still settle a
    # claim-conditional stalled outcome. A later stale-running hold
    # remains the conservative no-replay fallback if work actually
    # dies before settlement; the deployment guard must keep this
    # rollover path away from live work.
    """
    if reason == TASK_APP_ROLLOVER_REASON:
        _LOG.warning(
            "admission %s interrupted by task-app scale-in/rollover; "
            "not recording a task stall",
            context.admission_id,
        )
        return False
    if await context.journal.get_outcome(context.admission_id) is not None:
        return False
    try:
        total, by_role, estimated = await _recorded_subtotal(context)
        await context.settlement.record_and_settle(
            _stalled_outcome(
                context.admission,
                reason,
                total_cost_usd=total,
                cost_by_role=by_role,
                estimated_by_role=estimated,
            ),
            admission_condition=lambda current: (
                current.status is AdmissionStatus.RUNNING
                and current.claim_id == claim_id
            ),
        )
    except JournalConflictError:
        # Claim moved, status moved, or a racing different outcome
        # landed first: not ours to settle.
        _LOG.warning(
            "stall journal skipped for %s: claim/status no longer ours",
            context.admission_id,
        )
        return False
    return True
