"""Live logging: stage/model/tool lines, redacted, INFO visible."""

import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)

from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from varsity.agents import _LogNarration, _connection_retry, run_role
from varsity.logsetup import configure_logging
from varsity.models import AdmissionDeps, Role
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_rpc import (
    PingRequest,
    PingResult,
    RpcRequest,
    RpcResponse,
    RunRequest,
    RunResult,
)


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


async def test_streamed_role_request_emits_attempt_marker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def response(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(),
            model_name="stream-test",
        )

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        yield "ok"

    agent = Agent(
        FunctionModel(
            response, stream_function=stream, model_name="stream-test"
        ),
        deps_type=AdmissionDeps,
        capabilities=[_connection_retry()],
    )
    with (
        caplog.at_level(logging.INFO, logger="varsity.agents"),
        override_allow_model_requests(True),
    ):
        result = await run_role(
            agent,
            "respond",
            role=Role.PLANNER,
            streamed=True,
            deps=AdmissionDeps(admission_id="stream-log", role=Role.PLANNER),
        )

    assert result.output == "ok"
    assert any(
        "model request attempt role=planner" in record.getMessage()
        and "attempt=1/3" in record.getMessage()
        and "outcome=success" in record.getMessage()
        for record in caplog.records
    )


def test_configure_logging_info_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Defaults preserve current live values exactly (issue #248).
    monkeypatch.delenv("VARSITY_LOG_LEVEL", raising=False)
    monkeypatch.delenv("VARSITY_LOG_LEVEL_SDK", raising=False)
    configure_logging()
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("varsity.pipeline").isEnabledFor(logging.INFO)
    for name in ("azure", "httpx", "httpcore", "openai"):
        assert logging.getLogger(name).level == logging.WARNING


def test_configure_logging_level_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VARSITY_LOG_LEVEL", "debug")
    monkeypatch.setenv("VARSITY_LOG_LEVEL_SDK", "ERROR")
    try:
        configure_logging()
        assert logging.getLogger().level == logging.DEBUG
        for name in ("azure", "httpx", "httpcore", "openai"):
            assert logging.getLogger(name).level == logging.ERROR
    finally:
        monkeypatch.delenv("VARSITY_LOG_LEVEL")
        monkeypatch.delenv("VARSITY_LOG_LEVEL_SDK")
        configure_logging()


@pytest.mark.parametrize(
    "variable", ["VARSITY_LOG_LEVEL", "VARSITY_LOG_LEVEL_SDK"]
)
def test_configure_logging_invalid_level_fails_loud(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.delenv("VARSITY_LOG_LEVEL", raising=False)
    monkeypatch.delenv("VARSITY_LOG_LEVEL_SDK", raising=False)
    configure_logging()
    monkeypatch.setenv(variable, "chatty")
    with pytest.raises(ValueError, match=variable):
        configure_logging()
    # Validated before any logger is touched: defaults intact.
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("azure").level == logging.WARNING
