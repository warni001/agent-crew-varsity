"""Deterministic builder capabilities, trajectory judge, estimates.

Owner-approved Dec 20, 2026: RequireVerification + ReportStaleFiles
(+ RepairToolArguments, already composed by Coder), Luna
TrajectoryJudge charged to the gate by bounded estimate, and
missing-usage estimate-instead-of-kill on priced deployments.
"""

from decimal import Decimal
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore
from pydantic_ai_harness.trajectory_judge import TrajectoryJudge

from varsity.agents import (
    JUDGE_DEFAULT_DEPLOYMENT,
    JUDGE_DEFAULT_EFFORT,
    JUDGE_EVERY,
    JUDGE_WINDOW,
    AgentConfig,
    build_builder_agent,
    build_role_agents,
)
from varsity.gate import SpendGate
from varsity.ledger import SpendEvent
from varsity.models import AdmissionDeps, Role
from varsity.prices import PriceTable, UnknownDeploymentError


def _capability_names(agent: Agent[AdmissionDeps, Any]) -> list[str]:
    root: Any = agent.root_capability
    return [type(capability).__name__ for capability in root.capabilities]


def _scripted(model_name: str = "gpt-6-luna") -> FunctionModel:
    async def fake(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(input_tokens=10, output_tokens=5),
            model_name=model_name,
        )

    return FunctionModel(fake, model_name=model_name)


def test_canary_builder_has_deterministic_three_and_no_judge() -> None:
    # gate=None is the scripted queue canary: deterministic
    # capabilities present, no billable judge.
    names = _capability_names(build_builder_agent(_scripted()))
    assert "RequireVerification" in names
    assert "ReportStaleFiles" in names
    # Composed by Coder, not added twice.
    assert names.count("RepairToolArguments") == 1
    assert not any("TrajectoryJudge" in name for name in names)


@pytest.mark.parametrize(
    ("effort_override", "expected_effort"),
    [(None, JUDGE_DEFAULT_EFFORT), ("high", "high")],
)
async def test_judge_reasoning_effort_reaches_model_request(
    effort_override: str | None, expected_effort: str
) -> None:
    request_efforts: list[Any] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        assert info.model_settings is not None
        request_efforts.append(info.model_settings.get("openai_reasoning_effort"))
        return ModelResponse(parts=[TextPart("ok")])

    env = {"FOUNDRY_ENDPOINT": "https://example.invalid"}
    if effort_override is not None:
        env["VARSITY_JUDGE_REASONING_EFFORT"] = effort_override
    config = AgentConfig.from_env(env)
    model = FunctionModel(respond)
    models: dict[Role, Model] = {
        role: model
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    }
    agents = build_role_agents(
        SpendGate(InMemorySpendStore(), PriceTable.load_default()),
        config,
        models=models,
    )
    root: Any = agents.builder.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )

    await judge._judge.run("prompt")

    assert request_efforts == [expected_effort]


def test_gated_builder_has_charged_judge() -> None:
    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default())
    agent = build_builder_agent(
        _scripted("gpt-6.2-sol"), gate=gate, judge_model=_scripted()
    )
    names = _capability_names(agent)
    assert "_ChargedTrajectoryJudge" in names
    root: Any = agent.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )
    assert judge.deployment == JUDGE_DEFAULT_DEPLOYMENT
    assert JUDGE_EVERY == 10
    assert JUDGE_WINDOW == 20_000


async def test_judge_actual_usage_charges_gate_and_ledger() -> None:
    store = InMemorySpendStore()
    gate = SpendGate(store, PriceTable.load_default())
    deps = AdmissionDeps(admission_id="issue-9", role=Role.BUILDER)
    usage = RequestUsage(input_tokens=20_000, output_tokens=500)
    charged = await gate.charge_actual(deps, JUDGE_DEFAULT_DEPLOYMENT, usage)
    # Astra actuals: 20k @ $8/M + 500 @ $40/M.
    expected = Decimal("0.18")
    assert charged == expected
    totals = await store.get_many(
        ["task|total|issue-9|total", "total|total|*|total", "role|total|builder|total"]
    )
    for key in totals:
        assert totals[key].usd == expected
        assert totals[key].requests == 1
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].estimated is False
    assert events[0].usd == expected
    assert events[0].model == JUDGE_DEFAULT_DEPLOYMENT
    assert events[0].input_tokens == 20_000
    assert events[0].output_tokens == 500


async def test_charge_estimate_unknown_deployment_charges_nothing() -> None:
    store = InMemorySpendStore()
    gate = SpendGate(store, PriceTable.load_default())
    with pytest.raises(UnknownDeploymentError):
        await gate.charge_estimate(
            AdmissionDeps(admission_id="issue-9", role=Role.BUILDER),
            "gpt-unknown",
            input_bound=1000,
            output_bound=100,
        )
    totals = await store.get_many(["total|total|*|total"])
    assert totals["total|total|*|total"].usd == Decimal(0)
    assert await gate.ledger.events() == []


