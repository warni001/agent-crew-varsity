"""Desired effort is config; supported effort is capability (#221).

Mini crew test #221 stalled: desired 'max' sent to a deployment
whose ceiling is 'xhigh'. Desired effort now wires .env ->
deploy.sh -> bicep -> task env -> AgentConfig like model
selection; discovery records supported efforts in the storage
registry; runtime clamps desired to the highest supported at
or below it, logging the clamp, and fails loud on unknown
capability instead of sending a rejected request.
"""

import logging
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.agents import AgentConfig, RoleModelConfig, build_role_agents
from varsity.catalog import (
    CatalogError,
    CatalogItem,
    _FoundryEntry,
    _FoundryModel,
    _supported_efforts,
    resolve_deployments,
)
from varsity.gate import SpendGate
from varsity.models import Role
from varsity.prices import PriceTable, UnsupportedEffortError
from varsity.registry import InMemoryRegistryStore
from price_fixture import price_table

_ROOT = Path(__file__).resolve().parents[1]
_ENV = {"FOUNDRY_ENDPOINT": "https://example.openai.azure.com"}


def _table_with(deployment: str, supported: list[str] | None) -> PriceTable:
    table = price_table()
    entry = table.deployments["gpt-6-luna"].model_copy(
        update={"supported_efforts": supported}
    )
    return PriceTable(
        deployments={**table.deployments, deployment: entry},
        catalog_names=dict(table.catalog_names),
        aliases=dict(table.aliases),
    )


# --- clamp ---


def test_clamp_max_to_xhigh_and_log(caplog: pytest.LogCaptureFixture) -> None:
    # The #221 shape: ceiling xhigh, desired max.
    table = _table_with(
        "mini-like", ["none", "low", "medium", "high", "xhigh"]
    )
    with caplog.at_level(logging.WARNING, logger="varsity.prices"):
        assert table.clamp_effort("mini-like", "max") == "xhigh"
    assert "clamped" in caplog.text
    assert "desired=max" in caplog.text and "sending=xhigh" in caplog.text


def test_exact_supported_effort_unchanged() -> None:
    table = _table_with(
        "mini-like", ["none", "low", "medium", "high", "xhigh"]
    )
    assert table.clamp_effort("mini-like", "xhigh") == "xhigh"
    assert table.clamp_effort("mini-like", "none") == "none"
    assert price_table().clamp_effort("gpt-6-luna", "max") == "max"


def test_clamp_skips_unsupported_below_desired() -> None:
    table = _table_with("always-on", ["low", "medium", "high", "xhigh", "max"])
    assert table.clamp_effort("always-on", "max") == "max"


def test_unknown_capability_fails_loud() -> None:
    # Entry predating effort discovery: refuse, never guess.
    table = _table_with("legacy", None)
    with pytest.raises(UnsupportedEffortError, match="no supported"):
        table.clamp_effort("legacy", "max")


def test_no_supported_at_or_below_desired_fails_loud() -> None:
    table = _table_with("always-on", ["low", "medium", "high"])
    with pytest.raises(UnsupportedEffortError, match="none at or below"):
        table.clamp_effort("always-on", "none")
    with pytest.raises(UnsupportedEffortError, match="none at or below"):
        table.clamp_effort("always-on", "minimal")


def test_agent_build_clamps_real_model_settings() -> None:
    # Real model construction (no network): desired max on an
    # xhigh-ceiling deployment reaches settings as xhigh; the
    # judge's desired max clamps the same way.
    mini = RoleModelConfig(deployment="mini-like", reasoning_effort="max")
    config = AgentConfig(
        foundry_endpoint="https://foundry.example.cognitiveservices.azure.com/",
        registry=_table_with(
            "mini-like", ["none", "low", "medium", "high", "xhigh"]
        ),
        planner=mini, builder=mini, reviewer=mini, auditor=mini,
        judge=mini, judge_enabled=True,
    )
    gate = SpendGate(
        InMemorySpendStore(), config.registry, task_cap_usd=Decimal("3")
    )
    agents = build_role_agents(gate, config)
    for agent in (agents.planner, agents.builder, agents.reviewer,
                  agents.auditor):
        settings: Any = agent.model_settings
        assert settings["openai_reasoning_effort"] == "xhigh"
    builder_root: Any = agents.builder.root_capability
    judge = next(
        c for c in builder_root.capabilities
        if type(c).__name__ == "_ChargedTrajectoryJudge"
    )
    assert judge._judge.model_settings["openai_reasoning_effort"] == "xhigh"


