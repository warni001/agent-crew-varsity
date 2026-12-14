"""Durable control-plane journal: deliveries, admissions, outcomes, effects.

One Azure Table partition (``control``) in the spend table holds every
row the receiver/settlement path needs, so a delivery, its admission,
and the issue pointer can commit in one Entity Group Transaction.
That atomicity is the dedup mechanism: a delivery is recorded exactly
once, an issue has exactly one current admission, and an outcome row
is written once. GitHub side effects are journaled as separate effect
rows and reconciled independently (FEATURE-MAP.md section 2.3) --
an outcome row cannot atomically commit with a comment or a close,
so settlement state is recoverable by construction, never inferred.

Rows carry a JSON payload plus an explicit ``version``; writes are
compare-and-swap on version (ETag If-Match in Table storage), the
same discipline as the kill fence. ``InMemoryControlStore`` carries
identical semantics for offline tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol, cast
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "AdmissionRecord",
    "AdmissionStatus",
    "AzureTableControlStore",
    "ControlJournal",
    "ControlStore",
    "DeliveryRecord",
    "EffectKind",
    "EffectRecord",
    "EffectStatus",
    "InMemoryControlStore",
    "IssueState",
    "JournalConflictError",
    "OutcomeStatus",
    "SettlementRecord",
    "SettlementStatus",
    "StoredRow",
    "TaskOutcome",
]

PARTITION_KEY = "control"


class JournalConflictError(RuntimeError):
    """A CAS/create lost to a concurrent writer; re-read and decide."""


class AdmissionStatus(StrEnum):
    PENDING_FENCE = "pending_fence"  # journaled; fence not yet consulted
    ADMITTED = "admitted"  # fence admitted; task not yet started
    STARTING = "starting"  # start attempt claimed; ARM call in flight
    RUNNING = "running"  # task execution claimed the admission
    START_FAILED = "start_failed"  # start attempt failed; liveness retries
    REFUSED = "refused"  # fence/global-stop refused; terminal for this id
    OUTCOME_RECORDED = "outcome_recorded"  # attempt returned; settling
    SETTLED = "settled"  # every settlement effect verified on GitHub


# Statuses in which an issue already has work in flight: a second
# admission for the same issue would double-run it.
ACTIVE_ADMISSION_STATUSES = frozenset(
    {
        AdmissionStatus.PENDING_FENCE,
        AdmissionStatus.ADMITTED,
        AdmissionStatus.STARTING,
        AdmissionStatus.RUNNING,
        AdmissionStatus.START_FAILED,
        AdmissionStatus.OUTCOME_RECORDED,
    }
)


class OutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    MERGED = "merged"
    STALLED = "stalled"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def success(self) -> bool:
        return self in (OutcomeStatus.SUCCEEDED, OutcomeStatus.MERGED)


_STATUS_ALIASES = {
    "success": OutcomeStatus.SUCCEEDED,
    "completed": OutcomeStatus.SUCCEEDED,
    "complete": OutcomeStatus.SUCCEEDED,
    "done": OutcomeStatus.SUCCEEDED,
    "ok": OutcomeStatus.SUCCEEDED,
    "stall": OutcomeStatus.STALLED,
    "blocked": OutcomeStatus.STALLED,
    "failure": OutcomeStatus.FAILED,
    "error": OutcomeStatus.FAILED,
    "canceled": OutcomeStatus.CANCELLED,
    "killed": OutcomeStatus.CANCELLED,
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class AdmissionRecord(_Model):
    """One admitted attempt. The id is minted once, at admission."""

    admission_id: str
    repo: str
    issue_number: int
    delivery_id: str
    generation: str  # digest of title+body as admitted
    trigger: str = "webhook"  # labeled | edited | opened | reopened | pull
    status: AdmissionStatus = AdmissionStatus.PENDING_FENCE
    start_attempt: str | None = None
    execution_id: str | None = None
    mailbox_prefix: str | None = None
    sandbox_execution_id: str | None = None
    refusal_reason: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: int = 0


class DeliveryRecord(_Model):
    """One webhook delivery, recorded once. Admission != delivery."""

    delivery_id: str
    repo: str
    issue_number: int
    generation: str
    disposition: str  # admitted | duplicate | blocked | refused | ignored
    admission_id: str | None = None
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: int = 0


class IssueState(_Model):
    """Current-admission pointer for one issue; the dedup anchor."""

    repo: str
    issue_number: int
    current_admission_id: str | None = None
    generation: str | None = None
    status: str = "idle"  # mirrors AdmissionStatus, or idle/stalled
    version: int = 0


class TaskOutcome(_Model):
    """What one attempt returned. Settlement consumes exactly this.

    Slice B (pipeline) defines its own outcome in parallel; this is
    the consumer-side shape stated in the wave-2 brief (status,
    issue, PR, head SHA, cost by role, findings, stall reason).
    ``normalize`` adapts mappings/objects with alias field names so
    the seam is one adapter, not a rewrite, when the slices meet.
    """

    admission_id: str
    repo: str
    issue_number: int
    status: OutcomeStatus
    pr_number: int | None = None
    head_sha: str | None = None
    cost_by_role: dict[str, Decimal] = Field(default_factory=dict)
    findings: list[str] = Field(default_factory=list)
    stall_reason: str | None = None
    summary: str | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _status_alias(cls, value: Any) -> Any:
        if isinstance(value, str):
            return _STATUS_ALIASES.get(value.strip().lower(), value.strip().lower())
        return value

    @classmethod
    def normalize(
        cls,
        raw: Any,
        *,
        admission_id: str,
        repo: str,
        issue_number: int,
    ) -> "TaskOutcome":
        """Adapt a pipeline return value to the settlement shape."""
        if isinstance(raw, TaskOutcome):
            return raw
        data: dict[str, Any]
        if isinstance(raw, Mapping):
            data = dict(raw)
        elif hasattr(raw, "model_dump"):
            data = dict(raw.model_dump())
        else:
            data = {
                name: getattr(raw, name)
                for name in (
                    "status",
                    "pr_number",
                    "pr",
                    "head_sha",
                    "cost_by_role",
                    "cost",
                    "findings",
                    "stall_reason",
                    "summary",
                    "admission_id",
                    "repo",
                    "issue_number",
                    "issue",
                )
                if hasattr(raw, name)
            }
        data.setdefault("admission_id", admission_id)
        data.setdefault("repo", repo)
        if "issue_number" not in data:
            data["issue_number"] = data.pop("issue", issue_number)
        if "pr_number" not in data and "pr" in data:
            pr = data.pop("pr")
            data["pr_number"] = getattr(pr, "number", pr)
        if "cost_by_role" not in data and "cost" in data:
            data["cost_by_role"] = data.pop("cost")
        # The journaled admission identity wins over whatever the
        # pipeline echoed back: settlement settles this admission.
        data["admission_id"] = admission_id
        data["repo"] = repo
        data["issue_number"] = issue_number
        return cls.model_validate(data)


class SettlementStatus(StrEnum):
    PENDING = "pending"
    SETTLED = "settled"


class SettlementRecord(_Model):
    """Outcome row + settlement completion, kept distinct on purpose."""

    admission_id: str
    outcome: TaskOutcome
    status: SettlementStatus = SettlementStatus.PENDING
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    settled_at: datetime | None = None
    version: int = 0


class EffectKind(StrEnum):
    COMMENT = "comment"
    ADD_STALLED = "add_stalled"
    REMOVE_STALLED = "remove_stalled"
    CLOSE_ISSUE = "close_issue"


class EffectStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"  # attempted, not verified; reconciler retries


class EffectRecord(_Model):
    """One GitHub side effect, journaled and verified independently."""

    admission_id: str
    kind: EffectKind
    marker: str
    status: EffectStatus = EffectStatus.PENDING
    attempts: int = 0
    last_error: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: int = 0


def effect_marker(admission_id: str, kind: EffectKind) -> str:
    return f"<!-- varsity-settlement:{admission_id}:{kind.value} -->"


def desired_effects(outcome: TaskOutcome) -> list[EffectKind]:
    """The deterministic effect set for an outcome, in apply order.

    Success: done-note, clear any stall tag, close. Anything else:
    summary note and the stalled hold tag; the issue stays open for
    explicit re-admission by body edit.
    """
    if outcome.status.success:
        return [EffectKind.COMMENT, EffectKind.REMOVE_STALLED, EffectKind.CLOSE_ISSUE]
    return [EffectKind.COMMENT, EffectKind.ADD_STALLED]


# -- row store -----------------------------------------------------------


class StoredRow(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    key: str
    payload: dict[str, Any]
    version: int
    etag: str | None = None


class RowOperation(BaseModel):
    """One create/update inside an atomic journal transaction."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    key: str
    payload: dict[str, Any]
    expected_version: int | None = None  # None = create; else CAS update
    etag: str | None = None