def test_old_ledger_row_without_estimated_reads_false() -> None:
    event = SpendEvent.model_validate(
        {
            "admission_id": "issue-1",
            "role": "builder",
            "model": "gpt-6.2-sol",
            "input_tokens": 10,
            "output_tokens": 5,
            "usd": "0.001",
        }
    )
    assert event.estimated is False


def test_estimate_formula_worked_examples() -> None:
    table = PriceTable.load_default()
    # Sol builder, 100k input bound: 100k @ $2.5/M cache-write
    # (higher than $2/M uncached) + 32768 @ $10/M.
    assert table.estimate_usage(
        "gpt-6.2-sol", None, input_bound=100_000, output_bound=32_768
    ) == Decimal("0.57768")
    # Default Astra judge, 20k input bound: 20k @ $10/M cache-write
    # (higher than $8/M uncached) + 16384 @ $40/M.
    # Well under the $3 task cap a flat 200k bound would blow.
    assert table.estimate_usage(
        JUDGE_DEFAULT_DEPLOYMENT, None, input_bound=20_000, output_bound=16_384
    ) == Decimal("0.85536")


async def test_charge_estimate_past_deadline_refuses_and_charges_nothing() -> None:
    from datetime import UTC, datetime, timedelta

    from varsity.gate import AdmissionsBlockedError

    store = InMemorySpendStore()
    gate = SpendGate(
        store,
        PriceTable.load_default(),
        deadline=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(AdmissionsBlockedError, match="past deadline"):
        await gate.charge_estimate(
            AdmissionDeps(admission_id="issue-9", role=Role.BUILDER),
            "gpt-6-luna",
            input_bound=22_000,
            output_bound=1_024,
        )
    totals = await store.get_many(["total|total|*|total"])
    assert totals["total|total|*|total"].usd == Decimal(0)
    assert await gate.ledger.events() == []


async def test_charge_estimate_at_stop_line_refuses_and_charges_nothing() -> None:
    from varsity.gate import AdmissionsBlockedError

    store = InMemorySpendStore()
    gate = SpendGate(
        store, PriceTable.load_default(), total_stop_usd=Decimal("0.003262")
    )
    deps = AdmissionDeps(admission_id="issue-9", role=Role.BUILDER)
    charged = await gate.charge_estimate(
        deps,
        "gpt-6-luna",
        input_bound=22_000,
        output_bound=1_024,
    )
    assert charged == Decimal("0.003262")
    with pytest.raises(AdmissionsBlockedError, match="stop line"):
        await gate.charge_estimate(
            deps,
            "gpt-6-luna",
            input_bound=22_000,
            output_bound=1_024,
        )
    totals = await store.get_many(["total|total|*|total"])
    assert totals["total|total|*|total"].usd == Decimal("0.003262")
    assert len(await gate.ledger.events()) == 1


async def test_judge_refusal_skips_evaluation_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    store = InMemorySpendStore()
    gate = SpendGate(
        store,
        PriceTable.load_default(),
        deadline=datetime.now(UTC) - timedelta(seconds=1),
    )
    agent = build_builder_agent(
        _scripted("gpt-6.2-sol"), gate=gate, judge_model=_scripted()
    )
    root: Any = agent.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )
    evaluated: list[bool] = []

    async def fake_evaluate(
        self: TrajectoryJudge[AdmissionDeps],
        ctx: Any,
        prompt: str,
        usage_limits: Any,
    ) -> None:
        evaluated.append(True)

    monkeypatch.setattr(TrajectoryJudge, "_evaluate", fake_evaluate)

    class Ctx:
        deps = AdmissionDeps(admission_id="issue-9", role=Role.BUILDER)

    await judge._evaluate(Ctx(), "prompt", None)  # must not raise
    assert evaluated == []
    assert await gate.ledger.events() == []


async def test_judge_failure_never_propagates_to_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemorySpendStore()
    gate = SpendGate(store, PriceTable.load_default())
    agent = build_builder_agent(
        _scripted("gpt-6.2-sol"), gate=gate, judge_model=_scripted()
    )
    root: Any = agent.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )

    async def exploding_evaluate(
        self: TrajectoryJudge[AdmissionDeps],
        ctx: Any,
        prompt: str,
        usage_limits: Any,
    ) -> None:
        raise RuntimeError("OutputTokenLimitExceeded: simulated")

    monkeypatch.setattr(TrajectoryJudge, "_evaluate", exploding_evaluate)

    class Ctx:
        deps = AdmissionDeps(admission_id="issue-122", role=Role.BUILDER)

    await judge._evaluate(Ctx(), "prompt", None)  # must not raise