def test_agent_build_unknown_capability_fails_loud() -> None:
    legacy = RoleModelConfig(deployment="legacy", reasoning_effort="max")
    config = AgentConfig(
        foundry_endpoint="https://foundry.example.cognitiveservices.azure.com/",
        registry=_table_with("legacy", None),
        planner=legacy, builder=legacy, reviewer=legacy, auditor=legacy,
    )
    gate = SpendGate(
        InMemorySpendStore(), config.registry, task_cap_usd=Decimal("3")
    )
    with pytest.raises(UnsupportedEffortError, match="no supported"):
        build_role_agents(gate, config)


# --- desired-effort config wiring ---


def test_role_effort_config_fallback_chain() -> None:
    default = AgentConfig.from_env(_ENV)
    assert default.planner.reasoning_effort == "max"

    role = AgentConfig.from_env(
        {**_ENV, "VARSITY_ROLE_REASONING_EFFORT": "HIGH"}
    )
    for config in (role.planner, role.builder, role.reviewer, role.auditor):
        assert config.reasoning_effort == "high"
    # Judge effort stays independent of the role setting.
    assert role.judge.reasoning_effort == "medium"

    override = AgentConfig.from_env(
        {
            **_ENV,
            "VARSITY_ROLE_REASONING_EFFORT": "high",
            "VARSITY_BUILDER_REASONING_EFFORT": "low",
        }
    )
    assert override.builder.reasoning_effort == "low"
    assert override.planner.reasoning_effort == "high"


def test_invalid_role_effort_names_the_variable() -> None:
    with pytest.raises(ValueError, match="VARSITY_ROLE_REASONING_EFFORT"):
        AgentConfig.from_env(
            {**_ENV, "VARSITY_ROLE_REASONING_EFFORT": "turbo"}
        )
    with pytest.raises(ValueError, match="VARSITY_BUILDER_REASONING_EFFORT"):
        AgentConfig.from_env(
            {
                **_ENV,
                "VARSITY_ROLE_REASONING_EFFORT": "high",
                "VARSITY_BUILDER_REASONING_EFFORT": "turbo",
            }
        )


def test_effort_wiring_deploy_surfaces() -> None:
    example = (_ROOT / ".env.example").read_text()
    assert "VARSITY_ROLE_REASONING_EFFORT=max" in example.splitlines()
    assert "VARSITY_JUDGE_REASONING_EFFORT=medium" in example.splitlines()
    deploy = (_ROOT / "infra" / "deploy.sh").read_text()
    for var in (
        "VARSITY_ROLE_REASONING_EFFORT",
        "VARSITY_PLANNER_REASONING_EFFORT",
        "VARSITY_BUILDER_REASONING_EFFORT",
        "VARSITY_REVIEWER_REASONING_EFFORT",
        "VARSITY_AUDITOR_REASONING_EFFORT",
        "VARSITY_JUDGE",
        "VARSITY_JUDGE_REASONING_EFFORT",
    ):
        # Allowlisted for .env parsing and blank-unset before
        # bicepparam defaults apply.
        assert f"|{var}|" in deploy or f"|{var})" in deploy
        assert f" {var} " in deploy
    param = (_ROOT / "infra" / "main.bicepparam").read_text()
    assert (
        "param roleReasoningEffort = "
        "readEnvironmentVariable('VARSITY_ROLE_REASONING_EFFORT', 'max')"
        in param
    )
    assert (
        "param judgeReasoningEffort = "
        "readEnvironmentVariable('VARSITY_JUDGE_REASONING_EFFORT', 'medium')"
        in param
    )
    assert "param judge = readEnvironmentVariable('VARSITY_JUDGE', 'off')" in param


