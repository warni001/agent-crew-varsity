"""Live logging: stage/model/tool lines, redacted, INFO visible."""

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)

from varsity.agents import _LogNarration
from varsity.logsetup import configure_logging
from varsity.models import Role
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


async def test_narration_and_thinking_log_by_role_and_ignore_other_parts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    capability = _LogNarration(Role.PLANNER)
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        await capability.after_model_request(
            None,
            request_context=None,
            response=ModelResponse(
                parts=[
                    TextPart(
                        "I will inspect the target\n\n"
                        "  I will keep this spacing  \n\n"
                        "   \n"
                        "I will report the result"
                    ),
                    ThinkingPart(
                        "I should inspect the target\n\n"
                        "  I should keep this spacing  \n\n"
                        "I should report the result"
                    ),
                    ThinkingPart(""),
                    ToolCallPart(tool_name="read_file", args={"path": "x.py"}),
                ]
            ),
        )
    assert [record.getMessage() for record in caplog.records] == [
        "narration role=planner I will inspect the target",
        "narration role=planner   I will keep this spacing  ",
        "narration role=planner " + " " * 3,
        "narration role=planner I will report the result",
        "thinking role=planner I should inspect the target",
        "thinking role=planner   I should keep this spacing  ",
        "thinking role=planner I should report the result",
    ]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        await capability.after_model_request(
            None,
            request_context=None,
            response=SimpleNamespace(
                parts=[
                    ToolReturnPart(
                        tool_name="read_file",
                        content="file contents",
                        tool_call_id="call-1",
                    )
                ]
            ),
        )
    assert not caplog.records


def test_configure_logging_info_stdout() -> None:
    configure_logging()
    assert logging.getLogger("varsity.pipeline").isEnabledFor(logging.INFO)
    assert logging.getLogger("azure").level == logging.WARNING
