"""Gate config: required per-admission cap (issue #207) plus
configurable budget stop + cutoff (issue #13).

Cap required: missing/invalid = refuse, no code default. Budget
and cutoff each optional: unset = not enforced, set = admission
refuses past it naming the configured value, invalid = refuse,
never silently disable. Bicep sets the $190 stop explicitly so a
deploy cannot silently drop it; cutoff is deploy config, unset =
not enforced. Offline, in-memory store, zero spend.
"""

import logging
import warnings
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore, SpendEntry

from varsity.gate import (
    _ROLE_OUTPUT_RATIO,
    AdmissionsBlockedError,
    EstimatePolicy,
    GateConfig,
    SpendGate,
)
from varsity.models import AdmissionDeps, Role
from varsity.prices import PriceTable
from price_fixture import price_table

_TOTAL_KEY = "total|total|*|total"
_FAR_FUTURE = datetime(2999, 1, 1, tzinfo=UTC)


def _env(**overrides: str) -> dict[str, str]:
    return {"VARSITY_TASK_CAP_USD": "3", **overrides}


def _gate(store: InMemorySpendStore, config: GateConfig) -> SpendGate:
    return SpendGate(
        store,
        price_table(),
        task_cap_usd=Decimal("1000"),
        total_stop_usd=config.total_stop_usd,
        deadline=config.deadline,
    )


async def _seed(store: InMemorySpendStore, usd: str) -> None:
    await store.add_many(
        [SpendEntry(key=_TOTAL_KEY, usd=Decimal(usd), requests=1)]
    )


def test_admission_cap_required_no_code_default() -> None:
    # Issue #207: cap is deploy config; missing refuses naming
    # the variable, never a code default.
    with pytest.raises(ValueError, match="VARSITY_TASK_CAP_USD is required"):
        GateConfig.from_env({})
    assert GateConfig.from_env(_env()).task_cap_usd == Decimal("3")
    assert GateConfig.from_env(
        _env(VARSITY_TASK_CAP_USD="2.50")
    ).task_cap_usd == Decimal("2.50")


@pytest.mark.parametrize(
    "raw", ["abc", "0", "-1", "-0.01", "NaN", "Infinity", "-Infinity", "", "  "]
)
def test_invalid_task_cap_refuses_naming_var(raw: str) -> None:
    with pytest.raises(ValueError, match="VARSITY_TASK_CAP_USD"):
        GateConfig.from_env({"VARSITY_TASK_CAP_USD": raw})


def test_unset_knobs_parse_to_none() -> None:
    config = GateConfig.from_env(_env())
    assert config.total_stop_usd is None
    assert config.deadline is None


async def test_unset_budget_and_cutoff_not_enforced() -> None:
    store = InMemorySpendStore()
    await _seed(store, "999999")
    gate = _gate(store, GateConfig.from_env(_env()))
    # Way past the old $190 line and the old Dec 26 deadline:
    # neither knob is configured, so neither refuses -- including
    # the pipeline's test-gate/ship deadline check (issue #19).
    await gate.check_admission(now=_FAR_FUTURE)
    gate.check_deadline(now=_FAR_FUTURE)


async def test_unset_budget_still_records_total_counter() -> None:
    # Count-only total budget: spend keeps accruing while the stop
    # is unenforced, so configuring one later does not undercount.
    store = InMemorySpendStore()
    gate = _gate(store, GateConfig.from_env(_env()))

    async def fake(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            # $1.50/call at bundled sol short-context rates
            # (250k in @ $2/M + 100k out @ $10/M; >272k input
            # would bill the LoCo tier instead).
            usage=RequestUsage(input_tokens=250_000, output_tokens=100_000),
            model_name="gpt-6.2-sol",
        )

    agent = Agent(
        FunctionModel(fake, model_name="gpt-6.2-sol"),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )
    await agent.run(
        "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
    )
    totals = await store.get_many([_TOTAL_KEY])
    assert totals[_TOTAL_KEY].usd == Decimal("1.5")
    assert totals[_TOTAL_KEY].requests == 1


async def test_set_budget_refuses_at_and_over_naming_value() -> None:
    config = GateConfig.from_env(_env(VARSITY_BUDGET_USD="80"))
    assert config.total_stop_usd == Decimal("80")

    under = InMemorySpendStore()
    await _seed(under, "79.99")
    await _gate(under, config).check_admission(now=_FAR_FUTURE)

    at = InMemorySpendStore()
    await _seed(at, "80")
    with pytest.raises(AdmissionsBlockedError, match=r"stop line \$80"):
        await _gate(at, config).check_admission(now=_FAR_FUTURE)


