"""Endpoint wiring pins: classic host + /openai/v1/ surface.

Issue #33 stalled on its first model call with ModelNotFoundError
404: _azure_models passed azure_endpoint=<cognitiveservices host>,
so Responses hit <endpoint>/openai/responses, which does not serve
these deployments. Agent-crew proved the working combination long
before (crew/config.py derive_classic_endpoint, crew/clients.py
build_smoke_client): derive https://<account>.openai.azure.com,
then base_url=<classic>/openai/v1/ with api_version="preview".
These tests pin that wiring so it cannot drift back.
"""

from typing import cast

import pytest
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness.repo_context import RepoContext

from varsity.agents import (
    AgentConfig,
    _azure_models,
    _classic_endpoint,
    build_builder_agent,
)
from varsity.models import Role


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


def test_azure_models_client_wiring() -> None:
    # Real construction, no network: the deployed path, not a fake.
    models = _azure_models(
        AgentConfig(
            foundry_endpoint="https://foundry-varsity-44vf5ft4.cognitiveservices.azure.com/"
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


def test_builder_repo_context_only_checks_agents_md() -> None:
    agent = build_builder_agent(TestModel())
    repo_context = next(
        capability
        for capability in agent.root_capability.capabilities
        if isinstance(capability, RepoContext)
    )
    assert repo_context.filenames == ("AGENTS.md",)
