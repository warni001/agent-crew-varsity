"""Azure Table spend store against a faithful fake client (no Azure calls).

Spike #4: ETag retry behavior with
admission/role/total counters in one partition, replay dedup,
concurrent admissions, ambiguous write failure.

The fake models what the real service + SDK do, because the previous
fake did not and masked real bugs:

- Entity Group Transactions are atomic: validate every operation,
  apply all or none.
- CREATE on an existing entity fails the transaction (409,
  EntityAlreadyExists); UPDATE with a stale If-Match etag fails it
  (412, UpdateConditionNotSatisfied). An UPDATE without
  match_condition=IfNotModified is unconditional -- exactly what the
  SDK sends when the caller only puts "etag" in the entity dict.
- Transaction failures raise TableTransactionError carrying an
  error_code and the failing operation index, NOT
  ResourceExistsError/ResourceModifiedError. (Verified against the
  pinned azure-data-tables 12.7.0 source: submit_transaction wraps
  per-operation errors via _decode_error(error_type=
  TableTransactionError).)
- Every write mints a fresh etag.
- Reads return TableEntity with the etag in .metadata (never an
  "etag" key); query_entities is a plain def returning an async
  pageable; plain ints serialize Edm.Int32 and raise TypeError at
  >= 2^31, EntityProperty(..., EdmType.INT64) is required past it.
  (Verified against installed azure-data-tables _entity.py /
  aio TableClient signatures.)
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceRequestError,
)
from azure.data.tables import (
    EdmType,
    EntityProperty,
    TableEntity,
    TableErrorCode,
    TableTransactionError,
    UpdateMode,
)
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import SpendEntry, SpendLimitExceeded

from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.ledger import InMemorySpendLedger, SpendEvent
from varsity.models import AdmissionDeps, Role
from varsity.prices import PriceTable
from varsity.store import (
    _MAX_ATTEMPTS,
    AzureTableSpendStore,
    AzureTableUnresolvedRequestStore,
    InMemoryUnresolvedRequestStore,
    UnresolvedRequest,
    UnresolvedRequestStore,
)

TOTAL = "total|total|*|total"


def _txn_error(index: int, code: TableErrorCode) -> TableTransactionError:
    error = TableTransactionError(message=f"{index}: {code.value}")
    setattr(error, "error_code", code)  # as SDK _decode_error does
    return error


class FakeTable:
    """In-memory Table client with EGT + ETag semantics and fault hooks."""

    def __init__(
        self, shared: dict[str, tuple[dict[str, Any], str]] | None = None
    ) -> None:
        # row_key -> (properties, etag); etag is metadata, not a key.
        # `shared` lets two client instances sit on one table.
        self.entities: dict[str, tuple[dict[str, Any], str]] = (
            shared if shared is not None else {}
        )
        self.submits = 0
        self.seen_operations: list[list[Any]] = []
        self._version = 0
        self._lock = asyncio.Lock()
        self._barrier: asyncio.Barrier | None = None
        self._barrier_arrivals = 0
        # Fault injection: (apply_first, exception) consumed per submit.
        self.fail_next: list[tuple[bool, Exception]] = []
        # Called under the lock before validation; simulates a writer
        # outside this client changing state mid-transaction.
        self.sabotage: Callable[["FakeTable"], None] | None = None

    def barrier_next_submits(self, parties: int) -> None:
        """Hold the first `parties` submits until all have arrived.

        Forces the interleaving that breaks naive read-modify-write:
        every writer has read, none has submitted.
        """
        self._barrier = asyncio.Barrier(parties)
        self._barrier_arrivals = parties

    def _mint_etag(self) -> str:
        self._version += 1
        return f'W/"{self._version}"'

    async def get_entity(self, partition_key: str, row_key: str) -> TableEntity:
        if row_key not in self.entities:
            raise ResourceNotFoundError("nope")
        props, etag = self.entities[row_key]
        if props.get("PartitionKey", partition_key) != partition_key:
            raise ResourceNotFoundError("nope")
        entity = TableEntity(props)
        entity._metadata = {"etag": etag, "timestamp": None}
        return entity

    async def create_entity(self, entity: dict[str, Any]) -> dict[str, Any]:
        # Single-entity create: 409 on existing, as the SDK surfaces
        # it (ResourceExistsError, fence.py pattern).
        row_key = entity["RowKey"]
        async with self._lock:
            if row_key in self.entities:
                raise ResourceExistsError("already exists")
            for value in entity.values():
                if isinstance(value, bool):
                    continue
                if isinstance(value, int) and abs(value) >= 2**31:
                    raise TypeError("int too large for Edm.Int32; use Int64")
            # Live shape: Int64 stays EntityProperty on read-back.
            props = dict(entity)
            etag = self._mint_etag()
            self.entities[row_key] = (props, etag)
        return {"etag": etag}

    async def submit_transaction(self, operations: list[Any]) -> list[Any]:
        self.submits += 1
        self.seen_operations.append(operations)
        if self._barrier is not None and self._barrier_arrivals > 0:
            self._barrier_arrivals -= 1
            await self._barrier.wait()
        async with self._lock:
            if self.fail_next:
                apply_first, exc = self.fail_next.pop(0)
                if apply_first:
                    self._apply(operations)
                raise exc
            if self.sabotage is not None:
                self.sabotage(self)
            self._apply(operations)
        return []

    def _apply(self, operations: list[Any]) -> None:
        seen: set[str] = set()
        for index, op in enumerate(operations):
            entity = op[1]
            row_key = entity["RowKey"]
            if row_key in seen:
                raise _txn_error(index, TableErrorCode.INVALID_DUPLICATE_ROW)
            seen.add(row_key)
            kwargs = op[2] if len(op) > 2 else {}
            if op[0].name == "CREATE":
                if row_key in self.entities:
                    raise _txn_error(index, TableErrorCode.ENTITY_ALREADY_EXISTS)
            elif op[0].name == "UPDATE":
                if row_key not in self.entities:
                    raise _txn_error(index, TableErrorCode.ENTITY_NOT_FOUND)
                if kwargs.get("match_condition") == MatchConditions.IfNotModified:
                    if kwargs.get("etag") != self.entities[row_key][1]:
                        raise _txn_error(
                            index, TableErrorCode.UPDATE_CONDITION_NOT_SATISFIED
                        )
            elif op[0].name == "DELETE":
                if row_key not in self.entities:
                    raise _txn_error(index, TableErrorCode.ENTITY_NOT_FOUND)
                if kwargs.get("match_condition") == MatchConditions.IfNotModified:
                    if kwargs.get("etag") != self.entities[row_key][1]:
                        raise _txn_error(
                            index, TableErrorCode.UPDATE_CONDITION_NOT_SATISFIED
                        )
            else:  # pragma: no cover - store only sends CREATE/UPDATE/DELETE
                raise AssertionError(f"unexpected operation {op[0]}")
            # SDK serialization: plain int is Edm.Int32.
            for value in entity.values():
                if isinstance(value, bool):
                    continue
                if isinstance(value, int) and abs(value) >= 2**31:
                    raise TypeError("int too large for Edm.Int32; use Int64")
        for op in operations:
            if op[0].name == "DELETE":
                self.entities.pop(op[1]["RowKey"], None)
                continue
            props = {k: v for k, v in op[1].items() if k != "etag"}
            kwargs = op[2] if len(op) > 2 else {}
            if op[0].name == "UPDATE" and kwargs.get("mode") is not UpdateMode.REPLACE:
                props = {**self.entities[props["RowKey"]][0], **props}
            self.entities[props["RowKey"]] = (props, self._mint_etag())

    def query_entities(self, query_filter: str, *, parameters: Any = None) -> Any:
        # SDK shape: plain def returning AsyncItemPaged.
        async def gen() -> Any:
            for props, etag in list(self.entities.values()):
                if "expires_at" in props:
                    entity = TableEntity(props)
                    entity._metadata = {"etag": etag, "timestamp": None}
                    yield entity

        return gen()

    async def delete_entity(
        self, partition_key: str, row_key: str, **kwargs: Any
    ) -> None:
        # SDK delete_entity swallows 404 and honors etag +
        # match_condition=IfNotModified (412 ResourceModifiedError
        # on a stale etag); model both.
        if row_key not in self.entities:
            return
        if kwargs.get("match_condition") == MatchConditions.IfNotModified:
            if kwargs.get("etag") != self.entities[row_key][1]:
                raise ResourceModifiedError("etag mismatch")
        self.entities.pop(row_key, None)


def _entries(admission: str, role: str, usd: str, token: str) -> list[SpendEntry]:
    """One response's entries: admission + total + role counters."""
    return [
        SpendEntry(key=f"task|total|{admission}|total", usd=Decimal(usd),
                   tokens=10, requests=1, token=token),
        SpendEntry(key=TOTAL, usd=Decimal(usd), tokens=10, requests=1,
                   token=token),
        SpendEntry(key=f"role|total|{role}|total", usd=Decimal(usd),
                   tokens=10, requests=1, token=token),
    ]


