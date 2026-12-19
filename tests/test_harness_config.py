"""Harness configuration owner-approved Dec 19, 2026: resolved values pinned."""

import pytest
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.usage import RequestUsage

from varsity.agents import (
    ROLE_DEFAULT_EFFORT,
    ROLE_MAX_TOKENS,
    ROLE_USAGE_LIMITS,
    AgentConfig,
    _read_file_key,
)
from varsity.models import Role
from varsity.prices import MissingUsageError, PriceTable


def test_role_limits_below_price_tier_step() -> None:
    for limits in ROLE_USAGE_LIMITS.values():
        assert limits.per_request_input_tokens_limit == 200_000
        assert limits.input_tokens_limit is None  # cache reads not punished
    assert ROLE_USAGE_LIMITS[Role.BUILDER].request_limit == 40
    assert ROLE_MAX_TOKENS[Role.BUILDER] == 32_768


def test_default_efforts() -> None:
    config = AgentConfig.from_env({"FOUNDRY_ENDPOINT": "https://x.openai.azure.com"})
    assert config.planner.reasoning_effort == "high"
    assert config.auditor.reasoning_effort == "high"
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
        table.price_usage("gpt-6-2-sol", None)
    with pytest.raises(MissingUsageError, match="unmeasured_requests=1"):
        table.price_usage("gpt-6-2-sol", RequestUsage(unmeasured_requests=1))
    with pytest.raises(MissingUsageError, match="zero input/output"):
        table.price_usage("gpt-6-2-sol", RequestUsage())
