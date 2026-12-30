"""Issue #12 mediums: failure records, sandbox close, bounded scans."""

import json
import logging
from typing import Any, cast

import pytest

from varsity.control import AzureTableControlStore, RowOperation
from varsity.failures import log_failure, redact
from varsity.pipeline import RemoteSandboxSession

_SENTINEL = "SENTINEL-SECRET-DO-NOT-LOG"


def test_redact_strips_secret_shapes() -> None:
    text = (
        f"Bearer {_SENTINEL} ghp_{_SENTINEL} "
        f"https://x.blob.core.windows.net/c/b?sig={_SENTINEL}&se=1 "
        f'{{"secret": "{_SENTINEL}"}} ' + "a" * 64
    )
    out = redact(text)
    assert _SENTINEL not in out
    assert "a" * 64 not in out
    assert len(redact("word " * 5000)) == 500


def test_redact_env_and_cli_secret_forms() -> None:
    # Copilot P2 examples plus quoted/marker-component variants.
    text = (
        f"AZURE_CLIENT_SECRET={_SENTINEL} --password {_SENTINEL} "
        f"GITHUB_TOKEN='{_SENTINEL} x' --token={_SENTINEL} "
        f'--api-key "{_SENTINEL} y" MY_PASSWORD={_SENTINEL} '
        f'{{"client_secret": "{_SENTINEL}"}} '
        "MONKEY=banana keyboard=us git status"
    )
    out = redact(text)
    assert _SENTINEL not in out
    assert "AZURE_CLIENT_SECRET=[redacted]" in out
    assert "--password [redacted]" in out
    # Non-secret names and plain commands pass through untouched.
    assert "MONKEY=banana keyboard=us git status" in out


def test_log_failure_is_one_redacted_json_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="varsity.failures"):
        log_failure(
            "build",
            RuntimeError(f"boom token={_SENTINEL}"),
            admission_id="adm-1",
        )
    assert _SENTINEL not in caplog.text
    record = json.loads(caplog.records[0].getMessage())
    assert record["event"] == "stage_failure"
    assert record["stage"] == "build"
    assert record["error_type"] == "RuntimeError"
    assert record["admission_id"] == "adm-1"


def _session(close: Any) -> RemoteSandboxSession:
    return RemoteSandboxSession(cast(Any, None), close, admission_id="adm-1")


async def test_sandbox_close_calls_transport_close_once() -> None:
    events: list[str] = []

    async def close() -> None:
        events.append("close")

    session = _session(close)
    await session.close()
    await session.close()  # idempotent
    assert events == ["close"]


async def test_sandbox_close_failure_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def close() -> None:
        raise RuntimeError(f"delete failed token={_SENTINEL}")

    with caplog.at_level(logging.WARNING):
        await _session(close).close()
    assert _SENTINEL not in caplog.text


class _RecordingTable:
    """query_entities fake capturing the filter (SDK shape)."""

    def __init__(self) -> None:
        self.entities: dict[str, dict[str, Any]] = {}
        self.filters: list[tuple[str, dict[str, Any]]] = []

    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> Any:
        self.filters.append((query_filter, parameters))

        async def gen() -> Any:
            for props in list(self.entities.values()):
                # Range semantics: only rows inside [low, high).
                if parameters["low"] <= props["RowKey"] < parameters["high"]:
                    from azure.data.tables import TableEntity

                    entity = TableEntity(props)
                    entity._metadata = {"etag": 'W/"1"', "timestamp": None}
                    yield entity

        return gen()

    async def submit_transaction(self, operations: list[Any]) -> list[Any]:
        for op in operations:
            self.entities[op[1]["RowKey"]] = dict(op[1])
        return []

    async def get_entity(self, partition_key: str, row_key: str) -> Any:
        raise AssertionError("not used")


async def test_list_rows_is_rowkey_range_bounded() -> None:
    table = _RecordingTable()
    store = AzureTableControlStore(cast(Any, table))
    await store.transact(
        [
            RowOperation(key="effect:a1:comment", payload={"n": 1}),
            RowOperation(key="outcome:a1", payload={"n": 2}),
            RowOperation(key="admission:a1", payload={"n": 3}),
        ]
    )
    rows = await store.list_rows("effect:")
    assert [row.key for row in rows] == ["effect:a1:comment"]
    query_filter, parameters = table.filters[-1]
    assert "RowKey ge @low" in query_filter
    assert "RowKey lt @high" in query_filter
    assert parameters["low"] == "effect:"
    assert parameters["high"] == "effect;"
