"""Kill fence: durable, externally enforced cancellation (spike #1).

The failure this exists to prevent: the old crew's #415 in-flight run
ignored a kill/delete order and merged. Stopping the task job does not
disarm GitHub auto-merge -- GitHub merges when requirements complete,
whether or not any crew process is alive -- and the old disarm was a
cooperative ``finally`` a hard-killed job may never run.

Design invariants:

1. **Intent before effect.** Ship intent (repo, PR number, head SHA) is
   persisted *before* auto-merge is armed, and cancellation intent is
   persisted *before* the job is stopped. No record therefore means
   "never armed", and a cancel record names exactly which PR an
   external actor must disarm. Nothing needed for enforcement lives
   only in the task job's memory.
2. **Enforcement is external.** ``request_cancel`` and ``reconcile``
   run outside the task job (receiver / liveness process). The job's
   cooperation is never required; its hard death changes nothing.
3. **Verify by reading, never by trusting the disarm call.** A disarm
   response can be lost after GitHub applied it, or fail after GitHub
   merged instead. Terminal state is assigned only from a fresh read
   of PR state.
4. **Every cancel ends classified.** Terminal states are
   ``DISARMED_VERIFIED``, ``ALREADY_MERGED``, and ``CLOSED_UNMERGED``.
   Until one is reached the record stays ``CANCEL_REQUESTED`` and the
   reconciler keeps driving it. There is no silent outcome.
5. **Admission stops first.** A cancelled admission (or the global
   stop row) refuses new admissions and refuses to arm. The arm path
   re-checks after arming, so a cancel that lands mid-arm is caught
   by the armer itself, and by the reconciler regardless. A global
   stop also cancels every existing admission, disarming ARMING/
   ARMED PRs; reconcile under a global stop finishes any of that a
   dead stop driver left behind.

The irreducible race, stated plainly: once auto-merge is armed, if
merge requirements complete before the disarm reaches GitHub, GitHub
merges. No client-side fence can retract that; ``ALREADY_MERGED`` is
the honest terminal state for it, reported loudly, never folded into
"cancelled". What the fence guarantees is that the window is only
that race -- kill intent is durable the moment it is recorded,
disarm does not depend on the dying job, and the outcome is always
verified and classified. If that residual race is unacceptable, the
consequence per FEATURE-MAP.md is that unattended auto-merge stays
disabled; branch protection alone is not the fallback.

Persistence shape: one row per admission in Azure Table storage
(PartitionKey ``fence``, RowKey = admission id), ETag compare-and-swap
on every transition so concurrent armer/canceller/reconciler writes
cannot silently overwrite each other. ``InMemoryFenceStore`` carries
the same CAS semantics for offline tests.
"""

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from azure.data.tables import TableEntity

from varsity.store import entity_int

__all__ = [
    "GLOBAL_STOP_ID",
    "AdmissionRefusedError",
    "AzureTableFenceStore",
    "CancelOutcome",
    "FenceRecord",
    "FenceState",
    "FenceStore",
    "GitHubMergeClient",
    "InMemoryFenceStore",
    "KillFence",
    "PullRequestState",
    "VersionConflictError",
]

GLOBAL_STOP_ID = "__global_stop__"
PARTITION_KEY = "fence"

_LOG = logging.getLogger(__name__)


class FenceState(StrEnum):
    ACTIVE = "active"  # admitted; no ship intent recorded yet
    ARMING = "arming"  # ship intent durable; arm may or may not have run
    ARMED = "armed"  # auto-merge arm confirmed by the ship step
    CANCEL_REQUESTED = "cancel_requested"  # kill intent durable; not yet terminal
    DISARMED_VERIFIED = "disarmed_verified"  # terminal: read back not armed, not merged
    ALREADY_MERGED = "already_merged"  # terminal, irreversible: merged before disarm landed
    CLOSED_UNMERGED = "closed_unmerged"  # terminal: PR closed without merging

    @property
    def terminal(self) -> bool:
        return self in (
            FenceState.DISARMED_VERIFIED,
            FenceState.ALREADY_MERGED,
            FenceState.CLOSED_UNMERGED,
        )


