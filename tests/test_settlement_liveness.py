"""Issue #229: settlement/admission liveness, parts 1-3 and 5.

Part 1 GitHub pagination lives in test_github_client.py; part 4
(execution-specific smoke) in test_smoke.py. Here: Azure pageable
exhaustion, per-record fault isolation, bounded evidence, and
journal aggregate validation.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from test_control_store import FakeControlTable

from varsity.control import (
    AzureTableControlStore,
    ControlJournal,
    InMemoryControlStore,
    RowOperation,
    SettlementRecord,
    validate_outcome_aggregate,
    validate_outcome_payload,
)
from varsity.github import Comment, GitHubEffects, Issue
from varsity.models import (
    EVIDENCE_ERROR_MAX_CHARS,
    EVIDENCE_REPORT_MAX_CHARS,
    EVIDENCE_TEST_OUTPUT_MAX_CHARS,
)
from varsity.settlement import SettlementService, render_outcome_comment

REPO = "warni001/agent-crew-varsity"
NOW = datetime(2026, 12, 30, tzinfo=UTC)


def _outcome(admission_id: str = "adm-1") -> dict[str, Any]:
    return {
        "status": "merged",
        "admission_id": admission_id,
        "repo": REPO,
        "issue_number": 7,
        "task_branch": "crew/task-7",
        "pr_number": 42,
        "pr_url": f"https://github.com/{REPO}/pull/42",
        "head_sha": "abc123",
        "tree_sha": "tree123",
        "tested_tree_sha": "tree123",
        "tested_fingerprint": "f" * 64,
        "cost_by_role": {"planner": "0.4226", "builder": "0.5569"},
        "estimated_by_role": {"planner": False, "builder": False},
        "malformed_events": 0,
        "phase_durations_ms": {},
        "cost_unknown": False,
        "total_cost_usd": "0.9795",
        "findings": [],
        "stall_reason": None,
        "prescription": None,
        "evidence_branch": None,
        "evidence_report": None,
        "evidence_test_output": None,
        "evidence_error": None,
        "fence_state": None,
    }


@dataclass
class FakeGitHub:
    labels: list[str] = field(default_factory=list)
    state: str = "open"
    comments: list[Comment] = field(default_factory=list)

    def _issue(self, number: int) -> Issue:
        return Issue(
            number=number,
            title="Do the thing",
            body="Task body",
            state=self.state,
            labels=list(self.labels),
            html_url=f"https://github.com/{REPO}/issues/{number}",
            updated_at=NOW,
        )

    async def get_issue(self, repo: str, number: int) -> Issue:
        return self._issue(number)

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]:
        return list(self.comments)

    async def create_issue_comment(
        self, repo: str, number: int, body: str
    ) -> Comment:
        comment = Comment(
            id=len(self.comments) + 1,
            body=body,
            html_url=f"https://github.com/{REPO}/issues/{number}#c1",
            created_at=NOW,
        )
        self.comments.append(comment)
        return comment

    async def add_labels(
        self, repo: str, number: int, labels: list[str]
    ) -> list[str]:
        self.labels.extend(labels)
        return list(self.labels)

    async def remove_label(self, repo: str, number: int, label: str) -> None:
        if label in self.labels:
            self.labels.remove(label)

    async def close_issue(self, repo: str, number: int) -> Issue:
        self.state = "closed"
        return self._issue(number)


async def test_azure_list_rows_consumes_pageable_to_exhaustion() -> None:
    """Part 1: records past page one are found.

    The SDK's AsyncItemPaged follows continuation tokens inside
    async-for; the fake models pages explicitly (one entity per
    page) and list_rows must consume every page.
    """

    class PagedTable(FakeControlTable):
        def query_entities(
            self, query_filter: str, *, parameters: dict[str, Any]
        ) -> Any:
            entities = list(self.entities.values())

            async def gen() -> Any:
                for page in entities:  # one entity per page
                    props, etag = page
                    yield self._entity(props, etag)

            return gen()

    store = AzureTableControlStore(PagedTable())
    for index in range(3):
        await store.transact(
            [RowOperation(key=f"outcome:adm-{index}", payload={"n": index})]
        )
    rows = await store.list_rows("outcome:")
    assert [row.key for row in rows] == [
        "outcome:adm-0",
        "outcome:adm-1",
        "outcome:adm-2",
    ]


async def test_malformed_record_isolated_others_settle(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Part 2: one bad outcome row among good ones."""
    store = InMemoryControlStore()
    journal = ControlJournal(store)
    await journal.record_outcome(_outcome("adm-good"))
    # Malformed: payload cannot hydrate as a SettlementRecord.
    await store.transact(
        [RowOperation(key="outcome:adm-bad", payload={"admission_id": "adm-bad"})]
    )
    await store.transact(
        [RowOperation(key="admission:adm-bad", payload={"bogus": True})]
    )

    with caplog.at_level(logging.WARNING):
        results = await SettlementService(
            journal, cast(GitHubEffects, FakeGitHub())
        ).reconcile_all()
        admissions = await journal.list_admissions()

    assert [(r.admission_id, r.settled) for r in results] == [("adm-good", True)]
    assert admissions == []  # bad admission isolated, not fatal
    assert "outcome:adm-bad" in caplog.text
    assert "admission:adm-bad" in caplog.text
    assert "isolated" in caplog.text
    # The bad rows stay journaled for investigation, not deleted.
    assert await store.get_row("outcome:adm-bad") is not None


