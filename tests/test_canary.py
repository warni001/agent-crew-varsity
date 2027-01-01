"""Live canary probe: sandbox edit + ship, cleanup always."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import varsity.canary as canary
from varsity.canary import _expect_met, run_canary
from varsity.github import PullRequest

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
        github=github,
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
        github=github,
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
    code = await run_canary(repo="o/r", github=github, workspace_factory=ws_factory,
                            sandbox_factory=sb_factory, canary_id="test123")
    assert code == 1
    assert "list:canary/test123" in github.calls and "close" in github.calls
