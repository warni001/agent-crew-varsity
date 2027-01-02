"""Queue canary: canonical issue, scripted roles, draft-only ship.

Offline fakes only -- no GitHub, Azure, or model spend. The shell
operator script is exercised against fake gh/az binaries.
"""

import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.admission import AdmissionContext, ReceiverService, run_admission
from varsity.agents import AgentConfig, build_role_agents
from varsity.canary import scripted_role_models
from varsity.canary_issue import (
    QUEUE_CANARY_BODY,
    QUEUE_CANARY_CONTENT,
    QUEUE_CANARY_GENERATION,
    QUEUE_CANARY_PATH,
    QUEUE_CANARY_TITLE,
    generation_digest,
    is_canonical_generation,
    is_canonical_issue,
)
from varsity.control import (
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    InMemoryControlStore,
)
from varsity.fence import InMemoryFenceStore, KillFence
from varsity.gate import SpendGate
from varsity.github import Comment, GitHubEffects, Issue, PullRequest
from varsity.models import Admission, AdmissionDeps, Role, TaskOutcome, TaskStatus
from varsity.pipeline import Pipeline, PipelineConfig, RemoteSandboxSession, SuiteResult
from varsity.prices import PriceTable
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_rpc import (
    ExistsResult,
    FileEntryModel,
    ListDirResult,
    PingResult,
    ReadBytesResult,
    RealpathResult,
    RpcError,
    RpcRequest,
    RpcResponse,
    StatResult,
    WriteBytesResult,
)
from varsity.sandbox_worker import tree_fingerprint
from varsity.settlement import SettlementResult
from varsity.task_queue import QueueMessage, QueueTaskStarter, TaskQueueConsumer
from price_fixture import price_table

REPO = "warni001/agent-crew-varsity"
ROOT = Path(__file__).parents[1]


def test_canonical_issue_exact_and_generation_pinned() -> None:
    assert is_canonical_issue(QUEUE_CANARY_TITLE, QUEUE_CANARY_BODY)
    assert not QUEUE_CANARY_BODY.endswith("\n")  # GitHub may strip it
    # Pin is the journal digest shape, computed independently here.
    digest = hashlib.sha256(
        f"{QUEUE_CANARY_TITLE}\x00{QUEUE_CANARY_BODY}".encode()
    ).hexdigest()
    assert QUEUE_CANARY_GENERATION == digest
    assert generation_digest(QUEUE_CANARY_TITLE, QUEUE_CANARY_BODY) == digest
    assert is_canonical_generation(digest)
    # Any edit un-canonicalises: near-copies are normal issues.
    assert not is_canonical_issue(QUEUE_CANARY_TITLE, QUEUE_CANARY_BODY + " ")
    assert not is_canonical_issue(QUEUE_CANARY_TITLE + "!", QUEUE_CANARY_BODY)
    assert not is_canonical_generation("0" * 64)


def test_canary_issue_file_runs_on_bare_python(tmp_path: Path) -> None:
    # The operator script runs this file directly (package import
    # would pull pydantic); title/body files are exact, no newline.
    title, body = tmp_path / "title", tmp_path / "body"
    out = subprocess.run(
        [sys.executable, str(ROOT / "varsity" / "canary_issue.py"),
         str(title), str(body)],
        check=True, capture_output=True, text=True,
    )
    assert out.stdout.strip() == QUEUE_CANARY_GENERATION
    assert title.read_text() == QUEUE_CANARY_TITLE
    assert body.read_text() == QUEUE_CANARY_BODY


def test_gate_none_requires_function_models_only() -> None:
    config = AgentConfig(foundry_endpoint="https://example.invalid")
    models = scripted_role_models(full=False)
    assert all(isinstance(m, FunctionModel) for m in models.values())
    agents = build_role_agents(None, config, models=models)
    assert agents.planner is not None
    with pytest.raises(ValueError, match="FunctionModels"):
        build_role_agents(None, config)
    billable = dict(models)
    billable[Role.PLANNER] = TestModel(call_tools=[])
    with pytest.raises(ValueError, match="FunctionModels only"):
        build_role_agents(None, config, models=billable)


