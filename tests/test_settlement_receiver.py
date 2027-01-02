"""Receiver admission + recoverable settlement: fake-only proof tests."""

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http import HTTPStatus
from typing import Any, cast

from pydantic_ai_harness.spend_limits import InMemorySpendStore, SpendEntry

from varsity.admission import (
    AdmissionContext,
    ArmJobClient,
    ReceiverService,
    Reconciler,
    journal_stall,
    run_admission,
)
from varsity.control import (
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    EffectKind,
    EffectStatus,
    InMemoryControlStore,
    generation_digest,
)
from varsity.fence import (
    FenceRecord,
    FenceState,
    InMemoryFenceStore,
    KillFence,
    PullRequestState,
)
from varsity.gate import SpendGate
from varsity.ledger import AdmissionCost, CostBucket, CostReport, SpendEvent
from varsity.models import RepoConfig, Role
from varsity.store import InMemoryUnresolvedRequestStore, UnresolvedRequest
from varsity.github import Comment, GitHubEffects, Issue
from varsity.prices import PriceTable
from varsity.settlement import SettlementService, render_outcome_comment
from price_fixture import price_table

REPO = "warni001/agent-crew-varsity"
SECRET = "webhook-secret"
NOW = datetime(2026, 12, 14, tzinfo=UTC)


