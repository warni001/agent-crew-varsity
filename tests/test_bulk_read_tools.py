"""Model-facing tree/read_files tools (issue #311 follow-up).

The tools run against the run's workspace backend, reached through
``ctx.workspace.backend``; these tests drive them through the
toolset's own call path with a stub context carrying a fake backend.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.workspaces import FileEntry

from varsity.agents import _bulk_read_toolset
from varsity.models import AdmissionDeps
from varsity.sandbox import ReadFileResult


class _FakeBackend:
    async def tree(self, path: str = "/workspace") -> list[FileEntry]:
        return [
            FileEntry(
                name="a.py", path="/workspace/a.py", is_dir=False, size=3
            ),
            FileEntry(
                name="sub", path="/workspace/sub", is_dir=True, size=None
            ),
        ]

    async def read_files(
        self, paths: Sequence[str]
    ) -> list[ReadFileResult]:
        return [
            ReadFileResult(path="/workspace/a.py", data=b"x = 1\n"),
            ReadFileResult(path="/workspace/nope.py", error="no such file"),
        ]


def _ctx(backend: Any) -> RunContext[AdmissionDeps]:
    return cast(
        RunContext[AdmissionDeps],
        SimpleNamespace(workspace=SimpleNamespace(backend=backend)),
    )


async def _call(
    ctx: RunContext[AdmissionDeps], name: str, args: dict[str, Any]
) -> Any:
    # The registered Tool's function is the tool body itself; the
    # framework's argument plumbing around it is pydantic-ai's own
    # tested surface, not this repo's.
    function = _bulk_read_toolset().tools[name].function
    return await function(ctx, **args)


def test_toolset_exposes_tree_and_read_files() -> None:
    assert set(_bulk_read_toolset().tools) == {"tree", "read_files"}


async def test_tree_tool_formats_entries() -> None:
    result = await _call(_ctx(_FakeBackend()), "tree", {})
    assert result == "/workspace/a.py\t3\n/workspace/sub\tdir"


async def test_read_files_tool_formats_contents_and_errors() -> None:
    result = await _call(
        _ctx(_FakeBackend()),
        "read_files",
        {"paths": ["/workspace/a.py", "/workspace/nope.py"]},
    )
    assert "===== /workspace/a.py =====\nx = 1\n" in result
    assert "===== /workspace/nope.py =====\n[error: no such file]" in result


async def test_backend_without_bulk_read_gets_retry() -> None:
    with pytest.raises(ModelRetry):
        await _call(_ctx(object()), "tree", {})
    with pytest.raises(ModelRetry):
        await _call(_ctx(object()), "read_files", {"paths": []})