async def test_add_many_writes_counter_and_marker_atomically() -> None:
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    totals = await store.add_many(
        [SpendEntry(key=TOTAL, usd=Decimal("1.5"), tokens=10,
                    requests=1, token="resp-1")]
    )
    assert totals[TOTAL].usd == Decimal("1.5")
    assert len(fake.entities) == 2  # counter + dedup marker, one transaction
    read = await store.get_many([TOTAL, "never|written"])
    assert read[TOTAL].usd == Decimal("1.5")
    assert read["never|written"].usd == Decimal(0)


async def test_replay_token_does_not_double_count() -> None:
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    entry = SpendEntry(key="k", usd=Decimal("2"), requests=1, token="resp-1")
    await store.add_many([entry])
    totals = await store.add_many([entry])  # marker conflict -> replay
    assert totals["k"].usd == Decimal("2")
    assert totals["k"].requests == 1


async def test_concurrent_first_writes_both_recorded() -> None:
    """Two admissions race to create the shared total counter.

    The loser gets EntityAlreadyExists on the counter CREATE. That is
    not a replay -- its marker does not exist -- so it must retry and
    record, not return the winner's total and drop its spend.
    """
    fake = FakeTable()
    fake.barrier_next_submits(2)
    store = AzureTableSpendStore(fake)
    await asyncio.gather(
        store.add_many(_entries("issue-1", "planner", "1.25", "resp-a")),
        store.add_many(_entries("issue-2", "builder", "2.50", "resp-b")),
    )
    totals = await store.get_many(
        [TOTAL, "task|total|issue-1|total", "task|total|issue-2|total",
         "role|total|planner|total", "role|total|builder|total"]
    )
    assert totals[TOTAL].usd == Decimal("3.75")
    assert totals[TOTAL].requests == 2
    assert totals["task|total|issue-1|total"].usd == Decimal("1.25")
    assert totals["task|total|issue-2|total"].usd == Decimal("2.50")
    assert totals["role|total|planner|total"].usd == Decimal("1.25")
    assert totals["role|total|builder|total"].usd == Decimal("2.50")