@dataclass
class FakeGitHub:
    labels: list[str] = field(default_factory=lambda: ["crew-task"])
    state: str = "open"
    title: str = "Do the thing"
    body: str = "Task body"
    comments: list[Comment] = field(default_factory=list)
    comment_attempts: list[tuple[int, str]] = field(default_factory=list)
    comment_error_after_post: bool = False
    metrics_comment_error: bool = False
    pr_armed: bool = False
    pr_merged: bool = False
    revoked: bool = False

    def _issue(self, number: int) -> Issue:
        return Issue(
            number=number,
            title=self.title,
            body=self.body,
            state=self.state,
            labels=list(self.labels),
            html_url=f"https://github.com/{REPO}/issues/{number}",
            updated_at=NOW,
        )

    async def get_issue(self, repo: str, number: int) -> Issue:
        return self._issue(number)

    async def list_issues(
        self, repo: str, *, label: str, state: str = "open"
    ) -> list[Issue]:
        if label in self.labels and self.state == state:
            return [self._issue(7)]
        return []

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]:
        return list(self.comments)

    async def create_issue_comment(self, repo: str, number: int, body: str) -> Comment:
        self.comment_attempts.append((number, body))
        if number == 42 and self.metrics_comment_error:
            self.metrics_comment_error = False
            raise RuntimeError("metrics comment unavailable")
        comment = Comment(
            id=len(self.comments) + 1,
            body=body,
            html_url=f"https://github.com/{REPO}/issues/{number}#c{len(self.comments) + 1}",
            created_at=NOW,
        )
        self.comments.append(comment)
        if self.comment_error_after_post:
            self.comment_error_after_post = False
            raise RuntimeError("response lost after posting")
        return comment

    async def add_labels(self, repo: str, number: int, labels: list[str]) -> list[str]:
        for label in labels:
            if label not in self.labels:
                self.labels.append(label)
        return list(self.labels)

    async def remove_label(self, repo: str, number: int, label: str) -> None:
        if label in self.labels:
            self.labels.remove(label)

    async def close_issue(self, repo: str, number: int) -> Issue:
        self.state = "closed"
        return self._issue(number)

    # fence protocol
    async def get_pull_request(self, repo: str, pr_number: int) -> PullRequestState:
        return PullRequestState(
            merged=self.pr_merged,
            closed=self.pr_merged,
            auto_merge_armed=self.pr_armed,
            head_sha="abc123",
        )

    async def arm_auto_merge(self, repo: str, pr_number: int, head_sha: str) -> None:
        self.pr_armed = True

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None:
        self.pr_armed = False

    async def revoke_token(self) -> None:
        self.revoked = True

    async def installation_token(self) -> str:
        return "fake-token"

    # Fence tests use only the auto-merge effects; keep the wider
    # canonical interface explicit and inert on this fake.
    async def repository_dispatch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def create_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def read_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def list_pull_requests_by_head(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def mark_pull_request_ready(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def convert_pull_request_to_draft(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def list_reviews(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def collaborator_permission(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def submit_review(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def merge_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def list_check_runs(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def get_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def branch_exists(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def close_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")

    async def delete_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in receiver test")


@dataclass
class FakeStarter:
    starts: list[str] = field(default_factory=list)
    fail_next: bool = False

    async def start_task(self, admission: AdmissionRecord) -> str:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("ARM unavailable")
        self.starts.append(admission.admission_id)
        return f"exec-{len(self.starts)}"


@dataclass
class FakeStopper:
    stops: list[tuple[str, str]] = field(default_factory=list)
    fail: bool = False

    async def stop_execution(self, job_name: str, execution_id: str) -> None:
        if self.fail:
            raise RuntimeError("ARM unavailable")
        self.stops.append((job_name, execution_id))


@dataclass
class Rig:
    journal: ControlJournal
    fence: KillFence
    github: FakeGitHub
    starter: FakeStarter
    stopper: FakeStopper
    receiver: ReceiverService
    settlement: SettlementService
    gate: SpendGate


def _rig(
    github: FakeGitHub | None = None, gate: SpendGate | None = None
) -> Rig:
    journal = ControlJournal(InMemoryControlStore())
    gh = github or FakeGitHub()
    fence = KillFence(InMemoryFenceStore(), gh)
    starter = FakeStarter()
    stopper = FakeStopper()
    gate = gate or SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    receiver = ReceiverService(
        journal,
        fence,
        cast(GitHubEffects, gh),
        starter,
        gate=gate,
        repo=REPO,
        webhook_secret=SECRET,
        stopper=stopper,
        task_job_name="ca-varsity-task",
    )
    return Rig(
        journal=journal,
        fence=fence,
        github=gh,
        starter=starter,
        stopper=stopper,
        receiver=receiver,
        settlement=SettlementService(journal, cast(GitHubEffects, gh)),
        gate=gate,
    )


def _delivery(
    action: str = "labeled",
    *,
    labels: list[str] | None = None,
    body_text: str = "Task body",
    label: str | None = "crew-task",
    edited: bool = False,
    repository: str = REPO,
) -> tuple[bytes, str, str]:
    payload: dict[str, Any] = {
        "action": action,
        "issue": {
            "number": 7,
            "title": "Do the thing",
            "body": body_text,
            "state": "open",
            "labels": [{"name": name} for name in (labels or ["crew-task"])],
        },
        "repository": {"full_name": repository},
    }
    if label is not None:
        payload["label"] = {"name": label}
    if edited:
        payload["changes"] = {"body": {"from": "old body"}}
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.digest(SECRET.encode(), body, hashlib.sha256).hex()
    return body, signature, str(uuid.uuid4())


async def test_unconfigured_repo_is_rejected_and_configured_repo_is_snapshotted() -> None:
    rig = _rig()
    body, signature, delivery = _delivery(repository="other/project")
    refused = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert refused.status is HTTPStatus.FORBIDDEN
    assert await rig.journal.list_admissions() == []

    config = RepoConfig(
        test_command=("cargo", "test"), sandbox_app="rust-sandbox"
    )
    rig.receiver = ReceiverService(
        rig.journal,
        rig.fence,
        cast(GitHubEffects, rig.github),
        rig.starter,
        gate=rig.gate,
        repo_configs={"other/project": config},
        webhook_secret=SECRET,
        stopper=rig.stopper,
        task_job_name="ca-varsity-task",
    )
    body, signature, delivery = _delivery(repository="other/project")
    admitted = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert admitted.disposition == "started"
    record = await rig.journal.get_admission(admitted.admission_id or "")
    assert record is not None
    assert record.repo == "other/project"
    assert record.repo_config == config


async def test_bad_hmac_refused_and_nothing_admitted() -> None:
    rig = _rig()
    body, _signature, delivery = _delivery()
    result = await rig.receiver.handle_delivery(
        body, signature="sha256=deadbeef", event="issues", delivery_id=delivery
    )
    assert result.status is HTTPStatus.FORBIDDEN
    assert await rig.journal.list_admissions() == []
    assert rig.starter.starts == []


async def test_duplicate_delivery_deduped() -> None:
    rig = _rig()
    body, signature, delivery = _delivery()
    first = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    second = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert first.disposition == "started"
    assert second.disposition == "duplicate_delivery"
    assert second.admission_id == first.admission_id
    assert len(rig.starter.starts) == 1
    assert len(await rig.journal.list_admissions()) == 1


async def test_stalled_blocks_label_and_body_edit_readmits() -> None:
    rig = _rig(FakeGitHub(labels=["crew-task", "stalled"]))
    body, signature, delivery = _delivery(labels=["crew-task", "stalled"])
    blocked = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert blocked.disposition == "blocked_stalled"
    assert rig.starter.starts == []

    rig.github.body = "Revised task body"
    body, signature, delivery = _delivery(
        "edited",
        labels=["crew-task", "stalled"],
        body_text="Revised task body",
        label=None,
        edited=True,
    )
    readmitted = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert readmitted.disposition == "started"
    assert "stalled" not in rig.github.labels  # hold cleared by the resume
    assert len(rig.starter.starts) == 1


async def test_global_stop_refuses_admission() -> None:
    rig = _rig()
    await rig.fence.request_global_stop()
    body, signature, delivery = _delivery()
    result = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert result.disposition == "refused"
    assert rig.starter.starts == []
    admission = await rig.journal.get_admission(result.admission_id or "")
    assert admission is not None
    assert admission.status is AdmissionStatus.REFUSED


async def test_start_failure_journaled_and_reconcile_retries() -> None:
    rig = _rig()
    rig.starter.fail_next = True
    body, signature, delivery = _delivery()
    result = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert result.status is HTTPStatus.ACCEPTED  # admission != delivery/start
    assert result.disposition == "start_failed"
    assert await rig.receiver.reconcile_pending() == ["started"]
    assert len(rig.starter.starts) == 1


def _outcome(status: str = "merged") -> dict[str, Any]:
    """Exact varsity.models.TaskOutcome JSON payload (slice B shape)."""
    return {
        "status": status,
        "admission_id": "adm-1",
        "repo": REPO,
        "issue_number": 7,
        "task_branch": "crew/task-7",
        "pr_number": 42,
        "pr_url": f"https://github.com/{REPO}/pull/42",
        "head_sha": "abc123",
        "tree_sha": "tree123",
        "tested_tree_sha": "tree123",
        "tested_fingerprint": "f" * 64,
        "cost_by_role": {"planner": "0.4226", "builder": "0.5569"},
        "estimated_by_role": {"planner": False, "builder": False},
        "malformed_events": 0,
        "phase_durations_ms": {},
        "cost_unknown": False,
        "total_cost_usd": "0.9795",
        "findings": ["one finding"],
        "stall_reason": "reviewer fault" if status == "stalled" else None,
        "prescription": None,
        "evidence_branch": None,
        "evidence_report": None,
        "evidence_test_output": None,
        "evidence_error": None,
        "fence_state": "armed" if status == "armed" else None,
    }


async def _seed_admission(rig: Rig) -> None:
    await rig.journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-1",
            repo=REPO,
            issue_number=7,
            delivery_id="d-1",
            generation="gen",
            status=AdmissionStatus.RUNNING,
        ),
        DeliveryRecord(
            delivery_id="d-1",
            repo=REPO,
            issue_number=7,
            generation="gen",
            disposition="admitted",
            admission_id="adm-1",
        ),
        expected_issue=None,
    )


async def test_settlement_success_comment_close_verified_by_read() -> None:
    rig = _rig(FakeGitHub(labels=["crew-task", "stalled"]))
    await _seed_admission(rig)
    result = await rig.settlement.record_and_settle(_outcome())
    assert result.settled
    assert rig.github.state == "closed"
    assert "stalled" not in rig.github.labels
    assert len(rig.github.comments) == 2
    assert "varsity-settlement:adm-1:comment" in rig.github.comments[0].body
    assert "$0.4226" in rig.github.comments[0].body  # exact, unrounded
    effects = await rig.journal.list_effects("adm-1")
    assert all(effect.status is EffectStatus.VERIFIED for effect in effects)
    # Crash-resume: settling again duplicates nothing.
    again = await rig.settlement.reconcile_all()
    assert again == []  # settled outcomes leave the sweep
    assert len(rig.github.comments) == 2


async def test_settlement_lost_comment_response_does_not_duplicate() -> None:
    rig = _rig()
    await _seed_admission(rig)
    rig.github.comment_error_after_post = True
    result = await rig.settlement.record_and_settle(_outcome())
    assert result.settled
    assert len(rig.github.comments) == 2  # both marker views landed once


async def test_pr_metrics_comment_matches_settled_outcome() -> None:
    rig = _rig()
    await _seed_admission(rig)
    outcome = _outcome()
    outcome["estimated_by_role"]["builder"] = True
    outcome["phase_durations_ms"] = {"build": 5678, "plan": 1234}

    result = await rig.settlement.record_and_settle(outcome)

    record = await rig.journal.get_outcome("adm-1")
    assert result.settled
    assert record is not None
    metrics = next(
        body for number, body in rig.github.comment_attempts if number == 42
    )
    assert "- Status: `merged`" in metrics
    assert f"- Total cost: ${record.outcome['total_cost_usd']}" in metrics
    assert (
        f"  - planner: ${record.outcome['cost_by_role']['planner']} "
        f"(estimated: false)"
    ) in metrics
    assert (
        f"  - builder: ${record.outcome['cost_by_role']['builder']} "
        f"(estimated: true)"
    ) in metrics
    for phase, duration in record.outcome["phase_durations_ms"].items():
        assert f"  - {phase}: {duration} ms" in metrics


async def test_pr_metrics_comment_failure_does_not_fail_settlement(
    caplog: Any,
) -> None:
    rig = _rig()
    await _seed_admission(rig)
    rig.github.metrics_comment_error = True

    result = await rig.settlement.record_and_settle(_outcome())

    record = await rig.journal.get_outcome("adm-1")
    assert result.settled
    assert record is not None
    assert any(number == 42 for number, _ in rig.github.comment_attempts)
    assert "settlement_pr_metrics_comment" in caplog.text
    assert "metrics comment unavailable" in caplog.text


async def test_settlement_without_pr_skips_pr_metrics_comment() -> None:
    rig = _rig()
    await _seed_admission(rig)
    outcome = _outcome("stalled")
    outcome["pr_number"] = None
    outcome["pr_url"] = None

    result = await rig.settlement.record_and_settle(outcome)

    record = await rig.journal.get_outcome("adm-1")
    assert result.settled
    assert record is not None
    # The existing issue summary remains; no metrics post is attempted on a PR.
    assert all(number != 42 for number, _ in rig.github.comment_attempts)
    assert [number for number, _ in rig.github.comment_attempts] == [7]


async def test_settlement_crash_resume_from_journaled_outcome() -> None:
    rig = _rig()
    await _seed_admission(rig)
    # Crash after outcome + comment, before label/close effects.
    record = await rig.journal.record_outcome(_outcome())
    effects = await rig.journal.ensure_effects(record.outcome)
    comment = next(e for e in effects if e.kind is EffectKind.COMMENT)
    await rig.github.create_issue_comment(
        REPO, 7, f"done\n{comment.marker}"
    )
    result = await rig.settlement.settle(record)
    assert result.settled
    assert len(rig.github.comments) == 2  # each marker view posted once
    assert rig.github.state == "closed"


async def test_stall_settlement_tags_and_summarizes() -> None:
    rig = _rig()
    await _seed_admission(rig)
    result = await rig.settlement.record_and_settle(_outcome("stalled"))
    assert result.settled
    assert "stalled" in rig.github.labels
    assert rig.github.state == "open"
    assert "Stall reason: reviewer fault" in rig.github.comments[0].body


async def test_reconcile_disarms_late_arm() -> None:
    rig = _rig()
    store = InMemoryFenceStore()
    await store.create(
        FenceRecord(
            admission_id="adm-late",
            state=FenceState.DISARMED_VERIFIED,
            repo=REPO,
            pr_number=42,
            head_sha="abc123",
        )
    )
    rig.github.pr_armed = True  # arm landed after the cancel terminalized
    fence = KillFence(store, rig.github)
    reconciler = Reconciler(fence, rig.settlement, rig.receiver)
    summary = await reconciler.reconcile_once(pull=False)
    assert summary.fence_outcomes == 1
    assert not rig.github.pr_armed


async def test_run_admission_settles_and_cleans_up() -> None:
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        assert record.admission_id == "adm-1"
        return _outcome()

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    result = await run_admission(
        context,
        pipeline,
        start_attempt="attempt-1",
        execution_id="exec-1",
    )
    assert result.code == 0
    assert result.disposition == "settled"
    assert rig.github.revoked
    settled = await rig.journal.get_admission("adm-1")
    assert settled is not None
    assert settled.status is AdmissionStatus.SETTLED
    assert settled.claim_id is not None


async def test_stolen_slot_blocks_execution_claim() -> None:
    """Slot stolen while STARTING: original consumer must not run."""
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    # Another admission holds the crew slot now.
    assert await rig.journal.claim_crew_slot(
        "adm-thief", can_steal=lambda holder: True
    )
    calls = 0

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _outcome()

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    result = await run_admission(
        context, pipeline, start_attempt="attempt-1", execution_id="exec-1"
    )
    assert result.disposition == "duplicate_execution"
    assert calls == 0
    current = await rig.journal.get_admission("adm-1")
    assert current is not None
    assert current.claim_id is None
    assert current.status is AdmissionStatus.STARTING


async def test_run_admission_dispatch_failure_does_not_fail_settlement(
    caplog: Any,
) -> None:
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    dispatch_calls: list[str] = []

    async def dispatch() -> None:
        current = await rig.journal.get_admission("adm-1")
        assert current is not None
        assert current.status is AdmissionStatus.SETTLED
        assert await rig.journal.get_outcome("adm-1") is not None
        dispatch_calls.append("sent")
        raise RuntimeError("Actions permission missing")

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        return _outcome()

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    with caplog.at_level(logging.WARNING, logger="varsity.failures"):
        result = await run_admission(
            context,
            pipeline,
            start_attempt="attempt-1",
            execution_id="exec-1",
            dispatch_reconciliation=dispatch,
        )

    assert dispatch_calls == ["sent"]
    assert result.code == 0
    assert result.disposition == "settled"
    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "varsity.failures"
    ]
    assert records == [
        {
            "admission_id": "adm-1",
            "error": "Actions permission missing",
            "error_type": "RuntimeError",
            "event": "stage_failure",
            "stage": "repository_dispatch",
        }
    ]



async def test_journal_stall_requires_exact_claim_and_running() -> None:
    # Issue #80: the SIGTERM stall journal settles only this
    # runner's exact claim while RUNNING -- a wrong claim (another
    # runner on duplicate delivery/rollover) or a moved status
    # journals nothing.
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1",
        status=AdmissionStatus.RUNNING,
        start_attempt="attempt-1",
        claim_id="claim-ours",
    )
    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    assert not await journal_stall(context, "SIGTERM", claim_id="claim-theirs")
    assert await rig.journal.get_outcome("adm-1") is None
    assert "stalled" not in rig.github.labels

    assert await journal_stall(context, "SIGTERM", claim_id="claim-ours")
    outcome = await rig.journal.get_outcome("adm-1")
    assert outcome is not None
    assert outcome.outcome["status"] == "stalled"
    assert "stalled" in rig.github.labels
    # Outcome already journaled: a repeat is a no-op, not an error.
    assert not await journal_stall(context, "SIGTERM", claim_id="claim-ours")


async def test_run_admission_reports_claim_via_on_claim() -> None:
    # Issue #80 minimal admission API: on_claim fires with the
    # exact CAS claim ID before the pipeline runs.
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    claims: list[str] = []

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        assert claims == [record.claim_id]
        return _outcome()

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    result = await run_admission(
        context,
        pipeline,
        start_attempt="attempt-1",
        execution_id="exec-1",
        on_claim=claims.append,
    )
    assert result.disposition == "settled"
    assert len(claims) == 1 and claims[0]


async def test_every_pipeline_status_settles_by_its_own_effects() -> None:
    """Seam test: each models.TaskOutcome status, exact payload."""
    expectations = {
        # status: (issue state after, stalled label present)
        "armed": ("open", False),  # armed is not merged: no close
        "ready": ("open", False),  # pending delivery: no close, no stall tag
        "verified_draft": ("open", False),  # verified draft: no close, no stall tag
        "merged": ("closed", False),
        "already_merged": ("closed", False),
        "closed_unmerged": ("open", True),
        "stalled": ("open", True),
        "refused": ("open", True),
    }
    for status, (state, stalled) in expectations.items():
        rig = _rig(FakeGitHub(labels=["crew-task", "stalled"]))
        await _seed_admission(rig)
        result = await rig.settlement.record_and_settle(_outcome(status))
        assert result.settled, status
        assert rig.github.state == state, status
        assert ("stalled" in rig.github.labels) is stalled, status
        assert len(rig.github.comments) == 2, status


async def test_outcome_alias_shape_rejected_loud() -> None:
    rig = _rig()
    await _seed_admission(rig)
    try:
        await rig.settlement.record_and_settle(
            {"status": "success", "pr": 42, "cost": {"builder": "1.25"}}
        )
    except ValueError as exc:
        assert "models.TaskOutcome" in str(exc)
    else:
        raise AssertionError("alias outcome shape must not settle")


async def test_duplicate_execution_same_attempt_runs_pipeline_once() -> None:
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    calls = 0

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return _outcome()

    def context() -> AdmissionContext:
        return AdmissionContext(
            admission=admission,
            journal=rig.journal,
            github=rig.github,
            settlement=rig.settlement,
            arm=None,
        )

    first, second = await asyncio.gather(
        run_admission(
            context(), pipeline, start_attempt="attempt-1", execution_id="exec-1"
        ),
        run_admission(
            context(), pipeline, start_attempt="attempt-1", execution_id="exec-2"
        ),
    )
    assert calls == 1  # one claim, one spend
    assert sorted([first.disposition, second.disposition]) == [
        "duplicate_execution",
        "settled",
    ]


async def test_fresh_starting_not_redriven_stale_starting_retried() -> None:
    rig = _rig()
    # Journal an admission stuck in fresh STARTING (ARM in flight).
    await rig.journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-starting",
            repo=REPO,
            issue_number=7,
            delivery_id="d-starting",
            generation="gen",
            status=AdmissionStatus.STARTING,
            start_attempt="attempt-x",
        ),
        DeliveryRecord(
            delivery_id="d-starting",
            repo=REPO,
            issue_number=7,
            generation="gen",
            disposition="admitted",
            admission_id="adm-starting",
        ),
        expected_issue=None,
    )
    assert await rig.receiver.reconcile_pending() == []  # fresh: hands off
    assert rig.starter.starts == []
    # Age it past the stale window: liveness may claim a new attempt.
    admission = await rig.journal.get_admission("adm-starting")
    assert admission is not None
    await rig.journal.update_admission(
        admission,
        updated_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    # update_admission stamps updated_at itself; drive via a clock
    # ten minutes ahead instead.
    later = ReceiverService(
        rig.journal,
        rig.fence,
        cast(GitHubEffects, rig.github),
        rig.starter,
        gate=rig.gate,
        repo=REPO,
        webhook_secret=SECRET,
        now=lambda: datetime.now(UTC) + timedelta(minutes=10),
    )
    assert await later.reconcile_pending() == ["started"]
    assert rig.starter.starts == ["adm-starting"]


async def test_reconciler_stage_failure_does_not_block_admissions() -> None:
    rig = _rig()

    class ExplodingSettlement:
        async def reconcile_all(self) -> list[Any]:
            raise RuntimeError("poisoned settlement")

    reconciler = Reconciler(
        rig.fence,
        ExplodingSettlement(),  # type: ignore[arg-type]
        rig.receiver,
    )
    body, signature, delivery = _delivery()
    await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    summary = await reconciler.reconcile_once(pull=False)
    assert summary.settlements_pending == 0
    assert summary.admissions_driven == 0  # already started; stage ran


async def test_settlement_reports_actual_effect_statuses() -> None:
    rig = _rig()
    await _seed_admission(rig)
    record = await rig.journal.record_outcome(_outcome())
    # Record claims settled while effects are still pending: the
    # report must show pending, and settle must drive them.
    record = await rig.journal.mark_settled(record)
    rig.github.state = "open"
    result = await rig.settlement.settle(record)
    assert result.settled
    assert set(result.verified) == {
        EffectKind.COMMENT,
        EffectKind.REMOVE_STALLED,
        EffectKind.CLOSE_ISSUE,
    }
    assert rig.github.state == "closed"


async def test_failed_effect_backs_off_instead_of_retrying_every_pass() -> None:
    rig = _rig()
    await _seed_admission(rig)
    outcome = _outcome()
    outcome["cost_by_role"] = {}
    outcome["total_cost_usd"] = "0"
    record = await rig.journal.record_outcome(outcome)
    effects = await rig.journal.ensure_effects(record.outcome)
    comment = next(e for e in effects if e.kind is EffectKind.COMMENT)
    await rig.journal.update_effect(
        comment, status=EffectStatus.FAILED, attempts=1, last_error="boom"
    )
    result = await rig.settlement.settle(record)
    assert not result.settled
    assert EffectKind.COMMENT in result.pending
    assert rig.github.comments == []  # backed off, not retried


async def test_unknown_cost_stated_in_comment() -> None:
    rig = _rig()
    await _seed_admission(rig)
    outcome = _outcome("stalled")
    outcome["cost_by_role"] = {}
    outcome["cost_unknown"] = True
    outcome["total_cost_usd"] = "0"
    outcome["findings"] = ["cost report unavailable"]
    result = await rig.settlement.record_and_settle(outcome)
    assert result.settled
    assert "Cost: unknown" in rig.github.comments[0].body


async def test_arm_start_task_merges_env_preserving_secret_refs() -> None:
    calls: list[tuple[str, str, Any]] = []

    def transport(method: str, url: str, body: Any, headers: Any) -> dict[str, Any]:
        calls.append((method, url, body))
        if method == "GET":
            return {
                "properties": {
                    "template": {
                        "containers": [
                            {
                                "name": "task",
                                "image": "ghcr.io/x:sha",
                                "command": ["python", "-m", "varsity.task"],
                                "env": [
                                    {
                                        "name": "VARSITY_GITHUB_APP_PRIVATE_KEY",
                                        "secretRef": "githubapppem",
                                    },
                                    {"name": "VARSITY_SPEND_TABLE_URL", "value": "https://t"},
                                ],
                            }
                        ]
                    }
                }
            }
        return {"name": "exec-9"}

    arm = ArmJobClient(
        subscription_id="sub",
        resource_group="rg",
        task_job_name="ca-varsity-task",
        token_provider=lambda: "arm-token",
        transport=transport,
    )
    admission = AdmissionRecord(
        admission_id="adm-1",
        repo=REPO,
        issue_number=7,
        delivery_id="d-1",
        generation="gen",
        start_attempt="attempt-1",
    )
    assert await arm.start_task(admission) == "exec-9"
    template = calls[1][2]
    env = {item["name"]: item for item in template["containers"][0]["env"]}
    assert env["VARSITY_GITHUB_APP_PRIVATE_KEY"] == {
        "name": "VARSITY_GITHUB_APP_PRIVATE_KEY",
        "secretRef": "githubapppem",
    }
    assert env["VARSITY_ADMISSION_ID"]["value"] == "adm-1"
    assert env["VARSITY_START_ATTEMPT"]["value"] == "attempt-1"



async def test_pipeline_crash_settles_stalled_cost_unknown() -> None:
    """Issue #11: a runner that raises still journals + settles.

    The hand-copied stalled payload omitted cost_unknown, so
    record_and_settle raised ValueError and the admission wedged
    RUNNING with no outcome, comment, or stall tag.
    """
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        raise RuntimeError("boom")

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    result = await run_admission(
        context, pipeline, start_attempt="attempt-1", execution_id="exec-1"
    )
    assert result.code == 0
    assert result.disposition == "settled"
    assert "stalled" in rig.github.labels
    assert len(rig.github.comments) == 1
    assert "RuntimeError: boom" in rig.github.comments[0].body
    assert "Cost: unknown" in rig.github.comments[0].body
    outcome = await rig.journal.get_outcome("adm-1")
    assert outcome is not None
    assert outcome.outcome["cost_unknown"] is True
    settled = await rig.journal.get_admission("adm-1")
    assert settled is not None
    assert settled.status is AdmissionStatus.SETTLED


async def test_mark_settled_one_transaction_and_reconcile_repairs_split() -> None:
    """Issue #11: final writes commit atomically; legacy split repaired."""

    class CountingStore(InMemoryControlStore):
        transacts = 0

        async def transact(self, operations: Any) -> Any:
            self.transacts += 1
            return await super().transact(operations)

    store = CountingStore()
    journal = ControlJournal(store)
    github = FakeGitHub()
    settlement = SettlementService(journal, cast(GitHubEffects, github))
    await journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-1",
            repo=REPO,
            issue_number=7,
            delivery_id="d-1",
            generation="gen",
            status=AdmissionStatus.RUNNING,
        ),
        DeliveryRecord(
            delivery_id="d-1",
            repo=REPO,
            issue_number=7,
            generation="gen",
            disposition="admitted",
            admission_id="adm-1",
        ),
        expected_issue=None,
    )
    record = await journal.record_outcome(_outcome())
    store.transacts = 0
    await journal.mark_settled(record)
    assert store.transacts == 1  # outcome + admission + issue, one EGT
    admission = await journal.get_admission("adm-1")
    assert admission is not None
    assert admission.status is AdmissionStatus.SETTLED

    # Simulate the pre-fix crash between the two final writes:
    # outcome settled + effects verified, admission left behind.
    rig = _rig()
    await _seed_admission(rig)
    result = await rig.settlement.record_and_settle(_outcome())
    assert result.settled
    await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.OUTCOME_RECORDED
    )
    repaired = await rig.settlement.reconcile_all()
    assert [entry.settled for entry in repaired] == [True]
    admission = await rig.journal.get_admission("adm-1")
    assert admission is not None
    assert admission.status is AdmissionStatus.SETTLED
    assert len(rig.github.comments) == 2  # repair duplicates nothing


