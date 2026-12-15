"""AzureTableControlStore against an SDK-shaped fake (issue #3).

The fake models the installed azure-data-tables shapes, verified
against its source: reads return TableEntity with etag in
.metadata; query_entities is a plain def returning an async
pageable; transaction UPDATE carries If-Match via kwargs etag +
match_condition, and a stale etag fails the whole transaction.
"""

from typing import Any

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.data.tables import TableEntity, TableErrorCode, TableTransactionError, UpdateMode

from varsity.control import (
    AdmissionRecord,
    AzureTableControlStore,
    ControlJournal,
    DeliveryRecord,
    IssueState,
    JournalConflictError,
    RowOperation,
)

REPO = "warni001/agent-crew-varsity"


def _txn_error(code: TableErrorCode) -> TableTransactionError:
    error = TableTransactionError(message=code.value)
    setattr(error, "error_code", code)  # as SDK _decode_error does
    return error


class FakeControlTable:
    def __init__(self) -> None:
        self.entities: dict[str, tuple[dict[str, Any], str]] = {}
        self._seq = 0

    def _mint(self) -> str:
        self._seq += 1
        return f'W/"{self._seq}"'

    @staticmethod
    def _entity(props: dict[str, Any], etag: str) -> TableEntity:
        entity = TableEntity(props)
        entity._metadata = {"etag": etag, "timestamp": None}
        return entity

    async def get_entity(self, partition_key: str, row_key: str) -> TableEntity:
        if row_key not in self.entities:
            raise ResourceNotFoundError("nope")
        props, etag = self.entities[row_key]
        return self._entity(props, etag)

    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> Any:
        async def gen() -> Any:
            for props, etag in list(self.entities.values()):
                yield self._entity(props, etag)

        return gen()

    async def submit_transaction(self, operations: list[Any]) -> list[Any]:
        for op in operations:
            entity = op[1]
            row_key = entity["RowKey"]
            kwargs = op[2] if len(op) > 2 else {}
            if op[0].name == "CREATE":
                if row_key in self.entities:
                    raise _txn_error(TableErrorCode.ENTITY_ALREADY_EXISTS)
            elif op[0].name == "UPDATE":
                if row_key not in self.entities:
                    raise _txn_error(TableErrorCode.ENTITY_NOT_FOUND)
                if kwargs.get("match_condition") == MatchConditions.IfNotModified:
                    if kwargs.get("etag") != self.entities[row_key][1]:
                        raise _txn_error(
                            TableErrorCode.UPDATE_CONDITION_NOT_SATISFIED
                        )
            else:  # pragma: no cover
                raise AssertionError(op[0])
        for op in operations:
            props = dict(op[1])
            # Azure caps a string property at 64 KiB UTF-16
            # (32768 code units); unchunked payloads must fail here.
            for value in props.values():
                if isinstance(value, str) and len(value) > 32768:
                    raise ValueError("string property exceeds 64 KiB")
            kwargs = op[2] if len(op) > 2 else {}
            if op[0].name == "UPDATE" and kwargs.get("mode") is not UpdateMode.REPLACE:
                # SDK default MERGE keeps omitted properties.
                props = {**self.entities[props["RowKey"]][0], **props}
            self.entities[props["RowKey"]] = (props, self._mint())
        return []


async def test_create_read_cas_update_and_list() -> None:
    store = AzureTableControlStore(FakeControlTable())
    assert await store.get_row("admission:a1") is None
    await store.transact([RowOperation(key="admission:a1", payload={"n": 1})])
    row = await store.get_row("admission:a1")
    assert row is not None
    assert (row.version, row.payload) == (1, {"n": 1})
    assert row.etag is not None  # from TableEntity.metadata

    stored = await store.transact(
        [
            RowOperation(
                key="admission:a1",
                payload={"n": 2},
                expected_version=row.version,
                etag=row.etag,
            )
        ]
    )
    assert stored[0].version == 2
    # Stale etag: the same CAS replay conflicts, nothing overwritten.
    with pytest.raises(JournalConflictError):
        await store.transact(
            [
                RowOperation(
                    key="admission:a1",
                    payload={"n": 3},
                    expected_version=row.version,
                    etag=row.etag,
                )
            ]
        )
    # Create over existing conflicts; CAS without etag refuses.
    with pytest.raises(JournalConflictError):
        await store.transact([RowOperation(key="admission:a1", payload={})])
    with pytest.raises(JournalConflictError):
        await store.transact(
            [RowOperation(key="admission:a1", payload={}, expected_version=2)]
        )
    rows = await store.list_rows("admission:")
    assert [(r.key, r.version) for r in rows] == [("admission:a1", 2)]


def _admission(admission_id: str = "a1") -> AdmissionRecord:
    return AdmissionRecord(
        admission_id=admission_id,
        repo=REPO,
        issue_number=7,
        delivery_id="d1",
        generation="gen",
    )


def _delivery() -> DeliveryRecord:
    return DeliveryRecord(
        delivery_id="d1",
        repo=REPO,
        issue_number=7,
        generation="gen",
        disposition="admitted",
        admission_id="a1",
    )


async def test_claim_then_update_admission_over_table_store() -> None:
    """The receiver path that was dead live: claim (create issue row),
    then CAS updates mirroring onto it, all etags from metadata."""
    journal = ControlJournal(AzureTableControlStore(FakeControlTable()))
    claimed = await journal.claim_admission(
        _admission(), _delivery(), expected_issue=None
    )
    assert claimed.version == 1
    issue = await journal.get_issue_state(REPO, 7)
    assert issue is not None
    assert issue.current_admission_id == "a1"

    from varsity.control import AdmissionStatus

    updated = await journal.update_admission(
        claimed, status=AdmissionStatus.ADMITTED
    )
    assert updated.version == 2
    issue = await journal.get_issue_state(REPO, 7)
    assert issue is not None
    assert issue.status == AdmissionStatus.ADMITTED.value
    assert [a.admission_id for a in await journal.list_admissions()] == ["a1"]


async def test_claim_with_stale_expected_issue_conflicts() -> None:
    """Version+etag bind from one read: if the issue row moved since
    the caller's expected_issue read, claim conflicts instead of
    writing the old version back over the new row."""
    journal = ControlJournal(AzureTableControlStore(FakeControlTable()))
    await journal.claim_admission(_admission(), _delivery(), expected_issue=None)
    stale = IssueState(repo=REPO, issue_number=7, version=0)
    second = _admission("a2").model_copy(update={"delivery_id": "d2"})
    delivery2 = _delivery().model_copy(
        update={"delivery_id": "d2", "admission_id": "a2"}
    )
    with pytest.raises(JournalConflictError):
        await journal.claim_admission(second, delivery2, expected_issue=stale)
    issue = await journal.get_issue_state(REPO, 7)
    assert issue is not None
    assert issue.current_admission_id == "a1"  # not overwritten
    assert issue.version == 1  # never went backwards
