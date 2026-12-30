"""Phase 0 offline contract tests.

Fake model + fake/in-memory spend store. Zero live calls, zero spend.
"""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import (
    InMemorySpendStore,
    SpendEntry,
    SpendLimitExceeded,
    Spent,
)

from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.models import AdmissionDeps, Role
from varsity.prices import DeploymentPrices, MissingUsageError, PriceTable, PriceTier

# $1.50 per call at sol short-context rates: 250k input @ $2/M
# + 100k output @ $10/M. Input stays under the 272k LoCo threshold
# so the intended $1.50/call thresholds below are unchanged.
USAGE = RequestUsage(input_tokens=250_000, output_tokens=100_000)


def make_agent(gate: SpendGate, calls: list[int], usage: RequestUsage = USAGE,
               model_name: str = "gpt-6.2-sol") -> Agent[AdmissionDeps, str]:
    async def fake(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        return ModelResponse(
            parts=[TextPart("ok")], usage=usage, model_name=model_name
        )

    return Agent(
        FunctionModel(fake, model_name=model_name), deps_type=AdmissionDeps, capabilities=[gate.capability()]
    )


def deps(role: Role, admission: str = "issue-1") -> AdmissionDeps:
    return AdmissionDeps(admission_id=admission, role=role)


async def test_shared_3_cap_across_role_runs() -> None:
    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default(), task_cap_usd=Decimal("3"))
    calls: list[int] = []
    agent = make_agent(gate, calls)
    await agent.run("plan", deps=deps(Role.PLANNER))    # $1.50
    await agent.run("build", deps=deps(Role.BUILDER))   # $3.00 total
    with pytest.raises(SpendLimitExceeded):
        await agent.run("review", deps=deps(Role.REVIEWER))
    assert len(calls) == 2  # refused before the model was invoked
    # A different admission has its own cap.
    await agent.run("plan", deps=deps(Role.PLANNER, admission="issue-2"))


async def test_count_only_role_budget_never_blocks() -> None:
    store = InMemorySpendStore()
    gate = SpendGate(store, PriceTable.load_default(), task_cap_usd=Decimal("1000"))
    calls: list[int] = []
    agent = make_agent(gate, calls)
    for i in range(5):
        await agent.run("x", deps=deps(Role.BUILDER, admission=f"issue-{i}"))
    totals = await store.get_many(["role|total|builder|total"])
    assert totals["role|total|builder|total"].requests == 5
    assert totals["role|total|builder|total"].usd == Decimal("7.5")


async def test_seeded_190_refuses_before_model_invoked() -> None:
    store = InMemorySpendStore()
    await store.add_many(
        [SpendEntry(key="total|total|*|total", usd=Decimal("190"), requests=1)]
    )
    gate = SpendGate(store, PriceTable.load_default(), task_cap_usd=Decimal("3"))
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission()
    calls: list[int] = []
    agent = make_agent(gate, calls)
    with pytest.raises(SpendLimitExceeded):
        await agent.run("x", deps=deps(Role.PLANNER))
    assert calls == []


async def test_missing_usage_charges_estimate_and_keeps_work() -> None:
    # Owner decision Dec 20, 2026: spend already happened, rates are
    # known -- charge a conservative estimate, keep the response,
    # do not block admissions. Unknown deployment still fails loud
    # (next test).
    store = InMemorySpendStore()
    gate = SpendGate(store, PriceTable.load_default(), task_cap_usd=Decimal("3"))
    calls: list[int] = []
    agent = make_agent(gate, calls, usage=RequestUsage(unmeasured_requests=1))
    result = await agent.run("x", deps=deps(Role.PLANNER))
    assert result.output == "ok"
    assert gate.blocked_reason is None
    await gate.check_admission()
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].estimated is True
    assert events[0].usd > 0
    totals = await store.get_many(["total|total|*|total", "task|total|issue-1|total"])
    # Accrual and ledger are the same number.
    assert totals["total|total|*|total"].usd == events[0].usd
    assert totals["task|total|issue-1|total"].usd == events[0].usd


async def test_unknown_deployment_fails_closed() -> None:
    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default(), task_cap_usd=Decimal("3"))
    calls: list[int] = []
    agent = make_agent(gate, calls, model_name="gpt-unknown")
    with pytest.raises(Exception):
        await agent.run("x", deps=deps(Role.PLANNER))
    assert gate.blocked_reason is not None


