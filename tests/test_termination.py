"""Issue #220 termination semantics: one test per part not already
covered elsewhere. Part 1 (journal ordering) lives in
test_task_app.py::test_stop_mid_run_cancels_before_claim_journal and
test_stop_grace_bounds_cancellation_ignoring_runner.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import sys
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from pydantic_ai.workspaces import WorkspaceTimeoutError

from varsity.control import (
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    InMemoryControlStore,
    RowOperation,
    StoredRow,
)
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_http import (
    SessionCreate,
    create_http_session,
    create_sandbox_app,
    generate_signing_keypair,
    sign_session,
)
from varsity.sandbox_rpc import (
    PingRequest,
    ReadBytesResult,
    RpcRequest,
    RpcResponse,
    RunRequest,
    RunResult,
)
from varsity.sandbox_worker import SandboxWorker, make_checkout_archive
from varsity.github import GitHubEffects
from varsity.settlement import SettlementService


# -- part 2: subprocess lifecycle ------------------------------------


def _run_child(
    tmp_path: Path, script: str
) -> tuple[SandboxWorker, threading.Thread, list[RpcResponse], int]:
    worker = SandboxWorker(tmp_path, env={"PATH": os.environ["PATH"]})
    responses: list[RpcResponse] = []

    def run() -> None:
        responses.append(
            worker.handle(
                RunRequest(
                    id="r",
                    command=[sys.executable, "-c", script],
                    shell=False,
                )
            )
        )

    thread = threading.Thread(target=run)
    thread.start()
    ready = tmp_path / "ready"
    for _ in range(200):
        if ready.exists():
            break
        time.sleep(0.01)
    assert ready.exists(), "child never became ready"
    return worker, thread, responses, int(ready.read_text())


def test_cancellation_terminates_gracefully_and_reaps(tmp_path: Path) -> None:
    script = (
        "import os, signal, time, pathlib;"
        "signal.signal(signal.SIGTERM, lambda *a: "
        "(pathlib.Path('termed').write_text('yes'), exit(0)));"
        "pathlib.Path('ready').write_text(str(os.getpid()));"
        "time.sleep(60)"
    )
    worker, thread, responses, pid = _run_child(tmp_path, script)
    assert worker.terminate_active(timeout=4.0)
    thread.join(timeout=4)
    assert not thread.is_alive()
    # SIGTERM was delivered and handled (not SIGKILL first)...
    assert (tmp_path / "termed").read_text() == "yes"
    assert responses[0].error is None
    # ...and the child was reaped: no zombie, no survivor.
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_cancellation_kills_term_ignoring_child(tmp_path: Path) -> None:
    script = (
        "import os, signal, time, pathlib;"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        "pathlib.Path('ready').write_text(str(os.getpid()));"
        "time.sleep(60)"
    )
    worker, thread, _responses, pid = _run_child(tmp_path, script)
    started = time.monotonic()
    assert worker.terminate_active(timeout=1.0)
    assert time.monotonic() - started < 2.0  # bounded grace, then kill
    thread.join(timeout=4)
    assert not thread.is_alive()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# -- part 3: deadline propagation into the sandbox --------------------


class _RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[RpcRequest, float]] = []

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        self.calls.append((request, timeout))
        if request.op == "run":
            return RpcResponse(
                id=request.id,
                result=RunResult(
                    exit_code=0, stdout="", stderr="", duration_ms=1
                ),
            )
        return RpcResponse(
            id=request.id, result=ReadBytesResult(data_b64="aGk=")
        )


async def test_sandbox_calls_derive_timeout_from_admission_deadline() -> None:
    transport = _RecordingTransport()
    backend = RemoteSandboxBackend(
        transport,
        execution_id="exec",
        deadline=time.monotonic() + 5.0,
    )
    await backend.read_bytes("/workspace/a.txt")
    assert transport.calls[-1][1] <= 5.0  # not the 59-minute call bound

    await backend.run(["true"])  # unbounded shell gets remaining time
    request, timeout = transport.calls[-1]
    assert isinstance(request, RunRequest)
    assert request.timeout is not None and request.timeout <= 5.0
    assert timeout <= request.timeout + 30.0  # existing verdict margin

    await backend.run(["true"], timeout=9999.0)  # over-long is capped
    request, _ = transport.calls[-1]
    assert isinstance(request, RunRequest)
    assert request.timeout is not None and request.timeout <= 5.0


async def test_sandbox_call_past_deadline_never_reaches_transport() -> None:
    transport = _RecordingTransport()
    backend = RemoteSandboxBackend(
        transport,
        execution_id="exec",
        deadline=time.monotonic() - 1.0,
    )
    with pytest.raises(WorkspaceTimeoutError):
        await backend.read_bytes("/workspace/a.txt")
    assert transport.calls == []


# -- part 4: session-create identity reconciliation -------------------


def _sandbox_client(tmp_path: Path) -> tuple[Any, str, bytes]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "a.txt").write_text("hi")
    private, public = generate_signing_keypair()
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_sandbox_app(public_key_pem=public, root=root)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sandbox"
    )
    return client, private, make_checkout_archive(checkout)


class _FlakyCreateClient:
    """First POST /sessions fails in transport; later calls delegate."""

    def __init__(self, inner: Any, *, deliver_first: bool) -> None:
        self._inner = inner
        self._deliver_first = deliver_first
        self.calls: list[str] = []

    async def post(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(f"POST {url}")
        if len(self.calls) == 1:
            if self._deliver_first:
                await self._inner.post(url, **kwargs)  # create lands...
            raise httpx.ConnectError(  # ...but the response is lost
                "response lost",
                request=httpx.Request("POST", url),
            )
        return await self._inner.post(url, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(f"GET {url}")
        return await self._inner.get(url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> Any:
        return await self._inner.delete(url, **kwargs)


async def test_create_retry_adopts_landed_session_by_identity(
    tmp_path: Path,
) -> None:
    inner, private, archive = _sandbox_client(tmp_path)
    flaky = _FlakyCreateClient(inner, deliver_first=True)
    transport = await create_http_session(
        base_url="http://sandbox",
        admission_id="adm-220",
        checkout_archive=archive,
        private_key_pem=private,
        client=flaky,
    )
    # Query by identity happened before any second create, and no
    # second create was needed.
    assert [call.split()[0] for call in flaky.calls] == ["POST", "GET"]
    resp = await transport.call(PingRequest(id="p1"), timeout=10)
    assert resp.error is None
    await transport.close()
    await inner.aclose()


async def test_create_retry_recreates_same_identity_when_absent(
    tmp_path: Path,
) -> None:
    inner, private, archive = _sandbox_client(tmp_path)
    flaky = _FlakyCreateClient(inner, deliver_first=False)
    transport = await create_http_session(
        base_url="http://sandbox",
        admission_id="adm-220",
        checkout_archive=archive,
        private_key_pem=private,
        client=flaky,
    )
    # Proven absent by query, then recreated (same identity: the
    # server would 409 a consumed id, and this succeeded once).
    assert [call.split()[0] for call in flaky.calls] == ["POST", "GET", "POST"]
    resp = await transport.call(PingRequest(id="p1"), timeout=10)
    assert resp.error is None
    await transport.close()
    await inner.aclose()


# -- part 5: non-blocking sandbox setup -------------------------------


async def test_health_responsive_during_session_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner, private, archive = _sandbox_client(tmp_path)
    from varsity.sandbox_worker import extract_tree_archive as real_extract

    def slow_extract(data: bytes, dest: Path) -> None:
        time.sleep(0.4)  # blocking setup work
        real_extract(data, dest)

    monkeypatch.setattr(
        "varsity.sandbox_http.extract_tree_archive", slow_extract
    )
    body = sign_session(
        private,
        SessionCreate(
            admission_id="adm-220",
            session_id="s1",
            checkout_archive_b64=base64.b64encode(archive).decode(),
            checkout_sha256=hashlib.sha256(archive).hexdigest(),
            token_hash=hashlib.sha256(b"tok").hexdigest(),
            expires_at=time.time() + 300,
            signature_b64="",
        ),
    )
    create = asyncio.create_task(
        inner.post("/sessions", json=body.model_dump())
    )
    await asyncio.sleep(0.05)
    health = await asyncio.wait_for(inner.get("/healthz"), timeout=0.2)
    assert health.status_code == 200
    assert health.json()["busy"] == "true"  # setup in flight, loop free
    assert not create.done()
    assert (await create).status_code == 201
    await inner.aclose()


# -- part 6: stale recovery vs claim refresh --------------------------


class _InterleavingStore:
    """Refreshes the claim inside the recovery outcome transaction."""

    def __init__(self, inner: InMemoryControlStore) -> None:
        self._inner = inner
        self.armed = False
        self.refresh: Any = None

    async def get_row(self, key: str) -> StoredRow | None:
        return await self._inner.get_row(key)

    async def list_rows(self, prefix: str) -> list[StoredRow]:
        return await self._inner.list_rows(prefix)

    async def transact(
        self, operations: Sequence[RowOperation]
    ) -> list[StoredRow]:
        if self.armed and any(
            op.key.startswith("outcome:") for op in operations
        ):
            self.armed = False
            await self.refresh()  # live claim refresh wins the CAS race
        return await self._inner.transact(operations)


class _UnusedGitHub:
    async def get_issue(self, repo: str, number: int) -> Any:
        raise AssertionError("recovery must not reach GitHub")

    async def list_issue_comments(self, repo: str, number: int) -> Any:
        raise AssertionError("recovery must not reach GitHub")

    async def create_issue_comment(self, repo: str, number: int, body: str) -> Any:
        raise AssertionError("recovery must not reach GitHub")

    async def add_labels(self, repo: str, number: int, labels: list[str]) -> Any:
        raise AssertionError("recovery must not reach GitHub")

    async def remove_label(self, repo: str, number: int, label: str) -> Any:
        raise AssertionError("recovery must not reach GitHub")

    async def close_issue(self, repo: str, number: int) -> Any:
        raise AssertionError("recovery must not reach GitHub")


async def test_stale_recovery_loses_to_interleaved_claim_refresh() -> None:
    store = _InterleavingStore(InMemoryControlStore())
    journal = ControlJournal(store)
    await journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-1",
            repo="o/r",
            issue_number=7,
            delivery_id="d-1",
            generation="gen",
            status=AdmissionStatus.RUNNING,
            claim_id="claim-1",
            claimed_at=datetime.now(UTC) - timedelta(hours=2),  # stale
        ),
        DeliveryRecord(
            delivery_id="d-1",
            repo="o/r",
            issue_number=7,
            generation="gen",
            disposition="admitted",
            admission_id="adm-1",
        ),
        expected_issue=None,
    )

    async def refresh() -> None:
        await journal.update_admission_retry(
            "adm-1", claimed_at=datetime.now(UTC)
        )

    store.refresh = refresh
    store.armed = True
    settlement = SettlementService(
        journal, cast(GitHubEffects, _UnusedGitHub())
    )
    results = await settlement.reconcile_all()
    # Recovery and refresh cannot both win: refresh landed inside
    # the outcome transaction, so no outcome was journaled and the
    # admission is still RUNNING under its live claim.
    assert results == []
    assert await journal.get_outcome("adm-1") is None
    admission = await journal.get_admission("adm-1")
    assert admission is not None
    assert admission.status is AdmissionStatus.RUNNING
    assert admission.claimed_at is not None
    assert datetime.now(UTC) - admission.claimed_at < timedelta(minutes=1)
