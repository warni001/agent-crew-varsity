"""Durable control-plane journal: deliveries, admissions, outcomes, effects.

One Azure Table partition (``control``) in the spend table holds every
row the receiver/settlement path needs, so a delivery, its admission,
and the issue pointer can commit in one Entity Group Transaction.
That atomicity is the dedup mechanism: a delivery is recorded exactly
once, an issue has exactly one current admission, and an outcome row
is written once. GitHub side effects are journaled as separate effect
rows and reconciled independently --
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
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Protocol, cast
from urllib.parse import quote

from azure.data.tables import TableEntity
from pydantic import BaseModel, ConfigDict, Field

from varsity.durations import CLAIM_STALE_AFTER
from varsity.failures import redact
from varsity.models import (
    EVIDENCE_ERROR_MAX_CHARS,
    EVIDENCE_REPORT_MAX_CHARS,
    EVIDENCE_TEST_OUTPUT_MAX_CHARS,
    RepoConfig,
    TaskOutcome,
    TaskStatus,
    bound_evidence,
)
from varsity.store import entity_int

__all__ = [
    "AdmissionRecord",
    "AdmissionStatus",
    "AzureTableControlStore",
    "CLAIM_STALE_AFTER",
    "ControlJournal",
    "ControlStore",
    "DeliveryRecord",
    "EffectKind",
    "EffectRecord",
    "EffectStatus",
    "InMemoryControlStore",
    "IssueState",
    "JournalConflictError",
    "SettlementRecord",
    "SettlementStatus",
    "StoredRow",
    "desired_effects",
    "validate_outcome_aggregate",
    "validate_outcome_payload",
]

PARTITION_KEY = "control"

_LOG = logging.getLogger(__name__)

# CLAIM_STALE_AFTER derives from the configured task limit in
# varsity/durations.py (issue #243).
# shortcut: a claim older than the task limit plus margin is
# presumed dead (hard-killed execution, no outcome will arrive);
# upgrade to a lease heartbeat if task limits grow.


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
    # Resolved at admission so a delayed job/queue run keeps the exact
    # toolchain and test command that were allowlisted for this repo.
    repo_config: RepoConfig | None = None
    status: AdmissionStatus = AdmissionStatus.PENDING_FENCE
    start_attempt: str | None = None
    execution_id: str | None = None
    # Task-execution claim (CAS): exactly one execution runs the
    # pipeline for an admission; see run_admission.
    claim_id: str | None = None
    claimed_at: datetime | None = None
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


# The pipeline outcome is varsity.models.TaskOutcome (slice B). It is
# journaled as its exact JSON payload -- no consumer-side copy, no
# alias adapter. Field/status sets derive from the model itself so
# they cannot drift from models.TaskOutcome.
TASK_OUTCOME_FIELDS = frozenset(TaskOutcome.model_fields)
TASK_OUTCOME_STATUSES = frozenset(status.value for status in TaskStatus)


def validate_outcome_payload(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Exact models.TaskOutcome payload, or fail loud. No aliases."""
    keys = set(outcome)
    if keys != TASK_OUTCOME_FIELDS:
        raise ValueError(
            "outcome payload fields differ from models.TaskOutcome: "
            f"missing={sorted(TASK_OUTCOME_FIELDS - keys)} "
            f"extra={sorted(keys - TASK_OUTCOME_FIELDS)}"
        )
    if outcome["status"] not in TASK_OUTCOME_STATUSES:
        raise ValueError(f"unknown task outcome status {outcome['status']!r}")
    for name in ("admission_id", "repo", "task_branch"):
        if not isinstance(outcome[name], str) or not outcome[name]:
            raise ValueError(f"outcome {name} must be a non-empty string")
    if not isinstance(outcome["issue_number"], int) or outcome["issue_number"] <= 0:
        raise ValueError("outcome issue_number must be a positive int")
    if not isinstance(outcome["cost_by_role"], Mapping):
        raise ValueError("outcome cost_by_role must be a mapping")
    if not isinstance(outcome["estimated_by_role"], Mapping):
        raise ValueError("outcome estimated_by_role must be a mapping")
    if not isinstance(outcome["findings"], list):
        raise ValueError("outcome findings must be a list")
    validate_outcome_aggregate(outcome)
    payload = dict(outcome)
    # Bounded evidence (issue #229): cap at the journal boundary
    # with the settlement render's existing limits, truncation
    # marked, so the journaled row and the comment agree and
    # neither grows unbounded. Deterministic, so a replayed
    # outcome still compares equal to the stored row.
    for name, cap, tail in (
        ("evidence_error", EVIDENCE_ERROR_MAX_CHARS, False),
        ("evidence_report", EVIDENCE_REPORT_MAX_CHARS, False),
        ("evidence_test_output", EVIDENCE_TEST_OUTPUT_MAX_CHARS, True),
    ):
        value = payload[name]
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"outcome {name} must be a string or None")
            payload[name] = bound_evidence(value, cap, tail=tail)
    return payload