def test_cache_token_pricing() -> None:
    table = PriceTable(
        deployments={
            "m": DeploymentPrices(
                tiers=[
                    PriceTier(
                        min_input_tokens=0,
                        input_per_million=Decimal("2"),
                        output_per_million=Decimal("10"),
                        cached_input_per_million=Decimal("0.2"),
                        cache_write_per_million=Decimal("2.5"),
                    )
                ]
            )
        }
    )
    response = ModelResponse(
        parts=[TextPart("ok")],
        usage=RequestUsage(
            input_tokens=1_000_000,
            cache_read_tokens=600_000,
            cache_write_tokens=100_000,
            output_tokens=100_000,
        ),
        model_name="m",
    )
    # 300k uncached @2 + 600k cached @0.2 + 100k write @2.5 + 100k out @10, per M
    assert table.price_response(response) == Decimal("0.6") + Decimal("0.12") \
        + Decimal("0.25") + Decimal("1")


def test_cache_tokens_without_rate_raise() -> None:
    # Bundled sol/astra rows now carry cached rates (ported); a row
    # without one must still fail closed on cache tokens.
    table = PriceTable(
        deployments={
            "m": DeploymentPrices(
                tiers=[
                    PriceTier(
                        min_input_tokens=0,
                        input_per_million=Decimal("2"),
                        output_per_million=Decimal("10"),
                    )
                ]
            )
        }
    )
    response = ModelResponse(
        parts=[TextPart("ok")],
        usage=RequestUsage(
            input_tokens=1000, cache_read_tokens=500, output_tokens=10
        ),
        model_name="m",
    )
    with pytest.raises(MissingUsageError):
        table.price_response(response)


def test_astra_long_context_tier() -> None:
    table = PriceTable.load_default()
    short = ModelResponse(
        parts=[TextPart("ok")],
        usage=RequestUsage(input_tokens=100_000, output_tokens=0),
        model_name="gpt-6.3-astra",
    )
    long = ModelResponse(
        parts=[TextPart("ok")],
        usage=RequestUsage(input_tokens=300_000, output_tokens=0),
        model_name="gpt-6.3-astra",
    )
    assert table.price_response(short) == Decimal("0.8")   # 100k @ $8/M
    assert table.price_response(long) == Decimal("4.8")    # 300k @ $16/M


async def test_concurrent_admissions_cannot_both_pass_spent_budget() -> None:
    store = InMemorySpendStore()
    await store.add_many(
        [SpendEntry(key="total|total|*|total", usd=Decimal("189"), requests=1)]
    )
    gate = SpendGate(store, PriceTable.load_default(), task_cap_usd=Decimal("3"))
    calls: list[int] = []
    agent = make_agent(gate, calls)  # $1.50/call crosses $190

    async def attempt(admission: str) -> str:
        try:
            await agent.run("x", deps=deps(Role.BUILDER, admission=admission))
            return "ran"
        except (SpendLimitExceeded, AdmissionsBlockedError):
            return "refused"

    results = await asyncio.gather(attempt("a"), attempt("b"), attempt("c"))
    # Stop-line semantics: the crossing call completes, but the
    # unresolved-request flag (issue #4) serializes billable
    # requests, so concurrent attempts refuse while one is in
    # flight and, once the total is recorded over the line, later
    # admissions refuse on budget -- every completed call is
    # recorded (no silent undercount).
    totals = await store.get_many(["total|total|*|total"])
    assert totals["total|total|*|total"].usd == Decimal("189") + Decimal("1.5") * len(calls)
    assert results.count("ran") == len(calls)
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission()


class FailingWriteStore:
    """Fake store whose writes ultimately fail (ambiguous write)."""

    def __init__(self) -> None:
        self._inner = InMemorySpendStore()

    async def get_many(self, keys: Sequence[str]) -> Mapping[str, Spent]:
        return await self._inner.get_many(keys)

    async def add_many(self, entries: Sequence[SpendEntry]) -> Mapping[str, Spent]:
        raise ConnectionError("table write failed after retries")


async def test_ambiguous_write_failure_blocks_admissions() -> None:
    gate = SpendGate(FailingWriteStore(), PriceTable.load_default(), task_cap_usd=Decimal("3"))
    calls: list[int] = []
    agent = make_agent(gate, calls)
    with pytest.raises(Exception):
        await agent.run("x", deps=deps(Role.BUILDER))
    assert gate.blocked_reason is not None
    assert "spend write failed" in gate.blocked_reason
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission()


async def test_deadline_refuses_admission() -> None:
    deadline = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
    gate = SpendGate(
        InMemorySpendStore(), PriceTable.load_default(), deadline=deadline,
        task_cap_usd=Decimal("3"),
    )
    await gate.check_admission(now=deadline - timedelta(seconds=1))
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission(now=deadline)