# --- discovery derivation ---


def _model(name: str, fmt: str = "OpenAI") -> _FoundryModel:
    return _FoundryModel(format=fmt, name=name, version="v-test")


def test_discovery_derives_supported_efforts_from_profile() -> None:
    # #221: mini ceiling is xhigh, no minimal.
    assert _supported_efforts(_model("gpt-5.4-mini"), "responses") == [
        "none", "low", "medium", "high", "xhigh",
    ]
    # Luna accepts max (and none, not minimal).
    assert _supported_efforts(_model("gpt-6-luna"), "responses") == [
        "none", "low", "medium", "high", "xhigh", "max",
    ]
    # Pinned set wins verbatim.
    assert _supported_efforts(_model("gpt-6.2-sol"), "responses") == [
        "low", "medium", "high", "xhigh", "max",
    ]


def test_discovery_unknown_model_derivation() -> None:
    # Newer than the pinned profile (judge deployment shape):
    # responses derives low..xhigh, chat the full range.
    assert _supported_efforts(_model("gpt-9.9-astra"), "responses") == [
        "low", "medium", "high", "xhigh",
    ]
    assert _supported_efforts(
        _model("Acme-9", fmt="Acme"), "chat"
    ) == ["none", "minimal", "low", "medium", "high", "xhigh", "max"]


def test_discovery_no_effort_knob_fails_loud() -> None:
    with pytest.raises(CatalogError, match="no reasoning_effort"):
        _supported_efforts(_model("gpt-5-search-api"), "responses")


def _item(meter: str, price: str) -> CatalogItem:
    return CatalogItem.model_validate(
        {"meterName": meter, "retailPrice": price, "unitOfMeasure": "1M"}
    )


def _entry(supported: list[str] | None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "format": "KnownFmt",
        "model": "known-a",
        "version": "v-known",
        "endpoint": "chat",
        "tiered": False,
        "capacity_unit": "rpm",
        "sku": "GlobalStandard",
        "tiers": [
            {
                "min_input_tokens": 0,
                "input_per_million": "1",
                "output_per_million": "2",
            }
        ],
    }
    if supported is not None:
        entry["supported_efforts"] = supported
    return entry


def test_resolve_backfills_missing_capability_only() -> None:
    # Stored entry predates effort discovery: resolution
    # backfills supported_efforts and leaves identity/SKU/rates
    # exactly as stored.
    store = InMemoryRegistryStore()
    store.create(
        PriceTable.model_validate(
            {
                "deployments": {
                    "known-a": _entry(None),
                    "known-judge": _entry(["low", "medium", "high"]),
                }
            }
        )
    )
    foundry = [
        _FoundryEntry.model_validate(
            {
                "kind": "AIServices",
                "model": {
                    "format": "KnownFmt",
                    "name": "known-a",
                    "version": "v-newer",
                    "isDefaultVersion": True,
                    "capabilities": {"chatCompletion": "true"},
                    "skus": [
                        {
                            "name": "GlobalStandard",
                            "usageName": "AIServices.GlobalStandard.known-a",
                        }
                    ],
                },
            }
        )
    ]
    resolve_deployments(
        store,
        {
            "VARSITY_ROLE_MODEL": "known-a",
            "VARSITY_ROLE_CAPACITY": "20",
            "VARSITY_JUDGE_MODEL": "known-judge",
            "VARSITY_JUDGE_CAPACITY": "10",
        },
        location="testloc",
        foundry=foundry,
        usage_limits={"AIServices.GlobalStandard.known-a": 50},
        items=[
            _item("known-a Inp Gl 1M Tokens", "9"),
            _item("known-a Opt Gl 1M Tokens", "9"),
        ],
    )
    snapshot = store.read()
    assert snapshot is not None
    entry = snapshot.table.deployments["known-a"]
    assert entry.supported_efforts == [
        "none", "minimal", "low", "medium", "high", "xhigh", "max",
    ]
    # Backfill only: stored identity and rates win.
    assert entry.version == "v-known"
    assert entry.tiers[0].input_per_million == Decimal("1")