async def test_dead_running_held_stalled_fresh_running_untouched() -> None:
    """Issue #11: hard-killed task = operator hold, never wedged/replayed."""
    rig = _rig()
    await _seed_admission(rig)  # RUNNING, fresh
    assert await rig.settlement.reconcile_all() == []
    assert await rig.journal.get_outcome("adm-1") is None
    assert "stalled" not in rig.github.labels

    await rig.journal.update_admission_retry(
        "adm-1", claimed_at=datetime.now(UTC) - timedelta(hours=2)
    )
    results = await rig.settlement.reconcile_all()
    assert [entry.settled for entry in results] == [True]
    assert "stalled" in rig.github.labels
    assert rig.github.state == "open"  # held, not closed
    assert len(rig.github.comments) == 1
    assert "Cost: unknown" in rig.github.comments[0].body
    outcome = await rig.journal.get_outcome("adm-1")
    assert outcome is not None
    assert outcome.outcome["status"] == "stalled"
    assert outcome.outcome["cost_unknown"] is True
    admission = await rig.journal.get_admission("adm-1")
    assert admission is not None
    assert admission.status is AdmissionStatus.SETTLED


async def test_concurrent_settlement_drivers_post_one_comment() -> None:
    """Issue #11: claim before comment post; no duplicate done-note."""

    class SlowGitHub(FakeGitHub):
        async def create_issue_comment(
            self, repo: str, number: int, body: str
        ) -> Comment:
            await asyncio.sleep(0.05)  # both drivers pass the marker check
            return await super().create_issue_comment(repo, number, body)

    rig = _rig(SlowGitHub())
    await _seed_admission(rig)
    record = await rig.journal.record_outcome(_outcome())
    first, second = await asyncio.gather(
        rig.settlement.settle(record), rig.settlement.settle(record)
    )
    assert len(rig.github.comments) == 2
    assert sorted([first.settled, second.settled]) == [False, True]
    # The losing driver left it pending, not duplicated; sweep settles.
    await rig.settlement.reconcile_all()
    assert len(rig.github.comments) == 2
    admission = await rig.journal.get_admission("adm-1")
    assert admission is not None
    assert admission.status is AdmissionStatus.SETTLED


