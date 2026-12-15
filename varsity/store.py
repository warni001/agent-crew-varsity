"""Spend counter storage: BatchSpendStore implementations.

Phase 0 uses the harness in-memory store. Phase 1's Azure Table store
is written here but not deployed or live-tested; owner runs deploy.sh.

Table design (FEATURE-MAP.md section 3): one table, one PartitionKey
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
"""

import asyncio
import hashlib
import random
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from azure.core import MatchConditions
from azure.core.exceptions import (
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

__all__ = ["AzureTableSpendStore", "BatchSpendStore", "InMemorySpendStore", "SpendEntry", "Spent"]

PARTITION_KEY = "spend"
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


def _row_key(key: str) -> str:
    # Store keys contain '|' and scope text; hash to a Table-safe RowKey.
    return "counter-" + hashlib.sha256(key.encode()).hexdigest()


def _marker_key(key: str, token: str) -> str:
    return "marker-" + hashlib.sha256(f"{key}\x00{token}".encode()).hexdigest()


class TableClientLike(Protocol):
    """The slice of azure.data.tables.aio.TableClient this store uses."""

    async def get_entity(self, partition_key: str, row_key: str) -> TableEntity: ...
    async def submit_transaction(self, operations: list[Any]) -> list[Any]: ...
    # SDK: query_entities is a plain def returning AsyncItemPaged;
    # list_entities takes no filter at all (kwargs-only).
    def query_entities(self, query_filter: str) -> Any: ...
    async def delete_entity(self, partition_key: str, row_key: str) -> None: ...


class AzureTableSpendStore:
    """BatchSpendStore over Azure Table storage. Not live-tested."""

    def __init__(self, client: TableClientLike) -> None:
        self._client = client

    @classmethod
    def from_table_url(cls, table_url: str) -> "AzureTableSpendStore":
        from azure.data.tables.aio import TableClient
        from azure.identity.aio import DefaultAzureCredential

        # SDK typing for credential/client is narrower than runtime;
        # cast at this boundary only.
        credential: Any = DefaultAzureCredential()
        client = TableClient.from_table_url(table_url, credential=credential)
        return cls(cast(TableClientLike, client))

    async def _read(self, key: str) -> tuple[Spent, str | None]:
        try:
            entity = await self._client.get_entity(PARTITION_KEY, _row_key(key))
        except ResourceNotFoundError:
            return Spent(), None
        spent = Spent(
            usd=Decimal(int(entity["usd_billionths"])) / _NANOS,
            tokens=int(entity["tokens"]),
            requests=int(entity["requests"]),
            unpriced_requests=int(entity["unpriced"]),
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
                "tokens": new.tokens,
                "requests": new.requests,
                "unpriced": new.unpriced_requests,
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
        now = datetime.now(UTC).isoformat()
        deleted = 0
        async for entity in self._client.query_entities(
            f"expires_at lt datetime'{now}'"
        ):
            await self._client.delete_entity(PARTITION_KEY, str(entity["RowKey"]))
            deleted += 1
        return deleted
