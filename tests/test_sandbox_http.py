from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from varsity.sandbox_http import (
    HttpSandboxTransport,
    SessionCreate,
    create_http_session,
    create_sandbox_app,
    generate_signing_keypair,
    route_sandbox_app,
    sandbox_app_name_from_url,
    sign_session,
)
from varsity.sandbox_rpc import (
    PingRequest,
    ReadManyRequest,
    RpcRequest,
    RpcResponse,
    RunRequest,
    RunResult,
    TreeRequest,
    WriteBytesRequest,
)
from varsity.sandbox_worker import RunControl, make_checkout_archive


def test_repo_config_routes_to_named_sandbox_app() -> None:
    current = "https://ca-python.internal.example.test"
    assert sandbox_app_name_from_url(current) == "ca-python"
    assert route_sandbox_app(current, "ca-rust") == (
        "https://ca-rust.internal.example.test"
    )
    with pytest.raises(ValueError, match="DNS label"):
        route_sandbox_app(current, "other.example")


def _setup(tmp_path: Path) -> tuple[TestClient, str, Path, bytes]:
    checkout = tmp_path / "checkout"; checkout.mkdir()
    (checkout / "a.txt").write_text("hi")
    (checkout / ".env.example").write_text("KEY=placeholder\n")
    archive = make_checkout_archive(checkout)
    private, public = generate_signing_keypair()
    root = tmp_path / "workspace"; root.mkdir()
    (root / "stale.txt").write_text("old")
    app = create_sandbox_app(public_key_pem=public, root=root)
    return TestClient(app), private, root, archive


def _create(
    private: str,
    archive: bytes,
    session: str = "s1",
    token: str = "tok",
    session_role: str = "builder",
) -> dict[str, object]:
    body = sign_session(private, SessionCreate(
        admission_id="adm1", session_id=session, session_role=session_role,
        checkout_archive_b64=base64.b64encode(archive).decode(),
        checkout_sha256=hashlib.sha256(archive).hexdigest(),
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        expires_at=time.time() + 300, signature_b64=""))
    return body.model_dump()


def _run_shell(
    client: TestClient,
    command: str | list[str],
    *,
    shell: bool,
    shell_id: str,
) -> dict[str, object]:
    headers = {"Authorization": "Bearer tok"}
    started = client.post(
        "/sessions/s1/shell",
        content=RunRequest(
            id=shell_id, command=command, shell=shell
        ).model_dump_json(),
        headers=headers,
    )
    assert started.status_code == 202
    for _ in range(50):
        poll = client.get(f"/sessions/s1/shell/{shell_id}", headers=headers)
        if poll.json()["status"] == "done":
            return cast(dict[str, object], poll.json()["response"]["result"])
        time.sleep(0.01)
    raise AssertionError("shell command did not finish")


