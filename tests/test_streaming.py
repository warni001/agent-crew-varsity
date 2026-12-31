"""Issue #281: role runs stream; usage and tool semantics pinned.

- The OpenAI chat wire request carries stream=true and
  stream_options.include_usage=true, and the gate ledger records
  the streamed usage chunk's tokens (not an estimate).
- A tool call streamed as partial deltas executes exactly once,
  with the complete assembled arguments.
- A mid-stream connection failure propagates as
  ModelConnectionError (today's stall semantics): the gate is
  not blocked by a phantom zero-usage record and the request's
  unresolved flag stays standing.
"""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic_ai import Agent, RunContext
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.exceptions import ModelConnectionError
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai_harness.spend_limits import InMemorySpendStore
from typing import cast

from varsity.agents import HarnessConfig, _connection_retry, run_role_streamed
from varsity.gate import SpendGate
from varsity.models import AdmissionDeps, Role
from price_fixture import price_table

_DEPS = AdmissionDeps(admission_id="stream-adm", role=Role.PLANNER)

_TEST_KEY = "sk" + "-test"


def _gate() -> SpendGate:
    return SpendGate(
        InMemorySpendStore(),
        price_table(),
        total_stop_usd=None,
        deadline=None,
        task_cap_usd=Decimal("3"),
    )


async def test_streamed_request_pins_include_usage_and_ledger_tokens() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))

        def chunk(delta: dict[str, Any], usage: Any = None) -> str:
            body: dict[str, Any] = {
                "id": "x",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "gpt-6.2-sol",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": None}
                ],
            }
            if usage is not None:
                body["usage"] = usage
            return "data: " + json.dumps(body) + "\n\n"

        sse = (
            chunk({"role": "assistant", "content": "o"})
            + chunk({"content": "k"})
            + chunk(
                {},
                usage={
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            content=sse,
            headers={"content-type": "text/event-stream"},
        )

    client = AsyncOpenAI(
        base_url="https://example.invalid/v1",
        api_key=_TEST_KEY,
        http_client=cast(
            Any, httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ),
    )
    model = OpenAIChatModel(
        "gpt-6.2-sol", provider=OpenAIProvider(openai_client=client)
    )
    gate = _gate()
    agent: Agent[AdmissionDeps, str] = Agent(
        model,
        deps_type=AdmissionDeps,
        output_type=str,
        capabilities=[gate.capability()],
    )
    with override_allow_model_requests(True):
        result = await run_role_streamed(
            agent, "hi", role=Role.PLANNER, deps=_DEPS
        )
    assert result.output == "ok"
    assert len(seen) == 1
    assert seen[0]["stream"] is True
    assert seen[0]["stream_options"]["include_usage"] is True
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].input_tokens == 10
    assert events[0].output_tokens == 5
    assert events[0].estimated is False


async def test_streamed_tool_call_executes_once_with_complete_args() -> None:
    calls: list[dict[str, Any]] = []

    async def record(ctx: RunContext[AdmissionDeps], payload: str, count: int) -> str:
        calls.append({"payload": payload, "count": count})
        return "recorded"

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> Any:
        has_return = any(
            isinstance(part, ToolReturnPart)
            for message in messages
            for part in message.parts
        )
        if has_return:
            yield "done"
            return
        # One tool call split across two deltas: neither delta
        # alone is valid JSON for the call.
        args = json.dumps({"payload": "complete-args", "count": 7})
        yield {0: DeltaToolCall(name="record", json_args=args[:20])}
        yield {0: DeltaToolCall(json_args=args[20:])}

    async def unused(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("streamed run must use stream_function")

    model = FunctionModel(unused, stream_function=stream, model_name="gpt-6.2-sol")
    agent: Agent[AdmissionDeps, str] = Agent(
        model,
        deps_type=AdmissionDeps,
        output_type=str,
        tools=[record],
    )
    with override_allow_model_requests(True):
        result = await run_role_streamed(
            agent, "go", role=Role.BUILDER, deps=_DEPS
        )
    assert result.output == "done"
    assert calls == [{"payload": "complete-args", "count": 7}]


async def test_mid_stream_connection_error_keeps_stall_semantics() -> None:
    async def stream(messages: list[ModelMessage], info: AgentInfo) -> Any:
        yield "partial"
        raise ModelConnectionError("gpt-6.2-sol", "connection dropped")

    async def unused(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("streamed run must use stream_function")

    model = FunctionModel(unused, stream_function=stream, model_name="gpt-6.2-sol")
    gate = _gate()
    agent: Agent[AdmissionDeps, str] = Agent(
        model,
        deps_type=AdmissionDeps,
        output_type=str,
        capabilities=[gate.capability()],
    )
    with override_allow_model_requests(True):
        with pytest.raises(ModelConnectionError):
            await run_role_streamed(agent, "go", role=Role.PLANNER, deps=_DEPS)
    # No phantom zero-usage record, no admission block; the
    # unresolved flag stands for the dead request, exactly as a
    # non-streamed connection failure leaves it.
    assert gate.blocked_reason is None
    assert await gate.ledger.events() == []
    assert await gate.unresolved_for("stream-adm") is not None


async def test_mid_stream_connection_error_retries_with_installed_capability() -> None:
    # Issue #290: with the _connection_retry capability installed,
    # a ModelConnectionError raised after the first streamed delta
    # is retried under that policy and the run completes -- parity
    # with the non-streamed path.
    calls = 0

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            yield "partial"
            raise ModelConnectionError("gpt-6.2-sol", "connection dropped")
        yield "recovered"

    async def unused(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("streamed run must use stream_function")

    model = FunctionModel(unused, stream_function=stream, model_name="gpt-6.2-sol")
    harness = HarnessConfig(
        connection_retry_max_attempts=3,
        connection_retry_initial_delay_seconds=0,
        connection_retry_max_delay_seconds=0,
    )
    agent: Agent[AdmissionDeps, str] = Agent(
        model,
        deps_type=AdmissionDeps,
        output_type=str,
        capabilities=[_connection_retry(harness)],
    )
    with override_allow_model_requests(True):
        result = await run_role_streamed(
            agent, "go", role=Role.PLANNER, deps=_DEPS
        )
    assert result.output == "recovered"
    assert calls == 2


async def test_streamed_text_response_usage_from_function_model() -> None:
    # The fake-model shape the pipeline tests use: text streamed
    # in chunks assembles into the full output.
    async def stream(messages: list[ModelMessage], info: AgentInfo) -> Any:
        yield "Hello, "
        yield "streamed world."

    async def unused(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("streamed run must use stream_function")

    model = FunctionModel(unused, stream_function=stream, model_name="gpt-6.2-sol")
    agent: Agent[AdmissionDeps, str] = Agent(
        model, deps_type=AdmissionDeps, output_type=str
    )
    with override_allow_model_requests(True):
        result = await run_role_streamed(
            agent, "go", role=Role.REVIEWER, deps=_DEPS
        )
    assert result.output == "Hello, streamed world."
