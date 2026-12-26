"""Spend counter storage: BatchSpendStore implementations.

Phase 0 uses the harness in-memory store. Phase 1's Azure Table store
is written here but not deployed or live-tested; owner runs deploy.sh.

Table design: one table, one PartitionKey
for counters + dedup markers, so one Entity Group Transaction applies
a response atomically. Counters are integer billionths of a dollar.
No native TTL: expires_at + opportunistic sweep; total-window
counters (ttl None) never expire.

Concurrency (spike #4, tests/test_table_store.py): updates carry
If-Match etags via operation kwargs -- the SDK sends no condition
for an "etag" key inside the entity dict, so that form is an
unconditional overwrite and loses concurrent increments. Transaction
failures arrive as TableTransactionError with an error_code, never
as ResourceExistsError/ResourceModifiedError. Conflicts re-read and
recompute, bounded, then raise. An already-exists conflict is a
replay only for entries whose dedup marker is present; a counter
CREATE losing a first-write race has no marker and must retry, or
its spend is silently dropped. Transport failures retry only when
every entry carries a dedup token, which makes a retry after an
ambiguous (applied-but-unacknowledged) write safe: the marker
proves the spend landed exactly once.

The unresolved-request flag (issue #4) also lives here: one row,
own partition, created before a billable model request is issued
and deleted only after its accrual and ledger record reconcile,
except explicit rate-limit rejections, which clear with an audit row.
Process death anywhere between leaves the row, so the next
admission sees a blocked state rather than an undercount. The row
carries no ``expires_at``: the sweep must never clear it. Creating
the row is the atomic claim -- a second billable request while one
is unresolved conflicts and refuses, which also serializes model
calls crew-wide until admission serialization lands separately.
"""

import asyncio
import hashlib
import random
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from azure.core import MatchConditions
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.data.tables import (
    EdmType,
    EntityProperty,
    TableEntity,
    TableErrorCode,
    TableTransactionError,
)
from pydantic_ai_harness.spend_limits import (
    BatchSpendStore,
    InMemorySpendStore,
    SpendEntry,
    Spent,
)

__all__ = [
    "AzureTableSpendStore",
    "AzureTableUnresolvedRequestStore",
    "BatchSpendStore",
    "InMemorySpendStore",
    "InMemoryUnresolvedRequestStore",
    "SpendEntry",
    "Spent",
    "UnresolvedRequest",
    "UnresolvedRequestStore",
    "unresolved_clear_audit_row",
]

PARTITION_KEY = "spend"
UNRESOLVED_PARTITION_KEY = "spend-unresolved"
_UNRESOLVED_ROW_KEY = "current"
_NANOS = Decimal(10) ** 9
_DEDUP_RETAIN = timedelta(hours=1)
_MAX_ATTEMPTS = 8

# 412: a concurrent writer moved a counter between our read and submit.
_CONFLICT_CODES = frozenset({
    TableErrorCode.UPDATE_CONDITION_NOT_SATISFIED,
    TableErrorCode.CONDITION_NOT_MET,
})
# 409: marker replay, or a counter CREATE losing a first-write race.
_EXISTS_CODES = frozenset({
    TableErrorCode.ENTITY_ALREADY_EXISTS,
    TableErrorCode.RESOURCE_ALREADY_EXISTS,
})
# Transient service-side failures; the transaction did not commit
# (or, for InternalError, may have -- dedup markers make retry safe
# only for tokened entries, checked by the caller).
_TRANSIENT_CODES = frozenset({
    TableErrorCode.SERVER_BUSY,
    TableErrorCode.OPERATION_TIMED_OUT,
    TableErrorCode.INTERNAL_ERROR,
})


def entity_int(value: Any) -> int:
    """Int from a Table entity value, live SDK shape.

    Edm.Int64 deserializes as EntityProperty(value, EdmType.INT64),
    never a plain int (azure.data.tables._deserialize
    _from_entity_int64); int() on it raises TypeError -- the Dec 15,
    2026 live stall reading back the spend counter. Edm.Int32
    deserializes as plain int. Accept both. Agent-crew's TableLedger
    never hit this: it stores JSON payload strings only, no typed
    numeric properties (crew/ledger.py _serialize/_decode).
    """
    if isinstance(value, EntityProperty):
        return int(value.value)
    return int(value)


