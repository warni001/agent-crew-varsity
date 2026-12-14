"""Azure Table spend store against a fake client (no Azure calls)."""

from decimal import Decimal
from typing import Any

import pytest
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from pydantic_ai_harness.spend_limits import SpendEntry

from varsity.store import AzureTableSpendStore


class FakeTable:
    def __init__(self) -> None:
        self.entities: dict[str, dict[str, Any]] = {}

    async def get_entity(self, partition_key: str, row_key: str) -> dict[str, Any]:
        if row_key not in self.entities:
            raise ResourceNotFoundError("nope")
        return dict(self.entities[row_key])

    async def submit_transaction(self, operations: list[Any]) -> list[Any]:
        for op in operations:
            entity = op[1]
            if op[0].name == "CREATE" and entity["RowKey"] in self.entities:
                raise ResourceExistsError("exists")
        for op in operations:
            entity = dict(op[1])
            entity["etag"] = "etag-1"
            self.entities[entity["RowKey"]] = entity
        return []

    async def list_entities(self, query_filter: str) -> Any:
        async def gen() -> Any:
            for entity in list(self.entities.values()):
                if "expires_at" in entity:
                    yield entity

        return gen()

    async def delete_entity(self, partition_key: str, row_key: str) -> None:
        self.entities.pop(row_key, None)


async def test_add_many_writes_counter_and_marker_atomically() -> None:
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    totals = await store.add_many(
        [SpendEntry(key="total|total|*|total", usd=Decimal("1.5"), tokens=10,
                    requests=1, token="resp-1")]
    )
    assert totals["total|total|*|total"].usd == Decimal("1.5")
    assert len(fake.entities) == 2  # counter + dedup marker, one transaction
    read = await store.get_many(["total|total|*|total", "never|written"])
    assert read["total|total|*|total"].usd == Decimal("1.5")
    assert read["never|written"].usd == Decimal(0)


async def test_replay_token_does_not_double_count() -> None:
    fake = FakeTable()
    store = AzureTableSpendStore(fake)
    entry = SpendEntry(key="k", usd=Decimal("2"), requests=1, token="resp-1")
    await store.add_many([entry])
    totals = await store.add_many([entry])  # marker conflict -> replay
    assert totals["k"].usd == Decimal("2")