@pytest.mark.parametrize(
    ("command", "shell"),
    [
        (["pytest"], False),
        (["python", "-m", "pytest"], False),
        (["uv", "run", "pytest"], False),
        (["pytest", "-W", "error"], False),
        (["pytest", "--pythonwarnings", "error"], False),
        (["pytest", "--doctest-glob", "*.rst"], False),
        ("pytest --doctest-glob '*.rst'", True),
        (["pytest", "tests"], False),
        (["pytest", "tests/"], False),
        (["pytest", "tests/*"], False),
        (["pytest", "tests/**"], False),
        ("pytest tests/*", True),
        ("pytest tests/**", True),
        ("pytest tests/test_*.py", True),
        ("if true; then pytest; fi", True),
        (["pytest", "-q", "-k", "ledger"], False),
        ("pytest", True),
        (["pytest"], True),
        ("pytest", False),
        ("pytest > /dev/null", True),
        ("pytest 2>/dev/null", True),
        ("pytest # comment", True),
        ("pytest\npytest tests/test_ledger.py", True),
        (["pytest", "-r", "a"], False),
        ("pytest -r a", True),
        (["pytest", "-n", "4"], False),
        (["uv", "run", "pytest", "-q", "--numprocesses", "4"], False),
        ("! pytest", True),
        ("time pytest", True),
        ("env FOO=1 pytest", True),
        ("env -S 'pytest tests'", True),
        ("env -uFOO -S 'pytest tests'", True),
        ("env -S 'pytest\\_ tests'", True),
        ("env -S '# note' pytest", True),
        ("env -S '\\c' pytest", True),
        ("env -S '-u FOO' pytest", True),
        (["pytest", "tests/test_ledger.py", "$OTHER"], False),
        ("nice -n 5 pytest", True),
        (["pytest", "--frobnicate", "tests/test_ledger.py"], False),
        (["pytest", "-Z", "tests/test_ledger.py"], False),
        (["pytest", "--log-cli-level", "INFO"], False),
        ("pytest $TARGET", True),
        (["pytest", "$TARGET"], False),
        ("(pytest)", True),
        (["pytest", "*"], False),
    ],
)
def test_builder_refuses_full_suite_pytest_before_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str | list[str],
    shell: bool,
) -> None:
    from varsity.sandbox_worker import SandboxWorker

    calls: list[RunRequest] = []

    def unexpected(
        self: SandboxWorker,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        assert isinstance(request, RunRequest)
        calls.append(request)
        raise AssertionError("refused command was executed")

    monkeypatch.setattr(SandboxWorker, "handle", unexpected)
    client, private, _, archive = _setup(tmp_path)
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201

    result = _run_shell(client, command, shell=shell, shell_id="refused")

    assert result["exit_code"] == 1
    assert result["stderr"] == (
        "Full-suite pytest is owned by the test gate; "
        "in a builder session, run it concurrently: uv run pytest -q -n auto."
    )
    assert calls == []


@pytest.mark.parametrize(
    ("command", "shell"),
    [
        (["pytest", "tests/test_ledger.py"], False),
        ("env -S 'pytest tests/test_ledger.py'", True),
        ("env -uFOO -S 'pytest tests/test_ledger.py'", True),
        ("env -S '# note' pytest tests/test_ledger.py", True),
        ("env -S '-u FOO' pytest tests/test_ledger.py", True),
        (["env", "-uFOO", "pytest", "tests/test_ledger.py"], False),
        (["pytest", "tests/unit"], False),
        (["pytest", "tests/test_ledger.py::test_record_spend"], False),
        ("pytest tests/test_ledger.py::test_record_spend", True),
        (["pytest", "-q", "tests/test_ledger.py"], False),
        (["pytest", "-ra", "tests/test_ledger.py"], False),
        (["pytest", "--maxfail=2", "tests/test_ledger.py"], False),
        (["pytest", "-qsv", "tests/test_ledger.py"], False),
        ("! pytest tests/test_ledger.py", True),
        ("pytest -k ledger tests/test_ledger.py", True),
        (["pytest", "tests/test_ledger.py", "--"], False),
        ("(pytest tests/test_ledger.py)", True),
        (["uv", "run", "pytest", "-q", "-n", "auto"], False),
        ("uv run pytest -q -n auto", True),
        (["pytest", "--numprocesses=auto"], False),
        (["pytest", "-nauto"], False),
        (["pytest", "-n", "auto", "tests"], False),
    ],
)
def test_builder_forwards_targeted_pytest_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str | list[str],
    shell: bool,
) -> None:
    from varsity.sandbox_worker import SandboxWorker

    calls: list[RunRequest] = []

    def executed(
        self: SandboxWorker,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        assert isinstance(request, RunRequest)
        calls.append(request)
        return RpcResponse(
            id=request.id,
            result=RunResult(exit_code=0, stdout="ran", stderr="", duration_ms=0),
        )

    monkeypatch.setattr(SandboxWorker, "handle", executed)
    client, private, _, archive = _setup(tmp_path)
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201

    result = _run_shell(client, command, shell=shell, shell_id="targeted")

    assert result["exit_code"] == 0
    assert len(calls) == 1
    assert calls[0].command == command
    assert calls[0].shell is shell


@pytest.mark.parametrize(
    "command",
    [["pytest"], ["pytest", "-q", "tests/test_ledger.py"]],
)
def test_gate_session_executes_pytest_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
) -> None:
    from varsity.sandbox_worker import SandboxWorker

    calls: list[RunRequest] = []

    def executed(
        self: SandboxWorker,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        assert isinstance(request, RunRequest)
        calls.append(request)
        return RpcResponse(
            id=request.id,
            result=RunResult(exit_code=0, stdout="gate ran", stderr="", duration_ms=0),
        )

    monkeypatch.setattr(SandboxWorker, "handle", executed)
    client, private, _, archive = _setup(tmp_path)
    assert client.post(
        "/sessions",
        json=_create(private, archive, session_role="gate"),
    ).status_code == 201

    result = _run_shell(client, command, shell=False, shell_id="gate")

    assert result["stdout"] == "gate ran"
    assert len(calls) == 1
    assert calls[0].command == command


def test_session_rpc_shell_and_wipe(tmp_path: Path) -> None:
    client, private, root, archive = _setup(tmp_path)
    assert client.get("/healthz").json()["status"] == "ok"
    tools = client.get("/tools").json()
    assert "run" in tools["rpc_ops"] and "export_tree" in tools["rpc_ops"]
    assert "python3" in tools["shell_binaries"] or "python" in tools["shell_binaries"]
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    assert not (root / "stale.txt").exists()
    assert (root / "a.txt").read_text() == "hi"
    # Stray-env cleanup must not delete the tracked template (#75).
    assert (root / ".env.example").read_text() == "KEY=placeholder\n"
    # busy
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 409
    headers = {"Authorization": "Bearer tok"}
    ping = client.post("/sessions/s1/rpc", content=PingRequest(id="p1").model_dump_json(), headers=headers)
    assert ping.status_code == 200 and ping.json()["result"]["op"] == "ping"
    assert client.post("/sessions/s1/rpc", content=PingRequest(id="p2").model_dump_json()).status_code == 401
    shell = client.post("/sessions/s1/shell", content=RunRequest(id="r1", command="pwd && cat a.txt", shell=True).model_dump_json(), headers=headers)
    assert shell.status_code == 202
    for _ in range(50):
        poll = client.get("/sessions/s1/shell/r1", headers=headers)
        if poll.json()["status"] == "done":
            break
        time.sleep(0.05)
    result = poll.json()["response"]["result"]
    assert result["exit_code"] == 0 and "hi" in result["stdout"]
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    assert list(root.iterdir()) == []


def test_forged_session_refused(tmp_path: Path) -> None:
    client, private, _, archive = _setup(tmp_path)
    body = _create(private, archive); body["admission_id"] = "evil"
    assert client.post("/sessions", json=body).status_code == 401


def test_session_role_is_covered_by_signature(tmp_path: Path) -> None:
    client, private, _, archive = _setup(tmp_path)
    body = _create(private, archive)
    body["session_role"] = "gate"
    assert client.post("/sessions", json=body).status_code == 401


def test_checkout_archive_hash_mismatch_refused(tmp_path: Path) -> None:
    # Archive swapped under a valid signature: signed hash no
    # longer matches the inline bytes, session setup refuses.
    client, private, root, archive = _setup(tmp_path)
    body = _create(private, archive)
    body["checkout_archive_b64"] = base64.b64encode(b"not the archive").decode()
    assert client.post("/sessions", json=body).status_code == 503
    assert list(root.iterdir()) == []


async def test_http_transport_round_trip(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"; checkout.mkdir(); (checkout / "a.txt").write_text("hi")
    private, public = generate_signing_keypair()
    root = tmp_path / "workspace"; root.mkdir()
    app = create_sandbox_app(public_key_pem=public, root=root)
    transport_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox")
    transport = await create_http_session(base_url="http://sandbox", admission_id="adm",
                                          checkout_archive=make_checkout_archive(checkout), private_key_pem=private,
                                          client=transport_client)
    resp = await transport.call(WriteBytesRequest(id="w1", path="/workspace/b.txt", data_b64="aGk="), timeout=10)
    assert resp.error is None
    run = await transport.call(RunRequest(id="r1", command="cat b.txt", shell=True), timeout=10)
    assert run.result is not None and run.result.op == "run"
    await transport.close()


def test_close_kills_shell_no_cross_session_contamination(tmp_path: Path) -> None:
    client, private, root, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    shell = client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="sleep 1; printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    )
    assert shell.status_code == 202
    time.sleep(0.2)
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 201
    time.sleep(1.2)
    assert not (root / "late.txt").exists()


def test_shell_poll_evicts_result(tmp_path: Path) -> None:
    client, private, _, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    client.post("/sessions/s1/shell", content=RunRequest(id="r1", command="true", shell=True).model_dump_json(), headers=headers)
    for _ in range(50):
        poll = client.get("/sessions/s1/shell/r1", headers=headers)
        if poll.json()["status"] == "done":
            break
        time.sleep(0.05)
    assert poll.json()["status"] == "done"
    assert client.get("/sessions/s1/shell/r1", headers=headers).status_code == 404


def test_shell_timeout_bounds_background_children(tmp_path: Path) -> None:
    from varsity.sandbox_worker import SandboxWorker
    worker = SandboxWorker(tmp_path)
    started = time.monotonic()
    resp = worker.handle(RunRequest(id="r", command="sleep 5 & echo done", shell=True, timeout=0.5))
    assert time.monotonic() - started < 3
    assert resp.error is None or resp.error.kind == "timeout"


def test_close_waits_for_delayed_shell_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Luna P1 reproduction: shell handler delayed until after close's
    # termination snapshot must not write into the next session.
    import varsity.sandbox_http as sandbox_http
    from varsity.sandbox_worker import SandboxWorker

    original = SandboxWorker.handle

    def delayed(
        self: SandboxWorker,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        time.sleep(0.5)
        return original(self, request, on_chunk=on_chunk, control=control)

    monkeypatch.setattr(SandboxWorker, "handle", delayed)
    client, private, root, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    shell = client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    )
    assert shell.status_code == 202
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    monkeypatch.undo()
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 201
    time.sleep(0.6)
    assert not (root / "late.txt").exists()
    assert sandbox_http.CLOSE_TIMEOUT_SECONDS > 0


def test_close_refuses_release_while_shell_thread_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import varsity.sandbox_http as sandbox_http
    from varsity.sandbox_worker import SandboxWorker

    original = SandboxWorker.handle

    def delayed(
        self: SandboxWorker,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        time.sleep(1.0)
        return original(self, request, on_chunk=on_chunk, control=control)

    monkeypatch.setattr(SandboxWorker, "handle", delayed)
    monkeypatch.setattr(sandbox_http, "CLOSE_TIMEOUT_SECONDS", 0.2)
    client, private, root, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    assert client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    ).status_code == 202
    # Thread still alive past the close bound: no release, still busy.
    assert client.delete("/sessions/s1", headers=headers).status_code == 503
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 409
    time.sleep(1.1)
    monkeypatch.undo()
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 201
    assert not (root / "late.txt").exists()


def test_expired_session_released_on_next_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #79: an abandoned session past TTL must not 409
    # forever; the next create terminates/wipes/releases it.
    import varsity.sandbox_http as sandbox_http

    client, private, root, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    (root / "residue.txt").write_text("abandoned")
    monkeypatch.setattr(sandbox_http, "SESSION_TTL_SECONDS", -1)
    # RPC/keepalive refuse the expired session...
    assert client.post("/sessions/s1/keepalive", headers=headers).status_code == 410
    # ...but create cleans it up and succeeds on a fresh workspace.
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 201
    assert not (root / "residue.txt").exists()
    assert (root / "a.txt").read_text() == "hi"


def test_expired_session_delete_close_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #79: DELETE on an expired session is cleanup, not RPC.
    import varsity.sandbox_http as sandbox_http

    client, private, root, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    monkeypatch.setattr(sandbox_http, "SESSION_TTL_SECONDS", -1)
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    assert list(root.iterdir()) == []
    monkeypatch.undo()
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 201


def test_expired_cleanup_failure_refuses_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #79: if the expired session's shell will not die,
    # cleanup fails closed (503, still busy), then a later create
    # retries the release once the thread is done.
    import varsity.sandbox_http as sandbox_http
    from varsity.sandbox_worker import SandboxWorker

    original = SandboxWorker.handle

    def delayed(
        self: SandboxWorker,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        time.sleep(1.0)
        return original(self, request, on_chunk=on_chunk, control=control)

    client, private, root, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    monkeypatch.setattr(SandboxWorker, "handle", delayed)
    monkeypatch.setattr(sandbox_http, "CLOSE_TIMEOUT_SECONDS", 0.2)
    assert client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    ).status_code == 202
    monkeypatch.setattr(sandbox_http, "SESSION_TTL_SECONDS", -1)
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 503
    time.sleep(1.1)
    monkeypatch.undo()
    monkeypatch.setattr(sandbox_http, "SESSION_TTL_SECONDS", -1)
    assert client.post("/sessions", json=_create(private, archive, "s2")).status_code == 201
    assert not (root / "late.txt").exists()


class _FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"{self.status_code}",
                request=httpx.Request("POST", "http://sandbox/x"),
                response=httpx.Response(self.status_code),
            )

    def json(self) -> dict[str, object]:
        return {}


class _FakeHttpClient:
    def __init__(self, *, keepalive_status: int = 200, delete_status: int = 200) -> None:
        self.keepalive_status = keepalive_status
        self.delete_status = delete_status
        self.posts: list[str] = []
        self.closed = False

    async def post(self, url: str, **kwargs: object) -> _FakeResponse:
        self.posts.append(url)
        if url.endswith("/keepalive"):
            return _FakeResponse(self.keepalive_status)
        return _FakeResponse(200)

    async def delete(self, url: str, **kwargs: object) -> _FakeResponse:
        return _FakeResponse(self.delete_status)

    async def aclose(self) -> None:
        self.closed = True


async def test_keepalive_exhaustion_latches_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #85: 3 failed keepalives latch; later calls raise
    # instead of paying for model work against a lost sandbox.
    import asyncio

    import varsity.sandbox_http as sandbox_http
    from pydantic_ai.workspaces import WorkspaceUnavailableError

    monkeypatch.setattr(sandbox_http, "KEEPALIVE_INTERVAL_SECONDS", 0.01)
    fake = _FakeHttpClient(keepalive_status=503)
    transport = HttpSandboxTransport(
        base_url="http://sandbox", session_id="s1", token="tok", client=fake
    )
    await transport.start_keepalive()
    for _ in range(100):
        if transport._keepalive_task is not None and transport._keepalive_task.done():
            break
        await asyncio.sleep(0.01)
    assert transport._keepalive_task is not None
    assert transport._keepalive_task.done()
    with pytest.raises(WorkspaceUnavailableError, match="keepalive lost"):
        await transport.call(PingRequest(id="p1"), timeout=5)
    # No RPC was attempted after the latch.
    assert all(url.endswith("/keepalive") for url in fake.posts)


async def test_close_raises_on_delete_failure_and_closes_owned_client() -> None:
    # Issue #85: a 503 DELETE raises (never looks successful) and
    # the owned client is closed in finally either way.
    fake = _FakeHttpClient(delete_status=503)
    transport = HttpSandboxTransport(
        base_url="http://sandbox", session_id="s1", token="tok",
        client=fake, owns_client=True,
    )
    with pytest.raises(httpx.HTTPStatusError):
        await transport.close()
    assert fake.closed


async def test_close_success_leaves_caller_client_open() -> None:
    fake = _FakeHttpClient(delete_status=200)
    transport = HttpSandboxTransport(
        base_url="http://sandbox", session_id="s1", token="tok", client=fake
    )
    await transport.close()
    assert not fake.closed


# --- #311: streamed shell, tree, read_many ---------------------------------


def test_shell_poll_interval_is_gone() -> None:
    import varsity.sandbox_http as sandbox_http

    assert not hasattr(sandbox_http, "SHELL_POLL_INTERVAL_SECONDS")


def test_shell_stream_pushes_output_before_completion(tmp_path: Path) -> None:
    client, private, _, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    started = client.post(
        "/sessions/s1/shell",
        content=RunRequest(
            id="stream1",
            command="printf 'one\\n'; sleep 1.2; printf 'two\\n'",
            shell=True,
        ).model_dump_json(),
        headers=headers,
    )
    assert started.status_code == 202
    frames: list[dict[str, Any]] = []
    output_at: float | None = None
    result_at = 0.0
    with client.websocket_connect(
        "/sessions/s1/shell/stream1/stream", headers=headers
    ) as ws:
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "output" and output_at is None:
                output_at = time.monotonic()
            if frame["type"] == "result":
                result_at = time.monotonic()
                break
    streamed = "".join(
        str(f["data"]) for f in frames if f["type"] == "output"
    )
    assert "one" in streamed
    result = frames[-1]["response"]["result"]
    assert result["stdout"] == "one\ntwo\n"
    assert result["exit_code"] == 0
    # The first output frame arrived while the command was still running.
    assert output_at is not None and result_at - output_at > 0.5


def test_shell_stream_terminate_control_ends_run(tmp_path: Path) -> None:
    client, private, _, archive = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private, archive)).status_code == 201
    started = client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="stream2", command=["sleep", "30"]).model_dump_json(),
        headers=headers,
    )
    assert started.status_code == 202
    began = time.monotonic()
    with client.websocket_connect(
        "/sessions/s1/shell/stream2/stream", headers=headers
    ) as ws:
        ws.send_json({"type": "terminate"})
        frame = ws.receive_json()
        while frame["type"] != "result":
            frame = ws.receive_json()
    assert time.monotonic() - began < 10
    assert frame["response"]["result"]["exit_code"] != 0


