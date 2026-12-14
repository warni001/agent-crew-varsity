"""Spend counter storage: BatchSpendStore implementations.

Phase 0 uses the harness in-memory store. Phase 1's Azure Table store
is written here but not deployed or live-tested; owner runs deploy.sh.

Table design (FEATURE-MAP.md section 3): one table, one PartitionKey
for counters + dedup markers, so one Entity Group Transaction applies
a response atomically. ETag If-Match with tenacity retry on conflict;
marker-insert conflict means replay. Counters are integer billionths
of a dollar. No native TTL: expires_at + opportunistic sweep;
total-window counters (ttl None) never expire.
"""

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
from pydantic_ai_harness.spend_limits import BatchSpendStore, InMemorySpendStore, SpendEntry, Spent
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

__all__ = ["AzureTableSpendStore", "BatchSpendStore", "InMemorySpendStore", "SpendEntry", "Spent"]

PARTITION_KEY = "spend"
_NANOS = Decimal(10) ** 9
_DEDUP_RETAIN = timedelta(hours=1)


def _row_key(key: str) -> str:
    # Store keys contain '|' and scope text; hash to a Table-safe RowKey.
    return "counter-" + hashlib.sha256(key.encode()).hexdigest()


def _marker_key(key: str, token: str) -> str:
    return "marker-" + hashlib.sha256(f"{key}\x00{token}".encode()).hexdigest()


class TableClientLike(Protocol):
    """The slice of azure.data.tables.aio.TableClient this store uses."""

    async def get_entity(self, partition_key: str, row_key: str) -> dict[str, Any]: ...
    async def submit_transaction(self, operations: list[Any]) -> list[Any]: ...
    async def list_entities(self, query_filter: str) -> Any: ...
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
        from azure.core.exceptions import ResourceNotFoundError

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
        etag = entity.get("etag")
        return spent, str(etag) if etag is not None else None

    async def get_many(self, keys: Sequence[str]) -> Mapping[str, Spent]:
        results = await asyncio.gather(*(self._read(key) for key in keys))
        return {key: spent for key, (spent, _etag) in zip(keys, results, strict=True)}

    @retry(
        retry=retry_if_exception_type(ResourceModifiedError),
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=0.05, max=1.0),
        reraise=True,
    )
    async def add_many(self, entries: Sequence[SpendEntry]) -> Mapping[str, Spent]:
        from azure.data.tables import TransactionOperation, UpdateMode

        now = datetime.now(UTC)
        operations: list[Any] = []
        totals: dict[str, Spent] = {}
        for entry in entries:
            current, etag = await self._read(entry.key)
            new = Spent(
                usd=current.usd + entry.usd,
                tokens=current.tokens + entry.tokens,
                requests=current.requests + entry.requests,
                unpriced_requests=current.unpriced_requests + entry.unpriced,
            )
            totals[entry.key] = new
            entity: dict[str, Any] = {
                "PartitionKey": PARTITION_KEY,
                "RowKey": _row_key(entry.key),
                "store_key": entry.key,
                "usd_billionths": int((new.usd * _NANOS).to_integral_value()),
                "tokens": new.tokens,
                "requests": new.requests,
                "unpriced": new.unpriced_requests,
            }
            if entry.ttl is not None:
                entity["expires_at"] = now + entry.ttl
            if etag is None:
                operations.append((TransactionOperation.CREATE, entity))
            else:
                entity["etag"] = etag
                operations.append(
                    (TransactionOperation.UPDATE, entity, {"mode": UpdateMode.REPLACE})
                )
            if entry.token is not None:
                operations.append(
                    (
                        TransactionOperation.CREATE,
                        {
                            "PartitionKey": PARTITION_KEY,
                            "RowKey": _marker_key(entry.key, entry.token),
                            "expires_at": now + _DEDUP_RETAIN,
                        },
                    )
                )
        try:
            await self._client.submit_transaction(operations)
        except ResourceExistsError:
            # Marker (or counter) already exists: replay, or a concurrent
            # first write. Return current totals without adding again.
            return await self.get_many([entry.key for entry in entries])
        return totals

    async def sweep_expired(self) -> int:
        """Delete entities past expires_at. Total-window rows have none."""
        now = datetime.now(UTC).isoformat()
        deleted = 0
        async for entity in await self._client.list_entities(f"expires_at lt datetime'{now}'"):
            await self._client.delete_entity(PARTITION_KEY, str(entity["RowKey"]))
            deleted += 1
        return deleted
