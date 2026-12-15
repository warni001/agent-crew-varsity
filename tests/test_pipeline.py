"""Pipeline core tests: fake models, GitHub, workspace, sandbox. No spend."""

import hashlib
import shutil
import subprocess
from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore, SpendEntry

from varsity.agents import AgentConfig, RoleAgents, build_role_agents, load_ponytail_text
from varsity.fence import InMemoryFenceStore, KillFence, PullRequestState
from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.github import Issue, PullRequest
from varsity.models import Admission, AdmissionDeps, BuildReport, Plan, Prescription, Role, TaskStatus, Verdict
from varsity.pipeline import (
    LocalGitWorkspace,
    Pipeline,
    PipelineConfig,
    PipelineStall,
    SuiteResult,
    _State,
    is_protected_path,
)
from varsity.prices import PriceTable
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_worker import export_tree_archive
from varsity.sandbox_rpc import RpcRequest, RpcResponse
from varsity.sandbox_worker import tree_fingerprint

PLAN = {
    "files_touched": [{"path": "varsity/x.py", "change_kind": "modify"}],
    "acceptance_criteria": ["x works"],
    "scenarios": [{"given": "g", "when": "w", "then": "t"}],
    "approach": "smallest change",
}
APPROVE = {"approved": True, "findings": [], "fault_target": "none"}