def _row_key(key: str) -> str:
    # Store keys contain '|' and scope text; hash to a Table-safe RowKey.
    return "counter-" + hashlib.sha256(key.encode()).hexdigest()


def _marker_key(key: str, token: str) -> str:
    return "marker-" + hashlib.sha256(f"{key}\x00{token}".encode()).hexdigest()


class TableClientLike(Protocol):
    """The slice of azure.data.tables.aio.TableClient this store uses."""

    async def get_entity(self, partition_key: str, row_key: str) -> TableEntity: ...
    async def create_entity(self, entity: dict[str, Any]) -> Any: ...
    async def submit_transaction(self, operations: list[Any]) -> list[Any]: ...
    # SDK: query_entities is a plain def returning AsyncItemPaged;
    # list_entities takes no filter at all (kwargs-only).
    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any] | None = None
    ) -> Any: ...
    async def delete_entity(
        self, partition_key: str, row_key: str, **kwargs: Any
    ) -> None: ...


@dataclass(frozen=True, kw_only=True)
class UnresolvedRequest:
    """Accounting flag for a model request that is not yet reconciled.

    The flag can stand even if the request was refused before issuance.
    """

    request_id: str
    admission_id: str
    role: str
    created_at: datetime


def unresolved_clear_audit_row(
    flag: UnresolvedRequest, note: str
) -> dict[str, Any]:
    """Build the established audit row for clearing this exact flag."""
    note = note.strip()
    if not note:
        raise ValueError("clear audit note must be non-empty")
    return {
        "PartitionKey": UNRESOLVED_PARTITION_KEY,
        "RowKey": (
            f"clear-{datetime.now(UTC).isoformat()}-{uuid.uuid4().hex[:8]}"
        ),
        "request_id": flag.request_id,
        "admission_id": flag.admission_id,
        "role": flag.role,
        "flag_since": flag.created_at,
        "note": note,
    }


class UnresolvedRequestStore(Protocol):
    """The single durable unresolved-request flag (issue #4).

    ``mark`` is create-or-conflict: False means a request is already
    unresolved and the caller must not issue another. After an ambiguous
    write error, ``mark`` can be used again to leave a block without
    overwriting any standing flag. ``clear`` deletes only the caller's
    own flag (request_id match), so a late clear can never unblock a
    successor's request; False means the flag present is not the caller's.
    ``clear_with_audit`` atomically clears the caller's flag and records
    the existing operator audit row.
    """

    async def mark(self, request: UnresolvedRequest) -> bool: ...

    async def current(self) -> UnresolvedRequest | None: ...

    async def clear(self, request_id: str) -> bool: ...

    async def clear_with_audit(
        self, request_id: str, audit: Mapping[str, Any]
    ) -> bool: ...


class InMemoryUnresolvedRequestStore:
    """Local/test flag. The Table store is the durable one."""

    def __init__(self) -> None:
        self._current: UnresolvedRequest | None = None
        self.audit_rows: list[dict[str, Any]] = []

    async def mark(self, request: UnresolvedRequest) -> bool:
        if self._current is not None:
            return False
        self._current = request
        return True

    async def current(self) -> UnresolvedRequest | None:
        return self._current

    async def clear(self, request_id: str) -> bool:
        if self._current is None:
            return True
        if self._current.request_id != request_id:
            return False
        self._current = None
        return True

    async def clear_with_audit(
        self, request_id: str, audit: Mapping[str, Any]
    ) -> bool:
        if audit.get("PartitionKey") != UNRESOLVED_PARTITION_KEY:
            raise ValueError(
                "audit row must be in the unresolved partition "
                f"{UNRESOLVED_PARTITION_KEY!r} for an atomic clear"
            )
        if self._current is None or self._current.request_id != request_id:
            return False
        self.audit_rows.append(dict(audit))
        self._current = None
        return True