async def test_scripted_planner_reviewer_auditor_outputs() -> None:
    agents = build_role_agents(
        None,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=scripted_role_models(full=False),
    )
    deps = AdmissionDeps(admission_id="adm-canary", role=Role.PLANNER)
    plan = (await agents.planner.run("issue", deps=deps)).output
    assert [c.path for c in plan.files_touched] == [QUEUE_CANARY_PATH]
    verdict = (await agents.reviewer.run("diff", deps=deps)).output
    assert verdict.approved is True
    assert verdict.review == (
        "What this change does: canary file.\nLooks good. Ship."
    )
    assert verdict.findings == []
    assert (await agents.auditor.run("stall", deps=deps)).output is None


class FakeTransport:
    """In-memory sandbox FS over the real RPC result shapes."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.ops: list[str] = []

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        self.ops.append(request.op)
        result: Any
        if request.op == "ping":
            result = PingResult()
        elif request.op == "write_bytes":
            self.files[request.path] = base64.b64decode(request.data_b64)
            result = WriteBytesResult()
        elif request.op == "read_bytes":
            if request.path not in self.files:
                return RpcResponse(id=request.id, error=RpcError(
                    kind="not_found", message=f"no such file: {request.path}"))
            result = ReadBytesResult(
                data_b64=base64.b64encode(self.files[request.path]).decode()
            )
        elif request.op == "exists":
            result = ExistsResult(exists=request.path in self.files)
        elif request.op == "realpath":
            result = RealpathResult(path=request.path)
        elif request.op == "stat":
            data = self.files.get(request.path)
            if data is None and request.path != "/workspace":
                return RpcResponse(id=request.id, error=RpcError(
                    kind="not_found", message=f"no such path: {request.path}"))
            result = StatResult(entry=FileEntryModel(
                name=Path(request.path).name, path=request.path,
                is_dir=data is None, size=len(data) if data else None,
            ))
        elif request.op == "list_dir":
            result = ListDirResult(entries=[])
        else:  # pragma: no cover - scripted builder uses no other op
            raise AssertionError(f"unexpected sandbox op {request.op}")
        return RpcResponse(id=request.id, result=result)


class FakeWorkspace:
    def __init__(self, root: Path, events: list[str]) -> None:
        self._root = root
        self.events = events
        self.head = "head-canary"
        self.tree = "tree-canary"

    @property
    def root(self) -> Path:
        return self._root

    async def prepare(self, admission: Admission) -> None:
        self.events.append("prepare")

    async def list_files(self) -> list[str]:
        return ["ponytail.md"]

    async def apply_export(self, archive: bytes) -> list[str]:
        self.events.append("apply")
        return [QUEUE_CANARY_PATH]

    async def commit(self, paths: Sequence[str], message: str) -> str:
        self.events.append(f"commit:{','.join(paths)}")
        return self.head

    async def sync_base(self, base_branch: str) -> str:
        return self.head

    async def branch_changed_paths(self, base_branch: str) -> list[str]:
        return []

    async def push(self, branch: str) -> None:
        self.events.append("push")

    async def push_stall_evidence(self, branch: str, message: str) -> None:
        self.events.append(f"evidence:{branch}")

    async def diff(self, base_branch: str) -> str:
        return f"diff --git a/{QUEUE_CANARY_PATH} b/{QUEUE_CANARY_PATH}\n"

    async def head_sha(self) -> str:
        return self.head

    async def tree_sha(self) -> str:
        return self.tree

    async def materialize_candidate(self, dest: Path) -> None:
        shutil.copytree(
            self._root, dest, ignore=shutil.ignore_patterns(".git")
        )

    async def close(self) -> None:
        self.events.append("workspace-close")


class FakeSession:
    def __init__(self, root: Path, events: list[str], transport: FakeTransport) -> None:
        self._root = root
        self.events = events
        self.backend = RemoteSandboxBackend(transport, execution_id="adm-canary")

    async def export_tree(self) -> bytes:
        return b"archive"

    async def run_tests(self, command: Sequence[str], *, timeout: float) -> SuiteResult:
        self.events.append("test")
        return SuiteResult(0, "ok", tested_fingerprint=tree_fingerprint(self._root))

    async def close(self) -> None:
        self.events.append("sandbox-close")


class FakeGitHub:
    def __init__(self, events: list[str], *, canonical: bool = True) -> None:
        self.events = events
        self.canonical = canonical
        self.draft = True
        self.pr: PullRequest | None = None

    def _make_pr(self) -> PullRequest:
        return PullRequest.model_validate({
            "number": 7, "title": "canary", "state": "open",
            "draft": self.draft, "node_id": "PR_7",
            "html_url": f"https://github.com/{REPO}/pull/7",
            "user": {"login": "agent-crew-varsity[bot]", "type": "Bot"},
            "head": {"ref": "crew/task-42", "sha": "head-canary"},
            "base": {"ref": "main", "sha": "base"},
            "mergeable": True, "mergeable_state": "clean",
        })

    async def get_issue(self, repo: str, number: int) -> Issue:
        return Issue(
            number=number,
            title=QUEUE_CANARY_TITLE if self.canonical else "Fix x",
            body=QUEUE_CANARY_BODY if self.canonical else "Make x work",
            state="open", labels=["crew-task"],
        )

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]:
        return []

    async def create_issue_comment(self, repo: str, number: int, body: str) -> Comment:
        self.events.append("comment")
        return Comment.model_validate({"body": body})

    async def list_pull_requests_by_head(
        self, repo: str, head_branch: str
    ) -> list[PullRequest]:
        return [self.pr] if self.pr else []

    async def create_pull_request(self, repo: str, **kw: Any) -> PullRequest:
        self.events.append("create-pr-draft" if kw["draft"] else "create-pr-ready")
        self.draft = kw["draft"]
        self.pr = self._make_pr()
        return self.pr

    async def read_pull_request(self, repo: str, number: int) -> PullRequest:
        self.pr = self._make_pr()
        return self.pr

    async def mark_pull_request_ready(self, repo: str, number: int) -> PullRequest:
        self.events.append("mark-ready")
        self.draft = False
        return self._make_pr()

    async def convert_pull_request_to_draft(
        self, repo: str, number: int
    ) -> PullRequest:
        self.events.append("convert-draft")
        self.draft = True
        return self._make_pr()

    async def list_reviews(self, repo: str, number: int) -> list[Any]:
        self.events.append("list-reviews")
        return []

    async def collaborator_permission(self, repo: str, login: str) -> str:
        return "none"

    async def list_check_runs(self, repo: str, sha: str) -> list[Any]:
        self.events.append("checks")
        return []

    async def merge_pull_request(self, repo: str, number: int, *, head_sha: str) -> Any:
        self.events.append("merge")
        raise AssertionError("canary must never merge")

    async def get_pull_request(self, repo: str, pr_number: int) -> Any:
        raise AssertionError("canary must never arm")

    async def arm_auto_merge(self, repo: str, pr_number: int, head_sha: str) -> None:
        self.events.append("arm")

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None:
        return None

    async def installation_token(self) -> str:
        return "fake"

    # The canary uses only part of GitHubEffects; all other effects fail
    # loudly if a test accidentally starts relying on them.
    async def revoke_token(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def list_issues(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def add_labels(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def remove_label(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def close_issue(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def repository_dispatch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def submit_review(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def get_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def branch_exists(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def close_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")

    async def delete_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in canary test")


def _pipeline(
    tmp_path: Path, *, canonical: bool = True, queue_canary: bool = True,
    arming: bool = True,
) -> tuple[Pipeline, list[str], FakeTransport, FakeGitHub]:
    events: list[str] = []
    transport = FakeTransport()
    workspace = FakeWorkspace(tmp_path, events)
    github = FakeGitHub(events, canonical=canonical)
    gate = SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    agents = build_role_agents(
        None,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=scripted_role_models(full=False),
    )

    async def workspace_factory(admission: Admission) -> FakeWorkspace:
        return workspace

    async def sandbox_factory(
        root: Path, admission: Admission, deadline: float, session_role: str
    ) -> FakeSession:
        assert session_role in {"builder", "gate"}
        events.append("sandbox")
        return FakeSession(root, events, transport)

    pipeline = Pipeline(
        github=cast(GitHubEffects, github), gate=gate,
        fence=KillFence(InMemoryFenceStore(), github),
        agents=agents, workspace_factory=workspace_factory,
        sandbox_factory=sandbox_factory,
        # Arming deliberately ON: canary ship must still stop draft.
        config=PipelineConfig(
            auto_merge_arming=arming, queue_canary=queue_canary,
            ship_poll_seconds=0,
        ),
    )
    return pipeline, events, transport, github


async def test_scripted_pipeline_draft_pr_zero_cost_known(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline, events, transport, github = _pipeline(tmp_path)
    with caplog.at_level(logging.INFO):
        outcome = await pipeline.run_task(
            Admission(admission_id="adm-canary", repo=REPO, issue_number=42)
        )
    assert outcome.status is TaskStatus.VERIFIED_DRAFT
    assert outcome.pr_number == 7
    assert github.draft is True
    assert "create-pr-draft" in events
    assert "mark-ready" not in events and "arm" not in events
    assert "merge" not in events and "list-reviews" not in events
    # Builder wrote exactly the canonical file through the sandbox.
    assert transport.files == {
        f"/workspace/{QUEUE_CANARY_PATH}": QUEUE_CANARY_CONTENT.encode()
    }
    # $0 known, not unknown: no ledger entry exists for scripted roles.
    assert outcome.cost_unknown is False
    assert outcome.total_cost_usd == Decimal(0)
    assert set(outcome.cost_by_role.values()) == {Decimal(0)}
    assert any("model cost $0 known" in f for f in outcome.findings)
    assert "marker=pr_draft" in caplog.text
    assert "issue=warni001/agent-crew-varsity#42" in caplog.text


@pytest.mark.parametrize("canonical,queue_canary", [(True, False), (False, True)])
async def test_canonical_selection_mismatch_refuses(
    tmp_path: Path, canonical: bool, queue_canary: bool
) -> None:
    # Canonical text on billable wiring, or scripted wiring on a
    # real issue: stall before any role/sandbox work.
    pipeline, events, transport, _github = _pipeline(
        tmp_path, canonical=canonical, queue_canary=queue_canary
    )
    outcome = await pipeline.run_task(
        Admission(admission_id="adm-canary", repo=REPO, issue_number=42)
    )
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "selection mismatch" in outcome.stall_reason
    assert "sandbox" not in events and transport.ops == []


# -- entrypoint selection: queue consumer and job path share it -------


def _record(generation: str) -> AdmissionRecord:
    return AdmissionRecord(
        admission_id="adm-canary", repo=REPO, issue_number=42,
        delivery_id="d-1", generation=generation,
        status=AdmissionStatus.STARTING, start_attempt="attempt-1",
    )


def _fake_services(record: AdmissionRecord) -> Any:
    async def get_admission(admission_id: str) -> AdmissionRecord:
        return record

    async def cost_report(admission_id: str) -> Any:
        raise AssertionError("not used")

    return SimpleNamespace(
        journal=SimpleNamespace(get_admission=get_admission),
        fence=KillFence(InMemoryFenceStore(), FakeGitHub([])),
        github=FakeGitHub([]),
        arm=None,
        settlement=SimpleNamespace(),
        gate=SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3")),
        registry=price_table(),
        cost_report=cost_report,
    )


async def test_entrypoint_selects_scripted_only_canonical_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import varsity.entrypoints as entrypoints
    import varsity.pipeline as pipeline_module

    captured: list[Any] = []

    async def fake_run_task(admission: Admission, pipeline: Any) -> str:
        captured.append(pipeline)
        return "ran"

    monkeypatch.setattr(pipeline_module, "run_task", fake_run_task)
    monkeypatch.setattr(
        entrypoints, "_factories",
        lambda env, services, config: (object(), object()),
    )
    env = {
        "FOUNDRY_ENDPOINT": "https://acct.openai.azure.com",
        "VARSITY_AUTO_MERGE_ARMING": "on",  # must be forced off
    }
    services = _fake_services(_record(QUEUE_CANARY_GENERATION))
    runner = entrypoints._build_pipeline_runner(env, services)
    assert await runner(_record(QUEUE_CANARY_GENERATION)) == "ran"
    pipeline = captured[-1]
    assert pipeline.config.queue_canary is True
    assert pipeline.config.auto_merge_arming is False
    for agent in (
        pipeline.agents.planner, pipeline.agents.builder,
        pipeline.agents.reviewer, pipeline.agents.auditor,
    ):
        assert isinstance(agent.model, FunctionModel)

    # Non-canonical generation: real wiring, arming as configured.
    assert await runner(_record("f" * 64)) == "ran"
    pipeline = captured[-1]
    assert pipeline.config.queue_canary is False
    assert pipeline.config.auto_merge_arming is True
    assert not isinstance(pipeline.agents.planner.model, FunctionModel)


@pytest.mark.parametrize("path", ["queue", "job"])
async def test_both_task_paths_use_scripted_runner(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    # _run_queued_admission (task app) and _task_from_env (job) both
    # hand run_admission the same _build_pipeline_runner selection.
    import varsity.entrypoints as entrypoints
    import varsity.pipeline as pipeline_module

    record = _record(QUEUE_CANARY_GENERATION)
    services = _fake_services(record)
    services.gate = SimpleNamespace(cost_report=services.cost_report)
    captured: list[Any] = []

    async def fake_run_task(admission: Admission, pipeline: Any) -> str:
        captured.append(pipeline)
        return "ran"

    async def fake_run_admission(context: Any, runner: Any, **kw: Any) -> Any:
        assert await runner(record) == "ran"
        return SimpleNamespace(code=0, disposition="settled",
                               admission_id=record.admission_id)

    monkeypatch.setattr(pipeline_module, "run_task", fake_run_task)
    monkeypatch.setattr(entrypoints, "_build_services", lambda env: services)
    monkeypatch.setattr(entrypoints, "run_admission", fake_run_admission)
    monkeypatch.setattr(
        entrypoints, "_factories",
        lambda env, svc, config: (object(), object()),
    )
    services.close = lambda: _noop()
    env = {
        "FOUNDRY_ENDPOINT": "https://acct.openai.azure.com",
        "VARSITY_ADMISSION_QUEUE_URL": "https://q.example/varsity-admissions",
        "VARSITY_ADMISSION_ID": record.admission_id,
        "VARSITY_START_ATTEMPT": "attempt-1",
    }
    if path == "queue":
        disposition = await entrypoints._run_queued_admission(
            env, record.admission_id, record.generation, "attempt-1",
            "msg-1", lambda claim: None,
        )
        assert disposition == "settled"
    else:
        assert await entrypoints._task_from_env(env) == 0
    assert captured[-1].config.queue_canary is True
    assert isinstance(captured[-1].agents.builder.model, FunctionModel)


async def _noop() -> None:
    return None


# -- marker logs ------------------------------------------------------


class _FakeQueue:
    def __init__(self) -> None:
        self.enqueued: list[str] = []
        self.deleted: list[str] = []

    async def enqueue(self, content: str) -> str:
        self.enqueued.append(content)
        return "msg-1"

    async def receive(self) -> QueueMessage | None:
        return None

    async def renew(self, message: QueueMessage) -> None:
        return None

    async def delete(self, message: QueueMessage) -> None:
        self.deleted.append(message.message_id)

    async def close(self) -> None:
        return None


async def test_enqueued_and_claimed_markers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    journal = ControlJournal(InMemoryControlStore())
    record = AdmissionRecord(
        admission_id="adm-canary", repo=REPO, issue_number=42,
        delivery_id="d-1", generation=QUEUE_CANARY_GENERATION,
        status=AdmissionStatus.ADMITTED,
    )
    await journal.claim_admission(
        record,
        DeliveryRecord(
            delivery_id="d-1", repo=REPO, issue_number=42,
            generation=QUEUE_CANARY_GENERATION, disposition="admitted",
            admission_id="adm-canary",
        ),
        expected_issue=None,
    )
    github = FakeGitHub([])

    async def get_issue(repo: str, number: int) -> Issue:
        return Issue(number=number, title=QUEUE_CANARY_TITLE,
                     body=QUEUE_CANARY_BODY, state="open",
                     labels=["crew-task"])

    github.get_issue = get_issue  # type: ignore[method-assign]
    receiver = ReceiverService(
        journal, KillFence(InMemoryFenceStore(), github), github,
        QueueTaskStarter(_FakeQueue()),
        gate=SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3")),
        repo=REPO, webhook_secret="s", defer_running_to_claim=True,
    )
    with caplog.at_level(logging.INFO):
        assert await receiver.drive_admission(record) == "enqueued"
    assert "marker=enqueued admission=adm-canary" in caplog.text
    assert f"issue={REPO}#42" in caplog.text

    # Claimed marker from run_admission's CAS claim.
    admitted = await journal.get_admission("adm-canary")
    assert admitted is not None and admitted.start_attempt

    async def record_and_settle(outcome: Any, **kw: Any) -> SettlementResult:
        return SettlementResult(
            admission_id="adm-canary", settled=True,
            verified=(), pending=(),
        )

    async def runner(rec: AdmissionRecord) -> TaskOutcome:
        return TaskOutcome(
            status=TaskStatus.READY, admission_id=rec.admission_id,
            repo=REPO, issue_number=42, task_branch="crew/task-42",
            cost_unknown=False,
        )

    context = AdmissionContext(
        admission=admitted, journal=journal, github=github,
        settlement=SimpleNamespace(record_and_settle=record_and_settle),  # type: ignore[arg-type]
        arm=None,
    )
    caplog.clear()
    with caplog.at_level(logging.INFO):
        result = await run_admission(
            context, runner, start_attempt=admitted.start_attempt,
            execution_id="queue:msg-1",
        )
    assert result.disposition == "settled"
    assert "marker=claimed admission=adm-canary" in caplog.text


async def test_consumer_markers_in_order(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _FakeQueue()
    message = QueueMessage(
        message_id="msg-1", pop_receipt="r-0",
        content=json.dumps({
            "admission_id": "adm-canary",
            "generation": QUEUE_CANARY_GENERATION,
            "start_attempt": "attempt-1",
        }),
    )

    async def run_one(*args: Any) -> str:
        (tmp_path / "checkout").mkdir()
        return "settled"

    consumer = TaskQueueConsumer(
        queue, run_one, wipe_roots=[tmp_path],
        poll_interval=0.01, renewal_interval=60,
    )
    with caplog.at_level(logging.INFO):
        await consumer._handle(message)
    markers = [
        line.split("marker=")[1].split()[0]
        for line in caplog.text.splitlines() if "varsity marker=" in line
    ]
    assert markers == ["dequeue", "pre_wipe", "message_deleted", "post_wipe"]
    assert queue.deleted == ["msg-1"]


async def test_sandbox_session_closed_marker_only_on_clean_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = RemoteSandboxBackend(FakeTransport(), execution_id="exec-1")

    async def close_ok() -> None:
        return None

    session = RemoteSandboxSession(
        backend, close_ok, admission_id="adm-canary"
    )
    with caplog.at_level(logging.INFO):
        await session.close()
        await session.close()  # idempotent: one marker
    assert caplog.text.count("marker=sandbox_session_closed") == 1
    assert "admission=adm-canary" in caplog.text

    async def close_bad() -> None:
        raise RuntimeError("session DELETE failed")

    caplog.clear()
    session = RemoteSandboxSession(
        backend, close_bad, admission_id="adm-canary"
    )
    with caplog.at_level(logging.INFO):
        await session.close()
    assert "marker=sandbox_session_closed" not in caplog.text


# -- operator script against fake gh/az -------------------------------

_FAKE_GH = r'''
import json, os, sys
from pathlib import Path
state = Path(os.environ["FAKE_STATE"]); state.mkdir(exist_ok=True)
issue_f, pr_f, branch_f = state/"issue.json", state/"pr.json", state/"branch"
args = sys.argv[1:]
def load(p, default):
    return json.loads(p.read_text()) if p.exists() else default
def save(p, v): p.write_text(json.dumps(v))
if args[:2] == ["auth", "status"]: sys.exit(0)
if args[:2] == ["repo", "view"]: print('{"nameWithOwner":"warni001/agent-crew-varsity"}'); sys.exit(0)
if args[:2] == ["label", "list"]: print('[{"name":"crew-task"}]'); sys.exit(0)
if args[:2] == ["issue", "list"]:
    issue = load(issue_f, None)
    if "--label" in args:
        print(json.dumps([issue] if issue and issue["state"]=="OPEN"
              and any(l["name"]=="crew-task" for l in issue["labels"]) else []))
    else:
        print(json.dumps([issue] if issue and issue["state"]=="OPEN" else []))
    sys.exit(0)
if args[:2] == ["pr", "list"]:
    pr = load(pr_f, None)
    if "--head" in args:
        print(json.dumps([pr] if pr else []))
    else:
        print(json.dumps([pr] if pr and pr["state"]=="OPEN" else []))
    sys.exit(0)
if args[:2] == ["issue", "create"]:
    title = args[args.index("--title")+1]
    body = Path(args[args.index("--body-file")+1]).read_text()
    save(issue_f, {"number":42,"title":title,"body":body,"labels":[],
                   "state":"OPEN","comments":[]})
    branch_f.write_text("x")
    print("https://github.com/warni001/agent-crew-varsity/issues/42"); sys.exit(0)
if args[:2] == ["issue", "view"]:
    print(json.dumps(load(issue_f, {}))); sys.exit(0)
if args[:2] == ["issue", "edit"]:
    issue = load(issue_f, {})
    if "--add-label" in args:
        issue["labels"] = [{"name":"crew-task"}]
        issue["comments"] = [{"body":"Crew task PR is a verified draft at the reviewed head.\n- total: $0"}]
        save(pr_f, {"number":7,"state":"OPEN","isDraft":True,
                    "title":"#42: canary","headRefName":"crew/task-42",
                    "url":"https://github.com/warni001/agent-crew-varsity/pull/7"})
    if "--remove-label" in args:
        drop = args[args.index("--remove-label")+1]
        issue["labels"] = [l for l in issue["labels"] if l["name"] != drop]
    save(issue_f, issue); sys.exit(0)
if args[:2] == ["issue", "close"]:
    issue = load(issue_f, {}); issue["state"] = "CLOSED"; save(issue_f, issue)
    sys.exit(0)
if args[:2] == ["pr", "close"]:
    pr = load(pr_f, {}); pr["state"] = "CLOSED"; save(pr_f, pr)
    branch_f.unlink(missing_ok=True); sys.exit(0)
if args[:2] == ["pr", "view"]:
    print(load(pr_f, {}).get("state", "")); sys.exit(0)
if args[:1] == ["api"]:
    if "-X" in args:
        branch_f.unlink(missing_ok=True); sys.exit(0)
    sys.exit(0 if branch_f.exists() else 1)
print(f"fake gh: unhandled {args}", file=sys.stderr); sys.exit(9)
'''

_FAKE_AZ = r'''
import json, os, sys
args = sys.argv[1:]
joined = " ".join(args)
if args[:2] == ["account", "show"]: print("sub-1"); sys.exit(0)
if "containerapp" in args and "show" in args:
    if "scale" in joined:
        print('{"minReplicas":0,"maxReplicas":1}')
    else:
        transport = os.environ.get("FAKE_TRANSPORT", "queue")
        print(json.dumps([
            {"name":"VARSITY_TASK_TRANSPORT","value":transport},
            {"name":"VARSITY_CUTOFF_AT","value":"2999-01-01T00:00:00Z"},
        ]))
    sys.exit(0)
if "log-analytics" in args and "workspace" in args:
    print("workspace-id"); sys.exit(0)
if "log-analytics" in args and "query" in args:
    if "take 1" in joined:
        print("[]"); sys.exit(0)
    issue = "issue=warni001/agent-crew-varsity#42"
    lines = [
        f"varsity marker=enqueued admission=adm-canary {issue} execution=queue:msg-1",
        "varsity marker=dequeue admission=adm-canary message=msg-1",
        "varsity marker=pre_wipe admission=adm-canary",
        f"varsity marker=claimed admission=adm-canary {issue} execution=queue:msg-1",
        "varsity marker=sandbox_session_closed admission=adm-canary execution=adm-canary session=aaa",
        "varsity marker=sandbox_session_closed admission=adm-canary execution=adm-canary session=bbb",
        f"varsity marker=pr_draft admission=adm-canary {issue} pr=7 head=head-canary",
        "varsity marker=message_deleted admission=adm-canary message=msg-1",
        "varsity marker=post_wipe admission=adm-canary",
    ]
    if os.environ.get("FAKE_MARKERS") == "partial":
        lines = lines[:1]
    print(json.dumps([{"Log_s": line} for line in lines])); sys.exit(0)
print(f"fake az: unhandled {args}", file=sys.stderr); sys.exit(9)
'''


def _run_queue_canary_script(
    tmp_path: Path, **env_extra: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("gh", _FAKE_GH), ("az", _FAKE_AZ)):
        exe = bin_dir / name
        exe.write_text(f"#!{sys.executable}\n{body}")
        exe.chmod(0o755)
    env = {
        **os.environ,
        "GH": str(bin_dir / "gh"), "AZ": str(bin_dir / "az"),
        "FAKE_STATE": str(tmp_path / "state"),
        "QUEUE_CANARY_TIMEOUT_SECONDS": "3",
        "QUEUE_CANARY_POLL_SECONDS": "1",
        **env_extra,
    }
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "queue-canary.sh")],
        capture_output=True, text=True, env=env, timeout=60,
    )


def test_queue_canary_script_success_and_cleanup(tmp_path: Path) -> None:
    result = _run_queue_canary_script(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "preflight ok" in result.stdout
    assert "marker=pr_draft" in result.stdout
    assert "cleanup verified" in result.stdout
    assert "healthy (ok)" in result.stdout
    state = tmp_path / "state"
    issue = json.loads((state / "issue.json").read_text())
    pr = json.loads((state / "pr.json").read_text())
    assert issue["state"] == "CLOSED" and issue["labels"] == []
    assert issue["title"] == QUEUE_CANARY_TITLE
    assert issue["body"] == QUEUE_CANARY_BODY
    assert pr["state"] == "CLOSED"
    assert not (state / "branch").exists()


def test_queue_canary_script_fails_by_stage_and_cleans_up(
    tmp_path: Path,
) -> None:
    result = _run_queue_canary_script(tmp_path, FAKE_MARKERS="partial")
    assert result.returncode == 1
    assert "FAILED stage=dequeue" in result.stderr
    state = tmp_path / "state"
    issue = json.loads((state / "issue.json").read_text())
    assert issue["state"] == "CLOSED"  # cleanup ran despite failure
    assert "cleanup verified" in result.stdout


def test_queue_canary_script_preflight_refuses_wrong_transport(
    tmp_path: Path,
) -> None:
    result = _run_queue_canary_script(tmp_path, FAKE_TRANSPORT="job")
    assert result.returncode == 1
    assert "FAILED stage=preflight" in result.stderr
    assert not (tmp_path / "state" / "issue.json").exists()


async def test_stale_attempt_message_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Message bound to attempt A must not adopt attempt B from the row."""
    import varsity.entrypoints as entrypoints

    record = _record(QUEUE_CANARY_GENERATION)  # row attempt-1
    services = _fake_services(record)
    services.close = lambda: _noop()
    monkeypatch.setattr(entrypoints, "_build_services", lambda env: services)
    env: dict[str, str] = {}
    disposition = await entrypoints._run_queued_admission(
        env, record.admission_id, record.generation, "attempt-stale",
        "msg-1", lambda claim: None,
    )
    assert disposition == "duplicate_execution"
