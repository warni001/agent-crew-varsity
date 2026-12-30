"""Cost tracking: append-only spend events + typed rollups.

The old crew's standout was real-time per-role/per-model attribution
(``by_role`` / ``by_model`` in every spend ledger row). Varsity keeps
that as an append-only event log distinct from the budget counters.
Outcome rows are append-only; nothing is inferred. Counters answer
"may we spend?"; events answer
"where did it go?" -- per admission, per role, per model.

Events are recorded by the gate's ``SpendLimits`` subclass after
each response is accrued, so attribution covers exactly what the
gate counted, including failed-attempt responses a fallback
rejected (billed, so recorded). Recording hooks
``wrap_model_request``, not the ``SpendRecordedEvent`` stream:
an event listener forces streamed model requests, and streaming
under budgets is exactly what the map says not to do silently.

shortcut: no dedup key on events -- the harness event carries no
unique id, so durable-execution replay could double-record an
event. Counters (the money gate) dedup by token; the ledger is
forensics. Upgrade when an event id exists to key on.
"""

import json
import logging
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, Self, cast

from azure.data.tables import EdmType, EntityProperty
from pydantic import BaseModel, Field

from varsity.models import Role

PARTITION_KEY = "spend-events"

_LOG = logging.getLogger(__name__)


def _int64_billionths(usd: Decimal) -> EntityProperty:
    return EntityProperty(int((usd * Decimal(10) ** 9).to_integral_value()), EdmType.INT64)
_ROW_KEY_MAX = 10**20


class SpendEvent(BaseModel):
    """One priced model response, attributed."""

    model_config = {"frozen": True}

    ts: datetime = Field(default_factory=lambda: datetime.now(UTC))
    admission_id: str
    role: Role
    model: str
    # Provider that ran the model (issue #261); rows written
    # before this field were all Foundry and read back so.
    provider: str = "foundry"
    input_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(ge=0)
    # Reasoning tokens where the provider reports them; a subset
    # of output_tokens, never added on top of it.
    reasoning_tokens: int = Field(default=0, ge=0)
    # Signed: bookkeeping corrections (true-ups to billed actuals)
    # can be negative. Priced requests stay non-negative by
    # construction -- price math over gt=0 rates and ge=0 tokens.
    usd: Decimal
    failed_attempt: bool = False
    # True when usd is a conservative bound, not provider usage:
    # missing-usage estimate or trajectory-judge charge. Old Table
    # rows without the field read back False (default).
    estimated: bool = False


class CostBucket(BaseModel):
    """Aggregated spend for one slice (total/role/model/admission)."""

    usd: Decimal = Decimal(0)
    # True when any counted event was estimated (issue #126):
    # a later actual event does not clear it.
    estimated: bool = False
    requests: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    def add(self, event: SpendEvent) -> None:
        self.usd += event.usd
        self.estimated = self.estimated or event.estimated
        self.requests += 1
        self.input_tokens += event.input_tokens
        self.cache_read_tokens += event.cache_read_tokens
        self.cache_write_tokens += event.cache_write_tokens
        self.output_tokens += event.output_tokens
        self.reasoning_tokens += event.reasoning_tokens


class AdmissionCost(CostBucket):
    """One admission's rollup, with its own by_role breakdown."""

    by_role: dict[str, CostBucket] = Field(default_factory=dict)
    by_model: dict[str, CostBucket] = Field(default_factory=dict)


class CostReport(BaseModel):
    """Queryable totals: overall, per admission, per role, per model."""

    # Malformed Table rows skipped while building this report:
    # totals are floors whenever this is nonzero. Forensics
    # degrades loudly, never blocks settlement.
    malformed_events: int = 0
    total: CostBucket = Field(default_factory=CostBucket)
    by_admission: dict[str, AdmissionCost] = Field(default_factory=dict)
    by_role: dict[str, CostBucket] = Field(default_factory=dict)
    by_model: dict[str, CostBucket] = Field(default_factory=dict)

    @classmethod
    def from_events(cls, events: Iterable[SpendEvent]) -> Self:
        report = cls()
        for event in events:
            report.total.add(event)
            admission = report.by_admission.setdefault(event.admission_id, AdmissionCost())
            admission.add(event)
            admission.by_role.setdefault(event.role.value, CostBucket()).add(event)
            admission.by_model.setdefault(event.model, CostBucket()).add(event)
            report.by_role.setdefault(event.role.value, CostBucket()).add(event)
            report.by_model.setdefault(event.model, CostBucket()).add(event)
        return report

    def snapshot(self) -> dict[str, Any]:
        """Ledger-friendly totals, old-crew shape: usd + by_model + by_role.

        Dollars as strings: exact, unrounded, JSON-safe.
        """

        def bucket_json(bucket: CostBucket) -> dict[str, Any]:
            data = bucket.model_dump(mode="json")
            data["usd"] = format(bucket.usd.normalize(), "f")
            return data

        return {
            "usd": format(self.total.usd.normalize(), "f"),
            "malformed_events": self.malformed_events,
            "by_model": {
                model: bucket_json(bucket)
                for model, bucket in sorted(self.by_model.items())
            },
            "by_role": {
                role: bucket_json(bucket)
                for role, bucket in sorted(self.by_role.items())
            },
        }