async def test_concurrent_updates_etag_conflict_retries() -> None:
    """Existing counter, two writers read the same etag: one 412s."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    await store.add_many(_entries("issue-0", "planner", "1", "resp-seed"))
    fake.barrier_next_submits(2)
    await asyncio.gather(
        store.add_many(_entries("issue-1", "planner", "0.40", "resp-a")),
        store.add_many(_entries("issue-2", "builder", "0.60", "resp-b")),
    )
    totals = await store.get_many([TOTAL])
    assert totals[TOTAL].usd == Decimal("2")
    assert totals[TOTAL].requests == 3


async def test_update_operations_carry_if_match() -> None:
    """The SDK only sends If-Match from kwargs, not the entity dict."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    await store.add_many(_entries("issue-1", "planner", "1", "resp-a"))
    await store.add_many(_entries("issue-1", "planner", "1", "resp-b"))
    updates = [op for op in fake.seen_operations[-1] if op[0].name == "UPDATE"]
    assert updates, "second write to existing counters must UPDATE"
    for op in updates:
        kwargs = op[2]
        assert kwargs["match_condition"] == MatchConditions.IfNotModified
        assert kwargs["etag"]


async def test_many_concurrent_writers_sum_exactly() -> None:
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    writers = 10
    fake.barrier_next_submits(writers)
    await asyncio.gather(*(
        store.add_many(_entries(f"issue-{i}", "builder", "0.10", f"resp-{i}"))
        for i in range(writers)
    ))
    totals = await store.get_many([TOTAL, "role|total|builder|total"])
    assert totals[TOTAL].usd == Decimal("1.00")
    assert totals[TOTAL].requests == writers
    assert totals[TOTAL].tokens == 10 * writers
    assert totals["role|total|builder|total"].usd == Decimal("1.00")


async def test_concurrent_replay_same_token_counts_once() -> None:
    """The same response presented twice at once (recovery race)."""
    fake = FakeTable()
    fake.barrier_next_submits(2)
    store = AzureTableSpendStore(fake)
    entries = _entries("issue-1", "planner", "1.50", "resp-a")
    first, second = await asyncio.gather(
        store.add_many(entries), store.add_many(entries)
    )
    assert first[TOTAL].usd == Decimal("1.50")
    assert second[TOTAL].usd == Decimal("1.50")
    totals = await store.get_many([TOTAL])
    assert totals[TOTAL].usd == Decimal("1.50")
    assert totals[TOTAL].requests == 1


