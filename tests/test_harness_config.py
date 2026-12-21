"""Harness configuration: dollar gate is sole cost authority; values pinned."""

import asyncio
import logging
import warnings

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import check_allow_model_requests
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness import HarnessDeprecationWarning
from pydantic_ai_harness.compaction import ContextUsageMeasuredEvent

from varsity.agents import (
    ROLE_DEFAULT_EFFORT,
    BUILDER_USAGE_LIMITS,
    NO_USAGE_LIMITS,
    AgentConfig,
    _LogContextUsage,
    _read_file_key,
    build_builder_agent,
    build_role_agents,
)
from varsity.gate import SpendGate
from varsity.models import Role
from varsity.prices import MissingUsageError, PriceTable


def test_suite_guards_block_model_requests_and_harness_deprecations() -> None:
    with pytest.raises(RuntimeError, match="Model requests are not allowed"):
        check_allow_model_requests()
    with pytest.raises(HarnessDeprecationWarning, match="test harness deprecation"):
        warnings.warn("test harness deprecation", HarnessDeprecationWarning)


def test_builder_limits_per_request_backstop_only() -> None:
    # Sole token limit: bounds the spend gate's crossing call and guards
    # overflow while Sol's window is unverified. No request/tool/output
    # or cumulative-input caps -- the dollar gate is cost authority.
    assert BUILDER_USAGE_LIMITS.per_request_input_tokens_limit == 200_000
    assert BUILDER_USAGE_LIMITS.request_limit is None
    assert BUILDER_USAGE_LIMITS.tool_calls_limit is None
    assert BUILDER_USAGE_LIMITS.input_tokens_limit is None
    assert BUILDER_USAGE_LIMITS.output_tokens_limit is None
    # Tool-free roles: no limits at all, explicit so the core default
    # request_limit=50 does not silently return.
    assert NO_USAGE_LIMITS.request_limit is None
    assert NO_USAGE_LIMITS.per_request_input_tokens_limit is None


def test_no_role_output_cap() -> None:
    # Owner Dec 21, 2026: no max_tokens on any role -- reasoning
    # tokens count against it, so a cap can waste the input spend
    # generating nothing. The dollar gate governs.
    from pydantic_ai.models import Model
    from pydantic_ai.models.test import TestModel
    from pydantic_ai_harness.spend_limits import InMemorySpendStore

    models: dict[Role, Model] = {
        role: TestModel(call_tools=[])
        for role in Role
        if role is not Role.DIAGNOSIS
    }
    agents = build_role_agents(
        SpendGate(InMemorySpendStore(), PriceTable.load_default()),
        AgentConfig(foundry_endpoint="https://example.invalid"),
        models=models,
    )
    for agent in (
        agents.planner,
        agents.builder,
        agents.reviewer,
        agents.fault_router,
        agents.auditor,
    ):
        settings = agent.model_settings
        assert isinstance(settings, dict)
        assert "max_tokens" not in settings


def test_default_efforts() -> None:
    config = AgentConfig.from_env({"FOUNDRY_ENDPOINT": "https://x.openai.azure.com"})
    assert config.planner.reasoning_effort == "max"
    assert config.auditor.reasoning_effort == "max"
    assert config.builder.reasoning_effort == "max"
    assert config.reviewer.reasoning_effort == "max"
    assert ROLE_DEFAULT_EFFORT[Role.REVIEWER] == "max"


def test_read_file_key_includes_range() -> None:
    call = ToolCallPart(
        tool_name="read_file", args={"path": "a.py", "offset": 10, "limit": 50}
    )
    assert _read_file_key(call) == "a.py:10:50"
    assert _read_file_key(ToolCallPart(tool_name="shell", args={"command": "cat a.py"})) is None
    assert _read_file_key(ToolCallPart(tool_name="read_file", args="not json")) is None


def test_missing_usage_cases_distinct() -> None:
    table = PriceTable.load_default()
    with pytest.raises(MissingUsageError, match="usage is None"):
        table.price_usage("gpt-6.2-sol", None)
    with pytest.raises(MissingUsageError, match="unmeasured_requests=1"):
        table.price_usage("gpt-6.2-sol", RequestUsage(unmeasured_requests=1))
    with pytest.raises(MissingUsageError, match="zero input/output"):
        table.price_usage("gpt-6.2-sol", RequestUsage())


def test_builder_construction_no_deprecation_warning() -> None:
    async def respond(messages: object, info: object) -> ModelResponse:
        return ModelResponse(parts=[TextPart("x")])

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        build_builder_agent(FunctionModel(respond))


def test_context_usage_event_logged(caplog: pytest.LogCaptureFixture) -> None:
    event = ContextUsageMeasuredEvent(
        used_tokens=123, window_tokens=200_000, resolved=False, fraction=0.000615
    )
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        asyncio.run(_LogContextUsage()._measured(None, event))  # type: ignore[arg-type]
    assert "used_tokens=123" in caplog.text
    assert "resolved=False" in caplog.text