async def test_receiver_refuses_at_spend_stop_and_past_deadline() -> None:
    # Issue #8: the receiver consults the durable gate before ARM
    # start -- seeded $190 total and a past deadline each refuse.
    store = InMemorySpendStore()
    await store.add_many(
        [SpendEntry(key="total|total|*|total", usd=Decimal("190"), requests=1)]
    )
    gates = [
        SpendGate(store, price_table(), task_cap_usd=Decimal("3")),
        SpendGate(
            InMemorySpendStore(),
            price_table(),
            deadline=datetime(2026, 12, 14, tzinfo=UTC),
            task_cap_usd=Decimal("3"),
        ),
    ]
    for gate in gates:
        rig = _rig(gate=gate)
        body, signature, delivery = _delivery()
        result = await rig.receiver.handle_delivery(
            body, signature=signature, event="issues", delivery_id=delivery
        )
        assert result.disposition == "refused"
        assert rig.starter.starts == []
        admission = await rig.journal.get_admission(result.admission_id or "")
        assert admission is not None
        assert admission.status is AdmissionStatus.REFUSED
        assert admission.refusal_reason


async def test_one_task_at_a_time_second_issue_defers_then_starts() -> None:
    rig = _rig()
    first = await rig.receiver.admit_issue(
        rig.github._issue(7), delivery_id="d-7", trigger="labeled"
    )
    assert first.disposition == "started"
    second = await rig.receiver.admit_issue(
        rig.github._issue(8), delivery_id="d-8", trigger="labeled"
    )
    assert second.disposition == "deferred_crew_busy"
    assert rig.starter.starts == [first.admission_id]
    deferred = await rig.journal.get_admission(second.admission_id or "")
    assert deferred is not None
    assert deferred.status is AdmissionStatus.ADMITTED  # journaled, not lost
    # Holder settles; reconcile starts the deferred admission.
    await rig.journal.update_admission_retry(
        first.admission_id or "", status=AdmissionStatus.SETTLED
    )
    assert await rig.receiver.reconcile_pending() == ["started"]
    assert rig.starter.starts == [first.admission_id, second.admission_id]