def test_tree_and_read_many_single_rpc(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "a.txt").write_text("hi")
    sub = checkout / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("bee")
    cache = checkout / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_text("junk")
    private, public = generate_signing_keypair()
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_sandbox_app(public_key_pem=public, root=root)
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok"}
    created = client.post(
        "/sessions", json=_create(private, make_checkout_archive(checkout))
    )
    assert created.status_code == 201
    tree = client.post(
        "/sessions/s1/rpc",
        content=TreeRequest(id="t1", path="/workspace").model_dump_json(),
        headers=headers,
    )
    assert tree.status_code == 200
    entries = tree.json()["result"]["entries"]
    paths = [entry["path"] for entry in entries]
    assert "/workspace/sub/b.txt" in paths
    assert not any("__pycache__" in path for path in paths)
    a_txt = next(entry for entry in entries if entry["path"] == "/workspace/a.txt")
    assert a_txt["is_dir"] is False and a_txt["size"] == 2
    many = client.post(
        "/sessions/s1/rpc",
        content=ReadManyRequest(
            id="m1",
            paths=["/workspace/a.txt", "/workspace/sub/b.txt", "/workspace/nope.txt"],
        ).model_dump_json(),
        headers=headers,
    )
    assert many.status_code == 200
    files = many.json()["result"]["files"]
    assert base64.b64decode(files[0]["data_b64"]) == b"hi"
    assert base64.b64decode(files[1]["data_b64"]) == b"bee"
    assert files[2]["data_b64"] is None and files[2]["error"]


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeHttp:
    def __init__(self, poll_payload: dict[str, Any] | None = None) -> None:
        self.posts: list[str] = []
        self.gets: list[str] = []
        self._poll_payload = poll_payload

    async def post(self, url: str, **_kwargs: Any) -> _FakeHttpResponse:
        self.posts.append(url)
        return _FakeHttpResponse({"shell_id": "r1"}, status_code=202)

    async def get(self, url: str, **_kwargs: Any) -> _FakeHttpResponse:
        self.gets.append(url)
        assert self._poll_payload is not None
        return _FakeHttpResponse(self._poll_payload)