async def test_partial_marker_replay_applies_only_unmarked() -> None:
    """Dedup is per (key, token): a replay covering a subset of keys
    plus a new key applies the new key, leaves the marked one alone."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    await store.add_many([
        SpendEntry(key="a", usd=Decimal("1"), requests=1, token="resp-1"),
        SpendEntry(key="b", usd=Decimal("1"), requests=1, token="resp-1"),
    ])
    totals = await store.add_many([
        SpendEntry(key="b", usd=Decimal("1"), requests=1, token="resp-1"),
        SpendEntry(key="c", usd=Decimal("3"), requests=1, token="resp-1"),
    ])
    assert totals["b"].usd == Decimal("1")
    assert totals["c"].usd == Decimal("3")


async def test_duplicate_keys_in_one_batch_aggregate() -> None:
    """BatchSpendStore contract: entries sharing a key collapse.
    Same (key, token) twice is a replay of itself: counted once."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    totals = await store.add_many([
        SpendEntry(key="k", usd=Decimal("1"), requests=1, token="resp-1"),
        SpendEntry(key="k", usd=Decimal("2"), requests=1, token="resp-2"),
        SpendEntry(key="k", usd=Decimal("1"), requests=1, token="resp-1"),
    ])
    assert totals["k"].usd == Decimal("3")
    assert totals["k"].requests == 2


async def test_conflict_exhaustion_fails_loud_and_applies_nothing() -> None:
    """A writer that always loses the etag race raises after bounded
    retries; the transaction atomicity means no counter or marker
    from the failed batch is left behind."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    await store.add_many(_entries("issue-0", "planner", "1", "resp-seed"))
    entities_before = len(fake.entities)

    def bump_etags(table: FakeTable) -> None:
        for row_key, (props, _etag) in list(table.entities.items()):
            table.entities[row_key] = (props, table._mint_etag())

    fake.sabotage = bump_etags
    with pytest.raises(TableTransactionError):
        await store.add_many(_entries("issue-1", "planner", "0.50", "resp-a"))
    fake.sabotage = None
    assert len(fake.entities) == entities_before  # no orphan markers
    totals = await store.get_many([TOTAL, "task|total|issue-1|total"])
    assert totals[TOTAL].usd == Decimal("1")
    assert totals["task|total|issue-1|total"].usd == Decimal(0)
    # The token was not consumed: the same entries record cleanly now.
    await store.add_many(_entries("issue-1", "planner", "0.50", "resp-a"))
    totals = await store.get_many([TOTAL])
    assert totals[TOTAL].usd == Decimal("1.50")


async def test_ambiguous_failure_applied_then_lost_recovers_via_marker() -> None:
    """Write lands, response is lost. The retry discovers the dedup
    marker, so accounting is known-correct: counted exactly once,
    no failure, no admission block. (A write that *ultimately*
    fails is the blocking case, tested below.)"""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    entries = _entries("issue-1", "planner", "1.50", "resp-a")
    fake.fail_next = [(True, ServiceRequestError("response lost"))]
    totals = await store.add_many(entries)
    assert totals[TOTAL].usd == Decimal("1.50")
    assert totals[TOTAL].requests == 1


async def test_ambiguous_failure_on_final_attempt_fails_loud() -> None:
    """The write lands on the last attempt but the response is lost:
    the store cannot know, so it raises. Re-presenting the same
    entries (reconciliation) must not double-count."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    entries = _entries("issue-1", "planner", "1.50", "resp-a")
    down: tuple[bool, Exception] = (False, ServiceRequestError("down"))
    lost: tuple[bool, Exception] = (True, ServiceRequestError("response lost"))
    fake.fail_next = [down] * (_MAX_ATTEMPTS - 1) + [lost]
    with pytest.raises(ServiceRequestError):
        await store.add_many(entries)
    fake.fail_next = []
    totals = await store.add_many(entries)
    assert totals[TOTAL].usd == Decimal("1.50")
    assert totals[TOTAL].requests == 1


async def test_transient_failure_before_apply_retries() -> None:
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    fake.fail_next = [(False, ServiceRequestError("connection reset"))]
    totals = await store.add_many(_entries("issue-1", "planner", "1.50", "resp-a"))
    assert totals[TOTAL].usd == Decimal("1.50")
    assert totals[TOTAL].requests == 1