async def test_concurrent_drives_start_exactly_one_task() -> None:
    rig = _rig()
    admissions = []
    for number in (7, 8):
        admissions.append(
            await rig.journal.claim_admission(
                AdmissionRecord(
                    admission_id=f"adm-{number}",
                    repo=REPO,
                    issue_number=number,
                    delivery_id=f"d-{number}",
                    generation="gen",
                ),
                DeliveryRecord(
                    delivery_id=f"d-{number}",
                    repo=REPO,
                    issue_number=number,
                    generation="gen",
                    disposition="admitted",
                    admission_id=f"adm-{number}",
                ),
                expected_issue=None,
            )
        )
    dispositions = await asyncio.gather(
        *(rig.receiver.drive_admission(a) for a in admissions)
    )
    assert sorted(dispositions) == ["deferred_crew_busy", "started"]
    assert len(rig.starter.starts) == 1


# -- operator kill path (issue #7) ---------------------------------------


async def _seed_pending(rig: Rig, admission_id: str = "adm-2") -> AdmissionRecord:
    admission = await rig.journal.claim_admission(
        AdmissionRecord(
            admission_id=admission_id,
            repo=REPO,
            issue_number=8,
            delivery_id=f"d-{admission_id}",
            generation="gen",
            status=AdmissionStatus.ADMITTED,
        ),
        DeliveryRecord(
            delivery_id=f"d-{admission_id}",
            repo=REPO,
            issue_number=8,
            generation="gen",
            disposition="admitted",
            admission_id=admission_id,
        ),
        expected_issue=None,
    )
    await rig.fence.admit(admission_id)
    return admission


