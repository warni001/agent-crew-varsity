"""Smoke job + operator flag-clear (deploy machine, agent-crew model)."""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from azure.data.tables import TableEntity

from test_table_store import FakeTable

from varsity.operator import clear_unresolved, main as operator_main
from varsity.smoke import run_smoke
from varsity.store import AzureTableUnresolvedRequestStore, UnresolvedRequest

ENV = {
    "FOUNDRY_ENDPOINT": "https://foundry.example.cognitiveservices.azure.com/",
    "CONTAINER_APP_JOB_EXECUTION_NAME": "ca-varsity-smoke-abc123",
}


async def _ok(_env: Mapping[str, str]) -> str:
    return "OK"


async def test_smoke_healthy_probes_table_accrual_and_model() -> None:
    table = FakeTable()
    assert await run_smoke(ENV, table_client=table, model_call=_ok) == 0
    # Probe entity cleaned up; $0 accrual counter remains as evidence.
    assert not any(k.startswith("smoke-") for k in table.entities)
    assert any(k.startswith("counter-") for k in table.entities)


async def test_smoke_429_is_healthy_other_failure_is_loud() -> None:
    class Throttled(Exception):
        status_code = 429

    async def throttled(_env: Mapping[str, str]) -> str:
        raise Throttled

    async def broken(_env: Mapping[str, str]) -> str:
        raise RuntimeError("404 ModelNotFound")

    assert await run_smoke(ENV, table_client=FakeTable(), model_call=throttled) == 0
    assert await run_smoke(ENV, table_client=FakeTable(), model_call=broken) == 1


async def _flagged_table() -> FakeTable:
    table = FakeTable()
    store = AzureTableUnresolvedRequestStore(table)
    assert await store.mark(
        UnresolvedRequest(
            request_id="req-1",
            admission_id="adm-1",
            role="planner",
            created_at=datetime.now(UTC),
        )
    )
    return table


async def test_operator_clear_refuses_without_yes_and_note() -> None:
    table = await _flagged_table()
    assert await clear_unresolved(table, note="", confirmed=False) == 2
    assert await clear_unresolved(table, note="reconciled", confirmed=False) == 2
    assert await clear_unresolved(table, note="", confirmed=True) == 2
    # Flag still standing after every refusal.
    assert await AzureTableUnresolvedRequestStore(table).current() is not None


async def test_operator_clear_refuses_without_request_id_with_yes() -> None:
    table = await _flagged_table()
    assert (
        await clear_unresolved(table, note="reconciled", confirmed=True) == 2
    )
    # Flag still standing, no audit row written.
    assert await AzureTableUnresolvedRequestStore(table).current() is not None
    assert not any(
        str(props.get("RowKey", "")).startswith("clear-")
        for props, _etag in table.entities.values()
    )


async def test_operator_clear_refuses_on_request_id_mismatch() -> None:
    table = await _flagged_table()
    code = await clear_unresolved(
        table,
        note="404, no usage billed",
        confirmed=True,
        request_id="req-other",
    )
    assert code == 2
    # Nothing cleared, nothing written.
    assert await AzureTableUnresolvedRequestStore(table).current() is not None
    assert not any(
        str(props.get("RowKey", "")).startswith("clear-")
        for props, _etag in table.entities.values()
    )


async def test_operator_clear_with_yes_and_note_writes_audit() -> None:
    table = await _flagged_table()
    code = await clear_unresolved(
        table, note="404, no usage billed", confirmed=True, request_id="req-1"
    )
    assert code == 0
    assert await AzureTableUnresolvedRequestStore(table).current() is None
    # Audit row lives in the unresolved partition (same-partition
    # transaction with the flag delete, issue #87).
    audits = [
        props
        for props, _etag in table.entities.values()
        if props.get("PartitionKey") == "spend-unresolved"
        and str(props.get("RowKey", "")).startswith("clear-")
    ]
    assert len(audits) == 1
    assert audits[0]["note"] == "404, no usage billed"
    assert audits[0]["request_id"] == "req-1"


def test_operator_main_requires_table_url() -> None:
    assert operator_main(["clear-unresolved"], environ={}) == 2


def test_operator_main_passes_request_id_through() -> None:
    # Sync test: operator_main calls asyncio.run itself.
    table = asyncio.run(_flagged_table())
    code = operator_main(
        [
            "clear-unresolved",
            "--table-url",
            "https://example.table.core.windows.net/VarsitySpend",
            "--note",
            "404, no usage billed",
            "--request-id",
            "req-1",
            "--yes",
        ],
        environ={},
        _table_client_factory=lambda _url: table,
    )
    assert code == 0
    assert asyncio.run(AzureTableUnresolvedRequestStore(table).current()) is None


def test_bicep_smoke_job_shape() -> None:
    bicep = (Path(__file__).resolve().parent.parent / "infra" / "main.bicep").read_text()
    block = bicep.split("resource smokeJob", 1)[1].split(
        "// Builder sandbox job", 1
    )[0]
    assert "triggerType: 'Manual'" in block
    assert "value: 'smoke'" in block
    assert "image: containerImage" in block
    assert "taskIdentity.id" in block
    assert "webhook" not in block.lower()
    assert "output smokeJobName string = smokeJob.name" in bicep


async def test_operator_clear_audit_atomic_on_table_failure() -> None:
    """#87: clear+audit commit together or not at all; rerun repairs."""
    table = await _flagged_table()
    table.fail_next.append((False, RuntimeError("table unavailable")))
    code = await clear_unresolved(
        table, note="404, no usage billed", confirmed=True, request_id="req-1"
    )
    assert code == 1
    # Neither half applied: flag still standing, no audit row.
    assert await AzureTableUnresolvedRequestStore(table).current() is not None
    assert not any(
        str(props.get("RowKey", "")).startswith("clear-")
        for props, _etag in table.entities.values()
    )
    # Rerun succeeds atomically.
    code = await clear_unresolved(
        table, note="404, no usage billed", confirmed=True, request_id="req-1"
    )
    assert code == 0
    assert await AzureTableUnresolvedRequestStore(table).current() is None
    audits = [
        props
        for props, _etag in table.entities.values()
        if str(props.get("RowKey", "")).startswith("clear-")
    ]
    assert len(audits) == 1
    assert audits[0]["PartitionKey"] == "spend-unresolved"


async def test_smoke_wrong_execution_identity_fails() -> None:
    """Issue #229: a probe read back under another execution fails."""

    class WrongIdentityTable(FakeTable):
        async def get_entity(self, partition_key: str, row_key: str) -> TableEntity:
            entity = await super().get_entity(partition_key, row_key)
            entity["execution"] = "ca-varsity-smoke-other"
            return entity

    assert await run_smoke(ENV, table_client=WrongIdentityTable(), model_call=_ok) == 1


async def test_smoke_without_execution_identity_fails() -> None:
    """Issue #229: no execution identity, no generic pass."""
    env = {"FOUNDRY_ENDPOINT": ENV["FOUNDRY_ENDPOINT"]}
    assert await run_smoke(env, table_client=FakeTable(), model_call=_ok) == 1
