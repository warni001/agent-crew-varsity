"""Issue #285: unresolved-flag auto-reconcile on settlement.

When any settlement completes, a spend-unresolved flag belonging
to an already-settled (dead) admission is cleared through the
etag-guarded clear_with_audit, with an audit row naming the
request and the auto-reconcile reason. A flag belonging to a
live/unsettled admission stays standing. The operator
clear-unresolved path is untouched.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.control import (
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    InMemoryControlStore,
)
from varsity.gate import SpendGate
from varsity.github import GitHubEffects
from varsity.settlement import SettlementService
from varsity.store import InMemoryUnresolvedRequestStore, UnresolvedRequest
from price_fixture import price_table
from test_settlement_receiver import FakeGitHub, _outcome

REPO = "warni001/agent-crew-varsity"
NOW = datetime(2026, 12, 30, tzinfo=UTC)


async def _claim(
    journal: ControlJournal,
    admission_id: str,
    delivery_id: str,
    issue_number: int = 7,
) -> None:
    await journal.claim_admission(
        AdmissionRecord(
            admission_id=admission_id,
            repo=REPO,
            issue_number=issue_number,
            delivery_id=delivery_id,
            generation="gen",
            status=AdmissionStatus.RUNNING,
        ),
        DeliveryRecord(
            delivery_id=delivery_id,
            repo=REPO,
            issue_number=issue_number,
            generation="gen",
            disposition="admitted",
            admission_id=admission_id,
        ),
        expected_issue=None,
    )


def _service(
    journal: ControlJournal, gate: SpendGate, github: FakeGitHub
) -> SettlementService:
    # The entrypoints wiring, verbatim in miniature: the settled
    # check reads the journal, the gate owns the audited clear.
    async def _is_settled(admission_id: str) -> bool:
        admission = await journal.get_admission(admission_id)
        return (
            admission is not None
            and admission.status is AdmissionStatus.SETTLED
        )

    async def _reconcile() -> None:
        await gate.reconcile_unresolved_for_settled(_is_settled)

    return SettlementService(
        journal, cast(GitHubEffects, github), auto_reconcile_unresolved=_reconcile
    )


async def _settled_admission(journal: ControlJournal) -> Any:
    """adm-1 (the _outcome() admission), settled; returns its record."""
    await _claim(journal, "adm-1", "d-1")
    record = await journal.record_outcome(_outcome())
    await journal.mark_settled(record)
    return record


async def test_settlement_clears_flag_of_already_settled_admission() -> None:
    journal = ControlJournal(InMemoryControlStore())
    github = FakeGitHub()
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        unresolved=unresolved,
        task_cap_usd=Decimal("3"),
    )
    record = await _settled_admission(journal)
    # The settled admission's flag is still standing (its request
    # died unresolved before settlement completed).
    await unresolved.mark(
        UnresolvedRequest(
            request_id="req-dead",
            admission_id="adm-1",
            role="builder",
            created_at=NOW,
        )
    )
    # Any later settlement (here: re-settling the same record,
    # which settle() always drives to mark_settled) triggers the
    # reconcile sweep.
    service = _service(journal, gate, github)
    result = await service.settle(record)
    assert result.settled
    assert await unresolved.current() is None
    assert len(unresolved.audit_rows) == 1
    row = unresolved.audit_rows[0]
    assert row["request_id"] == "req-dead"
    assert row["admission_id"] == "adm-1"
    assert "Auto-reconciled at settlement" in row["note"]
    assert "req-dead" in row["note"]


async def test_settlement_leaves_flag_of_live_admission_standing() -> None:
    journal = ControlJournal(InMemoryControlStore())
    github = FakeGitHub()
    unresolved = InMemoryUnresolvedRequestStore()
    gate = SpendGate(
        InMemorySpendStore(),
        price_table(),
        unresolved=unresolved,
        task_cap_usd=Decimal("3"),
    )
    # adm-live is claimed (RUNNING) and never settles; its flag
    # is live uncertainty.
    await _claim(journal, "adm-live", "d-live", issue_number=8)
    await unresolved.mark(
        UnresolvedRequest(
            request_id="req-live",
            admission_id="adm-live",
            role="builder",
            created_at=NOW,
        )
    )
    await _claim(journal, "adm-1", "d-1")
    service = _service(journal, gate, github)
    result = await service.record_and_settle(_outcome())
    assert result.settled
    current = await unresolved.current()
    assert current is not None and current.request_id == "req-live"
    assert unresolved.audit_rows == []


async def test_reconcile_hook_failure_never_unsettles() -> None:
    journal = ControlJournal(InMemoryControlStore())
    github = FakeGitHub()

    async def _boom() -> None:
        raise RuntimeError("flag store unreachable")

    service = SettlementService(
        journal, cast(GitHubEffects, github), auto_reconcile_unresolved=_boom
    )
    await _claim(journal, "adm-1", "d-1")
    result = await service.record_and_settle(_outcome())
    assert result.settled
    admission = await journal.get_admission("adm-1")
    assert admission is not None
    assert admission.status is AdmissionStatus.SETTLED
