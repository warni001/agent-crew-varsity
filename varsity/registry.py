"""Model registry in storage, not code (issue #236).

The registry (deployments, catalog names, aliases) lives in one
row of the existing spend table -- control partition, key
``registry:model-prices``, same chunked-Payload + version shape as
every control journal row (varsity/control.py) -- so discovery and
price refresh write storage, never the working tree, and runtime
pricing/endpoint lookup reads storage. No registry data lives in
code (owner amendment, Dec 30, 2026): the repo seed file is
deleted, existing entries migrate by discovery into storage
once, and an empty registry fails loud on lookup until deploy
discovery populates it.

Writes are whole-table compare-and-swap on the row version/etag:
discovery and refresh go through
``update_registry``, which re-reads and re-applies the mutation on
a lost race instead of overwriting a concurrent writer.

Runtime reads go through ``CachedPriceTable``: loaded at
construction (empty when no row exists yet -- construction must
not block admission/operator paths that never price), refreshed
from storage when older than
``REGISTRY_CACHE_TTL_SECONDS``. A refresh failure raises -- pricing
from a registry known to be stale could underprice, and the gate
already depends on this table for every accrual, so storage being
down is already fatal to a run. Missing deployment still fails
loud exactly as before.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from decimal import Decimal
from dataclasses import dataclass
from typing import Any, Protocol, cast

from pydantic import PrivateAttr
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

from varsity.prices import PriceTable
from varsity.store import entity_int

_LOG = logging.getLogger(__name__)

REGISTRY_KEY = "registry:model-prices"
_PARTITION_KEY = "control"  # varsity/control.py PARTITION_KEY

#: Stated cache refresh: a running task picks up a discovered or
#: refreshed entry within this bound without a restart.
# shortcut: fixed 60s TTL, not deploy config; upgrade to config if
# an operator ever needs faster/slower propagation than a minute.
REGISTRY_CACHE_TTL_SECONDS = 60.0

_MAX_ATTEMPTS = 5


class RegistryConflictError(RuntimeError):
    """A registry CAS write lost to a concurrent writer."""


@dataclass(frozen=True)
class RegistrySnapshot:
    table: PriceTable
    version: int
    etag: str | None = None


class RegistryStore(Protocol):
    """Sync registry row store (runtime pricing is sync)."""

    def read(self) -> RegistrySnapshot | None: ...

    def create(self, table: PriceTable) -> RegistrySnapshot:
        """Create the row; RegistryConflictError if it exists."""
        ...

    def update(
        self, table: PriceTable, snapshot: RegistrySnapshot
    ) -> RegistrySnapshot:
        """CAS-replace the row; RegistryConflictError on a lost race."""
        ...


def _payload(table: PriceTable) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(table.model_dump_json(exclude_none=True)))


def _table(payload: dict[str, Any]) -> PriceTable:
    return PriceTable.model_validate(payload)


class InMemoryRegistryStore:
    """Local/test registry with Table-identical CAS semantics."""

    def __init__(self) -> None:
        self._snapshot: RegistrySnapshot | None = None
        self._lock = threading.Lock()

    def read(self) -> RegistrySnapshot | None:
        return self._snapshot

    def create(self, table: PriceTable) -> RegistrySnapshot:
        with self._lock:
            if self._snapshot is not None:
                raise RegistryConflictError(REGISTRY_KEY)
            self._snapshot = RegistrySnapshot(table=table, version=1)
            return self._snapshot

    def update(
        self, table: PriceTable, snapshot: RegistrySnapshot
    ) -> RegistrySnapshot:
        with self._lock:
            if (
                self._snapshot is None
                or self._snapshot.version != snapshot.version
            ):
                raise RegistryConflictError(REGISTRY_KEY)
            self._snapshot = RegistrySnapshot(
                table=table, version=snapshot.version + 1
            )
            return self._snapshot


class AzureTableRegistryStore:
    """Registry row in the spend table, sync client.

    Same entity shape as AzureTableControlStore rows (journal_key,
    version, 30k-char PayloadNN chunks) so the row is a normal
    control-partition row. Auth is the caller's identity: runtime
    identities already hold Storage Table Data Contributor on the
    table (bicep); deploy.sh ensures the deployer the same grant
    before discovery writes.
    """

    def __init__(self, client: Any, credential: Any = None) -> None:
        self._client = client
        self._credential = credential

    @classmethod
    def from_table_url(cls, table_url: str) -> AzureTableRegistryStore:
        from azure.data.tables import TableClient
        from azure.identity import DefaultAzureCredential

        from varsity.store import _TABLE_IO

        credential = DefaultAzureCredential()
        # TableClient constructor (not from_table_url, whose stub
        # only admits key/SAS credentials) with the table URL
        # split into endpoint + table name.
        endpoint, _, table_name = table_url.rpartition("/")
        client = TableClient(
            endpoint=endpoint,
            table_name=table_name,
            credential=credential,
            **_TABLE_IO,
        )
        return cls(client, credential)

    def close(self) -> None:
        self._client.close()
        if self._credential is not None:
            self._credential.close()

    @staticmethod
    def _entity(table: PriceTable, version: int) -> dict[str, Any]:
        text = json.dumps(_payload(table), sort_keys=True)
        if len(text) > 99 * 30000:
            raise ValueError("registry payload exceeds chunked property cap")
        return {
            "PartitionKey": _PARTITION_KEY,
            "RowKey": REGISTRY_KEY,
            "journal_key": REGISTRY_KEY,
            "version": version,
            **{
                f"Payload{i // 30000:02}": text[i : i + 30000]
                for i in range(0, len(text), 30000)
            },
        }

    def read(self) -> RegistrySnapshot | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            entity = self._client.get_entity(_PARTITION_KEY, REGISTRY_KEY)
        except ResourceNotFoundError:
            return None
        text = "".join(
            str(entity[k]) for k in sorted(entity) if k.startswith("Payload")
        ) or str(entity["payload"])
        etag = entity.metadata.get("etag")
        return RegistrySnapshot(
            table=_table(json.loads(text)),
            version=entity_int(entity["version"]),
            etag=str(etag) if etag is not None else None,
        )

    def create(self, table: PriceTable) -> RegistrySnapshot:
        from azure.core.exceptions import ResourceExistsError

        try:
            self._client.create_entity(self._entity(table, 1))
        except ResourceExistsError as exc:
            raise RegistryConflictError(REGISTRY_KEY) from exc
        return RegistrySnapshot(table=table, version=1)

    def update(
        self, table: PriceTable, snapshot: RegistrySnapshot
    ) -> RegistrySnapshot:
        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceModifiedError
        from azure.data.tables import UpdateMode

        if snapshot.etag is None:
            raise RegistryConflictError(
                f"{REGISTRY_KEY}: CAS update without etag"
            )
        version = snapshot.version + 1
        try:
            self._client.update_entity(
                self._entity(table, version),
                mode=UpdateMode.REPLACE,
                etag=snapshot.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except ResourceModifiedError as exc:
            raise RegistryConflictError(REGISTRY_KEY) from exc
        return RegistrySnapshot(table=table, version=version)


def empty_table() -> PriceTable:
    return PriceTable(deployments={})


def ensure_registry(store: RegistryStore) -> RegistrySnapshot:
    """Storage registry snapshot, creating an empty row if absent."""
    for _ in range(_MAX_ATTEMPTS):
        snapshot = store.read()
        if snapshot is not None:
            return snapshot
        try:
            return store.create(empty_table())
        except RegistryConflictError:
            continue  # a concurrent first use created it; re-read
    raise RegistryConflictError(
        f"{REGISTRY_KEY}: create race did not settle in {_MAX_ATTEMPTS} attempts"
    )


def update_registry(
    store: RegistryStore,
    mutate: Callable[[PriceTable], PriceTable],
) -> PriceTable:
    """CAS-apply ``mutate`` to the storage registry; return the result.

    The mutation re-runs against the fresh table on a lost race,
    so it must be a pure function of the table it is given. A
    mutation returning the table unchanged writes nothing.
    """
    for _ in range(_MAX_ATTEMPTS):
        snapshot = ensure_registry(store)
        updated = mutate(snapshot.table)
        if updated == snapshot.table:
            return snapshot.table
        try:
            return store.update(updated, snapshot).table
        except RegistryConflictError:
            continue
    raise RegistryConflictError(
        f"{REGISTRY_KEY}: update race did not settle in {_MAX_ATTEMPTS} attempts"
    )


class CachedPriceTable(PriceTable):
    """PriceTable backed by the storage registry, TTL-refreshed.

    Construction is lazy (empty until first lookup); every lookup refreshes
    first when the cache is older than the stated TTL, so a
    discovered/refreshed entry reaches a running task without a
    restart. Refresh replaces the fields in place: holders of this
    object (the gate, agent wiring) see the new registry.
    """

    _store: RegistryStore = PrivateAttr()
    _ttl: float = PrivateAttr(default=REGISTRY_CACHE_TTL_SECONDS)
    _loaded_at: float | None = PrivateAttr(default=None)
    _clock: Callable[[], float] = PrivateAttr(default=time.monotonic)

    @classmethod
    def from_store(
        cls,
        store: RegistryStore,
        *,
        ttl: float = REGISTRY_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> CachedPriceTable:
        # Lazy: no storage read at construction (services are
        # built per request/pass, including paths that never
        # price); first lookup loads, then the TTL governs.
        table = cls(deployments={})
        table._store = store
        table._ttl = ttl
        table._clock = clock
        return table

    def refresh_if_stale(self) -> None:
        if (
            self._loaded_at is not None
            and self._clock() - self._loaded_at < self._ttl
        ):
            return
        snapshot = self._store.read()
        fresh = snapshot.table if snapshot is not None else empty_table()
        self.deployments = fresh.deployments
        self.catalog_names = fresh.catalog_names
        self.aliases = fresh.aliases
        self._loaded_at = self._clock()

    def resolve(self, model_name: str | None) -> str:
        self.refresh_if_stale()
        return super().resolve(model_name)

    def has_price_row(self, model_name: str | None) -> bool:
        self.refresh_if_stale()
        return super().has_price_row(model_name)

    def endpoint_for(self, deployment: str) -> str:
        self.refresh_if_stale()
        return super().endpoint_for(deployment)

    def provider_for(self, deployment: str) -> str:
        self.refresh_if_stale()
        return super().provider_for(deployment)

    def clamp_effort(self, deployment: str, desired: str) -> str:
        self.refresh_if_stale()
        return super().clamp_effort(deployment, desired)

    def price_response(self, response: ModelResponse) -> Decimal:
        self.refresh_if_stale()
        return super().price_response(response)

    def price_usage(
        self, model_name: str | None, usage: RequestUsage | None
    ) -> Decimal:
        self.refresh_if_stale()
        return super().price_usage(model_name, usage)

    def estimate_usage(
        self,
        model_name: str | None,
        usage: RequestUsage | None,
        *,
        input_bound: int,
        output_bound: int,
    ) -> Decimal:
        self.refresh_if_stale()
        return super().estimate_usage(
            model_name,
            usage,
            input_bound=input_bound,
            output_bound=output_bound,
        )