def fake_agent(output_type: Any, outputs: list[Any], calls: list[str], role: str, gate: SpendGate) -> Agent[Any, Any]:
    queue = deque(outputs)

    async def fake(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(role)
        args = queue.popleft()
        tool = info.output_tools[-1] if args is None else info.output_tools[0]
        if args is None:
            args = {"response": None}
        return ModelResponse(
            parts=[ToolCallPart(tool.name, args)],
            usage=RequestUsage(input_tokens=1000, output_tokens=100),
            model_name="gpt-6-2-sol",
        )

    return Agent(
        FunctionModel(fake, model_name="gpt-6-2-sol"),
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
        return self.head

    async def push(self, branch: str) -> None:
        self.events.append("push")

    async def diff(
        self, base_branch: str, *, max_chars: int
    ) -> tuple[str, bool]:
        self.events.append("diff")
        return "diff --git a/varsity/x.py b/varsity/x.py\n+small\n", False

    async def head_sha(self) -> str:
        return self.head

    async def tree_sha(self) -> str:
        if self.tree_sequence:
            self.tree = self.tree_sequence.popleft()
        return self.tree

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

    @property
    def backend(self) -> RemoteSandboxBackend:
        return self._backend

    async def export_tree(self) -> bytes:
        self.events.append("export")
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
    def __init__(self, events: list[str], workspace: FakeWorkspace, *, existing_pr: bool = False) -> None:
        self.events = events
        self.workspace = workspace
        self.pr = self._make_pr() if existing_pr else None
        self.armed = False
        self.merged = False

    def _make_pr(self) -> PullRequest:
        return PullRequest.model_validate(
            {
                "number": 7,
                "title": "x",
                "state": "open",
                "node_id": "PR_7",
                "html_url": "https://github.com/o/r/pull/7",
                "head": {"ref": "crew/task-1", "sha": self.workspace.head},
                "base": {"ref": "main", "sha": "base"},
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

    async def list_pull_requests_by_head(
        self, repo: str, head_branch: str
    ) -> list[PullRequest]:
        return [self.pr] if self.pr else []

    async def create_pull_request(
        self, repo: str, *, title: str, head: str, base: str, body: str
    ) -> PullRequest:
        self.events.append("create-pr")
        self.pr = self._make_pr()
        return self.pr

    async def read_pull_request(self, repo: str, number: int) -> PullRequest:
        assert self.pr is not None
        # Head moves with the fake workspace after commits.
        return self.pr.model_copy(
            update={"head": self.pr.head.model_copy(update={"sha": self.workspace.head})}
        )

    async def get_pull_request(self, repo: str, pr_number: int) -> PullRequestState:
        return PullRequestState(
            merged=self.merged,
            closed=False,
            auto_merge_armed=self.armed,
            head_sha=self.workspace.head,
        )

    async def arm_auto_merge(self, repo: str, pr_number: int, head_sha: str) -> None:
        self.events.append("arm")
        self.armed = True

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None:
        self.armed = False

    async def installation_token(self) -> str:
        return "fake-token"


def make_pipeline(
    tmp_path: Path,
    *,
    plans: list[Any] | None = None,
    verdicts: list[Any] | None = None,
    tests: list[SuiteResult] | None = None,
    existing_pr: bool = False,
    gate: SpendGate | None = None,
    config: PipelineConfig | None = None,
) -> tuple[Pipeline, list[str], list[str], FakeWorkspace]:
    events: list[str] = []
    calls: list[str] = []
    gate = gate or SpendGate(InMemorySpendStore(), PriceTable.load_default())
    workspace = FakeWorkspace(tmp_path, events)
    github = FakeGitHub(events, workspace, existing_pr=existing_pr)
    results = deque(tests or [SuiteResult(exit_code=0, output="ok")])
    agents = RoleAgents(
        planner=fake_agent(Plan, plans or [PLAN], calls, "planner", gate),
        builder=fake_agent(
            BuildReport,
            [{"summary": "done. Skipped: nothing. Risk: low."}] * 4,
            calls,
            "builder",
            gate,
        ),
        reviewer=fake_agent(Verdict, verdicts or [APPROVE], calls, "reviewer", gate),
        auditor=fake_agent(
            Prescription | None,
            [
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

    async def sandbox_factory(root: Path, admission: Admission) -> FakeSandbox:
        events.append("sandbox")
        return FakeSandbox(events, results, root)

    pipeline = Pipeline(
        github=github,
        gate=gate,
        fence=KillFence(InMemoryFenceStore(), github),
        agents=agents,
        workspace_factory=workspace_factory,
        sandbox_factory=sandbox_factory,
        # Existing ship tests exercise the arming path; the
        # default-off switch has its own tests below.
        config=config or PipelineConfig(auto_merge_arming=True),
    )
    return pipeline, events, calls, workspace


ADMISSION = Admission(admission_id="adm-1", repo="o/r", issue_number=1)


async def test_happy_path_arms_after_sync_test_review(tmp_path: Path) -> None:
    pipeline, events, calls, _ = make_pipeline(tmp_path)
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.ARMED
    assert outcome.pr_number == 7
    assert outcome.tested_tree_sha == outcome.tree_sha
    assert outcome.tested_fingerprint == tree_fingerprint(tmp_path)
    assert set(outcome.cost_by_role) == {"planner", "builder", "reviewer"}
    assert outcome.total_cost_usd > Decimal(0)
    assert events.index("sync") < events.index("test") < events.index("diff")
    assert events.index("test") < events.index("arm")
    assert calls == ["planner", "builder", "reviewer"]


async def test_plan_fault_reroutes_to_planner(tmp_path: Path) -> None:
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        plans=[PLAN, PLAN],
        verdicts=[
            {"approved": False, "findings": ["wrong scope"], "fault_target": "plan"},
            APPROVE,
        ],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.ARMED
    assert calls == ["planner", "builder", "reviewer", "planner", "builder", "reviewer"]


async def test_build_fault_reroutes_to_builder_only(tmp_path: Path) -> None:
    pipeline, _, calls, _ = make_pipeline(
        tmp_path,
        verdicts=[
            {"approved": False, "findings": ["bug"], "fault_target": "build"},
            APPROVE,
        ],
        tests=[SuiteResult(0, "ok"), SuiteResult(0, "ok")],
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.ARMED
    assert calls == ["planner", "builder", "reviewer", "builder", "reviewer"]


async def test_second_stall_stops_and_audits(tmp_path: Path) -> None:
    reject = {"approved": False, "findings": ["still bad"], "fault_target": "build"}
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


async def test_test_gate_failure_repairs_then_passes(tmp_path: Path) -> None:
    pipeline, events, calls, _ = make_pipeline(
        tmp_path, tests=[SuiteResult(1, "boom"), SuiteResult(0, "ok")]
    )
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.ARMED
    assert calls == ["planner", "builder", "builder", "reviewer"]
    assert events.count("test") == 2


async def test_budget_refuses_before_any_model_call(tmp_path: Path) -> None:
    store = InMemorySpendStore()
    await store.add_many(
        [SpendEntry(key="total|total|*|total", usd=Decimal("190"), requests=1)]
    )
    gate = SpendGate(store, PriceTable.load_default())
    pipeline, _, calls, _ = make_pipeline(tmp_path, gate=gate)
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.REFUSED
    assert calls == []


async def test_verify_only_skips_planner_and_builder(tmp_path: Path) -> None:
    pipeline, _, calls, _ = make_pipeline(tmp_path, existing_pr=True)
    outcome = await pipeline.run_task(ADMISSION)
    assert outcome.status is TaskStatus.ARMED
    assert calls == ["reviewer"]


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
    # (e.g. archive filtering dropped a tracked .env.example):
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

    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default())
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
    assert "Check the diff against ponytail.md explicitly" in reviewer_instructions
    # Verbatim in every role, not substance, not a reference.
    assert text in builder_instructions
    assert text in reviewer_instructions
    assert text in planner_instructions
    assert text in auditor_instructions


def test_protected_paths_at_any_depth() -> None:

    for path in [
        ".env",
        "sub/.env",
        "sub/.env.local",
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
    for path in ["varsity/pipeline.py", "docs/env.md", "src/environment.py"]:
        assert not is_protected_path(path), path


def _git_checkout(tmp_path: Path) -> tuple[LocalGitWorkspace, Path]:
    """Real git checkout + a builder copy of its tracked tree."""
    root = tmp_path / "checkout"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")
    (root / ".github" / "workflows" / "images.yml").write_text("name: images\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hi')\n")
    # Tracked but archive-excluded: absence from an export must not
    # read as a deletion (exporter/importer symmetry, issue #6).
    (root / ".npmrc").write_text("registry=https://example.invalid\n")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "app.pyc").write_bytes(b"bytecode")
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
    # The real exporter carries unchanged .github/workflows/* back
    # and drops .npmrc/__pycache__; import must accept the former
    # and preserve the latter.
    changed = await workspace.apply_export(export_tree_archive(builder))
    assert changed == ["src/app.py"]
    assert (workspace.root / ".npmrc").exists()
    assert (workspace.root / "__pycache__" / "app.pyc").exists()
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
    assert any("awaiting manual merge" in f for f in outcome.findings)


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
    assert outcome.status is TaskStatus.ARMED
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
        PriceTable.load_default(),
        deadline=datetime.now(UTC) - timedelta(seconds=1),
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
    assert not github.armed
