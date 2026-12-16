from __future__ import annotations

import hashlib
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from varsity.sandbox_http import (
    SessionCreate,
    create_http_session,
    create_sandbox_app,
    generate_signing_keypair,
    sign_session,
)
from varsity.sandbox_rpc import PingRequest, RpcRequest, RpcResponse, RunRequest, WriteBytesRequest
from varsity.sandbox_worker import make_checkout_archive


class FakeCheckout:
    def __init__(self, archive: bytes) -> None:
        self.archive = archive
    def get(self, url: str, *, max_bytes: int | None = None) -> bytes:
        return self.archive
    def put(self, url: str, data: bytes) -> None:
        raise AssertionError


def _setup(tmp_path: Path) -> tuple[TestClient, str, Path]:
    checkout = tmp_path / "checkout"; checkout.mkdir()
    (checkout / "a.txt").write_text("hi")
    (checkout / ".env.example").write_text("KEY=placeholder\n")
    archive = make_checkout_archive(checkout)
    private, public = generate_signing_keypair()
    root = tmp_path / "workspace"; root.mkdir()
    (root / "stale.txt").write_text("old")
    app = create_sandbox_app(public_key_pem=public, root=root, checkout_http=FakeCheckout(archive))
    return TestClient(app), private, root


def _create(private: str, session: str = "s1", token: str = "tok") -> dict[str, object]:
    body = sign_session(private, SessionCreate(
        admission_id="adm1", session_id=session, checkout_url="https://x/checkout",
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        expires_at=time.time() + 300, signature_b64=""))
    return body.model_dump()


def test_session_rpc_shell_and_wipe(tmp_path: Path) -> None:
    client, private, root = _setup(tmp_path)
    assert client.get("/healthz").json()["status"] == "ok"
    tools = client.get("/tools").json()
    assert "run" in tools["rpc_ops"] and "export_tree" in tools["rpc_ops"]
    assert "python3" in tools["shell_binaries"] or "python" in tools["shell_binaries"]
    assert client.post("/sessions", json=_create(private)).status_code == 201
    assert not (root / "stale.txt").exists()
    assert (root / "a.txt").read_text() == "hi"
    # Stray-env cleanup must not delete the tracked template (#75).
    assert (root / ".env.example").read_text() == "KEY=placeholder\n"
    # busy
    assert client.post("/sessions", json=_create(private, "s2")).status_code == 409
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
    client, private, _ = _setup(tmp_path)
    body = _create(private); body["admission_id"] = "evil"
    assert client.post("/sessions", json=body).status_code == 401


async def test_http_transport_round_trip(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"; checkout.mkdir(); (checkout / "a.txt").write_text("hi")
    private, public = generate_signing_keypair()
    root = tmp_path / "workspace"; root.mkdir()
    app = create_sandbox_app(public_key_pem=public, root=root,
                             checkout_http=FakeCheckout(make_checkout_archive(checkout)))
    transport_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox")
    transport = await create_http_session(base_url="http://sandbox", admission_id="adm",
                                          checkout_url="https://x/c", private_key_pem=private,
                                          client=transport_client)
    resp = await transport.call(WriteBytesRequest(id="w1", path="/workspace/b.txt", data_b64="aGk="), timeout=10)
    assert resp.error is None
    run = await transport.call(RunRequest(id="r1", command="cat b.txt", shell=True), timeout=10)
    assert run.result is not None and run.result.op == "run"
    await transport.close()


def test_close_kills_shell_no_cross_session_contamination(tmp_path: Path) -> None:
    client, private, root = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private)).status_code == 201
    shell = client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="sleep 1; printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    )
    assert shell.status_code == 202
    time.sleep(0.2)
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    assert client.post("/sessions", json=_create(private, "s2")).status_code == 201
    time.sleep(1.2)
    assert not (root / "late.txt").exists()


def test_shell_poll_evicts_result(tmp_path: Path) -> None:
    client, private, _ = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private)).status_code == 201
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

    def delayed(self: SandboxWorker, request: RpcRequest) -> RpcResponse:
        time.sleep(0.5)
        return original(self, request)

    monkeypatch.setattr(SandboxWorker, "handle", delayed)
    client, private, root = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private)).status_code == 201
    shell = client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    )
    assert shell.status_code == 202
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    monkeypatch.undo()
    assert client.post("/sessions", json=_create(private, "s2")).status_code == 201
    time.sleep(0.6)
    assert not (root / "late.txt").exists()
    assert sandbox_http.CLOSE_TIMEOUT_SECONDS > 0


def test_close_refuses_release_while_shell_thread_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import varsity.sandbox_http as sandbox_http
    from varsity.sandbox_worker import SandboxWorker

    original = SandboxWorker.handle

    def delayed(self: SandboxWorker, request: RpcRequest) -> RpcResponse:
        time.sleep(1.0)
        return original(self, request)

    monkeypatch.setattr(SandboxWorker, "handle", delayed)
    monkeypatch.setattr(sandbox_http, "CLOSE_TIMEOUT_SECONDS", 0.2)
    client, private, root = _setup(tmp_path)
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/sessions", json=_create(private)).status_code == 201
    assert client.post(
        "/sessions/s1/shell",
        content=RunRequest(id="r1", command="printf late > late.txt", shell=True).model_dump_json(),
        headers=headers,
    ).status_code == 202
    # Thread still alive past the close bound: no release, still busy.
    assert client.delete("/sessions/s1", headers=headers).status_code == 503
    assert client.post("/sessions", json=_create(private, "s2")).status_code == 409
    time.sleep(1.1)
    monkeypatch.undo()
    assert client.delete("/sessions/s1", headers=headers).status_code == 200
    assert client.post("/sessions", json=_create(private, "s2")).status_code == 201
    assert not (root / "late.txt").exists()