@dataclass(frozen=True, kw_only=True)
class FenceRecord:
    admission_id: str
    state: FenceState
    repo: str | None = None
    pr_number: int | None = None
    head_sha: str | None = None
    version: int = 0
    updated_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class PullRequestState:
    """PR state as read back from GitHub; the only basis for terminal state."""

    merged: bool
    closed: bool
    auto_merge_armed: bool
    head_sha: str


@dataclass(frozen=True, kw_only=True)
class CancelOutcome:
    admission_id: str
    state: FenceState

    @property
    def terminal(self) -> bool:
        return self.state.terminal


class AdmissionRefusedError(RuntimeError):
    """Admission or arming refused because the fence is cancelled/stopped."""


class VersionConflictError(RuntimeError):
    """CAS write lost to a concurrent transition; re-read and retry."""


class FenceStore(Protocol):
    """Durable fence rows, outside the task job. Writes are CAS on version."""

    async def get(self, admission_id: str) -> FenceRecord | None: ...

    async def create(self, record: FenceRecord) -> FenceRecord:
        """Insert a new row; raise VersionConflictError if it exists."""
        ...

    async def put(self, record: FenceRecord, *, expected_version: int) -> FenceRecord:
        """Replace a row iff its stored version is ``expected_version``."""
        ...

    async def list_records(self) -> list[FenceRecord]: ...


class GitHubMergeClient(Protocol):
    """The slice of GitHub the fence needs.

    Real implementation: GraphQL ``enablePullRequestAutoMerge`` with
    ``expectedHeadOid`` pinning the approved head, and
    ``disablePullRequestAutoMerge``. Both are idempotent from the
    fence's point of view because terminal state comes from
    ``get_pull_request``, never from these calls' responses.
    """

    async def get_pull_request(self, repo: str, pr_number: int) -> PullRequestState: ...

    async def arm_auto_merge(self, repo: str, pr_number: int, head_sha: str) -> None: ...

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None: ...


class InMemoryFenceStore:
    """FenceStore with the same CAS semantics as the Table store, for tests.

    Records are immutable and replaced wholesale, so a "dead job" in a
    test is just a discarded KillFence; the store (like Table storage)
    survives it.
    """

    def __init__(self) -> None:
        self._rows: dict[str, FenceRecord] = {}

    async def get(self, admission_id: str) -> FenceRecord | None:
        return self._rows.get(admission_id)

    async def create(self, record: FenceRecord) -> FenceRecord:
        if record.admission_id in self._rows:
            raise VersionConflictError(record.admission_id)
        stored = replace(record, version=1, updated_at=datetime.now(UTC))
        self._rows[record.admission_id] = stored
        return stored

    async def put(self, record: FenceRecord, *, expected_version: int) -> FenceRecord:
        current = self._rows.get(record.admission_id)
        if current is None or current.version != expected_version:
            raise VersionConflictError(record.admission_id)
        stored = replace(record, version=expected_version + 1, updated_at=datetime.now(UTC))
        self._rows[record.admission_id] = stored
        return stored

    async def list_records(self) -> list[FenceRecord]:
        return list(self._rows.values())


class FenceTableClientLike(Protocol):
    """The slice of azure.data.tables.aio.TableClient the fence store uses."""

    async def get_entity(self, partition_key: str, row_key: str) -> TableEntity: ...

    async def create_entity(self, entity: dict[str, Any]) -> dict[str, Any]: ...

    async def update_entity(
        self, entity: dict[str, Any], *, mode: Any, etag: str, match_condition: Any
    ) -> dict[str, Any]: ...

    # SDK: plain def returning AsyncItemPaged; list_entities has
    # no filter parameter (kwargs-only), filtering is query_entities.
    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> Any: ...


def _to_entity(record: FenceRecord) -> dict[str, Any]:
    entity: dict[str, Any] = {
        "PartitionKey": PARTITION_KEY,
        "RowKey": record.admission_id,
        "state": record.state.value,
        "version": record.version,
    }
    if record.repo is not None:
        entity["repo"] = record.repo
    if record.pr_number is not None:
        entity["pr_number"] = record.pr_number
    if record.head_sha is not None:
        entity["head_sha"] = record.head_sha
    return entity


def _from_entity(entity: dict[str, Any]) -> FenceRecord:
    return FenceRecord(
        admission_id=str(entity["RowKey"]),
        state=FenceState(str(entity["state"])),
        repo=str(entity["repo"]) if entity.get("repo") is not None else None,
        pr_number=entity_int(entity["pr_number"]) if entity.get("pr_number") is not None else None,
        head_sha=str(entity["head_sha"]) if entity.get("head_sha") is not None else None,
        version=entity_int(entity["version"]),
    )