async def test_ambiguous_failure_blocks_admissions_via_gate() -> None:
    """End to end: ultimately-failed write -> gate blocks admissions."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    gate = SpendGate(store, PriceTable.load_default())
    fake.fail_next = [(False, ServiceRequestError("table down"))] * 20
    # Drive the gate's blocking wrapper the way SpendLimits does.
    with pytest.raises(ServiceRequestError):
        await gate._store.add_many(_entries("issue-1", "planner", "1.50", "resp-a"))
    assert gate.blocked_reason is not None
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission()


async def test_concurrent_admissions_near_stop_line_all_recorded() -> None:
    """Stop-line semantics: both admissions pass the pre-check at
    $189.50 (post-hoc gate, owner decision), both cross, and both
    spends are recorded -- overshoot is bounded and visible, never
    silently dropped. The next admission then refuses."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    await store.add_many(
        [SpendEntry(key=TOTAL, usd=Decimal("189.50"), requests=1, token="seed")]
    )
    gate = SpendGate(store, PriceTable.load_default())
    await gate.check_admission()  # under the line: admitted
    fake.barrier_next_submits(2)
    await asyncio.gather(
        store.add_many(_entries("issue-1", "builder", "0.40", "resp-a")),
        store.add_many(_entries("issue-2", "builder", "0.40", "resp-b")),
    )
    totals = await store.get_many([TOTAL])
    assert totals[TOTAL].usd == Decimal("190.30")
    with pytest.raises(AdmissionsBlockedError):
        await gate.check_admission()


async def test_read_failure_refuses_rather_than_reading_zero() -> None:
    class BrokenRead(FakeTable):
        async def get_entity(self, partition_key: str, row_key: str) -> TableEntity:
            raise ServiceRequestError("table unreachable")

    store = AzureTableSpendStore(BrokenRead())
    with pytest.raises(ServiceRequestError):
        await store.get_many([TOTAL])
    gate = SpendGate(store, PriceTable.load_default())
    with pytest.raises(ServiceRequestError):
        await gate.check_admission()


async def test_existing_counter_update_across_two_client_instances() -> None:
    """Second process/client updates a counter the first created:
    etag comes from TableEntity.metadata, billionths past Int32."""
    shared: dict[str, tuple[dict[str, Any], str]] = {}
    first = AzureTableSpendStore(FakeTable(shared))
    await first.add_many(
        [SpendEntry(key=TOTAL, usd=Decimal("2.50"), requests=1, token="a")]
    )
    fake2 = FakeTable(shared)
    second = AzureTableSpendStore(fake2)
    totals = await second.add_many(
        [SpendEntry(key=TOTAL, usd=Decimal("1"), requests=1, token="b")]
    )
    assert totals[TOTAL].usd == Decimal("3.50")
    # The write carried explicit Int64, not a plain int.
    update = [op for op in fake2.seen_operations[-1] if op[0].name == "UPDATE"]
    assert update
    billionths = update[0][1]["usd_billionths"]
    assert isinstance(billionths, EntityProperty)
    assert billionths.edm_type == EdmType.INT64
    assert billionths.value == 3_500_000_000


async def test_counter_read_back_unwraps_int64_entity_property() -> None:
    """Dec 15, 2026 live stall: Edm.Int64 reads back as
    EntityProperty, and int() on it killed the build stage after a
    successful planner call. Write, then read through a fresh store
    (the live second-accrual path), tokens past Int32 included."""
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    await store.add_many([
        SpendEntry(key=TOTAL, usd=Decimal("0.050744"), tokens=3_000_000_000,
                   requests=1, token="tok-a")
    ])
    fresh = AzureTableSpendStore(fake)
    totals = await fresh.add_many([
        SpendEntry(key=TOTAL, usd=Decimal("0.050744"), tokens=10,
                   requests=1, token="tok-b")
    ])
    assert totals[TOTAL].usd == Decimal("0.101488")
    assert totals[TOTAL].tokens == 3_000_000_010
    assert totals[TOTAL].requests == 2
    read = await fresh.get_many([TOTAL])
    assert read[TOTAL] == totals[TOTAL]


# -- unresolved-request flag (issue #4) ------------------------------------
#
# A "new process" below is a new FakeTable client + stores + gate on
# the same shared entity dict: everything in-memory is discarded,
# only the table survives, exactly like a dead task job.

