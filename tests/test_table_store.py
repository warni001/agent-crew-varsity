"""Azure Table spend store against a faithful fake client (no Azure calls).

Spike #4 (FEATURE-MAP.md section 5): ETag retry behavior with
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
from decimal import Decimal
from typing import Any

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError, ServiceRequestError
from azure.data.tables import (
    EdmType,
    EntityProperty,
    TableEntity,
    TableErrorCode,
    TableTransactionError,
)
from pydantic_ai_harness.spend_limits import SpendEntry

from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.prices import PriceTable
from varsity.store import _MAX_ATTEMPTS, AzureTableSpendStore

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
        entity = TableEntity(props)
        entity._metadata = {"etag": etag, "timestamp": None}
        return entity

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
            else:  # pragma: no cover - store only sends CREATE/UPDATE
                raise AssertionError(f"unexpected operation {op[0]}")
            # SDK serialization: plain int is Edm.Int32.
            for value in entity.values():
                if isinstance(value, bool):
                    continue
                if isinstance(value, int) and abs(value) >= 2**31:
                    raise TypeError("int too large for Edm.Int32; use Int64")
        for op in operations:
            props = {
                key: value.value if isinstance(value, EntityProperty) else value
                for key, value in op[1].items()
                if key != "etag"
            }
            self.entities[props["RowKey"]] = (props, self._mint_etag())

    def query_entities(self, query_filter: str) -> Any:
        # SDK shape: plain def returning AsyncItemPaged.
        async def gen() -> Any:
            for props, etag in list(self.entities.values()):
                if "expires_at" in props:
                    entity = TableEntity(props)
                    entity._metadata = {"etag": etag, "timestamp": None}
                    yield entity

        return gen()

    async def delete_entity(self, partition_key: str, row_key: str) -> None:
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