async def test_operator_cancel_disarms_and_stops_running_task() -> None:
    rig = _rig()
    await _seed_admission(rig)
    await rig.journal.update_admission_retry("adm-1", execution_id="exec-1")
    await rig.fence.admit("adm-1")
    await rig.fence.arm_auto_merge(
        "adm-1", repo=REPO, pr_number=42, head_sha="abc123"
    )
    assert rig.github.pr_armed

    result = await rig.receiver.cancel_admission("adm-1")

    assert result.terminal
    assert result.fence_state == "disarmed_verified"
    assert result.execution_stopped
    assert result.stop_error is None
    assert rig.stopper.stops == [("ca-varsity-task", "exec-1")]
    assert not rig.github.pr_armed


async def test_operator_cancel_pending_admission_refuses_start() -> None:
    rig = _rig()
    pending = await _seed_pending(rig)

    result = await rig.receiver.cancel_admission("adm-2")

    assert result.terminal
    assert not result.execution_stopped
    admission = await rig.journal.get_admission("adm-2")
    assert admission is not None
    assert admission.status is AdmissionStatus.REFUSED
    assert await rig.receiver.drive_admission(pending) == "refused"
    assert rig.starter.starts == []


async def test_drive_rechecks_fence_after_direct_cancel() -> None:
    """Cancel recorded only in the fence still refuses a pending start."""
    rig = _rig()
    pending = await _seed_pending(rig)
    await rig.fence.request_cancel("adm-2")

    assert await rig.receiver.drive_admission(pending) == "refused"
    assert rig.starter.starts == []
    admission = await rig.journal.get_admission("adm-2")
    assert admission is not None
    assert admission.status is AdmissionStatus.REFUSED


async def test_drive_rechecks_fence_for_stale_starting() -> None:
    """Cancel landing while STARTING goes stale refuses the retry."""
    rig = _rig()
    await rig.journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-stale",
            repo=REPO,
            issue_number=7,
            delivery_id="d-stale",
            generation="gen",
            status=AdmissionStatus.STARTING,
            start_attempt="attempt-x",
        ),
        DeliveryRecord(
            delivery_id="d-stale",
            repo=REPO,
            issue_number=7,
            generation="gen",
            disposition="admitted",
            admission_id="adm-stale",
        ),
        expected_issue=None,
    )
    await rig.fence.admit("adm-stale")
    await rig.fence.request_cancel("adm-stale")
    later = ReceiverService(
        rig.journal,
        rig.fence,
        cast(GitHubEffects, rig.github),
        rig.starter,
        gate=rig.gate,
        repo=REPO,
        webhook_secret="s3cret",
        now=lambda: datetime.now(UTC) + timedelta(minutes=10),
    )
    admission = await rig.journal.get_admission("adm-stale")
    assert admission is not None
    assert await later.drive_admission(admission) == "refused"
    assert rig.starter.starts == []
    refused = await rig.journal.get_admission("adm-stale")
    assert refused is not None
    assert refused.status is AdmissionStatus.REFUSED