SharedTable = dict[str, tuple[dict[str, Any], str]]
# $0.20 per call: 100k input @ $2/M, no output.
_FLAG_USAGE = RequestUsage(input_tokens=100_000, output_tokens=0)


def _durable_gate(
    shared: SharedTable,
    *,
    ledger: InMemorySpendLedger | None = None,
    unresolved: UnresolvedRequestStore | None = None,
    # Relative, never a fixed date: a hard-coded deadline is a time
    # bomb that starts refusing admissions when the calendar passes
    # it (2026-12-26 fixture hung CI suite-wide that midnight UTC).
    deadline: datetime | None = datetime.now(UTC) + timedelta(days=1),
) -> tuple[SpendGate, FakeTable]:
    fake = FakeTable(shared)
    gate = SpendGate(
        AzureTableSpendStore(fake),
        PriceTable.load_default(),
        ledger=ledger,
        unresolved=(
            unresolved
            if unresolved is not None
            else AzureTableUnresolvedRequestStore(fake)
        ),
        deadline=deadline,
    )
    return gate, fake


def _flag_agent(
    gate: SpendGate,
    model: Callable[[list[ModelMessage], AgentInfo], Any],
) -> Agent[AdmissionDeps, str]:
    return Agent(
        FunctionModel(model, model_name="gpt-6.2-sol"),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )


def _ok_model(calls: list[str], label: str = "ok") -> Any:
    async def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(label)
        return ModelResponse(
            parts=[TextPart("ok")], usage=_FLAG_USAGE, model_name="gpt-6.2-sol"
        )

    return model


async def test_flag_marked_before_call_and_cleared_after_accrual() -> None:
    shared: SharedTable = {}
    gate, fake = _durable_gate(shared)
    seen: list[Any] = []

    async def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # The flag must already be durable while the request runs.
        seen.append(fake.entities["current"][0]["admission_id"])
        return ModelResponse(
            parts=[TextPart("ok")], usage=_FLAG_USAGE, model_name="gpt-6.2-sol"
        )

    await _flag_agent(gate, model).run(
        "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
    )
    assert seen == ["issue-1"]
    flag = AzureTableUnresolvedRequestStore(FakeTable(shared))
    assert await flag.current() is None  # cleared on reconciled accrual
    await gate.check_admission()
    totals = await AzureTableSpendStore(FakeTable(shared)).get_many([TOTAL])
    assert totals[TOTAL].usd == Decimal("0.2")


async def test_death_before_accrual_blocks_new_process_gate() -> None:
    """Request issued, process dies before accrual: flag stands."""
    shared: SharedTable = {}
    gate, _fake = _durable_gate(shared)

    async def dying(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("process died mid-request")

    with pytest.raises(Exception):
        await _flag_agent(gate, dying).run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
        )

    # New process: fresh gate, no in-memory block, still refused.
    gate2, _fake2 = _durable_gate(shared)
    assert gate2.blocked_reason is None
    with pytest.raises(AdmissionsBlockedError, match="unresolved.*issue-1"):
        await gate2.check_admission()
    calls: list[str] = []
    with pytest.raises(AdmissionsBlockedError):
        await _flag_agent(gate2, _ok_model(calls)).run(
            "x", deps=AdmissionDeps(admission_id="issue-2", role=Role.PLANNER)
        )
    assert calls == []  # refused before the model was invoked

    # Operator reconciliation: prove the accounting, clear by hand.
    flag = AzureTableUnresolvedRequestStore(FakeTable(shared))
    current = await flag.current()
    assert current is not None and current.admission_id == "issue-1"
    assert await flag.clear(current.request_id)
    await gate2.check_admission()


async def test_death_after_counter_commit_blocks_new_process_gate() -> None:
    """Counters commit, ledger write fails: flag stands (issue #4)."""

    class FailingLedger(InMemorySpendLedger):
        async def append(self, spend: SpendEvent) -> None:
            raise ConnectionError("ledger table write failed")

    shared: SharedTable = {}
    gate, _fake = _durable_gate(shared, ledger=FailingLedger())
    calls: list[str] = []
    with pytest.raises(Exception):
        await _flag_agent(gate, _ok_model(calls)).run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
        )
    assert calls == ["ok"]
    # The counter accrual did commit before the ledger failed.
    totals = await AzureTableSpendStore(FakeTable(shared)).get_many([TOTAL])
    assert totals[TOTAL].usd == Decimal("0.2")

    gate2, _fake2 = _durable_gate(shared)
    with pytest.raises(AdmissionsBlockedError, match="unresolved"):
        await gate2.check_admission()