class SpendLedger(Protocol):
    """Append-only spend event log."""

    async def append(self, event: SpendEvent) -> None: ...

    async def events(self, admission_id: str | None = None) -> list[SpendEvent]: ...

    async def report(self, admission_id: str | None = None) -> CostReport: ...


class InMemorySpendLedger:
    """Local/test ledger. The Table ledger is the durable one."""

    def __init__(self) -> None:
        self._events: list[SpendEvent] = []

    async def append(self, event: SpendEvent) -> None:
        self._events.append(event)

    async def events(self, admission_id: str | None = None) -> list[SpendEvent]:
        if admission_id is None:
            return list(self._events)
        return [e for e in self._events if e.admission_id == admission_id]

    async def report(self, admission_id: str | None = None) -> CostReport:
        return CostReport.from_events(await self.events(admission_id))


class LedgerTableClientLike(Protocol):
    """The slice of azure.data.tables.aio.TableClient this ledger uses."""

    async def create_entity(self, entity: dict[str, Any]) -> Any: ...

    # SDK: plain def returning AsyncItemPaged, not a coroutine.
    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> Any: ...


class AzureTableSpendLedger:
    """Append-only spend events in Azure Table storage. Not live-tested.

    Same table as the spend counters, own partition. RowKey is
    reverse-time + uuid so a partition scan reads newest first
    (old crew ledger pattern). Payload is the event JSON; one
    entity, events are small.
    """

    def __init__(self, client: LedgerTableClientLike) -> None:
        self._client = client
        self._last_key_time = 0

    @classmethod
    def from_table_url(cls, table_url: str) -> "AzureTableSpendLedger":
        from varsity.store import table_client_from_url

        return cls(cast(LedgerTableClientLike, table_client_from_url(table_url)))

    async def append(self, event: SpendEvent) -> None:
        # Single producer per process; monotonic even across clock steps.
        self._last_key_time = max(time.time_ns(), self._last_key_time + 1)
        row_key = f"{_ROW_KEY_MAX - self._last_key_time:020}-{uuid.uuid4().hex}"
        await self._client.create_entity(
            {
                "PartitionKey": PARTITION_KEY,
                "RowKey": row_key,
                "admission_id": event.admission_id,
                "role": event.role.value,
                "model": event.model,
                "provider": event.provider,
                # Explicit Int64: plain int is Edm.Int32, raises >= 2^31.
                "usd_billionths": _int64_billionths(event.usd),
                "payload": event.model_dump_json(),
            }
        )

    async def events(self, admission_id: str | None = None) -> list[SpendEvent]:
        found, _malformed = await self._events_with_malformed(admission_id)
        return found

    async def _events_with_malformed(
        self, admission_id: str | None = None
    ) -> tuple[list[SpendEvent], int]:
        query = "PartitionKey eq @partition"
        parameters: dict[str, Any] = {"partition": PARTITION_KEY}
        if admission_id is not None:
            query += " and admission_id eq @admission"
            parameters["admission"] = admission_id
        found: list[SpendEvent] = []
        malformed = 0
        async for entity in self._client.query_entities(query, parameters=parameters):
            payload = entity.get("payload")
            try:
                if not isinstance(payload, str):
                    raise TypeError(
                        f"payload is {type(payload).__name__}, not str"
                    )
                found.append(SpendEvent.model_validate(json.loads(payload)))
            except Exception as exc:
                # Count and log, never raise: a malformed forensic
                # row must not fail settlement. RowKey is the
                # pointer to investigate if this ever fires.
                malformed += 1
                _LOG.warning(
                    "malformed spend-ledger row %s skipped: %s: %s",
                    entity.get("RowKey"),
                    type(exc).__name__,
                    exc,
                )
        found.sort(key=lambda e: e.ts)
        return found, malformed

    async def report(self, admission_id: str | None = None) -> CostReport:
        found, malformed = await self._events_with_malformed(admission_id)
        report = CostReport.from_events(found)
        report.malformed_events = malformed
        return report


__all__ = [
    "AdmissionCost",
    "AzureTableSpendLedger",
    "CostBucket",
    "CostReport",
    "InMemorySpendLedger",
    "SpendEvent",
    "SpendLedger",
]