async def test_operator_global_stop_disarms_refuses_and_stops() -> None:
    rig = _rig()
    await _seed_admission(rig)
    await rig.journal.update_admission_retry("adm-1", execution_id="exec-1")
    await rig.fence.admit("adm-1")
    await rig.fence.arm_auto_merge(
        "adm-1", repo=REPO, pr_number=42, head_sha="abc123"
    )
    await _seed_pending(rig)

    result = await rig.receiver.global_stop()

    assert result.terminal
    assert {o.admission_id for o in result.outcomes} == {"adm-1", "adm-2"}
    assert result.executions_stopped == 1
    assert rig.stopper.stops == [("ca-varsity-task", "exec-1")]
    assert not rig.github.pr_armed
    pending = await rig.journal.get_admission("adm-2")
    assert pending is not None
    assert pending.status is AdmissionStatus.REFUSED
    await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.SETTLED
    )
    body, signature, delivery = _delivery()
    refused = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert refused.disposition == "refused"
    assert rig.starter.starts == []


async def test_operator_cancel_stop_failure_reported_not_hidden() -> None:
    rig = _rig()
    await _seed_admission(rig)
    await rig.journal.update_admission_retry("adm-1", execution_id="exec-1")
    await rig.fence.admit("adm-1")
    rig.stopper.fail = True

    result = await rig.receiver.cancel_admission("adm-1")

    # Disarm verified, but termination is not: terminal requires
    # both, reported separately (issue #77).
    assert result.fence_state == "disarmed_verified"
    assert not result.terminal
    assert not result.termination_verified
    assert not result.execution_stopped
    assert result.stop_error is not None and "ARM unavailable" in result.stop_error


# -- Astra 6.3 admission fixes (#77 #78 #81 #88, #82 render) ----------


async def test_unresolved_flag_does_not_defer_admission() -> None:
    """D4: flag standing is a record, not a parking brake."""
    unresolved = InMemoryUnresolvedRequestStore()
    await unresolved.mark(
        UnresolvedRequest(
            request_id="req-other",
            admission_id="adm-other",
            role="planner",
            created_at=NOW,
        )
    )
    gate = SpendGate(
        InMemorySpendStore(), price_table(), unresolved=unresolved,
        task_cap_usd=Decimal("3"),
    )
    rig = _rig(gate=gate)
    body, signature, delivery = _delivery()
    result = await rig.receiver.handle_delivery(
        body, signature=signature, event="issues", delivery_id=delivery
    )
    assert result.disposition == "started"
    assert rig.starter.starts == [result.admission_id]
    # The record is untouched: still visible for reconciliation.
    current = await unresolved.current()
    assert current is not None and current.request_id == "req-other"


async def test_deferred_pull_generation_admits_after_terminal() -> None:
    """#88: synthetic pull dedup must not consume a deferred generation."""
    rig = _rig()
    await rig.journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-old",
            repo=REPO,
            issue_number=7,
            delivery_id="d-old",
            generation="gen-old",
            status=AdmissionStatus.RUNNING,
        ),
        DeliveryRecord(
            delivery_id="d-old",
            repo=REPO,
            issue_number=7,
            generation="gen-old",
            disposition="admitted",
            admission_id="adm-old",
        ),
        expected_issue=None,
    )
    rig.github.body = "Edited while active"
    pulled = await rig.receiver.pull_open_issues()
    assert [r.disposition for r in pulled] == ["deferred_active"]
    generation = generation_digest(rig.github.title, rig.github.body)
    # The synthetic pull delivery was not finalized.
    assert (
        await rig.journal.get_delivery(f"pull:{REPO}#7:{generation}") is None
    )
    await rig.journal.update_admission_retry(
        "adm-old", status=AdmissionStatus.SETTLED
    )
    pulled = await rig.receiver.pull_open_issues()
    assert [r.disposition for r in pulled] == ["started"]
    admission = await rig.journal.get_admission(pulled[0].admission_id or "")
    assert admission is not None
    assert admission.generation == generation
    assert rig.starter.starts == [admission.admission_id]


async def test_stale_running_claim_never_taken_over() -> None:
    """#81: expired RUNNING is settlement's hold, not a replay."""
    rig = _rig()
    await _seed_admission(rig)  # RUNNING
    admission = await rig.journal.update_admission_retry(
        "adm-1",
        start_attempt="attempt-1",
        claim_id="claim-old",
        claimed_at=datetime.now(UTC) - timedelta(hours=2),
        execution_id="queue:msg-1",
    )
    calls = 0

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _outcome()

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
        fence=rig.fence,
    )
    result = await run_admission(
        context, pipeline, start_attempt="attempt-1", execution_id="queue:msg-2"
    )
    assert result.disposition == "duplicate_execution"
    assert calls == 0  # no replayed model work / side effects
    # The dead-running sweep holds it for explicit re-admission.
    results = await rig.settlement.reconcile_all()
    assert [entry.settled for entry in results] == [True]
    assert "stalled" in rig.github.labels


async def test_unclaimed_running_still_claims_job_mode() -> None:
    """#81 guard: receiver-marked RUNNING (claim_id None) still claims."""
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", start_attempt="attempt-1", execution_id="exec-1"
    )
    assert admission.claim_id is None

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        return _outcome()

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
    )
    result = await run_admission(
        context, pipeline, start_attempt="attempt-1", execution_id="exec-1"
    )
    assert result.disposition == "settled"


async def test_queue_cancel_not_terminal_until_termination_verified() -> None:
    """#77: fence-terminal alone is not cancel-terminal in queue mode."""
    rig = _rig()
    await _seed_admission(rig)
    await rig.journal.update_admission_retry(
        "adm-1", execution_id="queue:msg-1"
    )
    await rig.fence.admit("adm-1")
    queue_receiver = ReceiverService(
        rig.journal,
        rig.fence,
        cast(GitHubEffects, rig.github),
        rig.starter,
        gate=rig.gate,
        repo=REPO,
        webhook_secret=SECRET,
        stopper=None,
        task_job_name="ca-varsity-task",
        defer_running_to_claim=True,
    )
    result = await queue_receiver.cancel_admission("adm-1")
    assert result.fence_state == "disarmed_verified"
    assert not result.terminal
    assert not result.termination_verified
    assert result.stop_error is not None and "queue" in result.stop_error
    # Runner cancelled the coroutine and journaled the outcome;
    # a repeat cancel now verifies termination.
    await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.SETTLED
    )
    result = await queue_receiver.cancel_admission("adm-1")
    assert result.terminal
    assert result.termination_verified