async def test_missing_usage_estimates_and_clears_flag_for_new_process() -> None:
    # Dec 20, 2026: missing usage on a priced deployment charges a
    # labeled estimate and keeps the work; the flag clears and a
    # fresh process admits normally.
    shared: SharedTable = {}
    gate, _fake = _durable_gate(shared)

    async def no_usage(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(unmeasured_requests=1),
            model_name="gpt-6.2-sol",
        )

    result = await _flag_agent(gate, no_usage).run(
        "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
    )
    assert result.output == "ok"
    assert gate.blocked_reason is None
    events = await gate.ledger.events()
    assert len(events) == 1
    assert events[0].estimated is True
    gate2, _fake2 = _durable_gate(shared)
    await gate2.check_admission()


@pytest.mark.parametrize(
    ("commit_first", "fail_recovery"),
    [(False, False), (True, False), (False, True)],
    ids=["before-commit", "commit-then-error", "recovery-failure"],
)
async def test_mark_failure_refuses_before_model_invoked(
    commit_first: bool, fail_recovery: bool, caplog: pytest.LogCaptureFixture
) -> None:
    mark_error = ServiceRequestError("table write interrupted")

    class FailingCreate(FakeTable):
        fail_next_create = True
        committed: tuple[dict[str, Any], str] | None = None

        async def create_entity(self, entity: dict[str, Any]) -> dict[str, Any]:
            if self.fail_next_create:
                self.fail_next_create = False
                if commit_first:
                    await super().create_entity(entity)
                    props, etag = self.entities[entity["RowKey"]]
                    self.committed = (props.copy(), etag)
                raise mark_error
            if fail_recovery:
                raise ServiceRequestError("recovery write interrupted")
            return await super().create_entity(entity)

    fake = FailingCreate()
    gate = SpendGate(
        AzureTableSpendStore(fake),
        PriceTable.load_default(),
        unresolved=AzureTableUnresolvedRequestStore(fake),
        deadline=None,
    )
    calls: list[str] = []
    agent = _flag_agent(gate, _ok_model(calls))
    await gate.check_admission()
    with pytest.raises(AdmissionsBlockedError, match="refusing to issue") as refused:
        await agent.run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
        )
    assert refused.value.__cause__ is mark_error
    assert calls == []

    later = AdmissionDeps(admission_id="issue-2", role=Role.PLANNER)
    shared = fake.entities
    if not fail_recovery:
        durable_block = "admissions blocked: unresolved model request .*issue-1"
        admission_gate, _ = _durable_gate(shared, deadline=None)
        with pytest.raises(AdmissionsBlockedError, match=durable_block):
            await admission_gate.check_admission()
        # Model entry on an untouched gate must refuse without an admission check.
        request_gate, _ = _durable_gate(shared, deadline=None)
        with pytest.raises(AdmissionsBlockedError, match=durable_block):
            await _flag_agent(request_gate, _ok_model(calls)).run("x", deps=later)

    blocked = "admissions blocked: .*mark failed"
    with pytest.raises(AdmissionsBlockedError, match=blocked):
        await gate.check_admission()
    with pytest.raises(AdmissionsBlockedError, match=blocked):
        await agent.run("x", deps=later)
    assert calls == []

    if fail_recovery:
        assert not shared
        assert "could not confirm shared accounting block" in caplog.text
        return

    if commit_first:
        assert shared["current"] == fake.committed  # Properties and etag unchanged.
    flag = AzureTableUnresolvedRequestStore(FakeTable(shared))
    current = await flag.current()
    assert current is not None and current.admission_id == "issue-1"
    assert await flag.clear(current.request_id)
    reconciled_gate, _ = _durable_gate(shared, deadline=None)
    await reconciled_gate.check_admission()


async def test_existing_flag_refuses_admission_and_request() -> None:
    shared: SharedTable = {}
    flag = AzureTableUnresolvedRequestStore(FakeTable(shared))
    assert await flag.mark(
        UnresolvedRequest(
            request_id="other-request",
            admission_id="issue-9",
            role="builder",
            created_at=datetime.now(UTC),
        )
    )
    gate, _fake = _durable_gate(shared)
    with pytest.raises(AdmissionsBlockedError, match="issue-9"):
        await gate.check_admission()
    calls: list[str] = []
    with pytest.raises(AdmissionsBlockedError, match="issue-9"):
        await _flag_agent(gate, _ok_model(calls)).run(
            "x", deps=AdmissionDeps(admission_id="issue-2", role=Role.PLANNER)
        )
    assert calls == []


