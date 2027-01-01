"""Endpoint wiring pins: classic host + /openai/v1/ surface.

Issue #33 stalled on its first model call with ModelNotFoundError
404: _role_models passed azure_endpoint=<cognitiveservices host>,
so Responses hit <endpoint>/openai/responses, which does not serve
these deployments. Agent-crew proved the working combination long
before (crew/config.py derive_classic_endpoint, crew/clients.py
build_smoke_client): derive https://<account>.openai.azure.com,
then base_url=<classic>/openai/v1/ with api_version="preview".
These tests pin that wiring so it cannot drift back.
"""

from decimal import Decimal
from typing import Any, cast

import pytest
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness.repo_context import RepoContext
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.agents import (
    AgentConfig,
    _role_models,
    _classic_endpoint,
    build_builder_agent,
    build_role_agents,
)
from varsity.gate import SpendGate
from varsity.models import Role
from varsity.prices import PriceTable
from price_fixture import price_table


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "https://foundry-varsity-44vf5ft4.cognitiveservices.azure.com/",
            "https://foundry-varsity-44vf5ft4.openai.azure.com",
        ),
        (
            "https://foundry-varsity-44vf5ft4.services.ai.azure.com/api/projects/varsity",
            "https://foundry-varsity-44vf5ft4.openai.azure.com",
        ),
        (
            "https://foundry-varsity-44vf5ft4.openai.azure.com",
            "https://foundry-varsity-44vf5ft4.openai.azure.com",
        ),
    ],
)
def test_classic_endpoint_derivation(value: str, expected: str) -> None:
    assert _classic_endpoint(value) == expected


def test_classic_endpoint_rejects_unknown_host() -> None:
    with pytest.raises(ValueError, match="cannot derive"):
        _classic_endpoint("https://example.invalid/")


@pytest.mark.parametrize(
    "base_url",
    [
        "http://localhost:8000/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "https://nim.example/v1",
    ],
)
def test_agent_config_accepts_https_and_loopback_http_nim_base_urls(
    base_url: str,
) -> None:
    config = AgentConfig.from_env(
        {
            "VARSITY_ROLE_PROVIDER": "nvidia-nim",
            "VARSITY_NVIDIA_NIM_API_KEY": "test-nim-key",
            "VARSITY_NIM_BASE_URL": base_url,
        }
    )
    assert config.nim_base_url == base_url


def test_agent_config_rejects_http_nim_remote_host() -> None:
    with pytest.raises(
        ValueError, match="VARSITY_NIM_BASE_URL must use https for non-loopback"
    ):
        AgentConfig.from_env(
            {
                "VARSITY_ROLE_PROVIDER": "nvidia-nim",
                "VARSITY_NVIDIA_NIM_API_KEY": "test-nim-key",
                "VARSITY_NIM_BASE_URL": "http://nim.example/v1",
            }
        )


def test_role_models_client_wiring() -> None:
    # Real construction, no network: the deployed path, not a fake.
    models = _role_models(
        AgentConfig(
            foundry_endpoint="https://foundry-varsity-44vf5ft4.cognitiveservices.azure.com/",
            registry=price_table(),
        )
    )
    assert len(models) == 4
    planner = cast(OpenAIResponsesModel, models[Role.PLANNER])
    assert planner.provider is not None
    client = planner.provider.client
    assert str(client.base_url) == (
        "https://foundry-varsity-44vf5ft4.openai.azure.com/openai/v1/"
    )
    assert client.max_retries == 0


def test_role_agents_request_reasoning_summaries() -> None:
    config = AgentConfig.from_env(
        {
            "FOUNDRY_ENDPOINT": "https://example.openai.azure.com",
            "VARSITY_PLANNER_REASONING_EFFORT": "low",
            "VARSITY_BUILDER_REASONING_EFFORT": "high",
            "VARSITY_REVIEWER_REASONING_EFFORT": "medium",
            "VARSITY_AUDITOR_REASONING_EFFORT": "max",
        }
    )
    gate = SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    models: dict[Role, Model] = {
        role: TestModel()
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    }
    agents = build_role_agents(gate, config, models=models)

    for agent, role in (
        (agents.planner, Role.PLANNER),
        (agents.builder, Role.BUILDER),
        (agents.reviewer, Role.REVIEWER),
        (agents.auditor, Role.AUDITOR),
    ):
        settings: Any = agent.model_settings
        assert settings is not None
        assert settings["thinking_summary"] is True
        assert (
            settings["openai_reasoning_effort"]
            == config.for_role(role).reasoning_effort
        )

    # Issue #280: no trajectory-judge capability on the builder.
    builder_root: Any = agents.builder.root_capability
    assert not any(
        type(capability).__name__ == "_ChargedTrajectoryJudge"
        for capability in builder_root.capabilities
    )


def test_builder_repo_context_only_checks_agents_md() -> None:
    agent = build_builder_agent(TestModel())
    repo_context = next(
        capability
        for capability in agent.root_capability.capabilities
        if isinstance(capability, RepoContext)
    )
    assert repo_context.filenames == ("AGENTS.md",)


def test_chat_model_uses_foundry_host() -> None:
    from pydantic_ai.models.openai import OpenAIChatModel
    from varsity.agents import RoleModelConfig

    flash = RoleModelConfig(deployment="deepseek-v4.1-flash-1017")
    models = _role_models(
        AgentConfig(
            foundry_endpoint="https://foundry-varsity-44vf5ft4.cognitiveservices.azure.com/",
            planner=flash, builder=flash, reviewer=flash, auditor=flash,
            registry=price_table(),
        )
    )
    planner = cast(OpenAIChatModel, models[Role.PLANNER])
    assert planner.provider is not None
    # Plain client, not AsyncAzureOpenAI: the Azure client rewrites
    # chat paths to /deployments/{model}/chat/completions (404).
    from openai import AsyncAzureOpenAI

    assert not isinstance(planner.provider.client, AsyncAzureOpenAI)
    assert str(planner.provider.client.base_url) == (
        "https://foundry-varsity-44vf5ft4.cognitiveservices.azure.com/openai/v1/"
    )
