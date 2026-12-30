"""Harness configuration: dollar gate is sole cost authority; values pinned."""

from decimal import Decimal
import asyncio
import logging
import warnings
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import check_allow_model_requests
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness import HarnessDeprecationWarning
from pydantic_ai_harness.compaction import ContextUsageMeasuredEvent
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.agents import (
    JUDGE_DEFAULT_DEPLOYMENT,
    JUDGE_DEFAULT_EFFORT,
    ROLE_DEFAULT_EFFORT,
    ROLE_DEFAULT_DEPLOYMENT,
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
from price_fixture import price_table


def test_suite_guards_block_model_requests_and_harness_deprecations() -> None:
    with pytest.raises(RuntimeError, match="Model requests are not allowed"):
        check_allow_model_requests()
    with pytest.raises(HarnessDeprecationWarning, match="test harness deprecation"):
        warnings.warn("test harness deprecation", HarnessDeprecationWarning)


def test_no_usage_limits_any_role() -> None:
    # Tooling never enforces spending; the dollar gate alone does.
    # Explicit request_limit=None so the core default 50 does not
    # silently return.
    assert NO_USAGE_LIMITS.request_limit is None
    assert NO_USAGE_LIMITS.per_request_input_tokens_limit is None
    assert NO_USAGE_LIMITS.tool_calls_limit is None
    assert NO_USAGE_LIMITS.input_tokens_limit is None
    assert NO_USAGE_LIMITS.output_tokens_limit is None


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
        SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3")),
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
    env = {"FOUNDRY_ENDPOINT": "https://x.openai.azure.com"}
    config = AgentConfig.from_env(env)
    direct = AgentConfig(foundry_endpoint="https://x")
    assert config.planner.reasoning_effort == "max"
    assert config.auditor.reasoning_effort == "max"
    assert config.builder.reasoning_effort == "max"
    assert config.reviewer.reasoning_effort == "max"
    assert ROLE_DEFAULT_EFFORT[Role.REVIEWER] == "max"
    assert ROLE_DEFAULT_EFFORT[Role.AUDITOR] == "max"
    assert ROLE_DEFAULT_DEPLOYMENT[Role.PLANNER] == "gpt-6-luna"
    assert set(ROLE_DEFAULT_DEPLOYMENT.values()) == {"gpt-6-luna"}
    assert config.planner.deployment == "gpt-6-luna"
    assert config.builder.deployment == "gpt-6-luna"
    assert config.reviewer.deployment == "gpt-6-luna"
    assert config.auditor.deployment == "gpt-6-luna"
    assert direct.planner.deployment == "gpt-6-luna"
    assert direct.planner.reasoning_effort == "max"
    assert direct.judge.deployment == JUDGE_DEFAULT_DEPLOYMENT == "gpt-6.3-astra"
    assert direct.judge.reasoning_effort == JUDGE_DEFAULT_EFFORT == "medium"

    planner_override = AgentConfig.from_env(
        {
            **env,
            "VARSITY_PLANNER_MODEL": "gpt-6.3-astra",
            "VARSITY_PLANNER_REASONING_EFFORT": "HIGH",
        }
    )
    assert planner_override.planner.deployment == "gpt-6.3-astra"
    assert planner_override.planner.reasoning_effort == "high"
    with pytest.raises(ValueError, match="VARSITY_PLANNER_MODEL must not be blank"):
        AgentConfig.from_env({**env, "VARSITY_PLANNER_MODEL": " "})
    with pytest.raises(ValueError, match="VARSITY_PLANNER_REASONING_EFFORT"):
        AgentConfig.from_env({**env, "VARSITY_PLANNER_REASONING_EFFORT": "invalid"})

    auditor_override = AgentConfig.from_env(
        {
            "FOUNDRY_ENDPOINT": "https://x.openai.azure.com",
            "VARSITY_AUDITOR_MODEL": "gpt-6.3-astra",
            "VARSITY_AUDITOR_REASONING_EFFORT": "high",
        }
    )
    assert auditor_override.auditor.deployment == "gpt-6.3-astra"
    assert auditor_override.auditor.reasoning_effort == "high"


def test_judge_deployment_is_independent_of_reviewer() -> None:
    env = {
        "FOUNDRY_ENDPOINT": "https://x.openai.azure.com",
        "VARSITY_REVIEWER_MODEL": "gpt-6-luna",
    }
    default = AgentConfig.from_env(env, price_table())
    assert default.judge_enabled is False
    assert AgentConfig.from_env({**env, "VARSITY_JUDGE": "on"}).judge_enabled is True
    with pytest.raises(ValueError, match="VARSITY_JUDGE must be on or off"):
        AgentConfig.from_env({**env, "VARSITY_JUDGE": "yes"})
    assert default.judge.deployment == JUDGE_DEFAULT_DEPLOYMENT == "gpt-6.3-astra"
    assert default.judge.reasoning_effort == JUDGE_DEFAULT_EFFORT == "medium"

    override = AgentConfig.from_env(
        {
            **env,
            "VARSITY_JUDGE_MODEL": "gpt-6.2-sol",
            "VARSITY_JUDGE_REASONING_EFFORT": "HIGH",
        }
    )
    assert override.judge.deployment == "gpt-6.2-sol"
    assert override.judge.reasoning_effort == "high"
    assert override.reviewer.deployment == default.reviewer.deployment == "gpt-6-luna"

    reviewer_override = AgentConfig.from_env(
        {**env, "VARSITY_REVIEWER_MODEL": "gpt-6.2-sol"}
    )
    assert reviewer_override.judge.deployment == default.judge.deployment
    assert reviewer_override.judge.reasoning_effort == default.judge.reasoning_effort
    assert reviewer_override.reviewer.deployment == "gpt-6.2-sol"
    assert reviewer_override.builder.deployment == "gpt-6-luna"
    assert reviewer_override.planner.deployment == "gpt-6-luna"
    assert reviewer_override.auditor.deployment == "gpt-6-luna"
    with pytest.raises(ValueError, match="VARSITY_JUDGE_MODEL must not be blank"):
        AgentConfig.from_env({**env, "VARSITY_JUDGE_MODEL": " "})
    with pytest.raises(ValueError, match="VARSITY_JUDGE_REASONING_EFFORT"):
        AgentConfig.from_env({**env, "VARSITY_JUDGE_REASONING_EFFORT": " "})

    gate = SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    # Judge off by default (D3): no capability until opted in.
    off_agents = build_role_agents(gate, default)
    assert not any(
        type(capability).__name__ == "_ChargedTrajectoryJudge"
        for capability in off_agents.builder.root_capability.capabilities
    )
    default = AgentConfig.from_env({**env, "VARSITY_JUDGE": "on"}, price_table())
    override = AgentConfig.from_env(
        {**env, "VARSITY_JUDGE": "on",
         "VARSITY_JUDGE_MODEL": "gpt-6.2-sol",
         "VARSITY_JUDGE_REASONING_EFFORT": "HIGH"},
        price_table(),
    )
    reviewer_override = AgentConfig.from_env(
        {**env, "VARSITY_JUDGE": "on", "VARSITY_REVIEWER_MODEL": "gpt-6.2-sol"},
        price_table(),
    )
    for config, deployment, effort, reviewer_deployment in (
        (default, JUDGE_DEFAULT_DEPLOYMENT, "medium", "gpt-6-luna"),
        (override, "gpt-6.2-sol", "high", "gpt-6-luna"),
        (reviewer_override, JUDGE_DEFAULT_DEPLOYMENT, "medium", "gpt-6.2-sol"),
    ):
        agents = build_role_agents(gate, config)
        root: Any = agents.builder.root_capability
        judge = next(
            capability
            for capability in root.capabilities
            if type(capability).__name__ == "_ChargedTrajectoryJudge"
        )
        judge_model = judge._judge.model
        reviewer_model = agents.reviewer.model
        assert judge.deployment == deployment
        judge_settings: Any = judge._judge.model_settings
        assert judge_settings["openai_reasoning_effort"] == effort
        assert isinstance(judge_model, OpenAIResponsesModel)
        assert judge_model.model_name == deployment
        assert isinstance(reviewer_model, OpenAIResponsesModel)
        assert reviewer_model.model_name == reviewer_deployment


def test_read_file_key_includes_range() -> None:
    call = ToolCallPart(
        tool_name="read_file", args={"path": "a.py", "offset": 10, "limit": 50}
    )
    assert _read_file_key(call) == "a.py:10:50"
    assert _read_file_key(ToolCallPart(tool_name="shell", args={"command": "cat a.py"})) is None
    assert _read_file_key(ToolCallPart(tool_name="read_file", args="not json")) is None


def test_missing_usage_cases_distinct() -> None:
    table = price_table()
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


# Harness tuning config (issue #244): defaults are exactly the
# literals live before they became config; overrides reach the
# constructed capabilities; invalid values fail loud.
_HARNESS_ENV_DEFAULTS = {
    "VARSITY_BUILDER_COMPACTION_TOKENS": "60000",
    "VARSITY_BUILDER_LOOP_WINDOW": "25",
    "VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD": "3",
    "VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD": "2",
    "VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD": "2",
    "VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD": "2",
    "VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD": "3",
    "VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS": "180",
    "VARSITY_BUILDER_AUTONOMY": "max",
    "VARSITY_BUILDER_CACHING": "on",
    "VARSITY_BUILDER_WARN_ON_CACHE_BUSTS": "off",
    "VARSITY_ROLE_TOOL_RETRIES": "1",
    "VARSITY_ROLE_OUTPUT_RETRIES": "1",
    "VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS": "3",
    "VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS": "0.1",
    "VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS": "0.1",
}


def _capability(agent: Any, name: str) -> Any:
    return next(
        c for c in agent.root_capability.capabilities
        if type(c).__name__ == name
    )


def test_harness_defaults_match_pre_config_literals() -> None:
    from pydantic_ai.models.test import TestModel

    from varsity.agents import HarnessConfig

    assert HarnessConfig.from_env({}) == HarnessConfig()
    assert HarnessConfig.from_env(_HARNESS_ENV_DEFAULTS) == HarnessConfig()
    agent = build_builder_agent(TestModel())
    assert _capability(agent, "CompactionThreshold").tokens == 60_000
    loops = _capability(agent, "DetectLoops")
    assert (loops.window, loops.repeated_call_threshold) == (25, 3)
    assert loops.repeated_result_threshold == 2
    assert loops.alternating_calls_threshold == 2
    assert loops.repeated_text_threshold == 2
    assert loops.repeated_parallel_call_threshold == 3
    assert loops.action == "nudge"
    assert _capability(agent, "WrapUpAtLimits").timeout_margin == 180.0
    assert _capability(agent, "WarnOnCacheBusts").warn is False
    assert any(
        type(c).__name__ == "_DefaultCaching"
        for c in agent.root_capability.capabilities
    )
    assert "Work fully autonomously" in _capability(
        agent, "_CoderGuidance"
    ).guidance
    retry = _capability(agent, "RetryOnModelErrors")
    assert (retry.max_attempts, retry.initial_delay, retry.max_delay) == (
        3, 0.1, 0.1,
    )
    assert agent._max_tool_retries == 1
    assert agent._max_output_retries == 1


def test_harness_overrides_reach_capabilities() -> None:
    from pydantic_ai.models.test import TestModel

    env = {
        "FOUNDRY_ENDPOINT": "https://x.openai.azure.com",
        "VARSITY_BUILDER_COMPACTION_TOKENS": "12345",
        "VARSITY_BUILDER_LOOP_WINDOW": "30",
        "VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD": "4",
        "VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD": "5",
        "VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD": "6",
        "VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD": "7",
        "VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD": "8",
        "VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS": "42.5",
        "VARSITY_BUILDER_AUTONOMY": "low",
        "VARSITY_BUILDER_CACHING": "off",
        "VARSITY_BUILDER_WARN_ON_CACHE_BUSTS": "on",
        "VARSITY_ROLE_TOOL_RETRIES": "2",
        "VARSITY_ROLE_OUTPUT_RETRIES": "3",
        "VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS": "5",
        "VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS": "0.25",
        "VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS": "2",
    }
    config = AgentConfig.from_env(env)
    agent = build_builder_agent(TestModel(), harness=config.harness)
    assert _capability(agent, "CompactionThreshold").tokens == 12345
    loops = _capability(agent, "DetectLoops")
    assert (loops.window, loops.repeated_call_threshold) == (30, 4)
    assert loops.repeated_result_threshold == 5
    assert loops.alternating_calls_threshold == 6
    assert loops.repeated_text_threshold == 7
    assert loops.repeated_parallel_call_threshold == 8
    assert _capability(agent, "WrapUpAtLimits").timeout_margin == 42.5
    assert _capability(agent, "WarnOnCacheBusts").warn is True
    assert not any(
        type(c).__name__ == "_DefaultCaching"
        for c in agent.root_capability.capabilities
    )
    assert "Propose a plan" in _capability(agent, "_CoderGuidance").guidance
    retry = _capability(agent, "RetryOnModelErrors")
    assert (retry.max_attempts, retry.initial_delay, retry.max_delay) == (
        5, 0.25, 2.0,
    )
    assert agent._max_tool_retries == 2
    assert agent._max_output_retries == 3
    # Role retries / connection retry reach every pipeline role.
    gate = SpendGate(
        InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3")
    )
    agents = build_role_agents(
        gate,
        config,
        models={
            role: TestModel() for role in Role if role is not Role.DIAGNOSIS
        },
    )
    for role_agent in (
        agents.planner, agents.builder, agents.reviewer,
        agents.fault_router, agents.auditor,
    ):
        assert role_agent._max_tool_retries == 2
        assert role_agent._max_output_retries == 3
        assert _capability(role_agent, "RetryOnModelErrors").max_attempts == 5


def test_harness_invalid_values_fail_loud() -> None:
    from varsity.agents import HarnessConfig

    bad = [
        {"VARSITY_BUILDER_COMPACTION_TOKENS": "0"},
        {"VARSITY_BUILDER_COMPACTION_TOKENS": "many"},
        {"VARSITY_BUILDER_LOOP_WINDOW": "-1"},
        {"VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD": ""},
        {"VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS": "-5"},
        {"VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS": "nan"},
        {"VARSITY_BUILDER_AUTONOMY": "yolo"},
        {"VARSITY_BUILDER_CACHING": "yes"},
        {"VARSITY_BUILDER_WARN_ON_CACHE_BUSTS": "maybe"},
        {"VARSITY_ROLE_TOOL_RETRIES": "-1"},
        {"VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS": "0"},
        {"VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS": "2",
         "VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS": "1"},
    ]
    for env in bad:
        with pytest.raises(ValueError, match="VARSITY_"):
            HarnessConfig.from_env(env)
    with pytest.raises(ValueError, match="VARSITY_BUILDER_COMPACTION_TOKENS"):
        HarnessConfig(compaction_tokens=0)


def test_harness_config_wired_through_deploy() -> None:
    from pathlib import Path

    root = Path(__file__).parents[1]
    example = (root / ".env.example").read_text()
    deploy = (root / "infra" / "deploy.sh").read_text()
    bicep = (root / "infra" / "main.bicep").read_text()
    param = (root / "infra" / "main.bicepparam").read_text()
    for name, default in _HARNESS_ENV_DEFAULTS.items():
        assert f"{name}={default}" in example.splitlines()
        assert name in deploy  # .env allowlist + blank-unset list
        assert f"name: '{name}'" in bicep
        assert f"readEnvironmentVariable('{name}', '{default}')" in param