async def test_clear_failure_preserves_response_but_blocks() -> None:
    class FailingClearStore(AzureTableUnresolvedRequestStore):
        async def clear(self, request_id: str) -> bool:
            raise ConnectionError("table down")

    shared: SharedTable = {}
    _gate, fake = _durable_gate(shared)
    gate = SpendGate(
        AzureTableSpendStore(fake),
        PriceTable.load_default(),
        unresolved=FailingClearStore(fake),
    )
    calls: list[str] = []
    result = await _flag_agent(gate, _ok_model(calls)).run(
        "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
    )
    assert result.output == "ok"  # reconciled response is not thrown away
    assert gate.blocked_reason is not None
    assert "clear failed" in gate.blocked_reason
    gate2, _fake2 = _durable_gate(shared)
    with pytest.raises(AdmissionsBlockedError, match="unresolved"):
        await gate2.check_admission()


async def test_concurrent_request_refused_while_one_unresolved() -> None:
    shared: SharedTable = {}
    gate, _fake = _durable_gate(shared)
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def slow(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append("slow")
        started.set()
        await release.wait()
        return ModelResponse(
            parts=[TextPart("ok")], usage=_FLAG_USAGE, model_name="gpt-6.2-sol"
        )

    task = asyncio.create_task(
        _flag_agent(gate, slow).run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.BUILDER)
        )
    )
    await started.wait()
    with pytest.raises(AdmissionsBlockedError, match="unresolved"):
        await _flag_agent(gate, _ok_model(calls, "fast")).run(
            "x", deps=AdmissionDeps(admission_id="issue-2", role=Role.PLANNER)
        )
    assert calls == ["slow"]  # second request never issued
    release.set()
    await task
    # Flag cleared with the first request's accrual: retry succeeds.
    await _flag_agent(gate, _ok_model(calls, "fast")).run(
        "x", deps=AdmissionDeps(admission_id="issue-2", role=Role.PLANNER)
    )
    assert calls == ["slow", "fast"]


async def test_flag_clear_only_clears_own_request() -> None:
    for flag in (
        AzureTableUnresolvedRequestStore(FakeTable()),
        InMemoryUnresolvedRequestStore(),
    ):
        mine = UnresolvedRequest(
            request_id="mine",
            admission_id="issue-1",
            role="planner",
            created_at=datetime.now(UTC),
        )
        other = UnresolvedRequest(
            request_id="other",
            admission_id="issue-2",
            role="builder",
            created_at=datetime.now(UTC),
        )
        assert await flag.mark(mine)
        assert not await flag.mark(other)  # create-or-conflict
        assert not await flag.clear("other")  # never unblock a successor
        current = await flag.current()
        assert current is not None and current.request_id == "mine"
        assert await flag.clear("mine")
        assert await flag.current() is None
        assert await flag.clear("mine")  # already gone is cleared


async def test_deadline_refuses_billable_request_before_marking() -> None:
    shared: SharedTable = {}
    gate, _fake = _durable_gate(
        shared, deadline=datetime.now(UTC) - timedelta(seconds=1)
    )
    calls: list[str] = []
    with pytest.raises(AdmissionsBlockedError, match="deadline"):
        await _flag_agent(gate, _ok_model(calls)).run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
        )
    assert calls == []
    flag = AzureTableUnresolvedRequestStore(FakeTable(shared))
    assert await flag.current() is None


async def test_budget_refusal_clears_flag_request_never_issued() -> None:
    """SpendLimitExceeded is a pre-issuance refusal, not uncertainty:
    the flag clears or every routine $3/$190 cap hit would block
    the crew until manual reconciliation."""
    shared: SharedTable = {}
    gate, fake = _durable_gate(shared)
    await AzureTableSpendStore(fake).add_many(
        [SpendEntry(key=TOTAL, usd=Decimal("190"), requests=1, token="seed")]
    )
    calls: list[str] = []
    with pytest.raises(SpendLimitExceeded):
        await _flag_agent(gate, _ok_model(calls)).run(
            "x", deps=AdmissionDeps(admission_id="issue-1", role=Role.PLANNER)
        )
    assert calls == []
    flag = AzureTableUnresolvedRequestStore(FakeTable(shared))
    assert await flag.current() is None