class ControlStore(Protocol):
    async def get_row(self, key: str) -> StoredRow | None: ...

    async def list_rows(self, prefix: str) -> list[StoredRow]: ...

    async def transact(self, operations: Sequence[RowOperation]) -> list[StoredRow]:
        """Apply all operations atomically or raise JournalConflictError."""
        ...


class InMemoryControlStore:
    """ControlStore with Table-identical CAS/transaction semantics."""

    def __init__(self) -> None:
        self._rows: dict[str, StoredRow] = {}
        self._lock = asyncio.Lock()

    async def get_row(self, key: str) -> StoredRow | None:
        return self._rows.get(key)

    async def list_rows(self, prefix: str) -> list[StoredRow]:
        return [row for key, row in sorted(self._rows.items()) if key.startswith(prefix)]

    async def transact(self, operations: Sequence[RowOperation]) -> list[StoredRow]:
        async with self._lock:
            for op in operations:
                current = self._rows.get(op.key)
                if op.expected_version is None:
                    if current is not None:
                        raise JournalConflictError(op.key)
                elif current is None or current.version != op.expected_version:
                    raise JournalConflictError(op.key)
            stored: list[StoredRow] = []
            for op in operations:
                version = 1 if op.expected_version is None else op.expected_version + 1
                row = StoredRow(key=op.key, payload=dict(op.payload), version=version)
                self._rows[op.key] = row
                stored.append(row)
            return stored