async def test_judge_skips_polling_only_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default())
    agent = build_builder_agent(
        _scripted("gpt-6.2-sol"), gate=gate, judge_model=_scripted()
    )
    root: Any = agent.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )
    evaluated: list[str] = []

    async def fake_evaluate(
        self: TrajectoryJudge[AdmissionDeps],
        ctx: Any,
        prompt: str,
        usage_limits: Any,
    ) -> None:
        evaluated.append(prompt)

    monkeypatch.setattr(TrajectoryJudge, "_evaluate", fake_evaluate)

    class Ctx:
        deps = AdmissionDeps(admission_id="issue-149", role=Role.BUILDER)

    base = "builder edited varsity/entrypoints.py\nran focused tests"
    polling = (
        "\ntool op=read_bytes args=/workspace/.pydantic-ai-harness/"
        "shell/abc/status.json"
        "\ntool op=stat args=/workspace/log_clears error=not_found"
    )
    await judge._evaluate(Ctx(), base, None)
    # Same judge-worthy trajectory plus polling: no second billed call.
    await judge._evaluate(Ctx(), base + polling, None)
    await judge._evaluate(Ctx(), base + polling + polling, None)
    assert evaluated == [base]
    # New judge-worthy work evaluates again.
    await judge._evaluate(Ctx(), base + "\nbuilder edited tests", None)
    assert len(evaluated) == 2


async def test_polling_tool_calls_do_not_advance_cadence() -> None:
    from pydantic_ai.messages import ToolCallPart

    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default())
    agent = build_builder_agent(
        _scripted("gpt-6.2-sol"), gate=gate, judge_model=_scripted()
    )
    root: Any = agent.root_capability
    judge = next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )
    polling = ModelResponse(parts=[ToolCallPart(
        "shell",
        {"command": "tail /workspace/.pydantic-ai-harness/shell/x/output.log"},
    )])
    result = await judge.after_model_request(
        None, request_context=None, response=polling
    )
    assert result is polling
    assert judge._steps == 0


async def test_judge_charge_lands_under_judge_role() -> None:
    store = InMemorySpendStore()
    gate = SpendGate(store, PriceTable.load_default())
    deps = AdmissionDeps(admission_id="issue-149", role=Role.BUILDER)
    usage = RequestUsage(input_tokens=20_000, output_tokens=100)
    await gate.charge_actual(
        deps, JUDGE_DEFAULT_DEPLOYMENT, usage, role=Role.JUDGE
    )
    events = await gate.ledger.events()
    assert [event.role for event in events] == [Role.JUDGE]
    totals = await store.get_many(
        ["role|total|judge|total", "role|total|builder|total"]
    )
    assert totals["role|total|judge|total"].usd > 0
    assert totals["role|total|builder|total"].usd == 0
    # AgentConfig resolves the judge role like every other role.
    config = AgentConfig.from_env({"FOUNDRY_ENDPOINT": "https://x.invalid"})
    assert config.for_role(Role.JUDGE).deployment == JUDGE_DEFAULT_DEPLOYMENT
def test_compaction_threshold_targets_held_capability() -> None:
    # Regression: dedupe nested only inside CompactionThreshold had
    # its compaction requests dropped live (history unchanged).
    from pydantic_ai.capabilities import CompactionThreshold
    from pydantic_ai_harness.compaction import DeduplicateFileReads

    agent = build_builder_agent(_scripted())
    root: Any = agent.root_capability
    held = [c for c in root.capabilities
            if isinstance(c, DeduplicateFileReads)]
    thresholds = [c for c in root.capabilities
                  if isinstance(c, CompactionThreshold)]
    assert len(held) == 1 and len(thresholds) == 1
    assert thresholds[0].capability is held[0]


def test_narration_logging(caplog: Any) -> None:
    import asyncio
    import logging
    from types import SimpleNamespace

    from pydantic_ai.messages import TextPart, ToolCallPart

    from varsity.agents import _LogNarration
    from varsity.models import Role

    hook = _LogNarration(role=Role.BUILDER)
    response = SimpleNamespace(parts=[
        TextPart(content="Reading the gate\nbefore editing."),
        ToolCallPart(tool_name="read_file", args={"path": "x"}),
        TextPart(content="   "),
    ])
    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        out = asyncio.run(hook.after_model_request(
            None, request_context=None, response=response))
    assert out is response
    lines = [r.getMessage() for r in caplog.records
             if "narration" in r.getMessage()]
    assert lines == [
        "narration role=builder Reading the gate before editing."]
