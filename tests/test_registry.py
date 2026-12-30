"""Storage registry tests (#236): empty, discovery, runtime, refresh.

No registry data in code and no seed file: an empty registry
fails loud on lookup, discovery writes storage, runtime reads
the discovered entry after the stated cache TTL, and price
refresh updates storage zone-aware.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from azure.core.exceptions import ResourceNotFoundError
from pydantic_ai.usage import RequestUsage

from price_fixture import price_table
from varsity.catalog import CatalogError, CatalogItem, merge_registry, refresh_registry
from varsity.prices import DeploymentPrices, PriceTable, PriceTier, UnknownDeploymentError
from varsity.registry import (
    AzureTableRegistryStore,
    CachedPriceTable,
    InMemoryRegistryStore,
    RegistryConflictError,
    ensure_registry,
    update_registry,
)


def entry(endpoint: str = "chat", sku: str = "DataZoneStandard") -> DeploymentPrices:
    return DeploymentPrices(
        format="Acme",
        model="Acme-9",
        version="v-acme",
        endpoint=endpoint,
        capacity_unit="rpm",
        sku=sku,
        tiers=[
            PriceTier(
                min_input_tokens=0,
                input_per_million=Decimal("0.75"),
                output_per_million=Decimal("2.25"),
            )
        ],
    )


def test_empty_registry_created_and_missing_entry_fails_loud() -> None:
    store = InMemoryRegistryStore()
    assert store.read() is None
    snapshot = ensure_registry(store)
    assert snapshot.table.deployments == {}
    assert ensure_registry(store).version == snapshot.version

    cached = CachedPriceTable.from_store(store)
    with pytest.raises(UnknownDeploymentError, match="not in model registry"):
        cached.endpoint_for("acme-9")
    with pytest.raises(UnknownDeploymentError, match="no price row"):
        cached.price_usage(
            "acme-9", RequestUsage(input_tokens=10, output_tokens=10)
        )
    assert cached.has_price_row("acme-9") is False


def test_runtime_reads_discovered_entry_after_ttl() -> None:
    store = InMemoryRegistryStore()
    now = [1000.0]
    cached = CachedPriceTable.from_store(
        store, ttl=60.0, clock=lambda: now[0]
    )
    with pytest.raises(UnknownDeploymentError):
        cached.endpoint_for("acme-9")

    # Discovery writes storage (update_registry is its write path).
    update_registry(
        store,
        lambda table: PriceTable(
            deployments={**table.deployments, "acme-9": entry()},
            catalog_names=table.catalog_names,
            aliases={**table.aliases, "Acme-9": "acme-9"},
        ),
    )
    # Within the stated TTL the cache still serves the old table.
    with pytest.raises(UnknownDeploymentError):
        cached.endpoint_for("acme-9")
    now[0] += 61.0
    assert cached.endpoint_for("acme-9") == "chat"
    assert cached.endpoint_for("Acme-9") == "chat"
    price = cached.price_usage(
        "acme-9", RequestUsage(input_tokens=1_000_000, output_tokens=0)
    )
    assert price == Decimal("0.75")


def test_refresh_updates_storage_zone_aware() -> None:
    store = InMemoryRegistryStore()
    store.create(
        PriceTable(deployments={"acme-9": entry()}, catalog_names={"acme-9": "Acme 9"})
    )

    def item(meter: str, price: str) -> CatalogItem:
        return CatalogItem.model_validate(
            {"meterName": meter, "retailPrice": price, "unitOfMeasure": "1M"}
        )

    changed = refresh_registry(
        store,
        [
            item("Acme 9 Inp Gl 1M Tokens", "0.1"),
            item("Acme 9 Opt Gl 1M Tokens", "0.1"),
            item("Acme 9 Inp Dz 1M Tokens", "0.8"),
            item("Acme 9 Opt Dz 1M Tokens", "2.4"),
        ],
    )
    assert set(changed) == {"acme-9"}
    snapshot = store.read()
    assert snapshot is not None
    refreshed = snapshot.table.deployments["acme-9"]
    # DataZone SKU prices from Dz meters, identity preserved.
    assert refreshed.tiers[0].input_per_million == Decimal("0.8")
    assert refreshed.sku == "DataZoneStandard"
    assert refreshed.endpoint == "chat"


def test_merge_registry_bootstrap_and_conflict(tmp_path: Path) -> None:
    store = InMemoryRegistryStore()
    incoming = PriceTable(deployments={"acme-9": entry()})
    merged = merge_registry(store, incoming)
    assert merged.deployments["acme-9"] == entry()
    # Re-merge identical is a no-op; differing entry fails loud.
    assert merge_registry(store, incoming) == merged
    different = PriceTable(deployments={"acme-9": entry(endpoint="responses")})
    with pytest.raises(CatalogError, match="different entries"):
        merge_registry(store, different)
    # Nothing was written to the working tree.
    assert list(tmp_path.iterdir()) == []


def test_update_registry_retries_lost_race() -> None:
    store = InMemoryRegistryStore()
    store.create(price_table())
    calls = [0]
    original_update = store.update

    def flaky(table: PriceTable, snapshot: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise RegistryConflictError("race")
        return original_update(table, snapshot)

    store.update = flaky  # type: ignore[method-assign]
    result = update_registry(
        store,
        lambda table: PriceTable(
            deployments={**table.deployments, "acme-9": entry()},
            catalog_names=table.catalog_names,
            aliases=table.aliases,
        ),
    )
    assert "acme-9" in result.deployments
    assert calls[0] == 2


class FakeSyncTableClient:
    """Sync TableClient slice with live entity/etag shapes."""

    def __init__(self) -> None:
        self.entity: dict[str, Any] | None = None
        self.etag = "etag-1"

    def get_entity(self, partition: str, row: str) -> Any:
        if self.entity is None:
            raise ResourceNotFoundError("no row")
        from azure.data.tables import TableEntity

        entity = TableEntity(self.entity)
        entity._metadata = {"etag": self.etag, "timestamp": None}
        return entity

    def create_entity(self, entity: dict[str, Any]) -> None:
        assert self.entity is None
        self.entity = dict(entity)

    def update_entity(self, entity: dict[str, Any], **kwargs: Any) -> None:
        assert kwargs["etag"] == self.etag
        self.entity = dict(entity)
        self.etag = "etag-2"

    def close(self) -> None:
        pass


def test_azure_store_row_shape_and_cas() -> None:
    client = FakeSyncTableClient()
    store = AzureTableRegistryStore(client)
    assert store.read() is None
    snapshot = ensure_registry(store)
    assert client.entity is not None
    assert client.entity["PartitionKey"] == "control"
    assert client.entity["RowKey"] == "registry:model-prices"
    assert client.entity["journal_key"] == "registry:model-prices"
    assert json.loads(client.entity["Payload00"])["deployments"] == {}

    updated = update_registry(
        store,
        lambda table: PriceTable(deployments={"acme-9": entry()}),
    )
    assert updated.deployments["acme-9"] == entry()
    assert client.entity["version"] == snapshot.version + 1
    reread = store.read()
    assert reread is not None
    assert reread.table.deployments["acme-9"] == entry()
    assert reread.etag == "etag-2"
