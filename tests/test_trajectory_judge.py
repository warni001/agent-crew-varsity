"""Spend-trigger tests for the charged trajectory judge."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage, UsageLimits
from pydantic_ai_harness.spend_limits import InMemorySpendStore
from pydantic_ai_harness.trajectory_judge import TrajectoryJudge

from varsity.agents import JUDGE_DEFAULT_SPEND_THRESHOLD_USD, build_builder_agent
from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.models import AdmissionDeps
from varsity.prices import PriceTable
from price_fixture import price_table


def _scripted(model_name: str) -> FunctionModel:
    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(parts=[TextPart("unused")], model_name=model_name)

    return FunctionModel(respond, model_name=model_name)


def _judge(spend_threshold_usd: Decimal = JUDGE_DEFAULT_SPEND_THRESHOLD_USD) -> Any:
    prices = price_table()
    for tier in prices.deployments["gpt-6-luna"].tiers:
        tier.input_per_million = Decimal("1")
    agent = build_builder_agent(
        _scripted("gpt-6-luna"),
        gate=SpendGate(InMemorySpendStore(), prices, task_cap_usd=Decimal("3")),
        judge_model=_scripted("gpt-6.3-astra"),
        judge_spend_threshold_usd=spend_threshold_usd,
    )
    root: Any = agent.root_capability
    return next(
        capability
        for capability in root.capabilities
        if type(capability).__name__ == "_ChargedTrajectoryJudge"
    )


def _context() -> Any:
    return SimpleNamespace(
        durability=SimpleNamespace(active=True),
        run_id=None,
        usage=RunUsage(),
        usage_limits=None,
    )


def _response(input_tokens: int, content: str) -> ModelResponse:
    return ModelResponse(
        parts=[TextPart(content)],
        usage=RequestUsage(input_tokens=input_tokens),
        model_name="gpt-6-luna",
    )


async def _send(judge: Any, ctx: Any, response: ModelResponse) -> Any:
    return await judge.after_model_request(
        ctx,
        request_context=SimpleNamespace(_hooked_messages=None, messages=[]),
        response=response,
    )


def _record_evaluations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    evaluated: list[str] = []

    async def fake_evaluate(
        self: TrajectoryJudge[AdmissionDeps],
        ctx: Any,
        prompt: str,
        usage_limits: UsageLimits | None,
    ) -> None:
        evaluated.append(prompt)
        ctx.usage.requests -= 1

    monkeypatch.setattr(TrajectoryJudge, "_evaluate", fake_evaluate)
    return evaluated


async def test_evaluation_fires_at_exactly_twenty_cents_of_builder_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    assert JUDGE_DEFAULT_SPEND_THRESHOLD_USD == Decimal("0.20")
    assert judge.spend_threshold_usd == Decimal("0.20")

    # The test price table is $1/M input tokens: this request costs
    # $0.199999, even though its context exceeds the old token trigger.
    await _send(judge, ctx, _response(199_999, "below threshold"))
    assert evaluated == []

    await _send(judge, ctx, _response(1, "at threshold"))
    assert len(evaluated) == 1


async def test_large_context_growth_below_spend_threshold_does_not_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()

    # 150,000 input tokens exceed the former 100k trigger but cost only $0.15.
    await _send(judge, ctx, _response(150_000, "large context, low spend"))

    assert evaluated == []


async def test_many_builder_requests_below_spend_threshold_do_not_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()

    # 300 requests at $0.0005 each total $0.15.
    for _ in range(300):
        await _send(judge, ctx, _response(500, "builder work"))

    assert evaluated == []


async def test_polling_only_response_does_not_advance_builder_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    await _send(judge, ctx, _response(150_000, "builder work"))

    polling = ModelResponse(
        parts=[
            ToolCallPart(
                "shell",
                {"command": "tail /workspace/.pydantic-ai-harness/shell/x/output.log"},
            )
        ],
        usage=RequestUsage(input_tokens=1_000_000),
        model_name="gpt-6-luna",
    )
    assert await _send(judge, ctx, polling) is polling
    assert evaluated == []

    await _send(judge, ctx, _response(49_999, "still below"))
    assert evaluated == []
    await _send(judge, ctx, _response(1, "at threshold"))
    assert len(evaluated) == 1


async def test_digest_identical_window_skips_billed_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    await _send(judge, ctx, _response(200_000, "same trajectory"))
    assert len(evaluated) == 1

    # Another $0.20 trigger with the same judge-worthy transcript skips
    # the billed call without leaking Harness's request claim.
    requests_before_skip = ctx.usage.requests
    await _send(judge, ctx, _response(200_000, "same trajectory"))
    assert len(evaluated) == 1
    assert ctx.usage.requests == requests_before_skip

    # A digest skip is not a verdict, so accumulated spend remains eligible.
    await _send(judge, ctx, _response(1, "changed trajectory"))
    assert len(evaluated) == 2
    assert ctx.usage.requests == requests_before_skip


async def test_blocked_preflight_releases_request_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()

    async def refuse_charge() -> None:
        raise AdmissionsBlockedError("blocked")

    monkeypatch.setattr(judge.gate, "preflight_charge", refuse_charge)
    await _send(judge, ctx, _response(200_000, "blocked evaluation"))

    assert evaluated == []
    assert ctx.usage.requests == 0


async def test_builder_spend_baseline_resets_after_each_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()

    await _send(judge, ctx, _response(200_000, "first verdict"))
    assert len(evaluated) == 1

    await _send(judge, ctx, _response(199_999, "below fresh threshold"))
    assert len(evaluated) == 1
    await _send(judge, ctx, _response(1, "second verdict"))
    assert len(evaluated) == 2


async def test_final_qualifying_response_is_queued_while_evaluation_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated: list[str] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    final_evaluated = asyncio.Event()

    async def fake_evaluate(
        self: TrajectoryJudge[AdmissionDeps],
        ctx: Any,
        prompt: str,
        usage_limits: UsageLimits | None,
    ) -> None:
        if "active evaluation response" in prompt:
            first_started.set()
            await release_first.wait()
        evaluated.append(prompt)
        ctx.usage.requests -= 1
        if "final builder response" in prompt:
            final_evaluated.set()

    monkeypatch.setattr(TrajectoryJudge, "_evaluate", fake_evaluate)

    class InFlight:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []
            self.works: list[Any] = []

        def live(self) -> tuple[Any, ...]:
            return tuple(work for work in self.works if work.state == "running")

        def start(self, work: Any, **kwargs: Any) -> Any:
            handle = SimpleNamespace(id=kwargs["id"], state="running")
            self.works.append(handle)

            async def run() -> None:
                try:
                    await work()
                finally:
                    handle.state = "succeeded"

            self.tasks.append(asyncio.create_task(run()))
            return handle

    judge = _judge()
    ctx = _context()
    ctx.durability.active = False
    in_flight = InFlight()
    ctx.in_flight = in_flight

    ctx.run_step = 1
    await _send(judge, ctx, _response(200_000, "active evaluation response"))
    await first_started.wait()

    ctx.run_step = 2
    await _send(judge, ctx, _response(100_000, "superseded response"))
    ctx.run_step = 3
    await _send(judge, ctx, _response(100_000, "final builder response"))
    assert judge._queued_response is not None
    assert evaluated == []

    release_first.set()
    await final_evaluated.wait()
    await asyncio.gather(*in_flight.tasks)

    assert len(evaluated) == 2
    assert "active evaluation response" in evaluated[0]
    assert "final builder response" in evaluated[1]
    assert "superseded response" not in evaluated[1]
    assert judge._builder_spend_since_verdict == Decimal("0")
    assert judge._queued_response is None


async def test_configured_spend_threshold_fires_at_configured_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge(Decimal("0.05"))
    ctx = _context()

    # $1/M test price: $0.049999 is below the configured $0.05,
    # one more token crosses it -- well under the $0.20 default.
    await _send(judge, ctx, _response(49_999, "below configured threshold"))
    assert evaluated == []
    await _send(judge, ctx, _response(1, "at configured threshold"))
    assert len(evaluated) == 1