class AzureTableUnresolvedRequestStore:
    """Unresolved-request flag in Azure Table storage. Not live-tested.

    Same table as the spend counters, own partition, one row:
    ``spend-unresolved`` / ``current``. An operator reconciling a
    stuck flag reads that row (admission, role, since); nothing in
    code clears another request's flag.
    """

    def __init__(self, client: TableClientLike) -> None:
        self._client = client

    async def mark(self, request: UnresolvedRequest) -> bool:
        try:
            await self._client.create_entity(
                {
                    "PartitionKey": UNRESOLVED_PARTITION_KEY,
                    "RowKey": _UNRESOLVED_ROW_KEY,
                    "request_id": request.request_id,
                    "admission_id": request.admission_id,
                    "role": request.role,
                    "created_at": request.created_at,
                }
            )
        except ResourceExistsError:
            return False
        return True

    async def _read(self) -> tuple[UnresolvedRequest, str | None] | None:
        try:
            entity = await self._client.get_entity(
                UNRESOLVED_PARTITION_KEY, _UNRESOLVED_ROW_KEY
            )
        except ResourceNotFoundError:
            return None
        created_at = entity["created_at"]
        request = UnresolvedRequest(
            request_id=str(entity["request_id"]),
            admission_id=str(entity["admission_id"]),
            role=str(entity["role"]),
            created_at=(
                created_at
                if isinstance(created_at, datetime)
                else datetime.fromisoformat(str(created_at))
            ),
        )
        etag = entity.metadata.get("etag")
        return request, str(etag) if etag is not None else None

    async def current(self) -> UnresolvedRequest | None:
        read = await self._read()
        return read[0] if read is not None else None

    async def clear(self, request_id: str) -> bool:
        read = await self._read()
        if read is None:
            return True  # already gone; nothing left blocking
        request, etag = read
        if request.request_id != request_id or etag is None:
            # Not ours, or no etag to guard the delete with: never
            # blind-delete a flag that may be a successor's.
            return False
        try:
            await self._client.delete_entity(
                UNRESOLVED_PARTITION_KEY,
                _UNRESOLVED_ROW_KEY,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except ResourceModifiedError:
            return False
        return True

    async def clear_with_audit(
        self, request_id: str, audit: Mapping[str, Any]
    ) -> bool:
        """Clear + audit row in one Table transaction (#87).

        The audit entity must live in the unresolved partition
        (Entity Group Transactions are single-partition): create
        audit + ETag-guarded delete of the flag commit together or
        not at all, so a crash/Table failure can never leave the
        flag cleared with no audit evidence. False means the flag
        present is not ``request_id`` (or moved under us); other
        Table failures raise -- the transaction applied both
        writes or neither; after an ambiguous failure, the caller
        must re-read the flag and audit row before reconciliation.
        """
        from azure.data.tables import TransactionOperation

        if audit.get("PartitionKey") != UNRESOLVED_PARTITION_KEY:
            raise ValueError(
                "audit row must be in the unresolved partition "
                f"{UNRESOLVED_PARTITION_KEY!r} for an atomic clear"
            )
        read = await self._read()
        if read is None:
            return False
        request, etag = read
        if request.request_id != request_id or etag is None:
            return False
        try:
            await self._client.submit_transaction(
                [
                    (TransactionOperation.CREATE, dict(audit)),
                    (
                        TransactionOperation.DELETE,
                        {
                            "PartitionKey": UNRESOLVED_PARTITION_KEY,
                            "RowKey": _UNRESOLVED_ROW_KEY,
                        },
                        {
                            "etag": etag,
                            "match_condition": MatchConditions.IfNotModified,
                        },
                    ),
                ]
            )
        except TableTransactionError as exc:
            code = getattr(exc, "error_code", None)
            if code in _CONFLICT_CODES or code in _EXISTS_CODES:
                return False
            raise
        return True


# Agent-crew crew/ledger.py:208 _IO, proven live: every Table call
# bounded at 4s, SDK retries off (callers own conflict/ambiguous
# retry; an SDK retry inside submit_transaction would re-apply an
# EGT whose first attempt may have landed). Varsity constructed
# clients with SDK defaults -- minutes of hidden retry per call.
_TABLE_IO: dict[str, Any] = {
    "timeout": 4,
    "connection_timeout": 4,
    "read_timeout": 4,
    "retry_total": 0,
}


def table_client_from_url(table_url: str) -> Any:
    """The one TableClient construction (old crew table_client shape).

    Credential stays DefaultAzureCredential: varsity identities are
    user-assigned with AZURE_CLIENT_ID wired in bicep (live-proven
    Dec 15), where agent-crew's ManagedIdentityCredential matched
    its system-assigned identity (crew/ledger.py:234).
    """
    from azure.data.tables.aio import TableClient
    from azure.identity.aio import DefaultAzureCredential

    credential: Any = DefaultAzureCredential(
        connection_timeout=4, read_timeout=4, retry_total=0
    )
    return TableClient.from_table_url(
        table_url, credential=credential, **_TABLE_IO
    )


class AzureTableSpendStore:
    """BatchSpendStore over Azure Table storage.

    Live-proven Dec 15, 2026 except counter read-back, which died
    on EntityProperty (see entity_int); fixed with regression test.
    """

    def __init__(self, client: TableClientLike) -> None:
        self._client = client

    @classmethod
    def from_table_url(cls, table_url: str) -> "AzureTableSpendStore":
        return cls(cast(TableClientLike, table_client_from_url(table_url)))

    async def _read(self, key: str) -> tuple[Spent, str | None]:
        try:
            entity = await self._client.get_entity(PARTITION_KEY, _row_key(key))
        except ResourceNotFoundError:
            return Spent(), None
        spent = Spent(
            usd=Decimal(entity_int(entity["usd_billionths"])) / _NANOS,
            tokens=entity_int(entity["tokens"]),
            requests=entity_int(entity["requests"]),
            unpriced_requests=entity_int(entity["unpriced"]),
        )
        # SDK TableEntity carries etag in .metadata, never as a key.
        etag = entity.metadata.get("etag")
        return spent, str(etag) if etag is not None else None

    async def get_many(self, keys: Sequence[str]) -> Mapping[str, Spent]:
        results = await asyncio.gather(*(self._read(key) for key in keys))
        return {key: spent for key, (spent, _etag) in zip(keys, results, strict=True)}

    async def _marker_exists(self, entry: SpendEntry) -> bool:
        if entry.token is None:
            return False
        try:
            await self._client.get_entity(
                PARTITION_KEY, _marker_key(entry.key, entry.token)
            )
        except ResourceNotFoundError:
            return False
        return True

    async def _build_operations(
        self, pending: Sequence[SpendEntry]
    ) -> tuple[list[Any], dict[str, Spent]]:
        """Read counters and build one EGT applying every pending entry.

        Entries sharing a key aggregate into one counter operation
        (the BatchSpendStore contract); each distinct (key, token)
        still gets its own dedup marker.
        """
        from azure.data.tables import TransactionOperation, UpdateMode

        now = datetime.now(UTC)
        by_key: dict[str, list[SpendEntry]] = {}
        for entry in pending:
            by_key.setdefault(entry.key, []).append(entry)

        operations: list[Any] = []
        totals: dict[str, Spent] = {}
        for key, key_entries in by_key.items():
            current, etag = await self._read(key)
            new = Spent(
                usd=current.usd + sum((e.usd for e in key_entries), Decimal(0)),
                tokens=current.tokens + sum(e.tokens for e in key_entries),
                requests=current.requests + sum(e.requests for e in key_entries),
                unpriced_requests=current.unpriced_requests
                + sum(e.unpriced for e in key_entries),
            )
            totals[key] = new
            entity: dict[str, Any] = {
                "PartitionKey": PARTITION_KEY,
                "RowKey": _row_key(key),
                "store_key": key,
                # Plain int serializes Edm.Int32 and raises >= 2^31
                # ($2.147... in billionths); explicit Int64 required.
                "usd_billionths": EntityProperty(
                    int((new.usd * _NANOS).to_integral_value()), EdmType.INT64
                ),
                # Int64 like usd_billionths: cumulative tokens pass
                # 2^31 in normal crew life; plain int would raise.
                "tokens": EntityProperty(new.tokens, EdmType.INT64),
                "requests": EntityProperty(new.requests, EdmType.INT64),
                "unpriced": EntityProperty(new.unpriced_requests, EdmType.INT64),
            }
            ttl = key_entries[-1].ttl
            if ttl is not None:
                entity["expires_at"] = now + ttl
            if etag is None:
                operations.append((TransactionOperation.CREATE, entity))
            else:
                operations.append((
                    TransactionOperation.UPDATE,
                    entity,
                    {
                        "mode": UpdateMode.REPLACE,
                        "etag": etag,
                        "match_condition": MatchConditions.IfNotModified,
                    },
                ))
            for entry in key_entries:
                if entry.token is not None:
                    operations.append((
                        TransactionOperation.CREATE,
                        {
                            "PartitionKey": PARTITION_KEY,
                            "RowKey": _marker_key(entry.key, entry.token),
                            "expires_at": now + _DEDUP_RETAIN,
                        },
                    ))
        return operations, totals

    async def add_many(self, entries: Sequence[SpendEntry]) -> Mapping[str, Spent]:
        # Same (key, token) twice in one batch is a replay of itself.
        seen: set[tuple[str, str]] = set()
        pending: list[SpendEntry] = []
        for entry in entries:
            if entry.token is not None:
                marker = (entry.key, entry.token)
                if marker in seen:
                    continue
                seen.add(marker)
            pending.append(entry)
        if not pending:
            return {}
        all_keys = list(dict.fromkeys(entry.key for entry in pending))

        last_error: Exception | None = None
        for attempt in range(_MAX_ATTEMPTS):
            operations, totals = await self._build_operations(pending)
            try:
                await self._client.submit_transaction(operations)
            except TableTransactionError as exc:
                # SDK sets error_code in _decode_error; not in its stubs.
                code = getattr(exc, "error_code", None)
                if code in _EXISTS_CODES:
                    # Replay only where the marker proves prior
                    # application; unmarked entries (first-write
                    # race) stay pending and retry.
                    marked = await asyncio.gather(
                        *(self._marker_exists(entry) for entry in pending)
                    )
                    pending = [
                        entry
                        for entry, exists in zip(pending, marked, strict=True)
                        if not exists
                    ]
                    if not pending:
                        return await self.get_many(all_keys)
                    last_error = exc
                elif code in _CONFLICT_CODES or (
                    code in _TRANSIENT_CODES
                    and all(entry.token is not None for entry in pending)
                ):
                    last_error = exc
                else:
                    raise
            except (ServiceRequestError, ServiceResponseError) as exc:
                # Ambiguous: the write may have landed. Retry is
                # safe only with dedup tokens on every entry; the
                # marker check on the next conflict proves it.
                if not all(entry.token is not None for entry in pending):
                    raise
                last_error = exc
            else:
                if len(totals) < len(all_keys):
                    # Some keys were already applied (partial replay);
                    # report their current totals alongside the new.
                    applied = await self.get_many(
                        [key for key in all_keys if key not in totals]
                    )
                    totals = {**applied, **totals}
                return totals
            if attempt + 1 < _MAX_ATTEMPTS:
                # Jittered backoff desyncs concurrent writers.
                await asyncio.sleep(random.uniform(0, min(0.05 * 2**attempt, 0.5)))
        assert last_error is not None  # loop only falls through on error
        raise last_error

    async def sweep_expired(self) -> int:
        """Delete entities past expires_at. Total-window rows have none."""
        deleted = 0
        # Parameterized: SDK serializes datetime parameters as
        # datetime'...Z' (_serialize._parameter_filter_substitution);
        # a hand-built isoformat literal carries +00:00, not the
        # OData shape the service accepts.
        async for entity in self._client.query_entities(
            "expires_at lt @now", parameters={"now": datetime.now(UTC)}
        ):
            await self._client.delete_entity(PARTITION_KEY, str(entity["RowKey"]))
            deleted += 1
        return deleted