def validate_outcome_aggregate(outcome: Mapping[str, Any]) -> None:
    """Journal totals reconcile in aggregate, or fail loud (#229).

    ``total_cost_usd`` must equal the sum of ``cost_by_role``
    exactly (Decimal, unrounded) whenever a per-role report
    exists; an empty per-role report is the sanctioned
    no-per-role-report shape and carries no aggregate to check.
    Tolerant of fields absent in old journaled outcomes, so
    settlement can run it on any stored row before trusting it.
    """
    cost_by_role = outcome.get("cost_by_role") or {}
    if not isinstance(cost_by_role, Mapping):
        raise ValueError("outcome cost_by_role must be a mapping")
    if not cost_by_role:
        return
    try:
        by_role_total = sum(
            (Decimal(str(value)) for value in cost_by_role.values()),
            Decimal(0),
        )
        total = Decimal(str(outcome.get("total_cost_usd") or 0))
    except InvalidOperation as exc:
        raise ValueError(f"outcome cost total is not a number: {exc}") from exc
    if by_role_total != total:
        raise ValueError(
            f"outcome cost total does not reconcile: total_cost_usd="
            f"{total} but cost_by_role sums to {by_role_total}"
        )


class SettlementStatus(StrEnum):
    PENDING = "pending"
    SETTLED = "settled"


class SettlementRecord(_Model):
    """Outcome row + settlement completion, kept distinct on purpose."""

    admission_id: str
    outcome: dict[str, Any]  # exact models.TaskOutcome JSON payload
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
    # Driver claim (CAS): exactly one settlement driver applies a
    # non-idempotent effect (the comment post); see claim_effect.
    claim_id: str | None = None
    claimed_at: datetime | None = None
    attempts: int = 0
    last_error: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: int = 0


def effect_marker(admission_id: str, kind: EffectKind) -> str:
    return f"<!-- varsity-settlement:{admission_id}:{kind.value} -->"


