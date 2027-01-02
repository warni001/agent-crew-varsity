"""Pipeline core tests: fake models, GitHub, workspace, sandbox. No spend."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
from collections import deque
from dataclasses import replace
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pydantic_ai.capabilities.retry_on_model_errors as retry_on_model_errors
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.capabilities import RetryOnModelErrors
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelHTTPError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore, SpendEntry

from varsity.agents import (
    AgentConfig,
    RoleAgents,
    build_role_agents,
    load_ponytail_review_text,
    load_ponytail_text,
)
from varsity.control import generation_digest
from varsity.fence import (
    AdmissionRefusedError,
    InMemoryFenceStore,
    KillFence,
    PullRequestState,
)
from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.ledger import InMemorySpendLedger, SpendEvent
from varsity.store import InMemoryUnresolvedRequestStore, UnresolvedRequest
from varsity.github import (
    CheckRun,
    Comment,
    GitHubEffects,
    Issue,
    MergeResult,
    PullRequest,
    Review,
)
from varsity.models import Admission, AdmissionDeps, BuildReport, FaultTarget, Plan, Prescription, RepoConfig, Role, TaskStatus, Verdict
from varsity.pipeline import (
    LocalGitWorkspace,
    Pipeline,
    PipelineConfig,
    PipelineStall,
    SuiteResult,
    SyncConflict,
    _State,
    _format_issue_comments,
    is_protected_path,
    stall_branch_name,
)
from varsity.prices import PriceTable
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_worker import export_tree_archive
from varsity.sandbox_rpc import RpcRequest, RpcResponse
from varsity.sandbox_worker import tree_fingerprint
from price_fixture import price_table

PLAN = {
    "files_touched": [{"path": "varsity/x.py", "change_kind": "modify"}],
    "acceptance_criteria": ["x works"],
    "scenarios": [{"given": "g", "when": "w", "then": "t"}],
    "approach": "smallest change",
}
# Typed reviewer verdicts (issue #295): neither prose review
# carries a verdict line at all -- the fields alone decide.
APPROVE: dict[str, Any] = {
    "review": "What this change does: x.\nLooks good. Ship.",
    "approved": True,
    "findings": [],
    "fault_target": "none",
}
REJECT: dict[str, Any] = {
    "review": "What this change does: x.\n1. **Bug**",
    "approved": False,
    "findings": ["1. **Bug**"],
    "fault_target": "build",
}
REJECT_PLAN: dict[str, Any] = {
    **REJECT,
    "findings": ["the plan misses a file"],
    "fault_target": "plan",
}


def fake_agent(output_type: Any, outputs: list[Any], calls: list[str], role: str, gate: SpendGate, prompts: list[tuple[str, str]] | None = None) -> Agent[Any, Any]:
    queue = deque(outputs)

    async def fake(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(role)
        if prompts is not None:
            text = "\n".join(
                str(getattr(part, "content", ""))
                for message in messages
                for part in getattr(message, "parts", [])
            )
            prompts.append((role, text))
        args = queue.popleft()
        if isinstance(args, BaseException):
            raise args
        if isinstance(args, str):
            return ModelResponse(
                parts=[TextPart(args)],
                usage=RequestUsage(input_tokens=1000, output_tokens=100),
                model_name="gpt-6.2-sol",
            )
        tool = info.output_tools[-1] if args is None else info.output_tools[0]
        if args is None:
            args = {"response": None}
        return ModelResponse(
            parts=[ToolCallPart(tool.name, args)],
            usage=RequestUsage(input_tokens=1000, output_tokens=100),
            model_name="gpt-6.2-sol",
        )

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> Any:
        # Issue #281: pipeline role runs are streamed, so the fake
        # needs the streaming shape too (canary's _scripted_model
        # pattern): replay the queued response as deltas -- text
        # in chunks, tool calls as DeltaToolCall parts the
        # framework assembles before executing.
        response = await fake(messages, info)
        for part in response.parts:
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                args = part.args if isinstance(part.args, str) else json.dumps(part.args)
                yield {0: DeltaToolCall(name=part.tool_name, json_args=args)}

    return Agent(
        FunctionModel(fake, stream_function=stream, model_name="gpt-6.2-sol"),
        deps_type=AdmissionDeps,
        output_type=output_type,
        capabilities=[gate.capability()],
    )


class FakeTransport:
    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        raise AssertionError("builder fake model must not call sandbox tools")


class FakeWorkspace:
    def __init__(self, root: Path, events: list[str]) -> None:
        self._root = root
        self.events = events
        self.head = "head1"
        self.tree = "tree1"
        self.tree_sequence: deque[str] = deque()
        self.changed = ["varsity/x.py"]
        self.branch_changed: list[str] = []
        self.sync_error: Exception | None = None

    @property
    def root(self) -> Path:
        return self._root

    async def prepare(self, admission: Admission) -> None:
        self.events.append("prepare")

    async def list_files(self) -> list[str]:
        return ["varsity/x.py", "ponytail.md"]

    async def apply_export(self, archive: bytes) -> list[str]:
        self.events.append("apply")
        return list(self.changed)

    async def commit(self, paths: Sequence[str], message: str) -> str:
        self.events.append(f"commit:{','.join(paths)}")
        self.head = f"head{len(self.events)}"
        self.tree = f"tree{len(self.events)}"
        return self.head

    async def sync_base(self, base_branch: str) -> str:
        self.events.append("sync")
        if self.sync_error is not None:
            raise self.sync_error
        return self.head

    async def branch_changed_paths(self, base_branch: str) -> list[str]:
        self.events.append("branch-changed")
        return list(self.branch_changed)

    async def push(self, branch: str) -> None:
        self.events.append("push")

    async def push_stall_evidence(self, branch: str, message: str) -> None:
        self.events.append(f"evidence:{branch}")

    async def diff(self, base_branch: str) -> str:
        self.events.append("diff")
        return "diff --git a/varsity/x.py b/varsity/x.py\n+small\n"

    async def head_sha(self) -> str:
        return self.head

    async def tree_sha(self) -> str:
        if self.tree_sequence:
            self.tree = self.tree_sequence.popleft()
        return self.tree

    async def materialize_candidate(self, dest: Path) -> None:
        # Fake committed tree = the fake root, minus .git.
        shutil.copytree(
            self._root, dest, ignore=shutil.ignore_patterns(".git")
        )

    async def close(self) -> None:
        self.events.append("workspace-close")


class FakeSandbox:
    def __init__(
        self, events: list[str], results: deque[SuiteResult], root: Path
    ) -> None:
        self.events = events
        self.results = results
        self.root = root
        self._backend = RemoteSandboxBackend(FakeTransport(), execution_id="fake")
        self.export_error: Exception | None = None

    @property
    def backend(self) -> RemoteSandboxBackend:
        return self._backend

    async def export_tree(self) -> bytes:
        self.events.append("export")
        if self.export_error is not None:
            raise self.export_error
        return b"archive"

    async def run_tests(self, command: Sequence[str], *, timeout: float) -> SuiteResult:
        self.events.append("test")
        result = self.results.popleft()
        if result.tested_fingerprint is None:
            # Measure the candidate root, as the real session
            # measures the materialized sandbox tree.
            from dataclasses import replace

            result = replace(
                result, tested_fingerprint=tree_fingerprint(self.root)
            )
        return result

    async def close(self) -> None:
        self.events.append("sandbox-close")


class FakeGitHub:
    """Simulated GitHub ship surface (issue #10).

    Defaults are the happy path: a write collaborator has
    approved the current head, CI is green, and arming merges.
    Tests move one knob at a time off that path.
    """

    def __init__(self, events: list[str], workspace: FakeWorkspace, *, existing_pr: bool = False) -> None:
        self.events = events
        self.workspace = workspace
        self.draft = False
        self.armed = False
        self.merged = False
        self.closed = False
        self.convert_error: Exception | None = None
        self.pr_head_ref = "crew/task-1"
        self.pr_base_ref = "main"
        self.pr = self._make_pr() if existing_pr else None
        self.merge_on_arm = True
        self.arm_error: Exception | None = None
        self.merge_calls: list[tuple[str, int, str]] = []
        # Side effects that landed before an arm response was lost.
        self.armed_on_arm_error = False
        self.merged_on_arm_error = False
        # Collaborator approval knobs.
        self.approver = "muse-code-agent"
        self.approver_permission = "write"
        self.review_state = "APPROVED"
        self.review_head: str | None = None  # None = current head
        self.reviews: list[Review] | None = None  # explicit override
        # Per-read review lists (approval arriving mid-poll).
        self.review_sequence: deque[list[Review]] = deque()
        # CI knobs: a deque of per-read check lists, else green.
        self.check_sequence: deque[list[CheckRun]] = deque()
        self.comments: list[Comment] = []
        self.posted_comments: list[tuple[int, str]] = []
        self.posted_comment_heads: list[str] = []
        self.checks: list[CheckRun] = [
            CheckRun(name="test", status="completed", conclusion="success")
        ]

    def _make_pr(self) -> PullRequest:
        return PullRequest.model_validate(
            {
                "number": 7,
                "title": "x",
                "state": "closed" if (self.merged or self.closed) else "open",
                "draft": self.draft,
                "merged": self.merged,
                "node_id": "PR_7",
                "html_url": "https://github.com/o/r/pull/7",
                "user": {"login": "agent-crew-varsity[bot]", "type": "Bot"},
                "head": {"ref": self.pr_head_ref, "sha": self.workspace.head},
                "base": {"ref": self.pr_base_ref, "sha": "base"},
                "mergeable": True,
                "mergeable_state": "clean",
                "auto_merge": {"merge_method": "MERGE"} if self.armed else None,
            }
        )

    async def get_issue(self, repo: str, number: int) -> Issue:
        return Issue(
            number=number,
            title="Fix x",
            body="Make x work",
            state="open",
            labels=["crew-task"],
            html_url="https://github.com/o/r/issues/1",
            updated_at=datetime.now(UTC),
        )

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]:
        return list(self.comments)

    async def create_issue_comment(
        self, repo: str, number: int, body: str
    ) -> Comment:
        self.events.append("verdict-comment")
        self.posted_comments.append((number, body))
        self.posted_comment_heads.append(self.workspace.head)
        return Comment.model_validate({"body": body})

    async def list_pull_requests_by_head(
        self, repo: str, head_branch: str
    ) -> list[PullRequest]:
        return [self.pr] if self.pr else []

    async def create_pull_request(
        self,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool = True,
    ) -> PullRequest:
        self.events.append("create-pr-draft" if draft else "create-pr-ready")
        self.draft = draft
        self.pr = self._make_pr()
        return self.pr

    async def read_pull_request(self, repo: str, number: int) -> PullRequest:
        assert self.pr is not None
        # Head moves with the fake workspace after commits; draft /
        # armed / merged reflect the simulated GitHub state.
        self.pr = self._make_pr()
        return self.pr

    async def mark_pull_request_ready(
        self, repo: str, number: int
    ) -> PullRequest:
        self.events.append("mark-ready")
        self.draft = False
        return await self.read_pull_request(repo, number)

    async def convert_pull_request_to_draft(
        self, repo: str, number: int
    ) -> PullRequest:
        self.events.append("convert-draft")
        if self.convert_error is not None:
            raise self.convert_error
        self.draft = True
        return await self.read_pull_request(repo, number)

    async def list_reviews(self, repo: str, number: int) -> list[Review]:
        self.events.append("list-reviews")
        if self.review_sequence:
            return self.review_sequence.popleft()
        if self.reviews is not None:
            return list(self.reviews)
        return [
            Review.model_validate(
                {
                    "id": 1,
                    "state": self.review_state,
                    "commit_id": self.review_head or self.workspace.head,
                    "user": {"login": self.approver, "type": "User"},
                }
            )
        ]

    async def collaborator_permission(self, repo: str, login: str) -> str:
        return self.approver_permission if login == self.approver else "none"

    async def list_check_runs(self, repo: str, sha: str) -> list[CheckRun]:
        self.events.append("checks")
        if self.check_sequence:
            return self.check_sequence.popleft()
        return list(self.checks)

    async def merge_pull_request(
        self, repo: str, number: int, *, head_sha: str
    ) -> MergeResult:
        self.events.append("direct-merge")
        self.merge_calls.append((repo, number, head_sha))
        assert head_sha == self.workspace.head
        self.merged = True
        return MergeResult(sha="merge-sha", merged=True)

    async def get_pull_request(self, repo: str, pr_number: int) -> PullRequestState:
        return PullRequestState(
            merged=self.merged,
            closed=self.closed and not self.merged,
            auto_merge_armed=self.armed,
            head_sha=self.workspace.head,
        )

    async def arm_auto_merge(self, repo: str, pr_number: int, head_sha: str) -> None:
        self.events.append("arm")
        if self.arm_error is not None:
            if self.armed_on_arm_error:
                self.armed = True
            if self.merged_on_arm_error:
                self.merged = True
            raise self.arm_error
        self.armed = True
        if self.merge_on_arm:
            self.merged = True

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None:
        self.armed = False

    async def installation_token(self) -> str:
        return "fake-token"

    # Pipeline and fence tests call only a subset of GitHubEffects.
    async def revoke_token(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def list_issues(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def add_labels(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def remove_label(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def close_issue(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def repository_dispatch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def get_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def branch_exists(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def close_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def delete_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")

    async def submit_review(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in pipeline test")


def make_pipeline(
    tmp_path: Path,
    *,
    plans: list[Any] | None = None,
    verdicts: list[Any] | None = None,
    tests: list[SuiteResult] | None = None,
    existing_pr: bool = False,
    gate: SpendGate | None = None,
    config: PipelineConfig | None = None,
    comments: list[Comment] | None = None,
    prompts: list[tuple[str, str]] | None = None,
    builds: list[Any] | None = None,
    changed: list[str] | None = None,
    audits: list[Any] | None = None,
    export_error: Exception | None = None,
) -> tuple[Pipeline, list[str], list[str], FakeWorkspace]:
    events: list[str] = []
    calls: list[str] = []
    gate = gate or SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    workspace = FakeWorkspace(tmp_path, events)
    if changed is not None:
        workspace.changed = changed
    github = FakeGitHub(events, workspace, existing_pr=existing_pr)
    github.comments = comments or []
    results = deque(tests or [SuiteResult(exit_code=0, output="ok")])
    agents = RoleAgents(
        planner=fake_agent(Plan, plans or [PLAN], calls, "planner", gate, prompts),
        builder=fake_agent(
            BuildReport,
            builds or [{"summary": "done. Skipped: nothing. Risk: low."}] * 4,
            calls,
            "builder",
            gate,
            prompts,
        ),
        reviewer=fake_agent(
            Verdict, verdicts or [APPROVE], calls, "reviewer", gate, prompts
        ),
        auditor=fake_agent(
            Prescription | None,
            audits
            or [
                {
                    "target": "implementation",
                    "rationale": "evidence",
                    "prescribed_change": "fix it",
                }
            ],
            calls,
            "auditor",
            gate,
        ),
    )

    async def workspace_factory(admission: Admission) -> FakeWorkspace:
        return workspace

    async def sandbox_factory(
        root: Path,
        admission: Admission,
        deadline: float,
        session_role: str = "builder",
    ) -> FakeSandbox:
        events.append("sandbox")
        events.append(f"sandbox-role:{session_role}")
        sandbox = FakeSandbox(events, results, root)
        sandbox.export_error = export_error
        return sandbox

    pipeline = Pipeline(
        github=cast(GitHubEffects, github),
        gate=gate,
        fence=KillFence(InMemoryFenceStore(), github),
        agents=agents,
        workspace_factory=workspace_factory,
        sandbox_factory=sandbox_factory,
        # Existing ship tests exercise the arming path; the
        # default-off switch has its own tests below.
        config=config or PipelineConfig(auto_merge_arming=True, ship_poll_seconds=0),
    )
    return pipeline, events, calls, workspace


ADMISSION = Admission(admission_id="adm-1", repo="o/r", issue_number=1)


async def test_pipeline_streams_each_configured_role(
    tmp_path: Path,
) -> None:
    pipeline, _events, calls, _workspace = make_pipeline(
        tmp_path,
        verdicts=[REJECT, REJECT],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    pipeline = replace(
        pipeline,
        agents=replace(
            pipeline.agents,
            streamed_roles=frozenset(
                {Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR}
            ),
        ),
    )

    outcome = await pipeline.run_task(ADMISSION)

    assert outcome.status is TaskStatus.STALLED
    assert calls == [
        "planner", "builder", "reviewer", "builder", "reviewer", "auditor"
    ]


async def test_outcome_records_phase_durations(tmp_path: Path) -> None:
    # Issue #325: phase timing rides the outcome record, keyed by
    # stage, instead of being dug out of traces after the fact.
    import time

    pipeline, _events, _calls, _ = make_pipeline(tmp_path)
    started = time.monotonic()
    outcome = await pipeline.run_task(ADMISSION)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    assert outcome.status is TaskStatus.MERGED
    assert {"plan", "build", "test_gate", "review"} <= set(
        outcome.phase_durations_ms
    )
    assert all(
        isinstance(value, int) and value >= 0
        for value in outcome.phase_durations_ms.values()
    )
    # Phases are sequential and disjoint: their sum cannot exceed
    # the run's wall clock (1s of slack for clock granularity).
    assert sum(outcome.phase_durations_ms.values()) <= elapsed_ms + 1000


async def test_pipeline_lines_carry_the_admission_id(
    tmp_path: Path,
) -> None:
    # Issue #326: run_task scopes the log correlation context, so
    # the run's stage lines are stamped admission=<id> by the
    # logsetup filter without threading the id through call sites.
    import io
    import logging

    from varsity.logsetup import _AdmissionStamp

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        logging.Formatter("%(name)s admission=%(admission_id)s %(message)s")
    )
    handler.addFilter(_AdmissionStamp())
    pipeline_logger = logging.getLogger("varsity.pipeline")
    old_level = pipeline_logger.level
    pipeline_logger.setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)
    try:
        pipeline, _events, _calls, _ = make_pipeline(tmp_path)
        outcome = await pipeline.run_task(ADMISSION)
    finally:
        logging.getLogger().removeHandler(handler)
        pipeline_logger.setLevel(old_level)
    assert outcome.status is TaskStatus.MERGED
    stage_lines = [
        line for line in stream.getvalue().splitlines() if "stage=" in line
    ]
    assert stage_lines
    # The formatter's admission field specifically, not the whole
    # line: the stage message itself names admission=adm-1, so a
    # substring check would pass even with the stamp broken.
    assert all(
        line.split(" ", 2)[1] == "admission=adm-1" for line in stage_lines
    )


async def test_happy_path_ships_after_sync_test_review(tmp_path: Path) -> None:
    pipeline, events, calls, _ = make_pipeline(tmp_path)
    outcome = await pipeline.run_task(ADMISSION)
    # Approval verified + CI green + fence arm + verified merge.
    assert outcome.status is TaskStatus.MERGED
    assert outcome.pr_number == 7
    assert outcome.tested_tree_sha == outcome.tree_sha
    assert outcome.tested_fingerprint == tree_fingerprint(tmp_path)
    assert set(outcome.cost_by_role) == {"planner", "builder", "reviewer"}
    assert outcome.total_cost_usd > Decimal(0)
    # Issue #10 ordering: test gate before push, draft PR before
    # review, mark-ready only after the verdict. Issue #302: the
    # arm follows mark-ready immediately; approval and CI are
    # GitHub's to converge afterwards, never polled before it.
    assert [event for event in events if event.startswith("sandbox-role:")] == [
        "sandbox-role:builder",
        "sandbox-role:gate",
    ]
    assert events.index("sync") < events.index("test")
    assert events.index("test") < events.index("push")
    assert events.index("push") < events.index("create-pr-draft")
    assert events.index("create-pr-draft") < events.index("diff")
    assert events.index("diff") < events.index("mark-ready")
    assert events.index("mark-ready") < events.index("arm")
    assert "checks" not in events
    assert "create-pr-ready" not in events
    assert calls == ["planner", "builder", "reviewer"]


# -- issue #297: branch sync before the builder session -----------------------


async def test_sync_before_builder_session_scope_gate_passes(
    tmp_path: Path,
) -> None:
    # Resume shape from #293: the branch is behind a main that
    # changed files outside the plan's scope. The pipeline syncs
    # first (the fake workspace's sync step stands in for that
    # merge), so the builder export the scope gate measures
    # contains only the planned file the builder edited.
    pipeline, events, calls, _ = make_pipeline(
        tmp_path, changed=["varsity/x.py"]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert events.index("sync") < events.index("sandbox")
    assert events.index("sync") < events.index("apply")
    assert "reviewer" in calls


async def test_sync_conflict_stalls_naming_conflict_before_builder(
    tmp_path: Path,
) -> None:
    pipeline, events, calls, workspace = make_pipeline(tmp_path)
    workspace.sync_error = SyncConflict(["varsity/x.py"])
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "sync conflict in: varsity/x.py" in outcome.stall_reason
    assert "builder" not in calls
    assert "sandbox" not in events


async def test_resume_branch_already_carries_planned_diff_proceeds(
    tmp_path: Path,
) -> None:
    # Empty builder session delta, but the branch already carries
    # the planned diff from the interrupted earlier run: the run
    # hands off to the test gate / review instead of stalling
    # "builder made no changes", and commits nothing new.
    pipeline, events, calls, workspace = make_pipeline(tmp_path, changed=[])
    workspace.branch_changed = ["varsity/x.py"]
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert outcome.stall_reason is None
    assert "reviewer" in calls
    assert not any(event.startswith("commit:") for event in events)
    assert events.index("branch-changed") < events.index("test")


async def test_empty_delta_with_out_of_scope_branch_diff_still_stalls(
    tmp_path: Path,
) -> None:
    pipeline, _, calls, workspace = make_pipeline(tmp_path, changed=[])
    workspace.branch_changed = ["varsity/other.py"]
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason == "builder made no changes"
    assert "reviewer" not in calls


def test_format_issue_comments_uncapped() -> None:
    comments = [
        Comment.model_validate(
            {
                "body": f"note {i} " + "x" * 5000,
                "user": {"login": f"user{i}"},
                "created_at": "2026-12-15T10:00:00Z",
            }
        )
        for i in range(25)
    ]
    text = _format_issue_comments(comments)
    assert "Issue comments (25;" in text
    assert "user0 @ 2026-12-15T10:00:00+00:00" in text
    assert "user24 @ 2026-12-15T10:00:00+00:00" in text
    assert "note 4 " + "x" * 5000 in text
    assert "omitted" not in text
    assert "truncated" not in text
    assert _format_issue_comments([]) == ""


async def test_planner_sees_issue_comments_builder_does_not(
    tmp_path: Path,
) -> None:
    prompts: list[tuple[str, str]] = []
    comments = [
        Comment.model_validate(
            {
                "body": "Auditor prescription: use sys.executable in tests",
                "user": {"login": "agent-crew-varsity[bot]"},
                "created_at": "2026-12-15T08:00:00Z",
            }
        )
    ]
    pipeline, _, _, _ = make_pipeline(
        tmp_path, comments=comments, prompts=prompts
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    planner_prompt = next(t for role, t in prompts if role == "planner")
    builder_prompt = next(t for role, t in prompts if role == "builder")
    assert "Auditor prescription: use sys.executable" in planner_prompt
    assert "agent-crew-varsity[bot] @" in planner_prompt
    assert "Auditor prescription" not in builder_prompt


async def test_rejected_review_routes_build_on_fault_target_field(
    tmp_path: Path,
) -> None:
    # Issue #295: routing is the verdict's fault_target field.
    # fault_target=build repairs with the builder only -- the
    # planner is not re-run.
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        verdicts=[REJECT, APPROVE],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["planner", "builder", "reviewer", "builder", "reviewer"]


async def test_rejected_review_with_plan_fault_replans(
    tmp_path: Path,
) -> None:
    # Issue #295: fault_target=plan routes the next cycle back
    # through the planner (carrying the findings), then rebuilds.
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        plans=[PLAN, PLAN],
        verdicts=[REJECT_PLAN, APPROVE],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == [
        "planner", "builder", "reviewer", "planner", "builder", "reviewer",
    ]


async def test_prose_without_verdict_line_ships_or_faults_on_fields(
    tmp_path: Path,
) -> None:
    # Issue #295: no verdict line exists in either prose review
    # (APPROVE / REJECT carry none); approved=True ships and
    # approved=False faults purely on the typed fields.
    assert "Verdict:" not in APPROVE["review"]
    assert "Verdict:" not in REJECT["review"]
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        verdicts=[REJECT, APPROVE],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["planner", "builder", "reviewer", "builder", "reviewer"]


def test_verdict_validator_rejects_inconsistent_route() -> None:
    # Issue #295: approved routes nowhere; rejected must route.
    with pytest.raises(ValidationError):
        Verdict(review="x", approved=True, fault_target=FaultTarget.PLAN)
    with pytest.raises(ValidationError):
        Verdict(review="x", approved=True, fault_target=FaultTarget.BUILD)
    with pytest.raises(ValidationError):
        Verdict(review="x", approved=False, fault_target=FaultTarget.NONE)
    with pytest.raises(ValidationError):
        Verdict(review="x", approved=False)
    with pytest.raises(ValidationError):
        Verdict(review="x", approved=True, findings=["fix x first"])
    with pytest.raises(ValidationError):
        Verdict(review="x", approved=False, fault_target=FaultTarget.BUILD)
    assert Verdict(review="x", approved=True).fault_target is FaultTarget.NONE
    assert (
        Verdict(
            review="x",
            approved=False,
            findings=["fix x first"],
            fault_target=FaultTarget.PLAN,
        ).fault_target
        is FaultTarget.PLAN
    )


async def test_verdict_findings_logged_and_posted_to_pr(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    long_finding = (
        "wrong scope (`varsity/pipeline.py:L1042-1048`) "
        + "detail " * 200
        + "GITHUB_TOKEN=sekrit"
    )
    pipeline, _, _, _ = make_pipeline(
        tmp_path,
        plans=[PLAN, PLAN],
        verdicts=[
            {
                "review": f"What this change does: x.\n{long_finding}",
                "approved": False,
                "findings": [long_finding],
                "fault_target": "build",
            },
            APPROVE,
        ],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    with caplog.at_level(logging.INFO):
        outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    github = _fake_github(pipeline)
    # Plan on issue #1 in cycle 1 only (a build-fault repair does
    # not re-plan), verdict on PR #7 each cycle.
    assert [number for number, _ in github.posted_comments] == [1, 7, 7]
    plan1, rejected, approved = (
        body for _, body in github.posted_comments
    )
    assert "Crew plan — cycle 1" in plan1
    assert "modify: varsity/x.py" in plan1
    assert "Given g" in plan1 and "x works" in plan1
    assert "cycle 1" in rejected and "approved: false" in rejected
    assert "fault_target: build" in rejected
    assert "varsity/pipeline.py:L1042-1048" in rejected
    assert f"head: `{github.posted_comment_heads[1]}`" in rejected
    assert "detail " * 200 in rejected  # full finding, not truncated
    assert "cycle 2" in approved and "approved: true" in approved
    assert f"head: `{outcome.head_sha}`" in approved
    assert f"head: `{github.posted_comment_heads[2]}`" in approved
    # The approved comment carries the prose review from the
    # `review` field, unparsed (it has no verdict line).
    assert "What this change does: x.\nLooks good. Ship." in approved
    for text in (caplog.text, rejected):
        assert "sekrit" not in text
        assert "GITHUB_TOKEN=[redacted]" in text
    assert "detail " * 200 in caplog.text
    # Stage visibility: plan, test output, ship PR link in logs.
    assert "Approach: smallest change" in caplog.text
    assert "output=" in caplog.text
    assert "pr=https://github.com/o/r/pull/7" in caplog.text


async def test_build_fault_reroutes_to_builder_only(tmp_path: Path) -> None:
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        verdicts=[REJECT, APPROVE],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["planner", "builder", "reviewer", "builder", "reviewer"]


async def test_second_stall_stops_and_audits(tmp_path: Path) -> None:
    reject = REJECT
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        verdicts=[reject, reject],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None and "second stall" in outcome.stall_reason
    assert outcome.prescription is not None
    assert calls[-1] == "auditor"
    assert calls.count("builder") == 2


async def test_pipeline_uses_configured_repo_test_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []
    original = FakeSandbox.run_tests

    async def capture(
        sandbox: FakeSandbox, command: Sequence[str], *, timeout: float
    ) -> SuiteResult:
        commands.append(tuple(command))
        return await original(sandbox, command, timeout=timeout)

    monkeypatch.setattr(FakeSandbox, "run_tests", capture)
    repo_config = RepoConfig(
        test_command=("uv", "run", "pytest", "-q", "tests/other"),
        sandbox_app="ca-other-sandbox",
    )
    pipeline, _, _, _ = make_pipeline(
        tmp_path,
        config=PipelineConfig(
            test_command=repo_config.test_command,
            sandbox_app=repo_config.sandbox_app,
            auto_merge_arming=True,
            ship_poll_seconds=0,
        ),
    )
    await pipeline.run_task(ADMISSION.model_copy(update={"repo_config": repo_config}))
    assert commands == [repo_config.test_command]


async def test_test_gate_failure_repairs_then_passes(tmp_path: Path) -> None:
    pipeline, events, calls, _ = make_pipeline(
        tmp_path, tests=[SuiteResult(1, "boom"), SuiteResult(0, "ok")]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["planner", "builder", "builder", "reviewer"]
    assert events.count("test") == 2


async def test_reviewer_sees_successful_test_gate_result_for_tested_tree(
    tmp_path: Path,
) -> None:
    prompts: list[tuple[str, str]] = []
    pipeline, _, _, _ = make_pipeline(
        tmp_path,
        tests=[SuiteResult(0, "=== 831 passed, 15 skipped in 1.23s ===")],
        prompts=prompts,
    )

    outcome = await pipeline.run_task(ADMISSION)

    assert outcome.status is TaskStatus.MERGED
    assert outcome.tested_tree_sha is not None
    reviewer_prompt = next(text for role, text in prompts if role == "reviewer")
    assert (
        f"Tested tree: {outcome.tested_tree_sha}\n"
        f"Test gate: exit 0 on tree {outcome.tested_tree_sha} — "
        "831 passed, 15 skipped\n"
    ) in reviewer_prompt


async def test_budget_refuses_before_any_model_call(tmp_path: Path) -> None:
    store = InMemorySpendStore()
    await store.add_many(
        [SpendEntry(key="total|total|*|total", usd=Decimal("190"), requests=1)]
    )
    gate = SpendGate(store, price_table(), task_cap_usd=Decimal("3"))
    pipeline, _, calls, _ = make_pipeline(tmp_path, gate=gate)
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.REFUSED
    assert calls == []


async def test_verify_only_skips_planner_and_builder(tmp_path: Path) -> None:
    pipeline, _, calls, _ = make_pipeline(tmp_path, existing_pr=True)
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["reviewer"]


async def test_adopted_ready_pr_converted_and_verified_draft_before_push(
    tmp_path: Path,
) -> None:
    # FakeGitHub defaults to a ready (non-draft) PR; the adopted-PR
    # push gate (#274 part 2) must convert it and verify draft
    # (its re-read feeds _ensure_pr / review) before the push.
    pipeline, events, calls, _ = make_pipeline(tmp_path, existing_pr=True)
    assert _fake_github(pipeline).draft is False
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["reviewer"]
    assert events.index("convert-draft") < events.index("push")


async def test_adopted_armed_pr_stalls_with_no_push(tmp_path: Path) -> None:
    pipeline, events, _, _ = make_pipeline(tmp_path, existing_pr=True)
    _fake_github(pipeline).armed = True
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "auto-merge armed" in outcome.stall_reason
    # FakeWorkspace.push records "push" in events; the gate
    # stalled before it, so the only push is stall evidence.
    assert "push" not in events


@pytest.mark.parametrize("state", ["merged", "closed"])
async def test_adopted_merged_or_closed_pr_stalls_with_no_push(
    tmp_path: Path, state: str
) -> None:
    pipeline, events, _, _ = make_pipeline(tmp_path, existing_pr=True)
    github = _fake_github(pipeline)
    if state == "merged":
        github.merged = True
    else:
        github.closed = True
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert state in outcome.stall_reason
    assert "push" not in events


async def test_adopted_pr_convert_failure_stalls_with_no_push(
    tmp_path: Path,
) -> None:
    pipeline, events, _, _ = make_pipeline(tmp_path, existing_pr=True)
    _fake_github(pipeline).convert_error = RuntimeError("convert refused")
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "could not be converted to draft" in outcome.stall_reason
    assert "push" not in events


async def test_adopted_pr_wrong_head_branch_stalls_with_no_push(
    tmp_path: Path,
) -> None:
    pipeline, events, _, _ = make_pipeline(tmp_path, existing_pr=True)
    _fake_github(pipeline).pr_head_ref = "crew/other"
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert "push" not in events


async def test_fresh_pr_path_has_no_adopted_gate(tmp_path: Path) -> None:
    # No PR at admission: nothing adopted, so no gate convert/read
    # precedes the push; the run creates its draft PR as before.
    pipeline, events, _, _ = make_pipeline(tmp_path)
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert "convert-draft" not in events
    assert events.index("push") < events.index("create-pr-draft")


async def test_protected_plan_refused_before_builder(tmp_path: Path) -> None:
    bad = dict(PLAN, files_touched=[{"path": ".github/workflows/ci.yml", "change_kind": "modify"}])
    pipeline, _, calls, _ = make_pipeline(tmp_path, plans=[bad])
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None and "protected" in outcome.stall_reason
    assert "builder" not in calls


async def test_tested_tree_gate_refuses_changed_tree(tmp_path: Path) -> None:
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    # tree_sha calls: after sync, review prompt state already stored;
    # ship reads a different tree than the tested one.
    workspace.tree_sequence = deque(["tree-tested", "tree-other"])
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None and "tested-tree" in outcome.stall_reason
    assert "arm" not in events


async def test_test_gate_refuses_unmeasured_or_diverged_tree(
    tmp_path: Path,
) -> None:
    # Sandbox materialized a different tree than the candidate
    # (e.g. archive filtering dropped a tracked .env):
    # proof is refused, never asserted from the local tree SHA.
    pipeline, events, calls, _ = make_pipeline(
        tmp_path,
        tests=[SuiteResult(0, "ok", tested_fingerprint="0" * 64)],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "tested-tree gate" in outcome.stall_reason
    assert "fingerprint" in outcome.stall_reason
    assert outcome.tested_tree_sha is None
    assert outcome.tested_fingerprint is None
    assert "arm" not in events
    assert "reviewer" not in calls


def test_ponytail_vendored_and_in_role_instructions() -> None:

    root = Path(__file__).resolve().parents[1]
    raw = (root / "ponytail.md").read_bytes()
    # Byte-identical to agent-crew's ponytail.md; drift fails here.
    assert hashlib.sha256(raw).hexdigest() == (
        "11cf34e099b4940733cacc0fdbf36b4b6a784ff2f1c43e5dca23f597258e1c87"
    )
    text = raw.decode()
    assert load_ponytail_text() == text  # runtime load, identity by construction

    gate = SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    from pydantic_ai.models.test import TestModel

    from pydantic_ai.models import Model

    models: dict[Role, Model] = {
        role: TestModel(call_tools=[]) for role in Role if role is not Role.DIAGNOSIS
    }
    agents = build_role_agents(
        gate, AgentConfig(foundry_endpoint="https://example.invalid"), models=models
    )
    from typing import cast

    builder_instructions = cast(str, agents.builder._instructions[0].instruction)  # noqa: SLF001
    reviewer_instructions = cast(str, agents.reviewer._instructions[0].instruction)  # noqa: SLF001
    planner_instructions = cast(str, agents.planner._instructions[0].instruction)  # noqa: SLF001
    auditor_instructions = cast(str, agents.auditor._instructions[0].instruction)  # noqa: SLF001
    review_raw = (root / "ponytail-review.md").read_bytes()
    # Upstream ponytail-review body, frontmatter stripped; drift fails.
    assert hashlib.sha256(review_raw).hexdigest() == (
        "d422c19fce253dc4f2c19270b9c0c12bf72c2229c6261285db3108d6ee1bf1c2"
    )
    review_text = review_raw.decode()
    assert load_ponytail_review_text() == review_text
    assert review_text in reviewer_instructions
    assert "curl -s localhost:8080/tools" in builder_instructions
    assert (
        "Batch independent tool calls in one response: several file reads, "
        "searches, or checks together, not one per response. One needed call "
        "goes alone. Never skip a needed call."
    ) in builder_instructions
    # Verbatim in every role, not substance, not a reference.
    assert text in builder_instructions
    assert text in planner_instructions
    assert text in auditor_instructions


def test_protected_paths_at_any_depth() -> None:

    for path in [
        ".env",
        "sub/.env",
        "sub/.env.local",
        ".env.example/.env",
        "secrets/.env.example",
        ".git/config",
        "sub/.git/config",
        "a/secrets/key.txt",
        ".github/workflows/ci.yml",
        ".github/workflows",
        "sub/.github/workflows",
        "sub/.github/workflows/ci.yml",
        "sub/.envrc",
        "x/y.pem",
        "x/y.key",
        ".secrets/token",
        "sub/.secrets/token",
    ]:
        assert is_protected_path(path), path
    for path in [
        "varsity/pipeline.py",
        "docs/env.md",
        "src/environment.py",
        # .env.example is config, not secret (issue #75, owner
        # directive Dec 16): plan/commit/import may change it.
        ".env.example",
        "sub/.env.example",
    ]:
        assert not is_protected_path(path), path


def _git_checkout(tmp_path: Path) -> tuple[LocalGitWorkspace, Path]:
    """Real git checkout + a builder copy of its tracked tree."""
    root = tmp_path / "checkout"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")
    (root / ".github" / "workflows" / "images.yml").write_text("name: images\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hi')\n")
    # Tracked non-secret template (issue #75): travels in archives
    # like a workflow file, protected against change/deletion.
    (root / ".env.example").write_text("KEY=placeholder\n")
    # Tracked but archive-excluded: absence from an export must not
    # read as a deletion (exporter/importer symmetry, issue #6).
    (root / ".npmrc").write_text("registry=https://example.invalid\n")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "app.pyc").write_bytes(b"bytecode")
    # Generated dirs from other toolchains (cargo target,
    # node_modules, dist): same archive-excluded treatment, or a
    # Rust/JS builder tree blows the export message cap
    # (drone-swarm#3 stall, Dec 25 2026).
    for generated in ["target", "node_modules", "dist"]:
        (root / generated).mkdir()
        (root / generated / "artifact.bin").write_bytes(b"generated")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A", "-f"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "init",
        ],
        cwd=root,
        check=True,
    )
    builder = tmp_path / "builder"
    shutil.copytree(root, builder, ignore=shutil.ignore_patterns(".git"))

    async def no_token() -> str:
        raise AssertionError("apply_export must not need a token")

    return LocalGitWorkspace(root, token_provider=no_token), builder


async def test_apply_export_accepts_unchanged_workflows(tmp_path: Path) -> None:
    workspace, builder = _git_checkout(tmp_path)
    (builder / "src" / "app.py").write_text("print('changed')\n")
    for generated in ["target", "node_modules", "dist"]:
        (builder / generated / "artifact.bin").write_bytes(b"rebuilt")
    # The real exporter carries unchanged .github/workflows/* back
    # and drops .npmrc/__pycache__/target/node_modules/dist; import
    # must accept the former and preserve the latter untouched.
    changed = await workspace.apply_export(export_tree_archive(builder))
    assert changed == ["src/app.py"]
    # Unchanged .env.example travelled back and was accepted (#75).
    assert (workspace.root / ".env.example").read_text() == "KEY=placeholder\n"
    assert (workspace.root / ".npmrc").exists()
    assert (workspace.root / "__pycache__" / "app.pyc").exists()
    for generated in ["target", "node_modules", "dist"]:
        assert (
            workspace.root / generated / "artifact.bin"
        ).read_bytes() == b"generated"
    assert (
        workspace.root / ".github" / "workflows" / "ci.yml"
    ).read_text() == "name: ci\n"


async def test_apply_export_rejects_changed_workflow_unmutated(
    tmp_path: Path,
) -> None:
    workspace, builder = _git_checkout(tmp_path)
    (builder / ".github" / "workflows" / "ci.yml").write_text("name: pwned\n")
    (builder / "src" / "app.py").write_text("print('changed')\n")
    with pytest.raises(PipelineStall, match="protected"):
        await workspace.apply_export(export_tree_archive(builder))
    # Validation precedes mutation: the innocent file is untouched.
    assert (workspace.root / "src" / "app.py").read_text() == "print('hi')\n"
    assert (
        workspace.root / ".github" / "workflows" / "ci.yml"
    ).read_text() == "name: ci\n"


async def test_apply_export_rejects_deleted_workflow(tmp_path: Path) -> None:
    workspace, builder = _git_checkout(tmp_path)
    (builder / ".github" / "workflows" / "ci.yml").unlink()
    with pytest.raises(PipelineStall, match="protected"):
        await workspace.apply_export(export_tree_archive(builder))
    assert (workspace.root / ".github" / "workflows" / "ci.yml").exists()


async def test_apply_export_accepts_changed_env_example(
    tmp_path: Path,
) -> None:
    # .env.example is config, not secret: a builder change imports
    # like any config file.
    workspace, builder = _git_checkout(tmp_path)
    (builder / ".env.example").write_text("KEY=changed\n")
    (builder / "src" / "app.py").write_text("print('changed')\n")
    await workspace.apply_export(export_tree_archive(builder))
    assert (workspace.root / "src" / "app.py").read_text() == "print('changed')\n"
    assert (workspace.root / ".env.example").read_text() == "KEY=changed\n"


async def test_apply_export_accepts_deleted_env_example(
    tmp_path: Path,
) -> None:
    workspace, builder = _git_checkout(tmp_path)
    (builder / ".env.example").unlink()
    await workspace.apply_export(export_tree_archive(builder))
    assert not (workspace.root / ".env.example").exists()


async def test_apply_export_accepts_created_env_example(
    tmp_path: Path,
) -> None:
    workspace, builder = _git_checkout(tmp_path)
    (builder / "src" / ".env.example").write_text("KEY=new\n")
    await workspace.apply_export(export_tree_archive(builder))
    assert (workspace.root / "src" / ".env.example").read_text() == "KEY=new\n"


def test_admission_refuses_base_or_protected_task_branch() -> None:

    for branch in ["main", "master", "HEAD"]:
        with pytest.raises(ValidationError):
            Admission(
                admission_id="a",
                repo="o/r",
                issue_number=1,
                task_branch=branch,
            )
    with pytest.raises(ValidationError):
        Admission(
            admission_id="a",
            repo="o/r",
            issue_number=1,
            base_branch="develop",
            task_branch="develop",
        )
    for branch in ["-x", "a..b", "a b", "a:b", "a~b", ".hidden", "x.lock"]:
        with pytest.raises(ValidationError):
            Admission(
                admission_id="a",
                repo="o/r",
                issue_number=1,
                task_branch=branch,
            )


async def test_arming_default_off_ships_ready_without_arming(
    tmp_path: Path,
) -> None:
    pipeline, events, _, _ = make_pipeline(
        tmp_path, config=PipelineConfig.from_env({})
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.READY
    assert outcome.pr_number == 7
    assert "arm" not in events
    # Deliberate handoff: draft until the verdict, then ready
    # for collaborator approval / manual merge.
    assert events.index("create-pr-draft") < events.index("mark-ready")
    assert any("awaiting collaborator" in f for f in outcome.findings)
    assert any("manual merge" in f for f in outcome.findings)


async def test_arming_garbage_value_does_not_arm(tmp_path: Path) -> None:
    pipeline, events, _, _ = make_pipeline(
        tmp_path,
        config=PipelineConfig.from_env({"VARSITY_AUTO_MERGE_ARMING": "yes"}),
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.READY
    assert "arm" not in events


async def test_arming_explicit_on_arms(tmp_path: Path) -> None:
    pipeline, events, _, _ = make_pipeline(
        tmp_path,
        config=PipelineConfig.from_env({"VARSITY_AUTO_MERGE_ARMING": "on"}),
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert "arm" in events


async def test_git_env_strips_inherited_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #20: inherited COUNT/VALUE without KEY is malformed
    # config (exit 128); every GIT_CONFIG_* must be dropped.
    workspace, _builder = _git_checkout(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "foo")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "bar")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/nonexistent/globalconfig")
    result = await workspace._git("status", "--porcelain")
    assert result.returncode == 0


def _past_deadline_gate() -> SpendGate:
    return SpendGate(
        InMemorySpendStore(),
        price_table(),
        deadline=datetime.now(UTC) - timedelta(seconds=1),
        task_cap_usd=Decimal("3"),
    )


async def test_test_gate_refuses_past_hard_deadline(tmp_path: Path) -> None:
    # Issue #19: admitted before cutoff, clock crosses it before
    # the test gate — suite must not run.
    pipeline, events, _, workspace = make_pipeline(
        tmp_path, gate=_past_deadline_gate()
    )
    with pytest.raises(AdmissionsBlockedError, match="past deadline"):
        await pipeline._test_gate(_State(admission=ADMISSION), workspace)
    assert "sandbox" not in events
    assert "test" not in events


async def test_ship_refuses_to_arm_past_hard_deadline(
    tmp_path: Path,
) -> None:
    # Issue #19: review finishes after cutoff — ship must not arm.
    pipeline, events, _, workspace = make_pipeline(
        tmp_path, gate=_past_deadline_gate()
    )
    github = pipeline.github
    assert isinstance(github, FakeGitHub)
    github.draft = True
    github.pr = github._make_pr()
    state = _State(
        admission=ADMISSION,
        pr=github.pr,
        head_sha=workspace.head,
        tree_sha=workspace.tree,
        tested_tree_sha=workspace.tree,
        tested_fingerprint=tree_fingerprint(tmp_path),
    )
    with pytest.raises(AdmissionsBlockedError, match="past deadline"):
        await pipeline._ship(state, workspace)
    assert "arm" not in events
    assert "mark-ready" not in events
    assert "list-reviews" not in events
    assert "checks" not in events
    assert not github.armed


async def test_ship_past_deadline_arming_off_settles_verified_draft(
    tmp_path: Path,
) -> None:
    # Part 3 of #274: with arming off, the hard deadline passing
    # before mark-ready leaves the PR as-is (still draft) -- that
    # is a verified draft, not a PR ready at the reviewed head.
    pipeline, events, _, workspace = make_pipeline(
        tmp_path,
        gate=_past_deadline_gate(),
        config=PipelineConfig(auto_merge_arming=False, ship_poll_seconds=0),
    )
    github = pipeline.github
    assert isinstance(github, FakeGitHub)
    github.draft = True
    github.pr = github._make_pr()
    state = _State(
        admission=ADMISSION,
        pr=github.pr,
        head_sha=workspace.head,
        tree_sha=workspace.tree,
        tested_tree_sha=workspace.tree,
        tested_fingerprint=tree_fingerprint(tmp_path),
    )
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.VERIFIED_DRAFT
    assert "mark-ready" not in events
    assert "arm" not in events
    assert any("hard deadline passed" in f for f in outcome.findings)


# -- issue #10: shipping completion -------------------------------------------


def _fake_github(pipeline: Pipeline) -> FakeGitHub:
    github = pipeline.github
    assert isinstance(github, FakeGitHub)
    return github


async def test_no_push_or_pr_before_test_gate_passes(tmp_path: Path) -> None:
    pipeline, events, calls, _ = make_pipeline(
        tmp_path,
        tests=[SuiteResult(1, "boom"), SuiteResult(1, "boom again")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.pr_number is None
    assert "push" not in events
    assert "create-pr-draft" not in events
    assert "create-pr-ready" not in events
    assert calls.count("builder") == 2


def _bound_spent_ship(pipeline: Pipeline) -> Pipeline:
    from dataclasses import replace

    return replace(
        pipeline,
        config=PipelineConfig(auto_merge_arming=True, ship_poll_seconds=0.05),
    )


async def test_arm_precedes_approval_and_ci_polling(
    tmp_path: Path,
) -> None:
    # Issue #302's check: with arming on and an approving
    # verdict, ship arms before any approval/checks polling, at
    # a head whose collaborator approval is still outstanding
    # (no reviews at all here). The armed PR sits under the
    # guard watch; with no merge landing, the spent bound
    # settles ARMED.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.reviews = []
    github.draft = True
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    state.deadline -= 59 * 60 - 0.2  # watch bound nearly spent
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.ARMED
    assert events.index("mark-ready") < events.index("arm")
    assert events.index("arm") < events.index("list-reviews")
    assert "checks" not in events
    assert "direct-merge" not in events


@pytest.mark.parametrize(
    ("knob", "value"),
    [
        ("review_head", "superseded-head"),
        ("approver_permission", "read"),
    ],
)
async def test_unusable_approval_still_arms(
    tmp_path: Path, knob: str, value: str
) -> None:
    # Pre-#302 a stale-head or under-privileged approval blocked
    # the arm. The arm no longer waits for a usable approval --
    # GitHub weighs approvals at merge time -- so ship arms and
    # the guard watch settles ARMED at the bound.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    setattr(github, knob, value)
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    state.deadline -= 59 * 60 - 0.2  # watch bound nearly spent
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.ARMED
    assert "arm" in events
    assert "direct-merge" not in events


async def test_changes_requested_after_arm_disarms(
    tmp_path: Path,
) -> None:
    # The guard (issue #302): a write collaborator's
    # changes-requested on an armed PR disarms it through the
    # fence and settles READY -- that head must not merge.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.review_state = "CHANGES_REQUESTED"
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.READY
    assert "arm" in events
    assert not github.armed
    assert outcome.fence_state == "disarmed_verified"
    assert any("requested changes" in f for f in outcome.findings)


async def test_changes_requested_arriving_mid_watch_disarms(
    tmp_path: Path,
) -> None:
    # First guard poll: no decisive review yet. Second: a write
    # collaborator requests changes -- the guard disarms the PR
    # through the fence and settles READY.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    requested = [
        Review.model_validate(
            {
                "id": 2,
                "state": "CHANGES_REQUESTED",
                "commit_id": github.workspace.head,
                "user": {"login": github.approver, "type": "User"},
            }
        )
    ]
    github.review_sequence = deque([[], requested])
    state = _ship_state(tmp_path, github, workspace)
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.READY
    assert "arm" in events
    assert not github.armed
    assert outcome.fence_state == "disarmed_verified"


@pytest.mark.parametrize(
    "checks",
    [
        [CheckRun(name="test", status="queued", conclusion=None)],
        [CheckRun(name="build", status="completed", conclusion="failure")],
    ],
)
async def test_arm_ignores_ci_state(
    tmp_path: Path, checks: list[CheckRun]
) -> None:
    # Pre-#302 ship polled CI before arming and bounced red CI
    # back to the builder as repair findings. The arm now lands
    # first and ship never reads CI: GitHub holds the merge
    # until checks clear, and the guard watch settles ARMED.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.checks = checks
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    state.deadline -= 59 * 60 - 0.2  # watch bound nearly spent
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.ARMED
    assert "arm" in events
    assert "checks" not in events
    assert "convert-draft" not in events


async def test_arm_failure_stalls_without_direct_merge(
    tmp_path: Path,
) -> None:
    # Part 1 of issue #274: an arm failure outside the fence
    # never falls back to a direct merge. The PR reads neither
    # merged nor armed, so ship stalls naming the arm failure
    # and that no direct merge was attempted.
    pipeline, events, _, _ = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.arm_error = RuntimeError("Pull request is in clean status")
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "arm auto-merge failed" in outcome.stall_reason
    assert "Pull request is in clean status" in outcome.stall_reason
    assert "no direct merge was attempted" in outcome.stall_reason
    assert "arm" in events
    assert "direct-merge" not in events
    assert github.merge_calls == []


async def test_arm_failure_merged_on_read_returns_merged(
    tmp_path: Path,
) -> None:
    # The arm response was lost but the merge landed: the PR
    # reads merged, so ship returns MERGED without merging.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.arm_error = RuntimeError("arm response lost")
    github.merged_on_arm_error = True
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.MERGED
    assert "direct-merge" not in events
    assert github.merge_calls == []


async def test_arm_failure_armed_on_read_watches_armed(
    tmp_path: Path,
) -> None:
    # The arm response was lost but the arm landed: the PR
    # reads armed, so ship watches it (bound spent -> ARMED)
    # without merging.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.arm_error = RuntimeError("arm response lost")
    github.armed_on_arm_error = True
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    state.deadline -= 59 * 60 - 0.2  # watch bound nearly spent
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.ARMED
    assert "direct-merge" not in events
    assert github.merge_calls == []


def _ship_state(
    tmp_path: Path, github: FakeGitHub, workspace: FakeWorkspace
) -> _State:
    github.pr = github._make_pr()
    return _State(
        admission=ADMISSION,
        pr=github.pr,
        head_sha=workspace.head,
        tree_sha=workspace.tree,
        tested_tree_sha=workspace.tree,
        tested_fingerprint=tree_fingerprint(tmp_path),
    )


async def test_ci_pending_past_watch_bound_settles_armed(
    tmp_path: Path,
) -> None:
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.checks = [
        CheckRun(name="test", status="queued", conclusion=None)
    ]
    github.merge_on_arm = False
    from dataclasses import replace

    pipeline = replace(
        pipeline,
        config=PipelineConfig(auto_merge_arming=True, ship_poll_seconds=0.05),
    )
    state = _ship_state(tmp_path, github, workspace)
    state.deadline -= 59 * 60 - 0.2  # watch bound nearly spent
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.ARMED
    assert "arm" in events
    assert any("Pending delivery" in f for f in outcome.findings)


async def test_armed_pending_past_watch_bound_reports_armed(
    tmp_path: Path,
) -> None:
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.merge_on_arm = False
    from dataclasses import replace

    pipeline = replace(
        pipeline,
        config=PipelineConfig(auto_merge_arming=True, ship_poll_seconds=0.05),
    )
    state = _ship_state(tmp_path, github, workspace)
    state.deadline -= 59 * 60 - 0.2  # watch bound nearly spent
    await pipeline.fence.admit(ADMISSION.admission_id)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.ARMED
    assert outcome.fence_state == "armed"
    assert "arm" in events
    assert any("Pending delivery" in f for f in outcome.findings)


async def test_hard_deadline_after_arm_disarms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guard (issue #302): the hard deadline passing while a
    # PR sits armed disarms it through the fence -- nothing
    # stays armed past the owner's stop line. The gate stub
    # flips to past-deadline the moment the PR is armed.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    await pipeline.fence.admit(ADMISSION.admission_id)
    real_check = pipeline.gate.check_deadline

    def deadline_once_armed() -> None:
        if github.armed:
            raise AdmissionsBlockedError("past deadline")
        return real_check()

    monkeypatch.setattr(
        pipeline.gate, "check_deadline", deadline_once_armed
    )
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.READY
    assert "arm" in events
    assert not github.armed
    assert outcome.fence_state == "disarmed_verified"
    assert any(
        "hard deadline passed after arming" in f for f in outcome.findings
    )


async def test_head_moved_after_arm_disarms_and_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guard (issue #302): a push landing on an armed PR's
    # branch disarms it through the fence and stalls -- an
    # unreviewed head must never ride a live arm into main.
    pipeline, events, _, workspace = make_pipeline(tmp_path)
    github = _fake_github(pipeline)
    github.merge_on_arm = False
    pipeline = _bound_spent_ship(pipeline)
    state = _ship_state(tmp_path, github, workspace)
    await pipeline.fence.admit(ADMISSION.admission_id)
    real_arm = github.arm_auto_merge

    async def arm_then_move(
        repo: str, pr_number: int, head_sha: str
    ) -> None:
        await real_arm(repo, pr_number, head_sha)
        workspace.head = "moved-head"

    monkeypatch.setattr(github, "arm_auto_merge", arm_then_move)
    outcome = await pipeline._ship(state, workspace)
    assert not isinstance(outcome, list)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "head moved after arming" in outcome.stall_reason
    assert not github.armed
    assert outcome.fence_state == "disarmed_verified"


async def test_pipeline_stage_and_model_log_lines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline, _, _, _ = make_pipeline(tmp_path)
    with caplog.at_level(logging.INFO):
        outcome = await pipeline.run_task(ADMISSION)
    assert outcome.pr_number == 7
    for needle in (
        "stage=admission role=none",
        "stage=plan role=planner",
        "stage=build role=builder",
        "stage=test_gate role=none",
        "exit=0",
        "stage=review role=reviewer",
        "approved=True",
        "stage=ship role=none",
        "stage=settle role=none",
        "issue=o/r#1 status=",
        "final_stage=ship",
        "model request start role=planner",
        "model request finish role=builder",
        "cost_usd=",
    ):
        assert needle in caplog.text, needle


async def test_cancelled_admission_refuses_billable_stages(tmp_path: Path) -> None:
    """#77: fence checked before role runs / builder, not only arm."""
    pipeline, events, calls, workspace = make_pipeline(tmp_path)
    await pipeline.fence.admit(ADMISSION.admission_id)
    await pipeline.fence.request_cancel(ADMISSION.admission_id)
    state = _State(admission=ADMISSION)
    state.issue = await pipeline.github.get_issue(ADMISSION.repo, 1)
    state.plan = Plan.model_validate(PLAN)
    with pytest.raises(AdmissionRefusedError, match="cancelled"):
        await pipeline._plan(state, workspace, [])
    with pytest.raises(AdmissionRefusedError, match="cancelled"):
        await pipeline._build(state, workspace, [])
    with pytest.raises(AdmissionRefusedError, match="cancelled"):
        await pipeline._review(state, workspace)
    with pytest.raises(AdmissionRefusedError, match="cancelled"):
        await pipeline._test_gate(state, workspace)
    assert calls == []  # no role spent
    assert "sandbox" not in events  # no sandbox launched


async def test_outcome_cost_unknown_while_own_request_unresolved(
    tmp_path: Path,
) -> None:
    """#82: recorded spend + own unresolved flag = subtotal, unknown."""
    unresolved = InMemoryUnresolvedRequestStore()
    ledger = InMemorySpendLedger()
    await ledger.append(
        SpendEvent(
            admission_id="adm-1",
            role=Role.PLANNER,
            model="gpt-6.2-sol",
            input_tokens=1000,
            cache_read_tokens=0,
            cache_write_tokens=0,
            output_tokens=100,
            usd=Decimal("0.4226"),
        )
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        ledger=ledger,
        unresolved=unresolved,
        task_cap_usd=Decimal("3"),
    )
    pipeline, _, _, _ = make_pipeline(tmp_path, gate=gate)
    state = _State(admission=ADMISSION)

    # No flag: recorded total is exact.
    outcome = await pipeline._outcome(
        state, TaskStatus.STALLED, stall_reason="x"
    )
    assert outcome.cost_unknown is False
    assert outcome.total_cost_usd == Decimal("0.4226")

    # Another admission's flag says nothing about this cost.
    await unresolved.mark(
        UnresolvedRequest(
            request_id="req-other",
            admission_id="adm-other",
            role="builder",
            created_at=datetime.now(UTC),
        )
    )
    outcome = await pipeline._outcome(
        state, TaskStatus.STALLED, stall_reason="x"
    )
    assert outcome.cost_unknown is False
    assert await unresolved.clear("req-other")

    # Own unresolved request: subtotal, cost_unknown.
    await unresolved.mark(
        UnresolvedRequest(
            request_id="req-own",
            admission_id="adm-1",
            role="builder",
            created_at=datetime.now(UTC),
        )
    )
    outcome = await pipeline._outcome(
        state, TaskStatus.STALLED, stall_reason="x"
    )
    assert outcome.cost_unknown is True
    assert outcome.total_cost_usd == Decimal("0.4226")  # recorded subtotal
    assert outcome.cost_by_role == {"planner": Decimal("0.4226")}
    assert any("subtotal" in finding for finding in outcome.findings)


def test_stall_branch_name() -> None:
    assert stall_branch_name(126, "9f748e5f5d7441c39271313ffe8ba999") == (
        "stall/126-9f748e5f"
    )
    assert stall_branch_name(7, "ADM-1_x") == "stall/7-adm1x"
    assert stall_branch_name(7, "---") == "stall/7-unknown"


async def test_justified_scope_expansion_ships(tmp_path: Path) -> None:
    builds = [{
        "summary": "done",
        "scope_expansions": [{
            "path": "varsity/y.py",
            "justification": "flag dies at outcome contract in y",
        }],
    }] * 4
    pipeline, _, calls, _ = make_pipeline(
        tmp_path, builds=builds, changed=["varsity/x.py", "varsity/y.py"]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert "reviewer" in calls


async def test_unjustified_scope_expansion_stalls(tmp_path: Path) -> None:
    pipeline, _, calls, _ = make_pipeline(
        tmp_path, changed=["varsity/x.py", "varsity/y.py"]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None
    assert "without justification" in outcome.stall_reason
    assert "reviewer" not in calls


async def test_protected_expansion_stalls_even_justified(tmp_path: Path) -> None:
    builds = [{
        "summary": "done",
        "scope_expansions": [{
            "path": ".github/workflows/ci.yml",
            "justification": "needed",
        }],
    }] * 4
    pipeline, _, _, _ = make_pipeline(
        tmp_path,
        builds=builds,
        changed=["varsity/x.py", ".github/workflows/ci.yml"],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason is not None and "protected" in outcome.stall_reason


def test_scope_expansion_requires_justification() -> None:
    with pytest.raises(ValidationError):
        BuildReport(scope_expansions=[{"path": "a.py", "justification": "  "}])


async def test_builder_exception_preserves_sandbox_tree_as_evidence(
    tmp_path: Path,
) -> None:
    # OutputTokenLimitExceeded class: builder dies with no report;
    # the tree it left must be exported before session close and
    # pushed as stall evidence, original failure unmasked.
    pipeline, events, calls, _ = make_pipeline(
        tmp_path, builds=[RuntimeError("model token limit exceeded")]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason == (
        "RuntimeError: model token limit exceeded"
    )
    assert outcome.evidence_branch == "stall/1-adm1"
    assert outcome.evidence_error == (
        "build: RuntimeError: model token limit exceeded"
    )
    assert events.index("export") < events.index("apply")
    assert events.index("apply") < events.index("sandbox-close")
    assert events.index("sandbox-close") < events.index(
        "evidence:stall/1-adm1"
    )
    # D4: the dead builder request leaves a record, not a block;
    # the auditor still runs.
    assert "auditor" in calls


async def test_builder_exception_capture_failure_never_masks(
    tmp_path: Path,
) -> None:
    pipeline, events, _, _ = make_pipeline(
        tmp_path,
        builds=[RuntimeError("builder died")],
        export_error=RuntimeError("sandbox unreachable"),
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason == "RuntimeError: builder died"
    assert any(
        "stall evidence capture failed" in f
        and "sandbox unreachable" in f
        for f in outcome.findings
    )
    # Workspace tree still pushed as the remaining evidence.
    assert outcome.evidence_branch == "stall/1-adm1"
    assert "evidence:stall/1-adm1" in events


async def test_planner_exception_still_pushes_evidence(
    tmp_path: Path,
) -> None:
    pipeline, events, calls, _ = make_pipeline(
        tmp_path, plans=[RuntimeError("planner died")]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.evidence_branch == "stall/1-adm1"
    assert outcome.evidence_error == "plan: RuntimeError: planner died"
    assert "builder" not in calls
    assert "evidence:stall/1-adm1" in events


async def test_reviewer_exception_preserves_report_and_evidence(
    tmp_path: Path,
) -> None:
    pipeline, events, _, _ = make_pipeline(
        tmp_path, verdicts=[RuntimeError("reviewer died")]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.evidence_branch == "stall/1-adm1"
    assert outcome.evidence_error == (
        "review: RuntimeError: reviewer died"
    )
    assert outcome.evidence_report is not None
    assert "done" in outcome.evidence_report
    assert "evidence:stall/1-adm1" in events


async def test_auditor_exception_is_a_finding_not_silence(
    tmp_path: Path,
) -> None:
    pipeline, _, _, _ = make_pipeline(
        tmp_path,
        changed=[],
        audits=[RuntimeError("auditor died")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.STALLED
    assert outcome.stall_reason == "builder made no changes"
    assert outcome.prescription is None
    assert any(
        "auditor failed, no prescription" in f and "auditor died" in f
        for f in outcome.findings
    )
    assert outcome.evidence_branch == "stall/1-adm1"


def _retry_test_models(
    failures: Sequence[BaseException], output: Any, calls: list[int]
) -> dict[Role, FunctionModel]:
    pending = deque(failures)
    model_name = "gpt-6.2-sol"

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        calls.append(len(calls) + 1)
        if pending:
            raise pending.popleft()
        parts = (
            [TextPart(output)]
            if isinstance(output, str)
            else [ToolCallPart(info.output_tools[0].name, output)]
        )
        return ModelResponse(
            parts=parts,
            usage=RequestUsage(input_tokens=100, output_tokens=20),
            model_name=model_name,
        )

    model = FunctionModel(respond, model_name=model_name)
    return {
        role: model
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    }


def _stub_model_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def no_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(retry_on_model_errors, "_agent_graph_sleep", no_sleep)
    return delays


@pytest.mark.parametrize(
    ("agent_name", "role", "output"),
    [
        ("planner", Role.PLANNER, PLAN),
        ("builder", Role.BUILDER, {"summary": "done"}),
        ("reviewer", Role.REVIEWER, APPROVE),
        (
            "auditor",
            Role.AUDITOR,
            {
                "target": "implementation",
                "rationale": "evidence",
                "prescribed_change": "fix it",
            },
        ),
    ],
)
async def test_connection_errors_retry_for_each_role(
    agent_name: str,
    role: Role,
    output: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays = _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    models = _retry_test_models(
        [ModelConnectionError("gpt-6.2-sol", "connection dropped")],
        output,
        calls,
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )

    role_agent: Any = getattr(agents, agent_name)
    deps = AdmissionDeps(admission_id="retry-adm", role=role)
    if agent_name == "builder":
        builder_root: Any = agents.builder.root_capability
        retry_capability = next(
            capability
            for capability in builder_root.capabilities
            if isinstance(capability, RetryOnModelErrors)
        )
        role_agent = Agent(
            models[Role.BUILDER],
            deps_type=AdmissionDeps,
            output_type=BuildReport,
            capabilities=[gate.capability(), retry_capability],
        )
    result = await role_agent.run("retry", deps=deps)
    if role is Role.PLANNER:
        assert result.output.approach == "smallest change"
    elif role is Role.BUILDER:
        assert result.output.summary == "done"
    elif role is Role.REVIEWER and agent_name == "reviewer":
        assert result.output.approved is True
        assert result.output.review == APPROVE["review"]
    elif role is Role.REVIEWER:
        assert result.output.quote == "Bug"
    else:
        assert result.output.prescribed_change == "fix it"
    charged_role = role

    assert calls == [1, 2]
    assert len(delays) == 1
    assert 0 < delays[0] <= 0.1
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].role is charged_role
    assert events[0].failed_attempt is False
    assert await gate.unresolved_for("retry-adm") is None
    await gate.check_admission()


@pytest.mark.parametrize(
    "rate_limit_error",
    [
        ModelHTTPError(429, "gpt-6.2-sol"),
        ModelHTTPError(
            400, "gpt-6.2-sol", provider_error_code="rate_limit_exceeded"
        ),
    ],
)
async def test_rate_limit_rejections_clear_audit_and_admit_next(
    rate_limit_error: Exception,
) -> None:
    calls: list[int] = []
    spend_store = InMemorySpendStore()
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        spend_store,
        price_table(),
        unresolved=unresolved,
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    models = _retry_test_models([rate_limit_error], PLAN, calls)
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )

    with pytest.raises(type(rate_limit_error)) as raised:
        await agents.planner.run(
            "rate limited",
            deps=AdmissionDeps(admission_id="rate-limit-adm", role=Role.PLANNER),
        )

    assert raised.value is rate_limit_error
    assert calls == [1]
    assert await unresolved.current() is None
    assert len(unresolved.audit_rows) == 1
    audit = unresolved.audit_rows[0]
    assert audit["PartitionKey"] == "spend-unresolved"
    assert str(audit["RowKey"]).startswith("clear-")
    assert audit["request_id"]
    assert audit["admission_id"] == "rate-limit-adm"
    assert audit["role"] == Role.PLANNER.value
    assert isinstance(audit["flag_since"], datetime)
    assert "no usage billed" in audit["note"]
    assert await gate.ledger.events() == []
    totals = await spend_store.get_many(
        [
            "task|total|rate-limit-adm|total",
            "total|total|*|total",
            "role|total|planner|total",
        ]
    )
    assert all(
        totals[key].usd == Decimal(0)
        and totals[key].tokens == 0
        and totals[key].requests == 0
        for key in totals
    )

    await gate.check_admission()
    result = await agents.planner.run(
        "next admission",
        deps=AdmissionDeps(admission_id="next-adm", role=Role.PLANNER),
    )
    assert result.output.approach == "smallest change"
    assert calls == [1, 2]
    assert len(unresolved.audit_rows) == 1
    assert await unresolved.current() is None


@pytest.mark.parametrize(
    ("failure", "label"),
    [
        pytest.param(
            ModelTimeoutError("gpt-6.2-sol", "request timed out"),
            "timeout",
            id="timeout",
        ),
        pytest.param(RuntimeError("unknown model outcome"), "unknown", id="unknown"),
        pytest.param(
            asyncio.CancelledError("SIGTERM"), "sigterm", id="sigterm"
        ),
    ],
)
async def test_ambiguous_model_failures_keep_unresolved_flag(
    failure: BaseException, label: str
) -> None:
    calls: list[int] = []
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        unresolved=unresolved,
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    models = _retry_test_models([failure], PLAN, calls)
    agent = Agent(
        models[Role.PLANNER],
        deps_type=AdmissionDeps,
        output_type=Plan,
        capabilities=[gate.capability()],
    )

    with pytest.raises(type(failure)) as raised:
        await agent.run(
            label,
            deps=AdmissionDeps(admission_id=f"ambiguous-{label}", role=Role.PLANNER),
        )

    assert raised.value is failure
    assert calls == [1]
    assert await unresolved.current() is not None
    assert unresolved.audit_rows == []
    assert await gate.ledger.events() == []
    # D4: the record stands, admission proceeds -- nothing parks.
    await gate.check_admission()


async def test_connection_retries_exhausted_preserve_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays = _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    errors = [
        ModelConnectionError("gpt-6.2-sol", f"drop {attempt}")
        for attempt in range(1, 4)
    ]
    models = _retry_test_models(errors, PLAN, calls)
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        unresolved=unresolved,
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )

    with pytest.raises(ModelConnectionError) as raised:
        await agents.planner.run(
            "retry",
            deps=AdmissionDeps(admission_id="retry-exhausted", role=Role.PLANNER),
        )

    assert raised.value is errors[-1]
    assert calls == [1, 2, 3]
    assert len(delays) == 2
    assert all(0 < delay <= 0.1 for delay in delays)
    assert await gate.ledger.events() == []
    assert await gate.unresolved_for("retry-exhausted") is not None
    assert await unresolved.current() is not None
    assert unresolved.audit_rows == []


async def test_non_connection_error_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays = _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    error = ValueError("invalid model request")
    models = _retry_test_models([error], PLAN, calls)
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        unresolved=unresolved,
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )

    with pytest.raises(ValueError) as raised:
        await agents.planner.run(
            "retry",
            deps=AdmissionDeps(admission_id="retry-non-connection", role=Role.PLANNER),
        )

    assert raised.value is error
    assert calls == [1]
    assert delays == []
    assert await unresolved.current() is not None
    assert unresolved.audit_rows == []


# --- Issue #283: attempt-level retry observability -----------------------


def _attempt_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "model request attempt" in record.getMessage()
    ]


async def test_connection_retry_attempts_are_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Two connection failures then success: three attempt
    # records at the retry boundary, role= and attempt= pinned.
    _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    models = _retry_test_models(
        [
            ModelConnectionError("gpt-6.2-sol", "connection dropped"),
            ModelConnectionError("gpt-6.2-sol", "connection dropped"),
        ],
        PLAN,
        calls,
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        result = await agents.planner.run(
            "retry",
            deps=AdmissionDeps(admission_id="retry-adm", role=Role.PLANNER),
        )
    assert result.output.approach == "smallest change"
    records = _attempt_records(caplog)
    assert len(records) == 3
    assert "role=planner" in records[0]
    assert "attempt=1/3" in records[0] and "outcome=error" in records[0]
    assert "attempt=2/3" in records[1] and "outcome=error" in records[1]
    assert "attempt=3/3" in records[2] and "outcome=success" in records[2]


async def test_connection_retry_exhaustion_logs_final_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    models = _retry_test_models(
        [ModelConnectionError("gpt-6.2-sol", "connection dropped")] * 3,
        PLAN,
        calls,
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        with pytest.raises(ModelConnectionError):
            await agents.planner.run(
                "retry",
                deps=AdmissionDeps(
                    admission_id="retry-adm", role=Role.PLANNER
                ),
            )
    records = _attempt_records(caplog)
    assert len(records) == 3
    assert "attempt=3/3" in records[2]
    assert "outcome=error-final" in records[2]
    assert "error=ModelConnectionError" in records[2]


async def test_single_attempt_success_logs_one_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[int] = []
    models = _retry_test_models([], PLAN, calls)
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        await agents.planner.run(
            "once",
            deps=AdmissionDeps(admission_id="retry-adm", role=Role.PLANNER),
        )
    records = _attempt_records(caplog)
    assert len(records) == 1
    assert "attempt=1/3" in records[0] and "outcome=success" in records[0]


# --- Issue #304: rate-limit errors retry after the window -----------------


def _rate_limit_wait_records(
    caplog: pytest.LogCaptureFixture,
) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "rate-limit wait" in record.getMessage()
    ]


async def test_rate_limit_error_retries_after_floor_and_recovers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # One 429 with no retry-after, then success: the request waits
    # the configured floor (65s default; the sleep is stubbed and
    # records the delay) and the stage completes in place.
    delays = _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    models = _retry_test_models(
        [ModelRateLimitError("gpt-6.2-sol", "rate limited")],
        PLAN,
        calls,
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        result = await agents.planner.run(
            "retry",
            deps=AdmissionDeps(
                admission_id="rate-limit-adm", role=Role.PLANNER
            ),
        )
    assert result.output.approach == "smallest change"
    assert calls == [1, 2]
    assert delays == [65.0]
    waits = _rate_limit_wait_records(caplog)
    assert len(waits) == 1
    assert "role=planner" in waits[0] and "delay=65.0" in waits[0]
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].failed_attempt is False


async def test_rate_limit_retry_after_is_honored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A provider-named wait is waited exactly, not floored up.
    delays = _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    models = _retry_test_models(
        [ModelRateLimitError("gpt-6.2-sol", "rate limited", retry_after=30.0)],
        PLAN,
        calls,
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )
    result = await agents.planner.run(
        "retry",
        deps=AdmissionDeps(admission_id="rate-limit-adm", role=Role.PLANNER),
    )
    assert result.output.approach == "smallest change"
    assert calls == [1, 2]
    assert delays == [30.0]


async def test_rate_limit_exhaustion_clears_audit_and_admits_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The #285 contract at the new boundary: a rate limit that
    # exhausts the retry budget propagates, the unresolved flag
    # clears with an audit row (429s do not bill), ledger empty.
    delays = _stub_model_retry_sleep(monkeypatch)
    calls: list[int] = []
    spend_store = InMemorySpendStore()
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        spend_store,
        price_table(),
        unresolved=unresolved,
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )
    error = ModelRateLimitError("gpt-6.2-sol", "rate limited")
    models = _retry_test_models([error] * 3, PLAN, calls)
    agents = build_role_agents(
        gate,
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )

    with pytest.raises(ModelRateLimitError) as raised:
        await agents.planner.run(
            "rate limited",
            deps=AdmissionDeps(
                admission_id="rate-limit-adm", role=Role.PLANNER
            ),
        )

    assert raised.value is error
    assert calls == [1, 2, 3]
    assert delays == [65.0, 65.0]
    assert await unresolved.current() is None
    assert len(unresolved.audit_rows) == 1
    audit = unresolved.audit_rows[0]
    assert audit["PartitionKey"] == "spend-unresolved"
    assert str(audit["RowKey"]).startswith("clear-")
    assert audit["request_id"]
    assert audit["admission_id"] == "rate-limit-adm"
    assert audit["role"] == Role.PLANNER.value
    assert isinstance(audit["flag_since"], datetime)
    assert "no usage billed" in audit["note"]
    assert await gate.ledger.events() == []


# --- Issue #284: scope change on resume -----------------------------------


def _plan_comment(body_hash: str) -> Comment:
    return Comment.model_validate(
        {
            "body": (
                "## Crew plan — cycle 1\n\nApproach: x\n\n"
                f"Plan body hash: {body_hash}\n"
            ),
            "user": {"login": "agent-crew-varsity[bot]"},
            "created_at": "2026-12-15T08:00:00Z",
        }
    )


async def test_resume_with_changed_body_discards_plan_and_replans(
    tmp_path: Path,
) -> None:
    # The adopted PR's plan was posted against an older issue
    # body: resume re-plans (and rebuilds) from the current body
    # instead of verify-only against the stale scope.
    stale = generation_digest("Fix x", "the old body")
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        existing_pr=True,
        comments=[_plan_comment(stale)],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["planner", "builder", "reviewer"]


async def test_resume_with_unchanged_body_resumes_verify_only(
    tmp_path: Path,
) -> None:
    # Stored hash matches the current body (FakeGitHub's issue is
    # title "Fix x", body "Make x work"): resume is exactly the
    # pre-#284 verify-only path.
    current = generation_digest("Fix x", "Make x work")
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        existing_pr=True,
        comments=[_plan_comment(current)],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["reviewer"]


async def test_resume_without_stored_hash_resumes_verify_only(
    tmp_path: Path,
) -> None:
    # Plans posted before #284 carry no hash: nothing to compare,
    # resume exactly as before.
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        existing_pr=True,
        comments=[
            Comment.model_validate(
                {
                    "body": "## Crew plan — cycle 1\n\nApproach: x\n",
                    "user": {"login": "agent-crew-varsity[bot]"},
                    "created_at": "2026-12-15T08:00:00Z",
                }
            )
        ],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["reviewer"]


def _human_hash_comment(body_hash: str) -> Comment:
    return Comment.model_validate(
        {
            "body": f"Quoting the plan:\n\nPlan body hash: {body_hash}\n",
            "user": {"login": "some-human"},
            "created_at": "2026-12-15T09:00:00Z",
        }
    )


async def test_human_hash_comment_does_not_suppress_replan(
    tmp_path: Path,
) -> None:
    # Issue #289: the crew plan hash is stale, and a human comment
    # quoting the current hash must not suppress the replan -- only
    # crew plan comments count.
    stale = generation_digest("Fix x", "the old body")
    current = generation_digest("Fix x", "Make x work")
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        existing_pr=True,
        comments=[_plan_comment(stale), _human_hash_comment(current)],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["planner", "builder", "reviewer"]


async def test_human_hash_comment_does_not_trigger_replan(
    tmp_path: Path,
) -> None:
    # Issue #289: the crew plan hash matches the current body, and
    # a human comment quoting a different hash must not trigger a
    # replan either.
    stale = generation_digest("Fix x", "the old body")
    current = generation_digest("Fix x", "Make x work")
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        existing_pr=True,
        comments=[_plan_comment(current), _human_hash_comment(stale)],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.MERGED
    assert calls == ["reviewer"]


# --- Issue #297: LocalGitWorkspace sync against a real origin ----------------


def _git_run(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout


def _commit_file(repo: Path, rel: str, content: str, message: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git_run(repo, "add", rel)
    _git_run(repo, "commit", "-qm", message)


def _sync_repos(tmp_path: Path) -> tuple[Path, Path]:
    """(origin, workspace root): main and crew/task-1 share a base.

    The task branch carries one planned commit (varsity/x.py);
    the caller then advances main before syncing.
    """
    origin = tmp_path / "origin.git"
    _git_run(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git_run(tmp_path, "init", "-q", "-b", "main", str(seed))
    _commit_file(seed, "src/app.py", "base\n", "base")
    _commit_file(seed, "varsity/x.py", "x base\n", "x base")
    _git_run(seed, "remote", "add", "origin", str(origin))
    _git_run(seed, "push", "-q", "origin", "main")
    root = tmp_path / "workspace"
    _git_run(tmp_path, "clone", "-q", "-b", "main", str(origin), str(root))
    _git_run(root, "checkout", "-q", "-B", "crew/task-1")
    _commit_file(root, "varsity/x.py", "x planned\n", "planned change")
    _git_run(root, "push", "-q", "origin", "crew/task-1")
    return origin, root


def _advance_main(tmp_path: Path, origin: Path, rel: str, content: str) -> None:
    adv = tmp_path / "advance"
    _git_run(tmp_path, "clone", "-q", "-b", "main", str(origin), str(adv))
    _commit_file(adv, rel, content, "main advances")
    _git_run(adv, "push", "-q", "origin", "main")


async def _fake_token() -> str:
    return "fake-token"


async def test_local_sync_base_merges_main_outside_plan_scope(
    tmp_path: Path,
) -> None:
    # Main changed a file outside the plan after the branch point:
    # sync_base lands it as a merge commit authored by the crew
    # identity, and the cumulative branch diff against main is
    # still only the planned file.
    origin, root = _sync_repos(tmp_path)
    _advance_main(tmp_path, origin, "varsity/other.py", "from main\n")
    workspace = LocalGitWorkspace(root, token_provider=_fake_token)
    await workspace.sync_base("main")
    assert (root / "varsity/other.py").read_text() == "from main\n"
    parents = _git_run(root, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 3  # a real merge commit, not a fast-forward
    assert _git_run(root, "log", "-1", "--format=%an").strip() == (
        "agent-crew-varsity[bot]"
    )
    assert await workspace.branch_changed_paths("main") == ["varsity/x.py"]


async def test_local_sync_base_conflict_stalls_and_aborts(
    tmp_path: Path,
) -> None:
    origin, root = _sync_repos(tmp_path)
    _commit_file(root, "src/app.py", "branch\n", "branch change")
    _advance_main(tmp_path, origin, "src/app.py", "main\n")
    workspace = LocalGitWorkspace(root, token_provider=_fake_token)
    with pytest.raises(SyncConflict) as raised:
        await workspace.sync_base("main")
    assert raised.value.paths == ["src/app.py"]
    assert "sync conflict in: src/app.py" in str(raised.value)
    # Aborted, not left mid-merge for an in-session resolution.
    assert _git_run(root, "status", "--porcelain") == ""
    assert not (root / ".git" / "MERGE_HEAD").exists()