def test_evidence_bounded_at_journal_with_truncation_marked() -> None:
    """Part 3: existing render caps, applied at the journal."""
    outcome = _outcome()
    outcome["evidence_error"] = "e" * (EVIDENCE_ERROR_MAX_CHARS + 500)
    outcome["evidence_report"] = "r" * (EVIDENCE_REPORT_MAX_CHARS + 500)
    outcome["evidence_test_output"] = (
        "x" * (EVIDENCE_TEST_OUTPUT_MAX_CHARS + 500) + "FAILED test_x"
    )
    payload = validate_outcome_payload(outcome)
    assert len(payload["evidence_error"]) <= EVIDENCE_ERROR_MAX_CHARS
    assert len(payload["evidence_report"]) <= EVIDENCE_REPORT_MAX_CHARS
    assert len(payload["evidence_test_output"]) <= EVIDENCE_TEST_OUTPUT_MAX_CHARS
    for name in ("evidence_error", "evidence_report", "evidence_test_output"):
        assert "[truncated: evidence exceeded" in payload[name]
    assert payload["evidence_test_output"].endswith("FAILED test_x")
    # Deterministic: re-validating the bounded payload is a no-op,
    # so record_outcome replay comparison still holds.
    assert validate_outcome_payload(payload) == payload


def test_render_marks_truncation_for_old_unbounded_rows() -> None:
    outcome = _outcome("adm-old")
    outcome["status"] = "stalled"
    outcome["evidence_report"] = "r" * (EVIDENCE_REPORT_MAX_CHARS + 500)
    body = render_outcome_comment(outcome, "marker")
    assert "[truncated: evidence exceeded" in body
    assert "r" * (EVIDENCE_REPORT_MAX_CHARS + 1) not in body


async def test_doctored_total_stalls_loud_others_settle() -> None:
    """Part 5: aggregate mismatch never settles; sweep isolates it."""
    doctored = _outcome("adm-doctored")
    doctored["total_cost_usd"] = "0.01"  # roles sum to 0.9795
    with pytest.raises(ValueError, match="does not reconcile"):
        validate_outcome_aggregate(doctored)
    with pytest.raises(ValueError, match="does not reconcile"):
        validate_outcome_payload(doctored)

    store = InMemoryControlStore()
    journal = ControlJournal(store)
    await journal.record_outcome(_outcome("adm-good"))
    # Pre-existing journaled row with a doctored total (written
    # before aggregate validation, or by hand): settlement itself
    # must refuse it, not only the record path.
    record = SettlementRecord(admission_id="adm-doctored", outcome=doctored)
    await store.transact(
        [
            RowOperation(
                key="outcome:adm-doctored",
                payload=record.model_dump(mode="json"),
            )
        ]
    )
    github = FakeGitHub()
    service = SettlementService(journal, cast(GitHubEffects, github))
    with pytest.raises(ValueError, match="does not reconcile"):
        await service.settle(record)

    results = await service.reconcile_all()
    by_id = {r.admission_id: r for r in results}
    assert by_id["adm-good"].settled is True
    assert by_id["adm-doctored"].settled is False
    assert by_id["adm-doctored"].pending  # stalled loud, retryable
    # Only the good admission's done-note and PR metrics view were posted.
    assert len(github.comments) == 2
    assert any("adm-good:comment" in comment.body for comment in github.comments)
    assert any("adm-good:metrics" in comment.body for comment in github.comments)