class ControlTableClientLike(Protocol):
    """The slice of azure.data.tables.aio.TableClient the store uses."""

    async def get_entity(self, partition_key: str, row_key: str) -> dict[str, Any]: ...

    async def list_entities(self, query_filter: str) -> Any: ...

    async def submit_transaction(self, operations: list[Any]) -> list[Any]: ...


def _row_key(key: str) -> str:
    # Table RowKeys forbid / \ # ? and control chars; quote the rest.
    return quote(key, safe=":.-_")


class AzureTableControlStore:
    """ControlStore over Azure Table storage. Fake-tested, not live-tested."""

    def __init__(self, client: ControlTableClientLike) -> None:
        self._client = client

    @classmethod
    def from_table_url(cls, table_url: str) -> "AzureTableControlStore":
        from azure.data.tables.aio import TableClient
        from azure.identity.aio import DefaultAzureCredential

        credential: Any = DefaultAzureCredential()
        client = TableClient.from_table_url(table_url, credential=credential)
        return cls(cast(ControlTableClientLike, client))

    @staticmethod
    def _entity(op: RowOperation, version: int) -> dict[str, Any]:
        return {
            "PartitionKey": PARTITION_KEY,
            "RowKey": _row_key(op.key),
            "journal_key": op.key,
            "version": version,
            "payload": json.dumps(op.payload, sort_keys=True),
        }

    @staticmethod
    def _from_entity(entity: Mapping[str, Any]) -> StoredRow:
        return StoredRow(
            key=str(entity["journal_key"]),
            payload=dict(json.loads(str(entity["payload"]))),
            version=int(entity["version"]),
            etag=str(entity["etag"]) if entity.get("etag") is not None else None,
        )

    async def get_row(self, key: str) -> StoredRow | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            entity = await self._client.get_entity(PARTITION_KEY, _row_key(key))
        except ResourceNotFoundError:
            return None
        return self._from_entity(entity)

    async def list_rows(self, prefix: str) -> list[StoredRow]:
        # shortcut: partition scan at crew volume; add a RowKey
        # range query if control history grows past a few thousand.
        rows: list[StoredRow] = []
        async for entity in await self._client.list_entities(
            f"PartitionKey eq '{PARTITION_KEY}'"
        ):
            row = self._from_entity(entity)
            if row.key.startswith(prefix):
                rows.append(row)
        return sorted(rows, key=lambda row: row.key)

    async def transact(self, operations: Sequence[RowOperation]) -> list[StoredRow]:
        from azure.core import MatchConditions
        from azure.data.tables import (
            TableErrorCode,
            TableTransactionError,
            TransactionOperation,
            UpdateMode,
        )

        azure_ops: list[Any] = []
        stored: list[StoredRow] = []
        for op in operations:
            version = 1 if op.expected_version is None else op.expected_version + 1
            entity = self._entity(op, version)
            if op.expected_version is None:
                azure_ops.append((TransactionOperation.CREATE, entity))
            else:
                if op.etag is None:
                    raise JournalConflictError(f"{op.key}: CAS update without etag")
                azure_ops.append(
                    (
                        TransactionOperation.UPDATE,
                        entity,
                        {
                            "mode": UpdateMode.REPLACE,
                            "etag": op.etag,
                            "match_condition": MatchConditions.IfNotModified,
                        },
                    )
                )
            stored.append(StoredRow(key=op.key, payload=dict(op.payload), version=version))
        try:
            await self._client.submit_transaction(azure_ops)
        except TableTransactionError as exc:
            code = getattr(exc, "error_code", None)
            if code in (
                TableErrorCode.ENTITY_ALREADY_EXISTS,
                TableErrorCode.RESOURCE_ALREADY_EXISTS,
                TableErrorCode.UPDATE_CONDITION_NOT_SATISFIED,
                TableErrorCode.CONDITION_NOT_MET,
            ):
                raise JournalConflictError(str(code)) from exc
            raise
        # ETags from the transaction response are not relied on: the
        # next CAS re-reads the row. Versions are authoritative here.
        return stored


