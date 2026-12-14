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
import inspect
import json
import logging
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from varsity.control import (
    ACTIVE_ADMISSION_STATUSES,
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    JournalConflictError,
    TaskOutcome,
    generation_digest,
)
from varsity.fence import AdmissionRefusedError, KillFence
from varsity.github import Issue
from varsity.isolation import SandboxSpec, validate_sandbox_spec
from varsity.settlement import SettlementService

__all__ = [
    "AdmissionContext",
    "ArmJobClient",
    "BlobMailboxCleaner",
    "MailboxCleaner",
    "ReceiverService",
    "ReconcileSummary",
    "Reconciler",
    "TaskRunResult",
    "TaskStarter",
    "WebhookResult",
    "run_admission",
    "verify_signature",
]

_LOG = logging.getLogger(__name__)
_ARM_API_VERSION = "2024-03-01"
_ARM_SCOPE = "https://management.azure.com/.default"
_ADMISSION_ACTIONS = frozenset({"opened", "labeled", "edited", "reopened"})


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


class ReceiverService:
    """Webhook admission + pending-start driving. Fake-tested offline."""

    def __init__(
        self,
        journal: ControlJournal,
        fence: KillFence,
        github: ReceiverGitHub,
        starter: TaskStarter,
        *,
        repo: str,
        webhook_secret: str,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._journal = journal
        self._fence = fence
        self._github = github
        self._starter = starter
        self._repo = repo
        self._secret = webhook_secret
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)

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
        if payload.repository.full_name != self._repo:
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
            issue = await self._github.get_issue(self._repo, payload.issue.number)
        except Exception:
            # Nothing journaled yet, so a redelivery/pull can retry.
            _LOG.exception("webhook issue verification failed")
            return WebhookResult(
                status=HTTPStatus.SERVICE_UNAVAILABLE, disposition="verify_failed"
            )
        return await self.admit_issue(
            issue, delivery_id=delivery_id, trigger=payload.action
        )

    async def admit_issue(
        self, issue: Issue, *, delivery_id: str, trigger: str
    ) -> WebhookResult:
        """Journal one admission for a verified issue, then drive it."""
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
                delivery_id, issue, generation, "ignored", None
            )
            return WebhookResult(status=HTTPStatus.NO_CONTENT, disposition="ignored")
        if "stalled" in issue.labels and trigger != "edited":
            await self._record_quietly(
                delivery_id, issue, generation, "blocked_stalled", None
            )
            return WebhookResult(
                status=HTTPStatus.ACCEPTED, disposition="blocked_stalled"
            )
        issue_state = await self._journal.get_issue_state(self._repo, issue.number)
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
                await self._record_quietly(
                    delivery_id, issue, generation, disposition, current.admission_id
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
            repo=self._repo,
            issue_number=issue.number,
            delivery_id=delivery_id,
            generation=generation,
            trigger=trigger,
        )
        delivery = DeliveryRecord(
            delivery_id=delivery_id,
            repo=self._repo,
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
            state = await self._journal.get_issue_state(self._repo, issue.number)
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
        # Hold semantics are re-checked live: a stall tag landing
        # after the webhook still blocks; an edited-trigger admission
        # is the explicit resume and clears the tag itself.
        try:
            issue = await self._github.get_issue(admission.repo, admission.issue_number)
        except Exception:
            _LOG.exception("admission %s hold check failed", admission.admission_id)
            return "pending_verify"
        if issue.state != "open" or "crew-task" not in issue.labels:
            await self._journal.update_admission_retry(
                admission.admission_id,
                status=AdmissionStatus.REFUSED,
                refusal_reason="issue closed or crew-task label removed",
            )
            return "refused"
        if "stalled" in issue.labels:
            if admission.trigger != "edited":
                await self._journal.update_admission_retry(
                    admission.admission_id,
                    status=AdmissionStatus.REFUSED,
                    refusal_reason="stalled label blocks admission",
                )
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
        if admission.status is AdmissionStatus.PENDING_FENCE:
            try:
                await self._fence.admit(admission.admission_id)
            except AdmissionRefusedError as exc:
                await self._journal.update_admission_retry(
                    admission.admission_id,
                    status=AdmissionStatus.REFUSED,
                    refusal_reason=str(exc),
                )
                return "refused"
            except Exception:
                _LOG.exception("admission %s fence check failed", admission.admission_id)
                return "pending_fence"
            admission = await self._journal.update_admission_retry(
                admission.admission_id, status=AdmissionStatus.ADMITTED
            )
        return await self._start(admission)

    async def _start(self, admission: AdmissionRecord) -> str:
        attempt = uuid.uuid4().hex
        try:
            claimed = await self._journal.update_admission(
                admission,
                status=AdmissionStatus.STARTING,
                start_attempt=attempt,
                execution_id=None,
            )
        except JournalConflictError:
            return "duplicate_start"
        try:
            execution_id = await self._starter.start_task(claimed)
        except Exception:
            _LOG.exception("admission %s task start failed", admission.admission_id)
            await self._journal.update_admission_retry(
                admission.admission_id, status=AdmissionStatus.START_FAILED
            )
            return "start_failed"
        # The task may already have claimed itself running; only fill
        # the execution name if this attempt still owns the row.
        current = await self._journal.get_admission(admission.admission_id)
        if current is not None and current.start_attempt == attempt:
            await self._journal.update_admission_retry(
                admission.admission_id,
                status=AdmissionStatus.RUNNING,
                execution_id=execution_id,
            )
        return "started"

    async def reconcile_pending(self) -> list[str]:
        """Drive every admission that has not reached the task job."""
        dispositions: list[str] = []
        for admission in await self._journal.list_admissions():
            if admission.status in (
                AdmissionStatus.PENDING_FENCE,
                AdmissionStatus.ADMITTED,
                AdmissionStatus.STARTING,
                AdmissionStatus.START_FAILED,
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
        for issue in await self._github.list_issues(self._repo, label="crew-task"):
            generation = generation_digest(issue.title, issue.body)
            delivery_id = f"pull:{self._repo}#{issue.number}:{generation}"
            results.append(
                await self.admit_issue(issue, delivery_id=delivery_id, trigger="pull")
            )
        return results

    async def _record_quietly(
        self,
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
                    repo=self._repo,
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
            "resources": {"cpu": 0.5, "memory": "1Gi"},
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
        body = await self._request(
            "GET", self._job_url(job_name, f"/executions/{execution_id}")
        )
        status = body.get("properties", {}).get("status")
        if not isinstance(status, str) or not status:
            raise ArmError(f"execution {execution_id} returned no status")
        return status


# -- reconcile -------------------------------------------------------------


class MailboxCleaner(Protocol):
    async def delete_prefix(self, prefix: str) -> int: ...


class BlobMailboxCleaner:
    """Delete orphaned mailbox blobs by recorded prefix (task identity)."""

    def __init__(self, blob_url: str, container: str) -> None:
        self._blob_url = blob_url
        self._container = container

    async def delete_prefix(self, prefix: str) -> int:
        def clean() -> int:
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient

            service = BlobServiceClient(self._blob_url, DefaultAzureCredential())
            container = service.get_container_client(self._container)
            deleted = 0
            for blob in container.list_blobs(name_starts_with=f"{prefix}/"):
                container.delete_blob(blob.name)
                deleted += 1
            return deleted

        return await asyncio.to_thread(clean)


@dataclass(frozen=True, kw_only=True)
class ReconcileSummary:
    fence_outcomes: int
    settlements_pending: int
    admissions_driven: int
    pulled: int
    mailbox_prefixes_cleaned: int
    orphan_mailbox_candidates: int


class Reconciler:
    """One liveness pass: fence, settlement, admissions, cleanup.

    Idempotent and safe to run from the receiver timer or a task-mode
    reconcile execution. Mailbox cleanup needs the task identity's
    blob role; a receiver-side pass without a cleaner reports orphan
    candidates instead of pretending to delete them.
    """

    def __init__(
        self,
        journal: ControlJournal,
        fence: KillFence,
        settlement: SettlementService,
        receiver: ReceiverService,
        *,
        mailbox_cleaner: MailboxCleaner | None = None,
        arm: ArmJobClient | None = None,
        sandbox_job_name: str | None = None,
    ) -> None:
        self._journal = journal
        self._fence = fence
        self._settlement = settlement
        self._receiver = receiver
        self._mailbox_cleaner = mailbox_cleaner
        self._arm = arm
        self._sandbox_job_name = sandbox_job_name

    async def reconcile_once(self, *, pull: bool = True) -> ReconcileSummary:
        fence_outcomes = await self._fence.reconcile()
        settlements = await self._settlement.reconcile_all()
        driven = await self._receiver.reconcile_pending()
        pulled = await self._receiver.pull_open_issues() if pull else []
        cleaned, orphans = await self._cleanup_settled()
        return ReconcileSummary(
            fence_outcomes=len(fence_outcomes),
            settlements_pending=sum(1 for result in settlements if not result.settled),
            admissions_driven=len(driven),
            pulled=len(pulled),
            mailbox_prefixes_cleaned=cleaned,
            orphan_mailbox_candidates=orphans,
        )

    async def _cleanup_settled(self) -> tuple[int, int]:
        cleaned = 0
        orphans = 0
        for admission in await self._journal.list_admissions():
            if admission.status is not AdmissionStatus.SETTLED:
                continue
            changes: dict[str, Any] = {}
            if admission.sandbox_execution_id and self._arm and self._sandbox_job_name:
                try:
                    await self._arm.stop_execution(
                        self._sandbox_job_name, admission.sandbox_execution_id
                    )
                    changes["sandbox_execution_id"] = None
                except Exception:
                    _LOG.exception(
                        "could not stop sandbox for %s", admission.admission_id
                    )
            if admission.mailbox_prefix:
                if self._mailbox_cleaner is None:
                    orphans += 1
                else:
                    try:
                        await self._mailbox_cleaner.delete_prefix(
                            admission.mailbox_prefix
                        )
                        changes["mailbox_prefix"] = None
                        cleaned += 1
                    except Exception:
                        _LOG.exception(
                            "could not clean mailbox for %s", admission.admission_id
                        )
            if changes:
                await self._journal.update_admission_retry(
                    admission.admission_id, **changes
                )
        return cleaned, orphans


# -- task execution --------------------------------------------------------


@dataclass
class AdmissionContext:
    """Everything one task execution carries; pipeline seam for slice B.

    ``run_task(context)`` returns a TaskOutcome (or a mapping/object
    ``TaskOutcome.normalize`` adapts). The pipeline registers cleanup
    it owns -- mailbox delete, sandbox stop -- and journals the
    mailbox prefix / sandbox execution id so a dead task's orphans
    are findable by reconcile. Task main runs cleanup in finally and
    revokes the installation token last.
    """

    admission: AdmissionRecord
    journal: ControlJournal
    fence: KillFence
    github: Any
    settlement: SettlementService
    arm: ArmJobClient | None
    env: Mapping[str, str]
    _cleanups: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    @property
    def admission_id(self) -> str:
        return self.admission.admission_id

    def register_cleanup(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        self._cleanups.append(cleanup)

    async def register_mailbox(self, prefix: str) -> None:
        self.admission = await self.journal.update_admission_retry(
            self.admission_id, mailbox_prefix=prefix
        )

    async def register_sandbox(self, execution_id: str) -> None:
        self.admission = await self.journal.update_admission_retry(
            self.admission_id, sandbox_execution_id=execution_id
        )


@dataclass(frozen=True, kw_only=True)
class TaskRunResult:
    code: int
    disposition: str
    admission_id: str


PipelineRunTask = Callable[[AdmissionContext], Awaitable[Any] | Any]


async def run_admission(
    context: AdmissionContext,
    pipeline_run_task: PipelineRunTask,
    *,
    start_attempt: str,
    execution_id: str | None,
    mailbox_cleaner: MailboxCleaner | None = None,
    sandbox_job_name: str | None = None,
) -> TaskRunResult:
    """Claim, run, settle, clean up. One admission, end to end."""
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
    if admission.status is AdmissionStatus.RUNNING and (
        admission.execution_id is not None
        and execution_id is not None
        and admission.execution_id != execution_id
    ):
        return TaskRunResult(
            code=0, disposition="duplicate_execution", admission_id=admission.admission_id
        )
    existing_outcome = await context.journal.get_outcome(admission.admission_id)
    if existing_outcome is not None:
        try:
            result = await context.settlement.settle(existing_outcome)
        finally:
            await _cleanup(context, mailbox_cleaner, sandbox_job_name)
        return TaskRunResult(
            code=0 if result.settled else 1,
            disposition="settled" if result.settled else "settlement_pending",
            admission_id=admission.admission_id,
        )
    context.admission = await context.journal.update_admission_retry(
        admission.admission_id,
        status=AdmissionStatus.RUNNING,
        execution_id=execution_id or admission.execution_id,
    )
    code = 1
    disposition = "failed"
    try:
        try:
            raw = pipeline_run_task(context)
            if inspect.isawaitable(raw):
                raw = await raw
            outcome = TaskOutcome.normalize(
                raw,
                admission_id=admission.admission_id,
                repo=admission.repo,
                issue_number=admission.issue_number,
            )
        except Exception as exc:
            # Attempt returned (badly) is still an outcome: journal it
            # and let settlement tag the hold. Never vanish silently.
            _LOG.exception("pipeline failed for %s", admission.admission_id)
            outcome = TaskOutcome(
                admission_id=admission.admission_id,
                repo=admission.repo,
                issue_number=admission.issue_number,
                status="stalled",
                stall_reason=f"{type(exc).__name__}: {exc}"[:1000],
            )
        result = await context.settlement.record_and_settle(outcome)
        disposition = "settled" if result.settled else "settlement_pending"
        code = 0 if result.settled else 1
    finally:
        await _cleanup(context, mailbox_cleaner, sandbox_job_name)
    return TaskRunResult(
        code=code, disposition=disposition, admission_id=admission.admission_id
    )


async def _cleanup(
    context: AdmissionContext,
    mailbox_cleaner: MailboxCleaner | None,
    sandbox_job_name: str | None,
) -> None:
    """Finally-block cleanup, bounded by credential expiry as backstop."""
    for cleanup in reversed(context._cleanups):
        try:
            await cleanup()
        except Exception:
            _LOG.exception("registered cleanup failed for %s", context.admission_id)
    admission = await context.journal.get_admission(context.admission_id)
    if admission is not None:
        if admission.sandbox_execution_id and context.arm and sandbox_job_name:
            try:
                await context.arm.stop_execution(
                    sandbox_job_name, admission.sandbox_execution_id
                )
            except Exception:
                _LOG.exception("could not stop sandbox for %s", context.admission_id)
        if admission.mailbox_prefix and mailbox_cleaner is not None:
            try:
                await mailbox_cleaner.delete_prefix(admission.mailbox_prefix)
            except Exception:
                _LOG.exception("could not delete mailbox for %s", context.admission_id)
    revoke = getattr(context.github, "revoke_token", None)
    if revoke is not None:
        try:
            await revoke()
        except Exception:
            _LOG.exception("could not revoke installation token; expiry is the bound")
