"""Cost-tracking tests: attribution, rollups, ledger stores. Offline."""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from azure.data.tables import EdmType, EntityProperty
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.ledger import (
    AzureTableSpendLedger,
    CostReport,
    InMemorySpendLedger,
    SpendEvent,
)
from varsity.models import AdmissionDeps, Role
from varsity.prices import PriceTable
from price_fixture import price_table


def event(
    admission: str, role: Role, model: str, usd: str, *, cache_read: int = 0
) -> SpendEvent:
    return SpendEvent(
        admission_id=admission,
        role=role,
        model=model,
        input_tokens=1_000_000,
        cache_read_tokens=cache_read,
        output_tokens=100_000,
        usd=Decimal(usd),
    )


async def test_rollups_by_admission_role_model() -> None:
    ledger = InMemorySpendLedger()
    await ledger.append(event("issue-1", Role.PLANNER, "gpt-6.2-sol", "1.5"))
    await ledger.append(event("issue-1", Role.BUILDER, "gpt-6.2-sol", "2", cache_read=600_000))
    await ledger.append(event("issue-1", Role.BUILDER, "gpt-6.3-astra", "4"))
    await ledger.append(event("issue-2", Role.REVIEWER, "gpt-6.2-sol", "0.5"))

    report = await ledger.report()
    assert report.total.usd == Decimal("8")
    assert report.total.requests == 4
    assert report.by_role["builder"].usd == Decimal("6")
    assert report.by_role["builder"].cache_read_tokens == 600_000
    assert report.by_model["gpt-6.2-sol"].usd == Decimal("4")
    assert report.by_model["gpt-6.3-astra"].requests == 1

    admission = report.by_admission["issue-1"]
    assert admission.usd == Decimal("7.5")
    assert admission.by_role["planner"].usd == Decimal("1.5")
    assert admission.by_model["gpt-6.3-astra"].usd == Decimal("4")

    scoped = await ledger.report("issue-2")
    assert scoped.total.usd == Decimal("0.5")
    assert list(scoped.by_admission) == ["issue-2"]

    snapshot = report.snapshot()
    assert snapshot["usd"] == "8"
    assert snapshot["by_role"]["builder"]["usd"] == "6"
    assert snapshot["by_model"]["gpt-6.2-sol"]["requests"] == 3


def test_empty_report() -> None:
    report = CostReport.from_events([])
    assert report.total.usd == Decimal(0)
    assert report.snapshot() == {
        "usd": "0",
        "malformed_events": 0,
        "by_model": {},
        "by_role": {},
    }


class FakeTableClient:
    def __init__(self) -> None:
        self.entities: list[dict[str, Any]] = []

    async def create_entity(self, entity: dict[str, Any]) -> None:
        # SDK serialization: plain int is Edm.Int32, raises >= 2^31.
        for value in entity.values():
            if isinstance(value, int) and not isinstance(value, bool):
                if abs(value) >= 2**31:
                    raise TypeError("int too large for Edm.Int32; use Int64")
        self.entities.append(entity)

    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        # SDK shape: plain def returning AsyncItemPaged.
        rows = [
            e
            for e in self.entities
            if e["PartitionKey"] == parameters["partition"]
            and ("admission" not in parameters or e["admission_id"] == parameters["admission"])
        ]

        async def gen() -> AsyncIterator[dict[str, Any]]:
            for row in sorted(rows, key=lambda e: str(e["RowKey"])):
                yield row

        return gen()


async def test_table_ledger_malformed_rows_counted_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeTableClient()
    ledger = AzureTableSpendLedger(client)
    await ledger.append(event("issue-1", Role.PLANNER, "gpt-6.2-sol", "1.5"))
    bad_rows: list[dict[str, Any]] = [
        # Missing payload.
        {"PartitionKey": "spend-events", "RowKey": "bad-missing",
         "admission_id": "issue-1"},
        # Non-string payload.
        {"PartitionKey": "spend-events", "RowKey": "bad-type",
         "admission_id": "issue-1", "payload": 42},
        # Invalid JSON.
        {"PartitionKey": "spend-events", "RowKey": "bad-json",
         "admission_id": "issue-1", "payload": "{not json"},
        # Valid JSON, invalid schema.
        {"PartitionKey": "spend-events", "RowKey": "bad-schema",
         "admission_id": "issue-1", "payload": '{"admission_id": "issue-1"}'},
    ]
    client.entities.extend(bad_rows)

    with caplog.at_level("WARNING", logger="varsity.ledger"):
        report = await ledger.report("issue-1")
    assert report.total.usd == Decimal("1.5")
    assert report.malformed_events == 4
    assert report.snapshot()["malformed_events"] == 4
    for row in bad_rows:
        assert str(row["RowKey"]) in caplog.text

    # events() keeps its signature and also never raises.
    assert [e.admission_id for e in await ledger.events()] == ["issue-1"]


