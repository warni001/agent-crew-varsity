"""Judge trigger thresholds are deploy config (issue #240).

Defaults preserve today exactly (0.20 / 20000 / 1, judge off);
env overrides reach the judge; garbage fails loud at config load.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.agents import AgentConfig, build_role_agents
from varsity.gate import SpendGate
from varsity.models import Role
from price_fixture import price_table

_ROOT = Path(__file__).parents[1]
_ENV = {"FOUNDRY_ENDPOINT": "https://example.invalid"}


def test_judge_threshold_defaults_preserve_today() -> None:
    config = AgentConfig.from_env(_ENV)
    assert config.judge_enabled is False
    assert config.judge_spend_threshold_usd == Decimal("0.20")
    assert config.judge_window_tokens == 20_000
    assert config.judge_every == 1


def test_judge_threshold_env_override_reaches_judge() -> None:
    config = AgentConfig.from_env(
        {
            **_ENV,
            "VARSITY_JUDGE": "on",
            "VARSITY_JUDGE_SPEND_THRESHOLD_USD": "0.05",
            "VARSITY_JUDGE_WINDOW_TOKENS": "5000",
            "VARSITY_JUDGE_EVERY": "3",
        }
    )
    assert config.judge_spend_threshold_usd == Decimal("0.05")
    assert config.judge_window_tokens == 5_000
    assert config.judge_every == 3

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(parts=[TextPart("ok")])

    model = FunctionModel(respond)
    models: dict[Role, Model] = {
        role: model
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    }
    agents = build_role_agents(
        SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3")),
        config,
        models=models,
    )
    root: Any = agents.builder.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )
    assert judge.spend_threshold_usd == Decimal("0.05")
    assert judge.window == 5_000
    assert judge.every == 3


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", ""),
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", " "),
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "abc"),
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "0"),
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "-0.20"),
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "NaN"),
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "Infinity"),
        ("VARSITY_JUDGE_WINDOW_TOKENS", ""),
        ("VARSITY_JUDGE_WINDOW_TOKENS", "abc"),
        ("VARSITY_JUDGE_WINDOW_TOKENS", "1.5"),
        ("VARSITY_JUDGE_WINDOW_TOKENS", "0"),
        ("VARSITY_JUDGE_WINDOW_TOKENS", "-20000"),
        ("VARSITY_JUDGE_EVERY", ""),
        ("VARSITY_JUDGE_EVERY", "abc"),
        ("VARSITY_JUDGE_EVERY", "1.5"),
        ("VARSITY_JUDGE_EVERY", "0"),
        ("VARSITY_JUDGE_EVERY", "-1"),
    ],
)
def test_judge_threshold_invalid_fails_loud(var: str, value: str) -> None:
    with pytest.raises(ValueError, match=var):
        AgentConfig.from_env({**_ENV, var: value})


def test_judge_threshold_wiring_deploy_surfaces() -> None:
    example = (_ROOT / ".env.example").read_text()
    for line in (
        "VARSITY_JUDGE=off",
        "VARSITY_JUDGE_SPEND_THRESHOLD_USD=0.20",
        "VARSITY_JUDGE_WINDOW_TOKENS=20000",
        "VARSITY_JUDGE_EVERY=1",
    ):
        assert line in example.splitlines()
    deploy = (_ROOT / "infra" / "deploy.sh").read_text()
    for var in (
        "VARSITY_JUDGE_SPEND_THRESHOLD_USD",
        "VARSITY_JUDGE_WINDOW_TOKENS",
        "VARSITY_JUDGE_EVERY",
    ):
        # Allowlisted for .env parsing and blank-unset before
        # bicepparam defaults apply.
        assert f"|{var}|" in deploy or f"|{var})" in deploy
        assert f" {var} " in deploy
    param = (_ROOT / "infra" / "main.bicepparam").read_text()
    for line in (
        "param judge = readEnvironmentVariable('VARSITY_JUDGE', 'off')",
        "param judgeSpendThresholdUsd = "
        "readEnvironmentVariable('VARSITY_JUDGE_SPEND_THRESHOLD_USD', '0.20')",
        "param judgeWindowTokens = "
        "readEnvironmentVariable('VARSITY_JUDGE_WINDOW_TOKENS', '20000')",
        "param judgeEvery = readEnvironmentVariable('VARSITY_JUDGE_EVERY', '1')",
    ):
        assert line in param
    bicep = (_ROOT / "infra" / "main.bicep").read_text()
    for line in (
        "param judge string = 'off'",
        "param judgeSpendThresholdUsd string = '0.20'",
        "param judgeWindowTokens string = '20000'",
        "param judgeEvery string = '1'",
        "{ name: 'VARSITY_JUDGE', value: judge }",
        "{ name: 'VARSITY_JUDGE_SPEND_THRESHOLD_USD', "
        "value: judgeSpendThresholdUsd }",
        "{ name: 'VARSITY_JUDGE_WINDOW_TOKENS', value: judgeWindowTokens }",
        "{ name: 'VARSITY_JUDGE_EVERY', value: judgeEvery }",
    ):
        assert line in bicep