# -- journal -------------------------------------------------------------


def _delivery_key(delivery_id: str) -> str:
    return f"delivery:{delivery_id}"


def _admission_key(admission_id: str) -> str:
    return f"admission:{admission_id}"


def _issue_key(repo: str, issue_number: int) -> str:
    return f"issue:{repo}#{issue_number}"


def _outcome_key(admission_id: str) -> str:
    return f"outcome:{admission_id}"


def _effect_key(admission_id: str, kind: EffectKind) -> str:
    return f"effect:{admission_id}:{kind.value}"


def generation_digest(title: str, body: str) -> str:
    """Authorized task text digest: same text, same generation."""
    return hashlib.sha256(f"{title}\x00{body}".encode()).hexdigest()


class ControlJournal:
    """Typed journal over a ControlStore. All writes are CAS."""

    def __init__(self, store: ControlStore) -> None:
        self._store = store

    # deliveries / admissions / issue pointer

    async def get_delivery(self, delivery_id: str) -> DeliveryRecord | None:
        row = await self._store.get_row(_delivery_key(delivery_id))
        return _hydrate(DeliveryRecord, row) if row else None

    async def record_delivery(self, delivery: DeliveryRecord) -> DeliveryRecord:
        stored = await self._store.transact(
            [RowOperation(key=_delivery_key(delivery.delivery_id), payload=_dump(delivery))]
        )
        return delivery.model_copy(update={"version": stored[0].version})

    async def get_issue_state(self, repo: str, issue_number: int) -> IssueState | None:
        row = await self._store.get_row(_issue_key(repo, issue_number))
        return _hydrate(IssueState, row) if row else None

    async def get_admission(self, admission_id: str) -> AdmissionRecord | None:
        row = await self._store.get_row(_admission_key(admission_id))
        return _hydrate(AdmissionRecord, row) if row else None

    async def list_admissions(self) -> list[AdmissionRecord]:
        rows = await self._store.list_rows("admission:")
        return [_hydrate(AdmissionRecord, row) for row in rows]

    async def claim_admission(
        self,
        admission: AdmissionRecord,
        delivery: DeliveryRecord,
        *,
        expected_issue: IssueState | None,
    ) -> AdmissionRecord:
        """Atomically record delivery + admission + issue pointer.

        Raises JournalConflictError if the delivery was already
        recorded or the issue pointer moved under us; the caller
        re-reads and classifies (duplicate vs. active admission).
        """
        issue = IssueState(
            repo=admission.repo,
            issue_number=admission.issue_number,
            current_admission_id=admission.admission_id,
            generation=admission.generation,
            status=admission.status.value,
            version=expected_issue.version if expected_issue else 0,
        )
        issue_row = await self._store.get_row(_issue_key(admission.repo, admission.issue_number))
        operations = [
            RowOperation(key=_delivery_key(delivery.delivery_id), payload=_dump(delivery)),
            RowOperation(key=_admission_key(admission.admission_id), payload=_dump(admission)),
            RowOperation(
                key=_issue_key(admission.repo, admission.issue_number),
                payload=_dump(issue),
                expected_version=expected_issue.version if expected_issue else None,
                etag=issue_row.etag if issue_row else None,
            ),
        ]
        stored = await self._store.transact(operations)
        return admission.model_copy(update={"version": stored[1].version})

    async def update_admission(
        self, admission: AdmissionRecord, **changes: Any
    ) -> AdmissionRecord:
        """CAS-update an admission and mirror status onto the issue row."""
        updated = admission.model_copy(
            update={**changes, "updated_at": datetime.now(UTC)}
        )
        row = await self._store.get_row(_admission_key(admission.admission_id))
        if row is None or row.version != admission.version:
            raise JournalConflictError(admission.admission_id)
        operations = [
            RowOperation(
                key=_admission_key(admission.admission_id),
                payload=_dump(updated),
                expected_version=admission.version,
                etag=row.etag,
            )
        ]
        issue = await self.get_issue_state(admission.repo, admission.issue_number)
        if issue is not None and issue.current_admission_id == admission.admission_id:
            issue_row = await self._store.get_row(
                _issue_key(admission.repo, admission.issue_number)
            )
            mirrored = issue.model_copy(update={"status": updated.status.value})
            operations.append(
                RowOperation(
                    key=_issue_key(admission.repo, admission.issue_number),
                    payload=_dump(mirrored),
                    expected_version=issue.version,
                    etag=issue_row.etag if issue_row else None,
                )
            )
        stored = await self._store.transact(operations)
        return updated.model_copy(update={"version": stored[0].version})

    async def update_admission_retry(
        self, admission_id: str, **changes: Any
    ) -> AdmissionRecord:
        """update_admission with CAS retry against the fresh row."""
        for _ in range(5):
            current = await self.get_admission(admission_id)
            if current is None:
                raise JournalConflictError(f"unknown admission {admission_id}")
            try:
                return await self.update_admission(current, **changes)
            except JournalConflictError:
                continue
        raise JournalConflictError(f"admission {admission_id} kept moving")

    # outcomes / effects

    async def get_outcome(self, admission_id: str) -> SettlementRecord | None:
        row = await self._store.get_row(_outcome_key(admission_id))
        return _hydrate(SettlementRecord, row) if row else None

    async def list_outcomes(self) -> list[SettlementRecord]:
        rows = await self._store.list_rows("outcome:")
        return [_hydrate(SettlementRecord, row) for row in rows]

    async def record_outcome(self, outcome: TaskOutcome) -> SettlementRecord:
        """Write the outcome row once. A replay returns the stored row.

        The outcome is the settlement input; a second, different
        outcome for the same admission is a bug and fails loud
        rather than silently replacing what settlement already read.
        """
        existing = await self.get_outcome(outcome.admission_id)
        if existing is not None:
            if existing.outcome != outcome:
                raise JournalConflictError(
                    f"outcome for {outcome.admission_id} already recorded differently"
                )
            return existing
        record = SettlementRecord(admission_id=outcome.admission_id, outcome=outcome)
        try:
            stored = await self._store.transact(
                [RowOperation(key=_outcome_key(outcome.admission_id), payload=_dump(record))]
            )
        except JournalConflictError:
            raced = await self.get_outcome(outcome.admission_id)
            if raced is not None and raced.outcome == outcome:
                return raced
            raise
        record = record.model_copy(update={"version": stored[0].version})
        admission = await self.get_admission(outcome.admission_id)
        if admission is not None and admission.status is not AdmissionStatus.SETTLED:
            await self.update_admission_retry(
                outcome.admission_id, status=AdmissionStatus.OUTCOME_RECORDED
            )
        return record

    async def ensure_effects(self, outcome: TaskOutcome) -> list[EffectRecord]:
        """Create any missing effect rows for the outcome's effect set."""
        effects: list[EffectRecord] = []
        for kind in desired_effects(outcome):
            key = _effect_key(outcome.admission_id, kind)
            row = await self._store.get_row(key)
            if row is not None:
                effects.append(_hydrate(EffectRecord, row))
                continue
            effect = EffectRecord(
                admission_id=outcome.admission_id,
                kind=kind,
                marker=effect_marker(outcome.admission_id, kind),
            )
            try:
                stored = await self._store.transact(
                    [RowOperation(key=key, payload=_dump(effect))]
                )
                effects.append(effect.model_copy(update={"version": stored[0].version}))
            except JournalConflictError:
                raced = await self._store.get_row(key)
                assert raced is not None
                effects.append(_hydrate(EffectRecord, raced))
        return effects

    async def list_effects(self, admission_id: str) -> list[EffectRecord]:
        rows = await self._store.list_rows(f"effect:{admission_id}:")
        return [_hydrate(EffectRecord, row) for row in rows]

    async def update_effect(self, effect: EffectRecord, **changes: Any) -> EffectRecord:
        updated = effect.model_copy(update={**changes, "updated_at": datetime.now(UTC)})
        key = _effect_key(effect.admission_id, effect.kind)
        row = await self._store.get_row(key)
        if row is None or row.version != effect.version:
            raise JournalConflictError(key)
        stored = await self._store.transact(
            [
                RowOperation(
                    key=key,
                    payload=_dump(updated),
                    expected_version=effect.version,
                    etag=row.etag,
                )
            ]
        )
        return updated.model_copy(update={"version": stored[0].version})

    async def mark_settled(self, record: SettlementRecord) -> SettlementRecord:
        """Settlement complete: outcome, admission, and issue agree."""
        if record.status is SettlementStatus.SETTLED:
            return record
        updated = record.model_copy(
            update={"status": SettlementStatus.SETTLED, "settled_at": datetime.now(UTC)}
        )
        row = await self._store.get_row(_outcome_key(record.admission_id))
        if row is None or row.version != record.version:
            raise JournalConflictError(record.admission_id)
        stored = await self._store.transact(
            [
                RowOperation(
                    key=_outcome_key(record.admission_id),
                    payload=_dump(updated),
                    expected_version=record.version,
                    etag=row.etag,
                )
            ]
        )
        await self.update_admission_retry(
            record.admission_id, status=AdmissionStatus.SETTLED
        )
        return updated.model_copy(update={"version": stored[0].version})


def _hydrate(model_type: Any, row: StoredRow) -> Any:
    """Row version is authoritative; payload version is a snapshot."""
    return model_type.model_validate(row.payload).model_copy(
        update={"version": row.version}
    )


def _dump(model: BaseModel) -> dict[str, Any]:
    data: dict[str, Any] = model.model_dump(mode="json")
    return data