async def test_table_ledger_round_trip() -> None:
    client = FakeTableClient()
    ledger = AzureTableSpendLedger(client)
    await ledger.append(event("issue-1", Role.PLANNER, "gpt-6.2-sol", "1.5"))
    await ledger.append(event("issue-2", Role.BUILDER, "gpt-6.3-astra", "4"))

    assert client.entities[0]["PartitionKey"] == "spend-events"
    billionths = client.entities[0]["usd_billionths"]
    assert isinstance(billionths, EntityProperty)
    assert billionths.edm_type == EdmType.INT64
    assert billionths.value == 1_500_000_000
    assert client.entities[0]["role"] == "planner"

    events = await ledger.events()
    assert [e.admission_id for e in events] == ["issue-1", "issue-2"]
    assert events[1].usd == Decimal("4")
    assert (await ledger.report("issue-1")).total.usd == Decimal("1.5")


def make_agent(
    gate: SpendGate, usage: RequestUsage, model_name: str
) -> Agent[AdmissionDeps, str]:
    async def fake(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("ok")], usage=usage, model_name=model_name)

    return Agent(
        FunctionModel(fake, model_name=model_name),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )


async def test_gate_records_attributed_events() -> None:
    gate = SpendGate(
        InMemorySpendStore(), price_table(), task_cap_usd=Decimal("1000")
    )
    # Sol LoCo (>272k input): 400k uncached @4 + 600k cache-read
    # @0.2 + 100k out @15 = $3.22
    sol_usage = RequestUsage(
        input_tokens=1_000_000, cache_read_tokens=600_000, output_tokens=100_000
    )
    # Astra alias name resolves to the deployment row: 100k @8 = $0.80
    astra_usage = RequestUsage(input_tokens=100_000, output_tokens=0)
    await make_agent(gate, sol_usage, "gpt-6.2-sol").run(
        "plan", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
    )
    await make_agent(gate, astra_usage, "gpt-6.3-astra").run(
        "build", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
    )

    report = await gate.cost_report()
    assert report.total.usd == Decimal("4.02")
    assert report.by_role["planner"].usd == Decimal("3.22")
    assert report.by_role["planner"].cache_read_tokens == 600_000
    assert report.by_model["gpt-6.3-astra"].usd == Decimal("0.8")
    assert report.by_admission["issue-1"].requests == 2


async def test_gate_records_failed_attempts() -> None:
    from datetime import UTC, datetime, timedelta

    from pydantic_ai.messages import ModelRequestAttempt

    gate = SpendGate(
        InMemorySpendStore(), price_table(), task_cap_usd=Decimal("1000")
    )

    async def fake(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(input_tokens=100_000, output_tokens=0),
            model_name="gpt-6.2-sol",
            failed_attempts=[
                ModelRequestAttempt(
                    model_name="gpt-6.3-astra",
                    outcome="rejected",
                    timestamp=datetime.now(UTC),
                    duration=timedelta(seconds=1),
                    usage=RequestUsage(input_tokens=100_000, output_tokens=0),
                )
            ],
        )

    agent = Agent(
        FunctionModel(fake, model_name="gpt-6.2-sol"),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )
    await agent.run(
        "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
    )
    report = await gate.cost_report()
    # Sol 100k @2 = $0.20 committed + Astra 100k @8 = $0.80 failed attempt.
    assert report.total.usd == Decimal("1")
    assert report.by_model["gpt-6.3-astra"].usd == Decimal("0.8")
    events = await gate.ledger.events()
    assert [e.failed_attempt for e in events] == [True, False]


class FailingLedger(InMemorySpendLedger):
    async def append(self, spend: SpendEvent) -> None:
        raise ConnectionError("ledger table write failed")


async def test_ledger_write_failure_blocks_admissions() -> None:
    gate = SpendGate(
        InMemorySpendStore(), price_table(), ledger=FailingLedger(),
        task_cap_usd=Decimal("3"),
    )
    usage = RequestUsage(input_tokens=1000, output_tokens=10)
    with pytest.raises(Exception):
        await make_agent(gate, usage, "gpt-6.2-sol").run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
        )
    assert gate.blocked_reason is not None
    assert "ledger" in gate.blocked_reason
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission()


async def test_negative_correction_event_sums_in_rollup() -> None:
    ledger = InMemorySpendLedger()
    await ledger.append(event("issue-1", Role.BUILDER, "gpt-6.2-sol", "5"))
    await ledger.append(
        SpendEvent(
            admission_id="trueup-azure-actuals-final-2026-12-20",
            role=Role.DIAGNOSIS,
            model="gpt-6-2-sol",
            input_tokens=0,
            output_tokens=0,
            usd=Decimal("-3.467433775"),
            estimated=True,
        )
    )
    report = await ledger.report()
    assert report.total.usd == Decimal("1.532566225")
    assert report.by_role["diagnosis"].usd == Decimal("-3.467433775")