async def test_set_cutoff_refuses_at_and_after_naming_value() -> None:
    config = GateConfig.from_env(
        _env(VARSITY_CUTOFF_AT="2027-01-15T12:00:00Z")
    )
    assert config.deadline == datetime(2027, 1, 15, 12, tzinfo=UTC)
    gate = _gate(InMemorySpendStore(), config)
    assert config.deadline is not None
    await gate.check_admission(now=config.deadline - timedelta(seconds=1))
    with pytest.raises(
        AdmissionsBlockedError, match=r"past deadline 2027-01-15T12:00:00\+00:00"
    ):
        await gate.check_admission(now=config.deadline)
    # The pipeline's test-gate/ship check enforces the same cutoff.
    with pytest.raises(AdmissionsBlockedError, match="past deadline"):
        gate.check_deadline(now=config.deadline)


def test_set_cutoff_accepts_offset_form() -> None:
    config = GateConfig.from_env(
        _env(VARSITY_CUTOFF_AT="2026-12-26T15:30:00-05:00")
    )
    assert config.deadline == datetime(2026, 12, 26, 20, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw", ["abc", "-1", "-0.01", "NaN", "Infinity", "-Infinity", "", "  "]
)
def test_invalid_budget_refuses_naming_var(raw: str) -> None:
    with pytest.raises(ValueError, match="VARSITY_BUDGET_USD"):
        GateConfig.from_env(_env(VARSITY_BUDGET_USD=raw))


@pytest.mark.parametrize(
    "raw",
    [
        "tomorrow",
        "2026-12-26",  # naive: no timezone, ambiguous instant
        "2026-12-26T20:08:36",  # naive datetime
        "2026-13-01T00:00:00Z",  # unparseable month
        "",
        "  ",
    ],
)
def test_invalid_cutoff_refuses_naming_var(raw: str) -> None:
    with pytest.raises(ValueError, match="VARSITY_CUTOFF_AT"):
        GateConfig.from_env(_env(VARSITY_CUTOFF_AT=raw))


def test_gate_rejects_unenforceable_configured_values() -> None:
    store = InMemorySpendStore()
    prices = price_table()
    with pytest.raises(ValueError, match="task_cap_usd"):
        SpendGate(store, prices, task_cap_usd=Decimal("0"))
    with pytest.raises(ValueError, match="task_cap_usd"):
        SpendGate(store, prices, task_cap_usd=Decimal("-1"))
    with pytest.raises(ValueError, match="task_cap_usd"):
        SpendGate(store, prices, task_cap_usd=Decimal("NaN"))
    with pytest.raises(ValueError, match="total_stop_usd"):
        SpendGate(store, prices, total_stop_usd=Decimal("-1"), task_cap_usd=Decimal("3"))
    with pytest.raises(ValueError, match="total_stop_usd"):
        SpendGate(store, prices, total_stop_usd=Decimal("NaN"), task_cap_usd=Decimal("3"))
    with pytest.raises(ValueError, match="timezone-aware"):
        SpendGate(store, prices, deadline=datetime(2026, 12, 26, 20, 8, 36), task_cap_usd=Decimal("3"))


def test_bicep_sets_stop_explicitly_cutoff_is_deploy_config() -> None:
    # Acceptance (issue #13, revised Dec 27, 2026): a deploy
    # without the exports cannot silently drop the $190 stop;
    # cutoff has no default date anywhere -- unset means the env
    # var is omitted and the knob is not enforced.
    infra = Path(__file__).parents[1] / "infra"
    bicep = (infra / "main.bicep").read_text()
    bicepparam = (infra / "main.bicepparam").read_text()
    assert "name: 'VARSITY_TASK_CAP_USD'" in bicep
    assert "param taskCapUsd string = ''" in bicep
    assert "readEnvironmentVariable('VARSITY_TASK_CAP_USD', '')" in bicepparam
    assert "name: 'VARSITY_BUDGET_USD'" in bicep
    assert "name: 'VARSITY_CUTOFF_AT'" in bicep
    assert "param budgetUsd string = '190'" in bicep
    assert "param cutoffAt string = ''" in bicep
    assert "readEnvironmentVariable('VARSITY_BUDGET_USD', '190')" in bicepparam
    assert "readEnvironmentVariable('VARSITY_CUTOFF_AT', '')" in bicepparam


async def test_no_deprecation_warning_and_warn_at_still_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # on_spend is deprecated; warn_at logging now reads statuses
    # back after accrual in wrap_model_request. Building the
    # capability and running a request through it must emit no
    # deprecation warning, and crossing warn_at (0.7 of the $2
    # task cap = $1.40; the call costs $1.50) must still log.
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        task_cap_usd=Decimal("2"),
        total_stop_usd=None,
        deadline=None,
    )

    async def fake(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(input_tokens=250_000, output_tokens=100_000),
            model_name="gpt-6.2-sol",
        )

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        agent = Agent(
            FunctionModel(fake, model_name="gpt-6.2-sol"),
            deps_type=AdmissionDeps,
            capabilities=[gate.capability()],
        )
        with caplog.at_level(logging.WARNING, logger="varsity.gate"):
            await agent.run(
                "x",
                deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER),
            )
    assert "spend budget warning name=task" in caplog.text
    assert "spent_usd=1.5" in caplog.text
    assert "limit_usd=2" in caplog.text


