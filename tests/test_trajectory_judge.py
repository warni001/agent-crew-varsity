"""Context-growth trigger tests for the charged trajectory judge."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage, UsageLimits
from pydantic_ai_harness.spend_limits import InMemorySpendStore
from pydantic_ai_harness.trajectory_judge import TrajectoryJudge

from varsity.agents import JUDGE_CONTEXT_GROWTH, build_builder_agent
from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.models import AdmissionDeps
from varsity.prices import PriceTable


def _scripted(model_name: str) -> FunctionModel:
    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(parts=[TextPart("unused")], model_name=model_name)

    return FunctionModel(respond, model_name=model_name)


def _judge() -> Any:
    agent = build_builder_agent(
        _scripted("builder-test"),
        gate=SpendGate(InMemorySpendStore(), PriceTable.load_default()),
        judge_model=_scripted("judge-test"),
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
        model_name="builder-test",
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


async def test_evaluation_fires_at_exactly_100k_context_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    assert JUDGE_CONTEXT_GROWTH == 100_000
    baseline = 0  # growth measured from zero, not first response

    await _send(judge, ctx, _response(baseline, "baseline"))
    await _send(
        judge,
        ctx,
        _response(baseline + JUDGE_CONTEXT_GROWTH - 1, "below threshold"),
    )
    assert evaluated == []

    await _send(
        judge,
        ctx,
        _response(baseline + JUDGE_CONTEXT_GROWTH, "at threshold"),
    )
    assert len(evaluated) == 1


async def test_turn_count_alone_does_not_trigger_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    baseline = 0
    await _send(judge, ctx, _response(baseline, "baseline"))

    # Many builder requests, but the latest context remains below +100k.
    for growth in range(500, JUDGE_CONTEXT_GROWTH, 500):
        await _send(judge, ctx, _response(baseline + growth, "builder work"))

    assert evaluated == []


async def test_polling_only_response_does_not_advance_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    baseline = 0
    await _send(judge, ctx, _response(baseline, "baseline"))

    polling = ModelResponse(
        parts=[
            ToolCallPart(
                "shell",
                {"command": "tail /workspace/.pydantic-ai-harness/shell/x/output.log"},
            )
        ],
        usage=RequestUsage(input_tokens=1_000_000),
        model_name="builder-test",
    )
    assert await _send(judge, ctx, polling) is polling

    await _send(
        judge,
        ctx,
        _response(baseline + JUDGE_CONTEXT_GROWTH - 1, "still below"),
    )
    assert evaluated == []
    await _send(
        judge,
        ctx,
        _response(baseline + JUDGE_CONTEXT_GROWTH, "at threshold"),
    )
    assert len(evaluated) == 1


async def test_digest_identical_window_skips_billed_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    baseline = 5_000
    await _send(judge, ctx, _response(baseline, "same trajectory"))
    await _send(
        judge,
        ctx,
        _response(baseline + JUDGE_CONTEXT_GROWTH, "same trajectory"),
    )
    assert len(evaluated) == 1

    # Another threshold crossing with the same judge-worthy transcript
    # must still be skipped by the existing digest check without leaking
    # Harness's request claim.
    requests_before_skip = ctx.usage.requests
    await _send(
        judge,
        ctx,
        _response(baseline + 2 * JUDGE_CONTEXT_GROWTH, "same trajectory"),
    )
    assert len(evaluated) == 1
    assert ctx.usage.requests == requests_before_skip

    # The baseline remains at the last verdict, so a changed window at
    # this context size is still eligible.
    await _send(
        judge,
        ctx,
        _response(baseline + 2 * JUDGE_CONTEXT_GROWTH, "changed trajectory"),
    )
    assert len(evaluated) == 2
    assert ctx.usage.requests == requests_before_skip


async def test_blocked_preflight_releases_request_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    baseline = 2_000
    await _send(judge, ctx, _response(baseline, "baseline"))

    async def refuse_charge() -> None:
        raise AdmissionsBlockedError("blocked")

    monkeypatch.setattr(judge.gate, "preflight_charge", refuse_charge)
    await _send(
        judge,
        ctx,
        _response(baseline + JUDGE_CONTEXT_GROWTH, "blocked evaluation"),
    )

    assert evaluated == []
    assert ctx.usage.requests == 0


async def test_context_growth_baseline_resets_after_each_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = _record_evaluations(monkeypatch)
    judge = _judge()
    ctx = _context()
    baseline = 10_000
    first_verdict_context = baseline + JUDGE_CONTEXT_GROWTH

    await _send(judge, ctx, _response(baseline, "baseline"))
    await _send(
        judge,
        ctx,
        _response(first_verdict_context, "first verdict window"),
    )
    assert len(evaluated) == 1

    await _send(
        judge,
        ctx,
        _response(first_verdict_context + JUDGE_CONTEXT_GROWTH - 1, "next window"),
    )
    assert len(evaluated) == 1
    await _send(
        judge,
        ctx,
        _response(first_verdict_context + JUDGE_CONTEXT_GROWTH, "later verdict window"),
    )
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
    baseline = 3_000
    active_context = baseline + JUDGE_CONTEXT_GROWTH
    final_context = active_context + 2 * JUDGE_CONTEXT_GROWTH

    await _send(judge, ctx, _response(baseline, "baseline"))
    ctx.run_step = 1
    await _send(
        judge,
        ctx,
        _response(active_context, "active evaluation response"),
    )
    await first_started.wait()

    ctx.run_step = 2
    await _send(
        judge,
        ctx,
        _response(active_context + JUDGE_CONTEXT_GROWTH, "superseded response"),
    )
    ctx.run_step = 3
    await _send(
        judge,
        ctx,
        _response(final_context, "final builder response"),
    )
    assert judge._queued_response is not None
    assert evaluated == []

    release_first.set()
    await final_evaluated.wait()
    await asyncio.gather(*in_flight.tasks)

    assert len(evaluated) == 2
    assert "active evaluation response" in evaluated[0]
    assert "final builder response" in evaluated[1]
    assert "superseded response" not in evaluated[1]
    assert judge._last_context_tokens == final_context
    assert judge._queued_response is None