def desired_effects(outcome: Mapping[str, Any]) -> list[EffectKind]:
    """The deterministic effect set for an outcome, in apply order.

    Merged (or already merged in the kill race): done-note, clear
    any stall tag, close. Armed/ready/verified-draft: done-note
    and clear the tag, but the issue stays open -- pending
    delivery (awaiting collaborator approval, CI, merge, or
    manual merge, issue #10) is neither merged nor stalled, and
    closing or stall-tagging here would bury a PR that has not
    landed. Anything else: summary note and the stalled hold
    tag; the issue stays open for explicit re-admission by
    body edit.
    """
    status = outcome["status"]
    if status in ("merged", "already_merged"):
        return [EffectKind.COMMENT, EffectKind.REMOVE_STALLED, EffectKind.CLOSE_ISSUE]
    if status in ("armed", "ready", "verified_draft"):
        return [EffectKind.COMMENT, EffectKind.REMOVE_STALLED]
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

    async def get_entity(self, partition_key: str, row_key: str) -> TableEntity: ...

    # SDK: plain def returning AsyncItemPaged; list_entities has
    # no filter parameter (kwargs-only), filtering is query_entities.
    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> Any: ...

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
        from varsity.store import table_client_from_url

        return cls(cast(ControlTableClientLike, table_client_from_url(table_url)))

    @staticmethod
    def _entity(op: RowOperation, version: int) -> dict[str, Any]:
        # Chunked payload, agent-crew crew/ledger.py _serialize
        # shape: Azure caps a string property at 64 KiB UTF-16, so
        # one "payload" property breaks on a large outcome/findings
        # row. 30k-char PayloadNN chunks, read back joined; legacy
        # single-"payload" rows still read (see _from_entity).
        text = json.dumps(op.payload, sort_keys=True)
        if len(text) > 99 * 30000:
            raise ValueError("journal payload exceeds chunked property cap")
        return {
            "PartitionKey": PARTITION_KEY,
            "RowKey": _row_key(op.key),
            "journal_key": op.key,
            "version": version,
            **{
                f"Payload{i // 30000:02}": text[i : i + 30000]
                for i in range(0, len(text), 30000)
            },
        }

    @staticmethod
    def _from_entity(entity: TableEntity) -> StoredRow:
        return StoredRow(
            key=str(entity["journal_key"]),
            payload=dict(
                json.loads(
                    "".join(
                        str(entity[k])
                        for k in sorted(entity)
                        if k.startswith("Payload")
                    )
                    or str(entity["payload"])
                )
            ),
            version=entity_int(entity["version"]),
            # SDK TableEntity: etag lives in .metadata, not a key.
            etag=(
                str(entity.metadata["etag"])
                if entity.metadata.get("etag") is not None
                else None
            ),
        )

    async def get_row(self, key: str) -> StoredRow | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            entity = await self._client.get_entity(PARTITION_KEY, _row_key(key))
        except ResourceNotFoundError:
            return None
        return self._from_entity(entity)

    async def list_rows(self, prefix: str) -> list[StoredRow]:
        # RowKey range query (issue #12): the prefix range is
        # server-side, so a list is bounded by its own prefix, not
        # the whole control partition. Range form per Azure Tables
        # query docs (ge/lt on RowKey; parameters auto-quoted).
        # Client-side startswith stays as the exactness check --
        # quoting can widen the range, never narrow the result.
        low = _row_key(prefix)
        high = low[:-1] + chr(ord(low[-1]) + 1) if low else low
        rows: list[StoredRow] = []
        # query_entities is AsyncItemPaged: async-for follows the
        # SDK continuation tokens to exhaustion (issue #229).
        async for entity in self._client.query_entities(
            "PartitionKey eq @partition and RowKey ge @low "
            "and RowKey lt @high",
            parameters={"partition": PARTITION_KEY, "low": low, "high": high},
        ):
            try:
                row = self._from_entity(entity)
            except Exception as exc:
                # Per-record fault isolation (#229): one malformed
                # entity is reported and skipped, never wedging
                # discovery for every other record. RowKey is the
                # pointer to investigate.
                _LOG.warning(
                    "malformed journal entity %s isolated: %s: %s",
                    entity.get("RowKey"),
                    type(exc).__name__,
                    redact(str(exc)),
                )
                continue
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