def test_estimate_bounds_at_defaults_pin_todays_sizes_per_role() -> None:
    # Issue #245: defaults preserve the former per-role literals
    # exactly; judge/diagnosis (formerly the silent max()
    # fallback) are explicit at that same size. Every role is
    # covered by construction -- a new Role without a ratio
    # fails here, not silently in production.
    assert set(_ROLE_OUTPUT_RATIO) == set(Role)
    policy = GateConfig.from_env(_env()).estimate
    assert policy == EstimatePolicy()
    assert {role: policy.output_bound(role) for role in Role} == {
        Role.PLANNER: 16_384,
        Role.BUILDER: 32_768,
        Role.REVIEWER: 16_384,
        Role.AUDITOR: 24_576,
        Role.JUDGE: 32_768,
        Role.DIAGNOSIS: 32_768,
    }
    # Input formula at defaults: max(2x, x + 1024), both arms.
    assert policy.input_bound(100) == 1_124
    assert policy.input_bound(2_048) == 4_096


def test_estimate_config_change_moves_bounds() -> None:
    policy = GateConfig.from_env(
        _env(
            VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS="1000",
            VARSITY_ESTIMATE_INPUT_MULTIPLIER="3",
            VARSITY_ESTIMATE_INPUT_SLACK_TOKENS="10",
        )
    ).estimate
    assert policy.output_bound(Role.PLANNER) == 1_000
    assert policy.output_bound(Role.AUDITOR) == 1_500
    assert policy.output_bound(Role.BUILDER) == 2_000
    assert policy.output_bound(Role.JUDGE) == 2_000
    assert policy.input_bound(100) == 300
    assert policy.input_bound(1) == 11


@pytest.mark.parametrize(
    ("var", "raw"),
    [
        ("VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS", "0"),
        ("VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS", "-1"),
        ("VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS", "abc"),
        ("VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS", ""),
        ("VARSITY_ESTIMATE_INPUT_MULTIPLIER", "0"),
        ("VARSITY_ESTIMATE_INPUT_MULTIPLIER", "1.5"),
        ("VARSITY_ESTIMATE_INPUT_SLACK_TOKENS", "-1"),
        ("VARSITY_ESTIMATE_INPUT_SLACK_TOKENS", "  "),
    ],
)
def test_invalid_estimate_config_refuses_naming_var(var: str, raw: str) -> None:
    with pytest.raises(ValueError, match=var):
        GateConfig.from_env(_env(**{var: raw}))


async def test_missing_usage_estimate_uses_config_and_keeps_work() -> None:
    # Issue #245 check: configured bounds size the labeled
    # estimate; the work is kept and admissions stay open.
    config = GateConfig.from_env(
        _env(VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS="1000")
    )
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        task_cap_usd=Decimal("3"),
        total_stop_usd=None,
        estimate=config.estimate,
    )

    async def fake(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(unmeasured_requests=1),
            model_name="gpt-6.2-sol",
        )

    agent = Agent(
        FunctionModel(fake, model_name="gpt-6.2-sol"),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )
    result = await agent.run(
        "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
    )
    assert result.output == "ok"
    assert gate.blocked_reason is None
    await gate.check_admission()
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].estimated is True
    # Builder ratio 2 x configured base 1000 = 2,000 output bound
    # (not the old 32,768): 1,024 input bound at the higher
    # cache-write rate $2.50/M + 2,000 output at $10/M.
    assert events[0].usd == Decimal("0.02256")


def test_estimate_config_wired_through_deploy_files() -> None:
    # .env -> deploy.sh allowlist -> bicepparam -> bicep -> task
    # env, defaults carrying today's values (issue #245).
    root = Path(__file__).parents[1]
    deploy = (root / "infra" / "deploy.sh").read_text()
    example = (root / ".env.example").read_text()
    bicep = (root / "infra" / "main.bicep").read_text()
    bicepparam = (root / "infra" / "main.bicepparam").read_text()
    for var, default in [
        ("VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS", "16384"),
        ("VARSITY_ESTIMATE_INPUT_MULTIPLIER", "2"),
        ("VARSITY_ESTIMATE_INPUT_SLACK_TOKENS", "1024"),
    ]:
        assert var in deploy
        assert f"{var}={default}" in example
        assert f"name: '{var}'" in bicep
        assert f"readEnvironmentVariable('{var}', '{default}')" in bicepparam
