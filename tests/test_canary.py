"""Live canary probe: sandbox edit + ship, cleanup always."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import varsity.canary as canary
from varsity.canary import _expect_met, run_canary
from varsity.github import GitHubEffects, PullRequest

HEAD = "a" * 40


def _pr(number: int = 99) -> PullRequest:
    return PullRequest.model_validate(
        {
            "number": number,
            "state": "open",
            "draft": True,
            "node_id": "PR_1",
            "html_url": "https://github.com/o/r/pull/99",
            "head": {"ref": "canary/test123", "sha": HEAD},
        }
    )


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def create_pull_request(self, repo: str, **kw: Any) -> PullRequest:
        self.calls.append(f"create:{kw['head']}:{kw['draft']}")
        return _pr()

    async def read_pull_request(self, repo: str, number: int) -> PullRequest:
        self.calls.append("read")
        return _pr(number)

    async def close_pull_request(self, repo: str, number: int) -> PullRequest:
        self.calls.append("close")
        return _pr(number)

    async def delete_branch(self, repo: str, branch: str) -> None:
        self.calls.append(f"delete:{branch}")

    async def list_pull_requests_by_head(self, repo: str, head_branch: str) -> list[PullRequest]:
        self.calls.append(f"list:{head_branch}")
        return []


class FakeWorkspace:
    root = Path("/tmp/canary-ws")

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def prepare(self, admission: Any) -> None:
        self.calls.append(f"prepare:{admission.branch}")

    async def apply_export(self, archive: bytes) -> list[str]:
        self.calls.append("apply")
        return [".varsity-canary-test123.txt"]

    async def commit(self, paths: Any, message: str) -> str:
        self.calls.append(f"commit:{list(paths)}")
        return HEAD

    async def push(self, branch: str) -> None:
        self.calls.append(f"push:{branch}")

    async def close(self) -> None:
        self.calls.append("close")


class FakeBackend:
    def __init__(self) -> None:
        self.written: tuple[str, bytes] | None = None

    async def write_bytes(self, path: str, data: bytes) -> None:
        self.written = (path, data)

    async def run(self, command: Any, **kw: Any) -> Any:
        return SimpleNamespace(
            exit_code=0, stdout="/usr/bin/git\nvarsity canary test123\n", stderr=""
        )


class FakeSession:
    def __init__(self) -> None:
        self.backend = FakeBackend()
        self.closed = False

    async def export_tree(self) -> bytes:
        return b"archive"

    async def close(self) -> None:
        self.closed = True


async def test_canary_script_uses_only_registered_builder_tools(
    tmp_path: Path,
) -> None:
    # Regression (PR #327 review): the scripted workflow names
    # its tools and raises when one is not registered on the
    # builder. When the builder's command tool changed from the
    # harness Shell to varsity's run (#324), the script kept
    # asking for "shell" and the live canary would have failed
    # before its first step. Drive the script's own validation
    # against the real builder's registered tool names.
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        ToolCallPart,
        ToolReturnPart,
    )
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.models.function import AgentInfo, FunctionModel
    from pydantic_ai.tools import ToolDefinition
    from pydantic_ai.usage import RequestUsage
    from pydantic_ai.workspaces import LocalWorkspaceBackend, Workspace

    from varsity.agents import build_builder_agent
    from varsity.canary import _builder_model
    from varsity.models import AdmissionDeps, Role

    captured: list[str] = []

    class _Captured(Exception):
        pass

    async def capture_stream(messages: Any, info: AgentInfo) -> Any:
        # The builder's model requests stream (Coder's event
        # capabilities). The inventory is in the first request's
        # info; record it and stop the run there — completing a
        # scripted streamed run is not what this test is for.
        captured.extend(tool.name for tool in info.function_tools)
        raise _Captured
        yield  # pragma: no cover - makes this an async generator

    agent = build_builder_agent(
        FunctionModel(stream_function=capture_stream)
    )
    with pytest.raises(_Captured):
        await agent.run(
            "capture the tool inventory",
            deps=AdmissionDeps(admission_id="capture", role=Role.BUILDER),
            workspace=Workspace(LocalWorkspaceBackend(tmp_path)),
        )
    assert "run" in captured
    assert "shell" not in captured

    model, state = _builder_model(
        "test123", ".varsity-canary-test123.txt", full=True, discovery=True
    )
    info = AgentInfo(
        function_tools=[ToolDefinition(name=name) for name in captured],
        allow_text_output=False,
        output_tools=[ToolDefinition(name="final_result")],
        model_settings=None,
        model_request_parameters=ModelRequestParameters(),
        instructions=None,
    )
    from collections.abc import Awaitable, Callable

    scripted = cast(
        Callable[..., Awaitable[ModelResponse]], model.function
    )
    messages: list[Any] = []
    for _ in range(state[1] + 2):
        response = await scripted(messages, info)
        part = response.parts[0]
        assert isinstance(part, ToolCallPart)
        if part.tool_name == "final_result":
            break
        # Feed back a return the script's own check accepts:
        # the step's expected text plus a clean exit marker.
        messages = [
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name=part.tool_name,
                        content="varsity canary test123 v2\n"
                        "passed Success v2 rpc_ops "
                        "ponytail Ponytail ponytail.md AGENTS.md "
                        ".varsity-canary-test123.txt\nExit code: 0",
                        tool_call_id=part.tool_call_id or "call",
                    )
                ]
            )
        ]
    assert state[0] == state[1]


def test_expect_met_requires_shell_exit_success() -> None:
    # A failing suite still prints "passed" for the tests that
    # passed: output alone must not satisfy the check (issue #272).
    assert not _expect_met("1 failed, 412 passed\nExit code: 1", "passed")
    assert not _expect_met("412 passed\nexit code: 2", "passed")
    assert not _expect_met("error: boom\nExit code: 137", "boom")
    # Clean exit-0 run, and the no-marker file-tool returns.
    assert _expect_met("412 passed\nExit code: 0", "passed")
    assert _expect_met("file contents with ponytail", "ponytail")
    assert not _expect_met("412 passed\nExit code: 0", "Success")


async def test_canary_proves_and_cleans_up(monkeypatch: Any) -> None:
    async def fake_workflow(backend: Any, cid: str, filename: str, *, discovery: bool = False) -> str:
        await backend.write_bytes(f"/workspace/{filename}", b"varsity canary test123 v2\n")
        return "summary"

    monkeypatch.setattr(canary, "_builder_workflow", fake_workflow)
    github, workspace, session = FakeGitHub(), FakeWorkspace(), FakeSession()

    async def ws_factory(admission: Any) -> Any:
        return workspace

    async def sb_factory(
        checkout: Path, admission: Any, deadline: float, session_role: str
    ) -> Any:
        assert session_role == "builder"
        return session

    code = await run_canary(
        repo="o/r",
        github=cast(GitHubEffects, github),
        workspace_factory=ws_factory,
        sandbox_factory=sb_factory,
        canary_id="test123",
    )
    assert code == 0
    assert session.closed
    assert session.backend.written is not None
    assert session.backend.written[0] == "/workspace/.varsity-canary-test123.txt"
    assert github.calls == [
        "create:canary/test123:True",
        "read",
        "close",
        "delete:canary/test123",
    ]
    assert workspace.calls[-1] == "close"


async def test_canary_failure_still_cleans_up() -> None:
    github, workspace = FakeGitHub(), FakeWorkspace()

    async def ws_factory(admission: Any) -> Any:
        return workspace

    async def sb_factory(
        checkout: Path, admission: Any, deadline: float, session_role: str
    ) -> Any:
        assert session_role == "builder"
        raise RuntimeError("sandbox launch failed sig=secret")

    code = await run_canary(
        repo="o/r",
        github=cast(GitHubEffects, github),
        workspace_factory=ws_factory,
        sandbox_factory=sb_factory,
        canary_id="test123",
    )
    assert code == 1
    assert github.calls == []  # nothing pushed, nothing to close/delete
    assert workspace.calls[-1] == "close"


async def test_canary_cleanup_reconciles_lost_create_response(monkeypatch: Any) -> None:
    async def fake_workflow(backend: Any, cid: str, filename: str, *, discovery: bool = False) -> str:
        return "summary"
    monkeypatch.setattr(canary, "_builder_workflow", fake_workflow)
    github, workspace, session = FakeGitHub(), FakeWorkspace(), FakeSession()
    async def create(repo: str, **kw: Any) -> Any:
        github.calls.append("create-lost")
        raise RuntimeError("response lost sig=secret")
    async def list_by_head(repo: str, head: str) -> list[Any]:
        github.calls.append(f"list:{head}")
        return [_pr(77)]
    github.create_pull_request = create  # type: ignore[method-assign]
    github.list_pull_requests_by_head = list_by_head  # type: ignore[assignment]
    async def ws_factory(admission: Any) -> Any: return workspace
    async def sb_factory(
        checkout: Path, admission: Any, deadline: float, session_role: str
    ) -> Any:
        assert session_role == "builder"
        return session
    code = await run_canary(
        repo="o/r",
        github=cast(GitHubEffects, github),
        workspace_factory=ws_factory,
        sandbox_factory=sb_factory,
        canary_id="test123",
    )
    assert code == 1
    assert "list:canary/test123" in github.calls and "close" in github.calls