_CREW_SLOT_KEY = "crew-slot"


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
        return _hydrate_list(AdmissionRecord, rows, "admission")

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
        # Version and etag bind from the same read: mixing an earlier
        # expected_version with a fresh etag defeats CAS (the write
        # succeeds against a row that already moved, version going
        # backwards). If the row moved since the caller's read, that
        # is a conflict for the caller to re-classify, not a write.
        issue_row = await self._store.get_row(_issue_key(admission.repo, admission.issue_number))
        if (issue_row is None) != (expected_issue is None) or (
            issue_row is not None
            and expected_issue is not None
            and issue_row.version != expected_issue.version
        ):
            raise JournalConflictError(
                _issue_key(admission.repo, admission.issue_number)
            )
        issue = IssueState(
            repo=admission.repo,
            issue_number=admission.issue_number,
            current_admission_id=admission.admission_id,
            generation=admission.generation,
            status=admission.status.value,
            version=issue_row.version if issue_row else 0,
        )
        operations = [
            RowOperation(key=_delivery_key(delivery.delivery_id), payload=_dump(delivery)),
            RowOperation(key=_admission_key(admission.admission_id), payload=_dump(admission)),
            RowOperation(
                key=_issue_key(admission.repo, admission.issue_number),
                payload=_dump(issue),
                expected_version=issue_row.version if issue_row else None,
                etag=issue_row.etag if issue_row else None,
            ),
        ]
        stored = await self._store.transact(operations)
        return admission.model_copy(update={"version": stored[1].version})

    async def claim_crew_slot(
        self,
        admission_id: str,
        *,
        can_steal: Callable[[AdmissionRecord | None], bool],
    ) -> bool:
        """Atomically claim the one crew-wide execution slot (issue #8).

        One slot row in the control partition; claiming is a create
        or a CAS steal, so concurrent receivers cannot both win.
        A steal binds the holder admission row's version in the
        same transaction: if the holder moved (e.g. a START_FAILED
        holder retrying into STARTING) since it was read, the
        steal conflicts and re-evaluates instead of double-running.
        The slot is never explicitly released -- the next claimant
        steals it once ``can_steal`` judges the holder done/stale.
        """
        for _ in range(5):
            slot = await self._store.get_row(_CREW_SLOT_KEY)
            if slot is None:
                try:
                    await self._store.transact(
                        [
                            RowOperation(
                                key=_CREW_SLOT_KEY,
                                payload={"admission_id": admission_id},
                            )
                        ]
                    )
                except JournalConflictError:
                    continue
                return True
            holder_id = str(slot.payload.get("admission_id") or "")
            if holder_id == admission_id:
                return True
            holder_row = (
                await self._store.get_row(_admission_key(holder_id))
                if holder_id
                else None
            )
            holder = (
                _hydrate(AdmissionRecord, holder_row) if holder_row else None
            )
            if not can_steal(holder):
                return False
            operations = [
                RowOperation(
                    key=_CREW_SLOT_KEY,
                    payload={"admission_id": admission_id},
                    expected_version=slot.version,
                    etag=slot.etag,
                )
            ]
            if holder_row is not None:
                # Rewrite unchanged: binds the steal to the holder
                # state just judged stealable.
                operations.append(
                    RowOperation(
                        key=_admission_key(holder_id),
                        payload=dict(holder_row.payload),
                        expected_version=holder_row.version,
                        etag=holder_row.etag,
                    )
                )
            try:
                await self._store.transact(operations)
            except JournalConflictError:
                continue
            return True
        raise JournalConflictError("crew slot kept moving")

    async def _admission_operations(
        self, admission: AdmissionRecord, **changes: Any
    ) -> tuple[AdmissionRecord, list[RowOperation]]:
        """CAS ops for an admission update + issue-status mirror.

        Callers fold these into a larger transaction (outcome
        record, settlement completion) so admission, issue pointer,
        and outcome commit in one Entity Group Transaction or not
        at all -- a crash between separate writes is what wedged
        admissions in OUTCOME_RECORDED (issue #11).
        """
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
        # One read binds issue state, version, and etag together.
        issue_row = await self._store.get_row(
            _issue_key(admission.repo, admission.issue_number)
        )
        issue = _hydrate(IssueState, issue_row) if issue_row else None
        if issue is not None and issue.current_admission_id == admission.admission_id:
            assert issue_row is not None
            mirrored = issue.model_copy(update={"status": updated.status.value})
            operations.append(
                RowOperation(
                    key=_issue_key(admission.repo, admission.issue_number),
                    payload=_dump(mirrored),
                    expected_version=issue_row.version,
                    etag=issue_row.etag,
                )
            )
        return updated, operations

    async def update_admission(
        self, admission: AdmissionRecord, **changes: Any
    ) -> AdmissionRecord:
        """CAS-update an admission and mirror status onto the issue row."""
        updated, operations = await self._admission_operations(admission, **changes)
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

    async def transition_admission(
        self,
        admission_id: str,
        condition: Callable[[AdmissionRecord], bool],
        **changes: Any,
    ) -> AdmissionRecord | None:
        """CAS transition guarded by a condition on the fresh row.

        Returns None when the condition does not hold (another
        execution already claimed/started/settled it); retries only
        on version conflicts, re-checking the condition each time.
        This is the claim primitive: check and write cannot split.
        """
        for _ in range(5):
            current = await self.get_admission(admission_id)
            if current is None or not condition(current):
                return None
            try:
                return await self.update_admission(current, **changes)
            except JournalConflictError:
                continue
        raise JournalConflictError(f"admission {admission_id} kept moving")

    async def claim_execution(
        self,
        admission_id: str,
        condition: Callable[[AdmissionRecord], bool],
        **changes: Any,
    ) -> AdmissionRecord | None:
        """Slot-bound execution claim: admission CAS + slot row, one txn.

        The claim lands only while the crew slot names this
        admission (or no slot row exists yet, in which case the
        claim creates it naming this admission). Admission row,
        issue mirror, and slot rewrite commit in one transaction:
        a slot stolen while this execution was slow to claim makes
        the claim fail instead of double-running beside the thief.
        Returns None when the condition does not hold or the slot
        names another admission; retries only on version conflicts,
        re-checking both each time.
        """
        for _ in range(5):
            current = await self.get_admission(admission_id)
            if current is None or not condition(current):
                return None
            slot = await self._store.get_row(_CREW_SLOT_KEY)
            if slot is not None and str(
                slot.payload.get("admission_id") or ""
            ) != admission_id:
                return None
            try:
                updated, operations = await self._admission_operations(
                    current, **changes
                )
            except JournalConflictError:
                continue
            operations.append(
                RowOperation(
                    key=_CREW_SLOT_KEY,
                    payload={"admission_id": admission_id},
                    expected_version=slot.version if slot else None,
                    etag=slot.etag if slot else None,
                )
            )
            try:
                stored = await self._store.transact(operations)
            except JournalConflictError:
                continue
            return updated.model_copy(update={"version": stored[0].version})
        raise JournalConflictError(f"admission {admission_id} kept moving")

    # outcomes / effects

    async def get_outcome(self, admission_id: str) -> SettlementRecord | None:
        row = await self._store.get_row(_outcome_key(admission_id))
        return _hydrate(SettlementRecord, row) if row else None

    async def list_outcomes(self) -> list[SettlementRecord]:
        rows = await self._store.list_rows("outcome:")
        return _hydrate_list(SettlementRecord, rows, "outcome")

    async def record_outcome(
        self,
        outcome: Mapping[str, Any],
        *,
        admission_condition: Callable[[AdmissionRecord], bool] | None = None,
    ) -> SettlementRecord:
        """Write the outcome row once. A replay returns the stored row.

        The outcome is the settlement input; a second, different
        outcome for the same admission is a bug and fails loud
        rather than silently replacing what settlement already read.

        Outcome, admission status, and issue mirror commit in one
        transaction: a crash cannot leave an outcome journaled
        under a still-RUNNING admission (or vice versa).
        ``admission_condition`` is re-checked against the fresh
        admission row on every CAS retry (the dead-RUNNING sweep
        passes its staleness test, so a task that turns out alive
        is never settled out from under itself).
        """
        payload = validate_outcome_payload(outcome)
        admission_id = str(payload["admission_id"])
        for _ in range(5):
            existing = await self.get_outcome(admission_id)
            if existing is not None:
                if existing.outcome != payload:
                    raise JournalConflictError(
                        f"outcome for {admission_id} already recorded differently"
                    )
                # Repair a pre-atomicity crash: outcome journaled,
                # admission never moved out of RUNNING. Guarded
                # transition, never a blind write: a concurrent
                # settlement may already have settled it.
                await self.transition_admission(
                    admission_id,
                    lambda current: current.status
                    not in (
                        AdmissionStatus.OUTCOME_RECORDED,
                        AdmissionStatus.SETTLED,
                    ),
                    status=AdmissionStatus.OUTCOME_RECORDED,
                )
                return existing
            admission = await self.get_admission(admission_id)
            if (
                admission_condition is not None
                and admission is not None
                and not admission_condition(admission)
            ):
                raise JournalConflictError(
                    f"admission {admission_id} no longer meets the "
                    "outcome-record condition"
                )
            record = SettlementRecord(admission_id=admission_id, outcome=payload)
            operations = [
                RowOperation(key=_outcome_key(admission_id), payload=_dump(record))
            ]
            try:
                if (
                    admission is not None
                    and admission.status is not AdmissionStatus.SETTLED
                ):
                    _, admission_ops = await self._admission_operations(
                        admission, status=AdmissionStatus.OUTCOME_RECORDED
                    )
                    operations.extend(admission_ops)
                stored = await self._store.transact(operations)
            except JournalConflictError:
                continue
            return record.model_copy(update={"version": stored[0].version})
        raise JournalConflictError(f"outcome {admission_id} kept moving")

    async def ensure_effects(
        self, outcome: Mapping[str, Any]
    ) -> list[EffectRecord]:
        """Create any missing effect rows for the outcome's effect set."""
        admission_id = str(outcome["admission_id"])
        effects: list[EffectRecord] = []
        for kind in desired_effects(outcome):
            key = _effect_key(admission_id, kind)
            row = await self._store.get_row(key)
            if row is not None:
                effects.append(_hydrate(EffectRecord, row))
                continue
            effect = EffectRecord(
                admission_id=admission_id,
                kind=kind,
                marker=effect_marker(admission_id, kind),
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
        return _hydrate_list(EffectRecord, rows, "effect")

    async def list_all_effects(self) -> dict[str, list[EffectRecord]]:
        """Every effect row in one prefix scan, grouped (issue #12).

        Reconcile used to list_effects per settled record -- each a
        partition scan, O(settled x partition) per minute. One
        bounded scan serves the whole sweep.
        """
        grouped: dict[str, list[EffectRecord]] = {}
        for effect in _hydrate_list(
            EffectRecord, await self._store.list_rows("effect:"), "effect"
        ):
            grouped.setdefault(effect.admission_id, []).append(effect)
        return grouped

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

    async def get_effect(
        self, admission_id: str, kind: EffectKind
    ) -> EffectRecord | None:
        row = await self._store.get_row(_effect_key(admission_id, kind))
        return _hydrate(EffectRecord, row) if row else None

    async def update_effect_retry(
        self, admission_id: str, kind: EffectKind, **changes: Any
    ) -> EffectRecord:
        """update_effect with CAS retry against the fresh row."""
        for _ in range(5):
            current = await self.get_effect(admission_id, kind)
            if current is None:
                raise JournalConflictError(f"unknown effect {admission_id}:{kind}")
            try:
                return await self.update_effect(current, **changes)
            except JournalConflictError:
                continue
        raise JournalConflictError(f"effect {admission_id}:{kind} kept moving")

    async def claim_effect(
        self,
        admission_id: str,
        kind: EffectKind,
        claim_id: str,
        *,
        now: datetime,
        stale_after: timedelta,
    ) -> EffectRecord | None:
        """CAS-claim one effect for this driver; None if another holds it.

        Check-then-post without a claim is how two concurrent
        settlement drivers duplicate the done-note comment. A claim
        older than ``stale_after`` may be taken over: its driver
        died mid-effect and the marker read decides whether the
        post landed.
        """
        for _ in range(5):
            current = await self.get_effect(admission_id, kind)
            if current is None or current.status is EffectStatus.VERIFIED:
                return None
            if current.claim_id == claim_id:
                return current
            if (
                current.claim_id is not None
                and current.claimed_at is not None
                and now - current.claimed_at < stale_after
            ):
                return None
            try:
                return await self.update_effect(
                    current, claim_id=claim_id, claimed_at=now
                )
            except JournalConflictError:
                continue
        raise JournalConflictError(f"effect {admission_id}:{kind} kept moving")

    async def mark_settled(self, record: SettlementRecord) -> SettlementRecord:
        """Settlement complete: outcome, admission, and issue agree.

        One transaction for all three rows, re-read fresh on CAS
        retry; idempotent, and repairs a pre-atomicity crash that
        settled the outcome row but left the admission behind.
        """
        for _ in range(5):
            current = await self.get_outcome(record.admission_id)
            if current is None:
                raise JournalConflictError(record.admission_id)
            admission = await self.get_admission(record.admission_id)
            operations: list[RowOperation] = []
            updated = current
            if current.status is not SettlementStatus.SETTLED:
                updated = current.model_copy(
                    update={
                        "status": SettlementStatus.SETTLED,
                        "settled_at": datetime.now(UTC),
                    }
                )
                row = await self._store.get_row(_outcome_key(record.admission_id))
                if row is None or row.version != current.version:
                    continue
                operations.append(
                    RowOperation(
                        key=_outcome_key(record.admission_id),
                        payload=_dump(updated),
                        expected_version=current.version,
                        etag=row.etag,
                    )
                )
            try:
                if (
                    admission is not None
                    and admission.status is not AdmissionStatus.SETTLED
                ):
                    _, admission_ops = await self._admission_operations(
                        admission, status=AdmissionStatus.SETTLED
                    )
                    operations.extend(admission_ops)
                if not operations:
                    return current
                stored = await self._store.transact(operations)
            except JournalConflictError:
                continue
            if updated is not current:
                return updated.model_copy(update={"version": stored[0].version})
            return current
        raise JournalConflictError(f"outcome {record.admission_id} kept moving")


def _hydrate_list(model_type: Any, rows: list[StoredRow], kind: str) -> list[Any]:
    """Hydrate a discovery list with per-record fault isolation.

    One malformed journal row is isolated and reported (key +
    redacted error) while every other record still settles /
    admits (issue #229); the bad row stays in the journal for
    investigation, it is not deleted or silently repaired.
    Single-row reads (get_*) still fail loud.
    """
    records: list[Any] = []
    for row in rows:
        try:
            records.append(_hydrate(model_type, row))
        except Exception as exc:
            _LOG.warning(
                "malformed journal %s row %s isolated: %s: %s",
                kind,
                row.key,
                type(exc).__name__,
                redact(str(exc)),
            )
    return records


def _hydrate(model_type: Any, row: StoredRow) -> Any:
    """Row version is authoritative; payload version is a snapshot."""
    return model_type.model_validate(row.payload).model_copy(
        update={"version": row.version}
    )


def _dump(model: BaseModel) -> dict[str, Any]:
    data: dict[str, Any] = model.model_dump(mode="json")
    return data