async def test_fence_monitor_cancels_running_pipeline() -> None:
    """#77: queue runner monitors durable cancellation, cancels coroutine."""
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    await rig.fence.admit("adm-1")
    cancelled = False

    async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
        nonlocal cancelled
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return _outcome()  # pragma: no cover - cancelled first

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
        fence=rig.fence,
    )
    run = asyncio.create_task(
        run_admission(
            context,
            pipeline,
            start_attempt="attempt-1",
            execution_id="queue:msg-1",
            cancel_poll_seconds=0.01,
        )
    )
    await asyncio.sleep(0.05)
    await rig.fence.request_cancel("adm-1")
    result = await asyncio.wait_for(run, timeout=5)
    assert cancelled
    assert result.disposition == "cancelled"
    outcome = await rig.journal.get_outcome("adm-1")
    assert outcome is not None
    assert outcome.outcome["status"] == "refused"
    assert outcome.outcome["cost_unknown"] is True
    assert "stalled" in rig.github.labels


def test_verified_draft_comment_distinct_from_ready() -> None:
    """Part 3 of #274: verified draft renders distinctly from ready."""
    draft = render_outcome_comment(_outcome("verified_draft"), "marker")
    assert "verified draft at the reviewed head" in draft
    assert "Not armed, not merged" in draft
    assert "Crew task stalled" not in draft
    ready = render_outcome_comment(_outcome("ready"), "marker")
    assert "PR is ready at the reviewed head" in ready
    assert "verified draft" not in ready


def test_cost_unknown_comment_shows_recorded_subtotal() -> None:
    """#82: recorded entries are a labelled subtotal, never exact."""
    outcome = _outcome("stalled")
    outcome["cost_unknown"] = True
    body = render_outcome_comment(outcome, "marker")
    assert "recorded subtotal" in body
    assert "$0.9795" in body
    assert "Cost: unknown" in body


def _subtotal_report(admission_id: str) -> CostReport:
    return CostReport(
        by_admission={
            admission_id: AdmissionCost(
                usd=Decimal("0.1234"),
                by_role={"planner": CostBucket(usd=Decimal("0.1234"))},
            )
        }
    )


async def test_cancel_and_crash_outcomes_carry_recorded_subtotal() -> None:
    """#94: known spend is a labelled subtotal, never hidden."""
    for mode in ("cancel", "crash"):
        rig = _rig()
        await _seed_admission(rig)
        admission = await rig.journal.update_admission_retry(
            "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
        )
        await rig.fence.admit("adm-1")

        async def pipeline(record: AdmissionRecord) -> dict[str, Any]:
            if mode == "crash":
                raise RuntimeError("boom")
            await asyncio.sleep(60)
            return _outcome()  # pragma: no cover - cancelled first

        async def cost_report(admission_id: str) -> CostReport:
            return _subtotal_report(admission_id)

        context = AdmissionContext(
            admission=admission,
            journal=rig.journal,
            github=rig.github,
            settlement=rig.settlement,
            arm=None,
            fence=rig.fence,
            cost_report=cost_report,
        )
        run = asyncio.create_task(
            run_admission(
                context,
                pipeline,
                start_attempt="attempt-1",
                execution_id="queue:msg-1",
                cancel_poll_seconds=0.01,
            )
        )
        if mode == "cancel":
            await asyncio.sleep(0.05)
            await rig.fence.request_cancel("adm-1")
        result = await asyncio.wait_for(run, timeout=5)
        assert result.code == 0, mode
        outcome = await rig.journal.get_outcome("adm-1")
        assert outcome is not None, mode
        assert outcome.outcome["cost_unknown"] is True, mode
        assert Decimal(str(outcome.outcome["total_cost_usd"])) == Decimal(
            "0.1234"
        ), mode
        assert "recorded subtotal $0.1234" in rig.github.comments[0].body, mode
        assert "no cost report" not in rig.github.comments[0].body, mode


def test_stall_evidence_comment() -> None:
    outcome = _outcome("stalled")
    outcome["evidence_branch"] = "stall/7-adm1"
    outcome["evidence_report"] = "tried the thing ``` broke"
    outcome["evidence_test_output"] = "x" * 5000 + "FAILED test_x"
    outcome["evidence_error"] = "build: OutputTokenLimitExceeded: cap ``` hit"
    body = render_outcome_comment(outcome, "marker")
    assert (
        "[`stall/7-adm1`]"
        "(https://github.com/warni001/agent-crew-varsity/tree/stall/7-adm1)"
    ) in body
    assert "never merge; delete when the issue closes" in body
    assert "tried the thing" in body
    assert "FAILED test_x" in body
    assert "x" * 4001 not in body  # test tail truncated
    assert "- Failure:" in body
    assert "OutputTokenLimitExceeded" in body


def test_estimated_spend_labeled_per_role_amounts_unchanged() -> None:
    """#126: estimated flag survives rollup -> outcome -> comment."""

    def body(*, planner_estimated: bool) -> str:
        def event(role: Role, usd: str, *, estimated: bool = False) -> SpendEvent:
            return SpendEvent(
                admission_id="adm-1",
                role=role,
                model="gpt-6.2-sol",
                input_tokens=1,
                output_tokens=1,
                usd=Decimal(usd),
                estimated=estimated,
            )

        report = CostReport.from_events(
            [
                event(Role.PLANNER, "0.4", estimated=planner_estimated),
                # Later actual does not clear the planner marker.
                event(Role.PLANNER, "0.0226"),
                event(Role.BUILDER, "0.5569"),
            ]
        )
        admission = report.by_admission["adm-1"]
        outcome = _outcome()
        outcome["cost_by_role"] = {
            role: str(bucket.usd) for role, bucket in admission.by_role.items()
        }
        outcome["estimated_by_role"] = {
            role: bucket.estimated for role, bucket in admission.by_role.items()
        }
        outcome["total_cost_usd"] = str(admission.usd)
        return render_outcome_comment(outcome, "marker")

    mixed = body(planner_estimated=True)
    assert "- planner: $0.4226 (includes estimated spend)" in mixed
    assert "- builder: $0.5569\n" in mixed
    assert mixed.count("includes estimated spend") == 1
    assert "- total: $0.9795" in mixed

    actuals = body(planner_estimated=False)
    assert "includes estimated spend" not in actuals
    assert "- planner: $0.4226\n" in actuals
    assert "- builder: $0.5569\n" in actuals
    assert "- total: $0.9795" in actuals
    # Toggling only the flag changes nothing but the marker.
    assert mixed.replace(" (includes estimated spend)", "") == actuals


def test_malformed_events_floor_label_in_settlement() -> None:
    outcome = _outcome()
    outcome["malformed_events"] = 2
    body = render_outcome_comment(outcome, "marker")
    assert "- total: $0.9795 (floor; 2 malformed ledger rows skipped)" in body

    outcome["malformed_events"] = 1
    assert "(floor; 1 malformed ledger row skipped)" in render_outcome_comment(
        outcome, "marker"
    )

    # Old journaled outcomes lack the field: render unmarked.
    del outcome["malformed_events"]
    assert "malformed" not in render_outcome_comment(outcome, "marker")