class AzureTableFenceStore:
    """FenceStore over Azure Table storage. Fake-tested, not live-tested.

    CAS is the entity ETag with If-Match; ``version`` is carried in the
    row so the protocol-level expected_version check is explicit and
    identical to the in-memory store's semantics.
    """

    def __init__(self, client: FenceTableClientLike) -> None:
        self._client = client
        self._etags: dict[str, str] = {}

    async def get(self, admission_id: str) -> FenceRecord | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            entity = await self._client.get_entity(PARTITION_KEY, admission_id)
        except ResourceNotFoundError:
            return None
        # SDK TableEntity: etag lives in .metadata, not a key.
        etag = entity.metadata.get("etag")
        if etag is not None:
            self._etags[admission_id] = str(etag)
        return _from_entity(entity)

    async def create(self, record: FenceRecord) -> FenceRecord:
        from azure.core.exceptions import ResourceExistsError

        stored = replace(record, version=1)
        try:
            result = await self._client.create_entity(_to_entity(stored))
        except ResourceExistsError as exc:
            raise VersionConflictError(record.admission_id) from exc
        # create/update return a header mapping carrying "etag"
        # (SDK _trim_service_metadata), unlike entity reads.
        etag = result.get("etag")
        if etag is not None:
            self._etags[record.admission_id] = str(etag)
        return stored

    async def put(self, record: FenceRecord, *, expected_version: int) -> FenceRecord:
        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceModifiedError
        from azure.data.tables import UpdateMode

        current = await self.get(record.admission_id)
        if current is None or current.version != expected_version:
            raise VersionConflictError(record.admission_id)
        stored = replace(record, version=expected_version + 1)
        etag = self._etags.get(record.admission_id)
        if etag is None:
            # Row exists but no etag was read for it: CAS cannot be
            # honored, so this is a conflict, never a blind write.
            raise VersionConflictError(record.admission_id)
        try:
            # REPLACE, agent-crew dispatch commit shape: SDK default
            # is MERGE, which would leave stale repo/pr_number/
            # head_sha properties standing when a record clears them
            # (_to_entity omits None fields).
            result = await self._client.update_entity(
                _to_entity(stored),
                mode=UpdateMode.REPLACE,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except ResourceModifiedError as exc:
            raise VersionConflictError(record.admission_id) from exc
        etag = result.get("etag")
        if etag is not None:
            self._etags[record.admission_id] = str(etag)
        return stored

    async def list_records(self) -> list[FenceRecord]:
        # Production prunes rows once the PR is closed/merged and a
        # retention window passes; the audit sweep only needs rows
        # whose PR could still be armed.
        records: list[FenceRecord] = []
        async for entity in self._client.query_entities(
            "PartitionKey eq @partition", parameters={"partition": PARTITION_KEY}
        ):
            records.append(_from_entity(entity))
        return records


class KillFence:
    """Fence operations. One instance per process; state lives in the store.

    The task job uses ``admit``/``arm_auto_merge``; the external killer
    and reconciler use ``request_cancel``/``request_global_stop``/
    ``reconcile``. Same class, different processes, shared store.
    """

    def __init__(self, store: FenceStore, github: GitHubMergeClient) -> None:
        self._store = store
        self._github = github

    async def admit(self, admission_id: str) -> FenceRecord:
        """Open an admission, unless stopped or previously cancelled."""
        await self._refuse_if_globally_stopped()
        existing = await self._store.get(admission_id)
        if existing is not None:
            if existing.state is FenceState.ACTIVE:
                return existing
            raise AdmissionRefusedError(
                f"admission {admission_id} is {existing.state.value}; "
                "re-admission needs a fresh admission id"
            )
        try:
            return await self._store.create(
                FenceRecord(admission_id=admission_id, state=FenceState.ACTIVE)
            )
        except VersionConflictError:
            # Lost a create race; the winner's row decides.
            return await self.admit(admission_id)

    async def cancellation_requested(self, admission_id: str) -> bool:
        """Durable kill intent for this admission, or a global stop.

        ARMING/ARMED are the admission's own ship progress, not
        cancellation; a missing record is not cancellation either
        (``admit`` has not run yet, and it refuses a cancel record
        or global stop itself). CANCEL_REQUESTED and every terminal
        state mean an operator cancelled: DISARMED_VERIFIED with no
        PR is where a cancel of a running, unshipped admission
        lands, and the pipeline must still stop spending.
        """
        if await self._globally_stopped():
            return True
        record = await self._store.get(admission_id)
        return record is not None and (
            record.state is FenceState.CANCEL_REQUESTED or record.state.terminal
        )

    async def check_not_cancelled(self, admission_id: str) -> None:
        """Refuse a billable/publishing stage after operator cancel."""
        if await self.cancellation_requested(admission_id):
            raise AdmissionRefusedError(
                f"admission {admission_id} cancelled by operator"
            )

    async def arm_auto_merge(
        self, admission_id: str, *, repo: str, pr_number: int, head_sha: str
    ) -> FenceRecord:
        """Record ship intent, arm, re-check: the only sanctioned arm path.

        Raises AdmissionRefusedError without arming if the admission is
        cancelled or globally stopped. If cancellation lands while the
        arm call is in flight, this disarms again before returning and
        raises AdmissionRefusedError; the reconciler is the backstop if
        this process dies first.
        """
        await self._refuse_if_globally_stopped()
        record = await self._transition(
            admission_id,
            allowed=(FenceState.ACTIVE, FenceState.ARMING),
            state=FenceState.ARMING,
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
        )
        await self._github.arm_auto_merge(repo, pr_number, head_sha)
        try:
            return await self._transition(
                admission_id,
                allowed=(FenceState.ARMING,),
                state=FenceState.ARMED,
                expected=record,
            )
        except AdmissionRefusedError:
            # Cancel landed mid-arm. Undo our own arm, verify, report.
            await self._drive_to_terminal(admission_id, attempts=3)
            raise

    async def request_cancel(self, admission_id: str, *, attempts: int = 3) -> CancelOutcome:
        """Persist kill intent, then drive to a verified terminal state.

        Safe to call from outside the task job, before or after the job
        is stopped, and safe to repeat. A non-terminal outcome means
        the PR is still armed (or GitHub unreachable): keep reconciling,
        do not report the task as cancelled.
        """
        record = await self._store.get(admission_id)
        if record is None:
            # No record => never admitted, therefore never armed
            # (invariant 1). Still record the cancel so a late arm
            # attempt for this id is refused.
            try:
                record = await self._store.create(
                    FenceRecord(
                        admission_id=admission_id, state=FenceState.CANCEL_REQUESTED
                    )
                )
            except VersionConflictError:
                record = await self._store.get(admission_id)
                assert record is not None
        if record.state in (FenceState.ALREADY_MERGED, FenceState.CLOSED_UNMERGED):
            return CancelOutcome(admission_id=admission_id, state=record.state)
        if record.state is FenceState.DISARMED_VERIFIED and record.pr_number is None:
            return CancelOutcome(admission_id=admission_id, state=record.state)
        if record.state not in (FenceState.CANCEL_REQUESTED, FenceState.DISARMED_VERIFIED):
            record = await self._force_state(record, FenceState.CANCEL_REQUESTED)
        return await self._drive_to_terminal(admission_id, attempts=attempts)

    async def request_global_stop(
        self, *, attempts: int = 3
    ) -> list[CancelOutcome]:
        """Stop everything: refuse new admissions/arms, disarm existing.

        The stop row is written first, so no new admission or arm can
        start while the sweep runs. Then every existing admission is
        cancelled -- ACTIVE included, because an arm that passed its
        stop check just before the row landed is still ACTIVE until
        its ARMING transition, and cancelling it makes that
        transition refuse instead of arming. ARMING/ARMED records are
        disarmed and verified; DISARMED_VERIFIED records with a PR
        are re-audited for a late arm. One record's GitHub failure
        does not block the rest: its outcome stays nonterminal and
        reconcile keeps driving it.
        """
        existing = await self._store.get(GLOBAL_STOP_ID)
        if existing is None:
            try:
                await self._store.create(
                    FenceRecord(
                        admission_id=GLOBAL_STOP_ID, state=FenceState.CANCEL_REQUESTED
                    )
                )
            except VersionConflictError:
                existing = await self._store.get(GLOBAL_STOP_ID)
                assert existing is not None
                if existing.state is not FenceState.CANCEL_REQUESTED:
                    await self._force_state(existing, FenceState.CANCEL_REQUESTED)
        elif existing.state is not FenceState.CANCEL_REQUESTED:
            await self._force_state(existing, FenceState.CANCEL_REQUESTED)
        outcomes: list[CancelOutcome] = []
        for record in await self._store.list_records():
            if record.admission_id == GLOBAL_STOP_ID:
                continue
            if record.state.terminal and not (
                record.state is FenceState.DISARMED_VERIFIED
                and record.pr_number is not None
            ):
                continue
            outcomes.append(
                await self._cancel_quietly(record.admission_id, attempts=attempts)
            )
        return outcomes

    async def reconcile(self, *, attempts: int = 3) -> list[CancelOutcome]:
        """Drive cancels to terminal and audit supposedly-disarmed PRs.

        Run by the external process on a timer and after any kill, so a
        cancel whose driver died mid-disarm is finished by the next pass.

        The audit half closes the arm-in-flight race: a cancel driver
        can read "not armed" and record DISARMED_VERIFIED while the
        ship step's arm call is still in flight, after which the arm
        lands. GitHub offers no compare-and-swap between arm and
        disarm, so the fence instead re-reads every PR carrying kill
        intent -- CANCEL_REQUESTED, or DISARMED_VERIFIED with a PR to
        audit; a late arm is disarmed, and if it merged first the
        record is corrected to ALREADY_MERGED. The outcome is still
        always disarm-or-already-merged, never silent.

        Under a global stop every non-terminal record carries kill
        intent, ARMING and ARMED included: a stop driver that died
        after writing the stop row but before disarming is finished
        here. Without kill intent an ARMING/ARMED record is a live
        ship, not something reconcile disarms on its own.
        """
        stopped = await self._globally_stopped()
        outcomes: list[CancelOutcome] = []
        for record in await self._store.list_records():
            if record.admission_id == GLOBAL_STOP_ID:
                continue
            if stopped:
                drive = not record.state.terminal or (
                    record.state is FenceState.DISARMED_VERIFIED
                    and record.pr_number is not None
                )
            else:
                drive = record.state is FenceState.CANCEL_REQUESTED or (
                    record.state is FenceState.DISARMED_VERIFIED
                    and record.pr_number is not None
                )
            if drive:
                outcomes.append(
                    await self._cancel_quietly(record.admission_id, attempts=attempts)
                )
        return outcomes

    async def _cancel_quietly(
        self, admission_id: str, *, attempts: int
    ) -> CancelOutcome:
        """request_cancel with per-record failure isolation for sweeps."""
        try:
            return await self.request_cancel(admission_id, attempts=attempts)
        except Exception:
            _LOG.exception("fence cancel failed for %s; reconcile retries", admission_id)
            record = await self._store.get(admission_id)
            state = record.state if record is not None else FenceState.CANCEL_REQUESTED
            return CancelOutcome(admission_id=admission_id, state=state)

    async def _globally_stopped(self) -> bool:
        stop = await self._store.get(GLOBAL_STOP_ID)
        return stop is not None and stop.state is FenceState.CANCEL_REQUESTED

    async def _drive_to_terminal(self, admission_id: str, *, attempts: int) -> CancelOutcome:
        for _ in range(max(attempts, 1)):
            record = await self._store.get(admission_id)
            assert record is not None
            if record.state in (FenceState.ALREADY_MERGED, FenceState.CLOSED_UNMERGED):
                return CancelOutcome(admission_id=admission_id, state=record.state)
            if record.repo is None or record.pr_number is None:
                # No ship intent was ever recorded => never armed.
                done = await self._force_state(record, FenceState.DISARMED_VERIFIED)
                return CancelOutcome(admission_id=admission_id, state=done.state)
            repo, pr_number = record.repo, record.pr_number
            try:
                pr = await self._github.get_pull_request(repo, pr_number)
            except Exception:
                # GitHub unreachable: kill intent is already durable,
                # so this is a nonterminal outcome, not an exception
                # the operator path dies on before stopping the job.
                # A DISARMED_VERIFIED audit that cannot read is
                # unverified, so it reverts to CANCEL_REQUESTED and
                # reconcile re-verifies instead of reporting stale
                # terminal state.
                _LOG.exception(
                    "fence PR read failed for %s; reconcile retries", admission_id
                )
                if record.state is FenceState.DISARMED_VERIFIED:
                    await self._force_state(record, FenceState.CANCEL_REQUESTED)
                continue
            terminal = self._classify(pr)
            if terminal is not None:
                done = await self._force_state(record, terminal)
                return CancelOutcome(admission_id=admission_id, state=done.state)
            if record.state is FenceState.DISARMED_VERIFIED:
                # Late arm landed after a verified disarm and is read
                # back armed: the stored terminal state is false.
                # Correct it before disarming so a driver death or
                # exhausted retries never report DISARMED_VERIFIED
                # for a PR GitHub still has armed.
                record = await self._force_state(record, FenceState.CANCEL_REQUESTED)
            # Open and still armed: disarm, then verify by reading.
            # The disarm call's own result is deliberately not trusted --
            # a lost response and a failed disarm look identical here.
            try:
                await self._github.disarm_auto_merge(repo, pr_number)
            except Exception:
                pass  # the verification read below decides
            try:
                pr = await self._github.get_pull_request(repo, pr_number)
            except Exception:
                _LOG.exception(
                    "fence PR verify read failed for %s; reconcile retries",
                    admission_id,
                )
                continue
            terminal = self._classify(pr)
            if terminal is not None:
                done = await self._force_state(record, terminal)
                return CancelOutcome(admission_id=admission_id, state=done.state)
        record = await self._store.get(admission_id)
        assert record is not None
        return CancelOutcome(admission_id=admission_id, state=record.state)

    @staticmethod
    def _classify(pr: PullRequestState) -> FenceState | None:
        if pr.merged:
            return FenceState.ALREADY_MERGED
        if pr.closed:
            return FenceState.CLOSED_UNMERGED
        if not pr.auto_merge_armed:
            return FenceState.DISARMED_VERIFIED
        return None  # open and armed: not terminal, keep driving

    async def _refuse_if_globally_stopped(self) -> None:
        if await self._globally_stopped():
            raise AdmissionRefusedError("global stop is in effect")

    async def _transition(
        self,
        admission_id: str,
        *,
        allowed: tuple[FenceState, ...],
        state: FenceState,
        repo: str | None = None,
        pr_number: int | None = None,
        head_sha: str | None = None,
        expected: FenceRecord | None = None,
    ) -> FenceRecord:
        record = expected if expected is not None else await self._store.get(admission_id)
        if record is None or record.state not in allowed:
            current = "missing" if record is None else record.state.value
            raise AdmissionRefusedError(
                f"admission {admission_id} is {current}; cannot move to {state.value}"
            )
        updated = replace(
            record,
            state=state,
            repo=repo if repo is not None else record.repo,
            pr_number=pr_number if pr_number is not None else record.pr_number,
            head_sha=head_sha if head_sha is not None else record.head_sha,
        )
        try:
            return await self._store.put(updated, expected_version=record.version)
        except VersionConflictError:
            # Someone transitioned under us (e.g. cancel mid-arm). The
            # fresh state decides; for the arm path that means refuse.
            fresh = await self._store.get(admission_id)
            current = "missing" if fresh is None else fresh.state.value
            raise AdmissionRefusedError(
                f"admission {admission_id} moved to {current} concurrently"
            ) from None

    async def _force_state(self, record: FenceRecord, state: FenceState) -> FenceRecord:
        """CAS transition retrying on conflict.

        Terminal states never move, with two exceptions, both a
        DISARMED_VERIFIED record contradicted by a fresh GitHub read:
        read back merged (late arm won the race) corrects to
        ALREADY_MERGED, and read back still armed corrects to
        CANCEL_REQUESTED so the disarm keeps driving. The read is
        ground truth; the earlier classification was not.
        """
        current = record
        while True:
            if current.state is state:
                return current
            if current.state.terminal and not (
                current.state is FenceState.DISARMED_VERIFIED
                and state
                in (FenceState.ALREADY_MERGED, FenceState.CANCEL_REQUESTED)
            ):
                return current
            try:
                return await self._store.put(
                    replace(current, state=state), expected_version=current.version
                )
            except VersionConflictError:
                fresh = await self._store.get(current.admission_id)
                assert fresh is not None
                current = fresh