class _FakeWs:
    def __init__(self, frames: list[str]) -> None:
        self._frames = frames
        self.sent: list[str] = []

    async def recv(self) -> str:
        if not self._frames:
            raise ConnectionError("closed")
        return self._frames.pop(0)

    async def send(self, data: str) -> None:
        self.sent.append(data)


class _FakeWsConnect:
    def __init__(self, ws: _FakeWs | Exception) -> None:
        self._ws = ws

    def __call__(self, url: str, headers: dict[str, str]) -> "_FakeWsConnect":
        return self

    async def __aenter__(self) -> _FakeWs:
        if isinstance(self._ws, Exception):
            raise self._ws
        return self._ws

    async def __aexit__(self, *_exc: Any) -> None:
        return None


def _run_frames() -> tuple[str, str]:
    response = RpcResponse(
        id="r1",
        result=RunResult(exit_code=0, stdout="ran", stderr="", duration_ms=1),
    )
    result_frame = json.dumps(
        {"type": "result", "response": json.loads(response.model_dump_json())}
    )
    output_frame = json.dumps({"type": "output", "stream": "stdout", "data": "ra"})
    return output_frame, result_frame


async def test_transport_run_streams_and_never_polls() -> None:
    output_frame, result_frame = _run_frames()
    http = _FakeHttp()
    transport = HttpSandboxTransport(
        base_url="http://sandbox.test",
        session_id="s1",
        token="tok",
        client=http,
        ws_connect=_FakeWsConnect(_FakeWs([output_frame, result_frame])),
    )
    result = await transport.call(RunRequest(id="r1", command=["true"]), timeout=30)
    assert isinstance(result.result, RunResult)
    assert result.result.stdout == "ran"
    assert len(http.posts) == 1
    assert http.gets == []


async def test_transport_dropped_stream_uses_status_fetch() -> None:
    _, result_frame = _run_frames()
    done = {"status": "done", "response": json.loads(result_frame)["response"]}
    http = _FakeHttp(poll_payload=done)
    transport = HttpSandboxTransport(
        base_url="http://sandbox.test",
        session_id="s1",
        token="tok",
        client=http,
        ws_connect=_FakeWsConnect(ConnectionError("dropped")),
    )
    result = await transport.call(RunRequest(id="r1", command=["true"]), timeout=30)
    assert isinstance(result.result, RunResult)
    assert result.result.stdout == "ran"
    assert len(http.gets) == 1

