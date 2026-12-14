"""Receiver admission + recoverable settlement: fake-only proof tests."""

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from http import HTTPStatus
from typing import Any

from varsity.admission import (
    AdmissionContext,
    ArmJobClient,
    ReceiverService,
    Reconciler,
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
    TaskOutcome,
)
from varsity.fence import (
    FenceRecord,
    FenceState,
    InMemoryFenceStore,
    KillFence,
    PullRequestState,
)
from varsity.github import Comment, Issue
from varsity.settlement import SettlementService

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
    comment_error_after_post: bool = False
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
class Rig:
    journal: ControlJournal
    fence: KillFence
    github: FakeGitHub
    starter: FakeStarter
    receiver: ReceiverService
    settlement: SettlementService


def _rig(github: FakeGitHub | None = None) -> Rig:
    journal = ControlJournal(InMemoryControlStore())
    gh = github or FakeGitHub()
    fence = KillFence(InMemoryFenceStore(), gh)
    starter = FakeStarter()
    receiver = ReceiverService(
        journal, fence, gh, starter, repo=REPO, webhook_secret=SECRET
    )
    return Rig(
        journal=journal,
        fence=fence,
        github=gh,
        starter=starter,
        receiver=receiver,
        settlement=SettlementService(journal, gh),
    )


def _delivery(
    action: str = "labeled",
    *,
    labels: list[str] | None = None,
    body_text: str = "Task body",
    label: str | None = "crew-task",
    edited: bool = False,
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
        "repository": {"full_name": REPO},
    }
    if label is not None:
        payload["label"] = {"name": label}
    if edited:
        payload["changes"] = {"body": {"from": "old body"}}
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.digest(SECRET.encode(), body, hashlib.sha256).hex()
    return body, signature, str(uuid.uuid4())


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


def _outcome(status: str = "merged") -> TaskOutcome:
    return TaskOutcome(
        admission_id="adm-1",
        repo=REPO,
        issue_number=7,
        status=status,
        pr_number=42,
        head_sha="abc123",
        cost_by_role={"planner": Decimal("0.4226"), "builder": Decimal("0.5569")},
        findings=["one finding"],
        stall_reason="reviewer fault" if status == "stalled" else None,
    )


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
    assert len(rig.github.comments) == 1
    assert "varsity-settlement:adm-1:comment" in rig.github.comments[0].body
    assert "$0.4226" in rig.github.comments[0].body  # exact, unrounded
    effects = await rig.journal.list_effects("adm-1")
    assert all(effect.status is EffectStatus.VERIFIED for effect in effects)
    # Crash-resume: settling again duplicates nothing.
    again = await rig.settlement.reconcile_all()
    assert again == []  # settled outcomes leave the sweep
    assert len(rig.github.comments) == 1


async def test_settlement_lost_comment_response_does_not_duplicate() -> None:
    rig = _rig()
    await _seed_admission(rig)
    rig.github.comment_error_after_post = True
    result = await rig.settlement.record_and_settle(_outcome())
    assert result.settled
    assert len(rig.github.comments) == 1  # marker read proved it landed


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
    assert len(rig.github.comments) == 1  # check-before-post by marker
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
    reconciler = Reconciler(
        rig.journal, fence, rig.settlement, rig.receiver
    )
    summary = await reconciler.reconcile_once(pull=False)
    assert summary.fence_outcomes == 1
    assert not rig.github.pr_armed


async def test_run_admission_settles_and_cleans_up() -> None:
    rig = _rig()
    await _seed_admission(rig)
    admission = await rig.journal.get_admission("adm-1")
    assert admission is not None
    admission = await rig.journal.update_admission_retry(
        "adm-1", status=AdmissionStatus.STARTING, start_attempt="attempt-1"
    )
    cleaned: list[str] = []

    class Cleaner:
        async def delete_prefix(self, prefix: str) -> int:
            cleaned.append(prefix)
            return 3

    async def pipeline(context: AdmissionContext) -> dict[str, Any]:
        await context.register_mailbox("mb-prefix")
        await context.register_sandbox("sandbox-exec")
        context.register_cleanup(_mark(cleaned))
        return {
            "status": "success",
            "pr": 42,
            "head_sha": "abc123",
            "cost": {"builder": "1.25"},
        }

    context = AdmissionContext(
        admission=admission,
        journal=rig.journal,
        fence=rig.fence,
        github=rig.github,
        settlement=rig.settlement,
        arm=None,
        env={},
    )
    result = await run_admission(
        context,
        pipeline,
        start_attempt="attempt-1",
        execution_id="exec-1",
        mailbox_cleaner=Cleaner(),
    )
    assert result.code == 0
    assert result.disposition == "settled"
    assert cleaned == ["registered", "mb-prefix"]
    assert rig.github.revoked
    settled = await rig.journal.get_admission("adm-1")
    assert settled is not None
    assert settled.status is AdmissionStatus.SETTLED


def _mark(cleaned: list[str]) -> Any:
    async def cleanup() -> None:
        cleaned.append("registered")

    return cleanup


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
        sandbox_job_name="ca-varsity-sandbox",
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
