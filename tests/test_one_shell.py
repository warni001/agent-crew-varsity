"""One command path for the builder (issue #324).

Coder's bundled Shell tool runs long commands through a file-poll
wrapper in the sandbox; the builder's commands instead go through
the ``run`` toolset, which calls the backend's streamed run
directly. These tests pin the tool inventory: no Shell capability
on the built builder, a stock Coder still carrying exactly one
Shell (the drift pin — if a harness upgrade renames or drops it,
the swap-out filter would silently match nothing), and the run
tool driving the backend through the toolset's own call path.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.models.test import TestModel
from pydantic_ai.workspaces import (
    CommandResult,
    WorkspaceOutputLimitError,
    WorkspaceTimeoutError,
)
from pydantic_ai_harness.coder import Coder
from pydantic_ai_harness.shell import Shell

from varsity.agents import _run_toolset, build_builder_agent
from varsity.models import AdmissionDeps


def _walk(capabilities: Any) -> list[Any]:
    found: list[Any] = []
    for capability in capabilities:
        found.append(capability)
        children = getattr(capability, "capabilities", None)
        if children:
            found.extend(_walk(children))
    return found


def test_builder_carries_no_shell_capability() -> None:
    agent = build_builder_agent(TestModel())
    assert not any(
        isinstance(capability, Shell)
        for capability in _walk(agent.root_capability.capabilities)
    )


def test_stock_coder_carries_exactly_one_shell() -> None:
    # Drift pin for _coder_without_shell: the day the installed
    # harness stops bundling exactly one Shell, this fails and the
    # swap-out gets re-examined instead of silently no-oping.
    shells = [
        capability
        for capability in _walk(Coder(max_image_side=None).capabilities)
        if isinstance(capability, Shell)
    ]
    assert len(shells) == 1


def test_run_toolset_exposes_run_only() -> None:
    assert set(_run_toolset().tools) == {"run"}


def test_run_tool_declares_shell_command_metadata() -> None:
    # RequireVerification recognizes verification runs through
    # this metadata (code_arg_language='shell'), not the tool name.
    tool = _run_toolset().tools["run"]
    assert tool.metadata == {
        "code_arg_language": "shell",
        "code_arg_name": "command",
    }


class _FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool, float | None]] = []

    async def run(
        self,
        command: str,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        self.calls.append((command, shell, timeout))
        return CommandResult(exit_code=3, stdout="out\n", stderr="err\n")


def _ctx(backend: Any) -> RunContext[AdmissionDeps]:
    return cast(
        RunContext[AdmissionDeps],
        SimpleNamespace(workspace=SimpleNamespace(backend=backend)),
    )


async def test_run_tool_calls_backend_shell_and_formats_result() -> None:
    backend = _FakeBackend()
    function = _run_toolset().tools["run"].function
    result = await function(_ctx(backend), command="pytest -q", timeout=60.0)
    assert backend.calls == [("pytest -q", True, 60.0)]
    # The trailing [exit code: N] is RequireVerification's failure
    # contract: it reads a check's failure from the last line.
    assert result == "exit code: 3\nout\n\nstderr:\nerr\n\n[exit code: 3]"


class _TimeoutBackend:
    async def run(
        self,
        command: str,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        raise WorkspaceTimeoutError(
            "command timed out", stdout="partial out", stderr="partial err"
        )


class _OverflowBackend:
    async def run(
        self,
        command: str,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        raise WorkspaceOutputLimitError(
            "output limit", limit=10, stdout="partial out", stderr=""
        )


class _DeadlineBackend:
    async def run(
        self,
        command: str,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        raise WorkspaceTimeoutError(
            "admission deadline exceeded before sandbox call"
        )


async def test_run_tool_returns_timeout_as_failed_result() -> None:
    function = _run_toolset().tools["run"].function
    result = await function(_ctx(_TimeoutBackend()), command="pytest -q")
    assert result == (
        "exit code: 124\npartial out\nstderr:\npartial err\n[exit code: 124]"
    )


async def test_run_tool_returns_overflow_as_failed_result() -> None:
    function = _run_toolset().tools["run"].function
    result = await function(_ctx(_OverflowBackend()), command="cat big.log")
    assert result == "exit code: 1\npartial out\n[exit code: 1]"


async def test_run_tool_deadline_expiry_stays_fatal() -> None:
    function = _run_toolset().tools["run"].function
    with pytest.raises(WorkspaceTimeoutError):
        await function(_ctx(_DeadlineBackend()), command="pytest -q")


async def test_run_tool_retries_without_command_backend() -> None:
    function = _run_toolset().tools["run"].function
    with pytest.raises(ModelRetry):
        await function(_ctx(object()), command="ls")
