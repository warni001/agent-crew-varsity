"""Live logging: stage/model/tool lines, redacted, INFO visible."""

import logging
from pathlib import Path

import pytest

from tests.test_pipeline import ADMISSION, make_pipeline
from varsity.logsetup import configure_logging
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_rpc import (
    PingRequest,
    PingResult,
    RpcRequest,
    RpcResponse,
    RunRequest,
    RunResult,
    encode_request,
)
from varsity.sandbox_worker import MailboxServer, SandboxWorker


async def test_pipeline_stage_and_model_lines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline, _, _, _ = make_pipeline(tmp_path)
    with caplog.at_level(logging.INFO):
        outcome = await pipeline.run_task(ADMISSION)
    assert outcome.pr_number == 7
    text = caplog.text
    for needle in (
        "stage admission",
        "stage plan",
        "stage build",
        "stage test_gate",
        "exit=0",
        "stage review",
        "approved=True",
        "stage ship",
        "stage settle",
        "model request start role=planner",
        "model request finish role=builder",
        "cost_usd=",
    ):
        assert needle in text, needle


class _Transport:
    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        if isinstance(request, PingRequest):
            return RpcResponse(id=request.id, result=PingResult())
        return RpcResponse(
            id=request.id,
            result=RunResult(exit_code=0, stdout="secret-out", stderr="", duration_ms=3),
        )


async def test_tool_line_redacts_command_and_hides_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = RemoteSandboxBackend(_Transport(), execution_id="exec-1")
    with caplog.at_level(logging.INFO):
        await backend.wait_ready()
        result = await backend.run(
            ["curl", "https://x.test/?sig=supersecretvalue"], shell=False
        )
    assert result.exit_code == 0
    assert "sandbox worker ready" in caplog.text
    assert "tool op=run" in caplog.text
    assert "sig=[redacted]" in caplog.text
    assert "supersecretvalue" not in caplog.text
    assert "secret-out" not in caplog.text


class _Http:
    def __init__(self, request: bytes) -> None:
        self._request: bytes | None = request
        self.puts: list[bytes] = []

    def get(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        data, self._request = self._request, None
        return data

    def put(self, url: str, data: bytes) -> None:
        self.puts.append(data)


def test_worker_op_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    http = _Http(encode_request(PingRequest(id="r1")))
    server = MailboxServer(
        SandboxWorker(tmp_path), http, "https://x/req?sig=a", "https://x/res?sig=b"
    )
    with caplog.at_level(logging.INFO):
        assert server.serve_once() is True
    assert "sandbox op=ping" in caplog.text
    assert "sig=" not in caplog.text


def test_configure_logging_info_stdout() -> None:
    configure_logging()
    assert logging.getLogger("varsity.pipeline").isEnabledFor(logging.INFO)
    assert logging.getLogger("azure").level == logging.WARNING
