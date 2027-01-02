"""Kill fence spike #1: fake-based proof tests (no Azure/GitHub calls).

The critical case: hard job stop after auto-merge is armed. The job
object is simply discarded -- no finally, no cleanup -- and an external
fence over the same store must still end disarm-or-already-merged.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableEntity

from varsity.fence import (
    GLOBAL_STOP_ID,
    AdmissionRefusedError,
    AzureTableFenceStore,
    FenceRecord,
    FenceState,
    InMemoryFenceStore,
    KillFence,
    PullRequestState,
    VersionConflictError,
)

REPO = "warni001/agent-crew-varsity"
PR = 42
HEAD = "abc123"


@dataclass
class FakePullRequest:
    merged: bool = False
    closed: bool = False
    armed: bool = False
    requirements_met: bool = False
    head_sha: str = HEAD


@dataclass
class FakeGitHub:
    """GitHub auto-merge semantics: armed + requirements met => merged."""

    prs: dict[tuple[str, int], FakePullRequest] = field(default_factory=dict)
    arm_calls: int = 0
    disarm_calls: int = 0
    fail_disarm_times: int = 0
    fail_get_times: int = 0
    lose_disarm_response: bool = False
    on_arm: Callable[[], Awaitable[None]] | None = None
    on_disarm: Callable[[], Awaitable[None]] | None = None

    def pr(self, repo: str = REPO, number: int = PR) -> FakePullRequest:
        return self.prs.setdefault((repo, number), FakePullRequest())

    def complete_requirements(self, repo: str = REPO, number: int = PR) -> None:
        pr = self.pr(repo, number)
        pr.requirements_met = True
        if pr.armed and not pr.closed:
            pr.merged = True
            pr.armed = False

    async def get_pull_request(self, repo: str, pr_number: int) -> PullRequestState:
        if self.fail_get_times > 0:
            self.fail_get_times -= 1
            raise RuntimeError("github 503")
        pr = self.pr(repo, pr_number)
        return PullRequestState(
            merged=pr.merged,
            closed=pr.closed,
            auto_merge_armed=pr.armed,
            head_sha=pr.head_sha,
        )

    async def arm_auto_merge(self, repo: str, pr_number: int, head_sha: str) -> None:
        self.arm_calls += 1
        if self.on_arm is not None:
            await self.on_arm()
        pr = self.pr(repo, pr_number)
        assert head_sha == pr.head_sha
        pr.armed = True
        if pr.requirements_met and not pr.closed:
            pr.merged = True
            pr.armed = False

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None:
        self.disarm_calls += 1
        if self.on_disarm is not None:
            await self.on_disarm()
        if self.fail_disarm_times > 0:
            self.fail_disarm_times -= 1
            raise RuntimeError("github 503")
        self.pr(repo, pr_number).armed = False
        if self.lose_disarm_response:
            raise RuntimeError("response lost after GitHub applied the disarm")

    # The canonical GitHubEffects surface is intentionally wider than
    # what the fence uses; these effects are inert in this test double.
    async def revoke_token(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def installation_token(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def get_issue(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def list_issues(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def list_issue_comments(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def create_issue_comment(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def add_labels(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def remove_label(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def close_issue(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def repository_dispatch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def create_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def read_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def list_pull_requests_by_head(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def mark_pull_request_ready(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def convert_pull_request_to_draft(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def list_reviews(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def collaborator_permission(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def submit_review(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def merge_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def list_check_runs(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def get_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def branch_exists(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def close_pull_request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")

    async def delete_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected GitHub effect in fence test")


def make_fences() -> tuple[InMemoryFenceStore, FakeGitHub, KillFence, KillFence]:
    """(store, github, job-side fence, external fence) sharing durable state."""
    store = InMemoryFenceStore()
    github = FakeGitHub()
    return store, github, KillFence(store, github), KillFence(store, github)


async def armed_admission(job: KillFence, admission_id: str = "adm-1") -> None:
    await job.admit(admission_id)
    record = await job.arm_auto_merge(admission_id, repo=REPO, pr_number=PR, head_sha=HEAD)
    assert record.state is FenceState.ARMED


async def test_hard_job_stop_after_arm_disarms_externally() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    del job  # hard stop: no finally, no cleanup, job memory gone

    outcome = await external.request_cancel("adm-1")

    assert outcome.state is FenceState.DISARMED_VERIFIED
    assert github.pr().armed is False
    github.complete_requirements()  # CI goes green after the kill
    assert github.pr().merged is False


async def test_cancel_driver_dies_mid_disarm_reconciler_finishes() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    github.fail_disarm_times = 99

    outcome = await external.request_cancel("adm-1", attempts=2)
    assert outcome.state is FenceState.CANCEL_REQUESTED  # never reported cancelled
    assert not outcome.terminal

    github.fail_disarm_times = 0
    outcomes = await external.reconcile()
    assert [o.state for o in outcomes] == [FenceState.DISARMED_VERIFIED]
    assert github.pr().armed is False


async def test_already_merged_is_terminal_and_loud() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    github.complete_requirements()  # merged before the kill arrived
    assert github.pr().merged is True

    outcome = await external.request_cancel("adm-1")

    assert outcome.state is FenceState.ALREADY_MERGED
    assert github.disarm_calls == 0  # nothing to disarm; not folded into "cancelled"
    again = await external.request_cancel("adm-1")
    assert again.state is FenceState.ALREADY_MERGED


async def test_merge_during_disarm_classifies_already_merged() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)

    async def requirements_complete_mid_disarm() -> None:
        github.complete_requirements()

    github.on_disarm = requirements_complete_mid_disarm
    outcome = await external.request_cancel("adm-1")

    assert outcome.state is FenceState.ALREADY_MERGED
    assert github.pr().merged is True


async def test_lost_disarm_response_verified_by_reading() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    github.lose_disarm_response = True

    outcome = await external.request_cancel("adm-1")

    assert outcome.state is FenceState.DISARMED_VERIFIED
    assert github.pr().armed is False


async def test_transient_disarm_failures_retry_then_verify() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    github.fail_disarm_times = 2

    outcome = await external.request_cancel("adm-1", attempts=3)

    assert outcome.state is FenceState.DISARMED_VERIFIED
    assert github.disarm_calls == 3


async def test_cancel_before_arm_refuses_arm() -> None:
    _store, github, job, external = make_fences()
    await job.admit("adm-1")
    outcome = await external.request_cancel("adm-1")
    assert outcome.state is FenceState.DISARMED_VERIFIED  # never armed, by invariant

    with pytest.raises(AdmissionRefusedError):
        await job.arm_auto_merge("adm-1", repo=REPO, pr_number=PR, head_sha=HEAD)
    assert github.arm_calls == 0
    assert github.pr().armed is False


async def test_cancel_of_unknown_admission_blocks_late_arm() -> None:
    _store, github, job, external = make_fences()
    outcome = await external.request_cancel("adm-ghost")
    assert outcome.state is FenceState.DISARMED_VERIFIED

    with pytest.raises(AdmissionRefusedError):
        await job.admit("adm-ghost")
    assert github.arm_calls == 0


async def test_cancel_landing_mid_arm_is_undone_by_armer() -> None:
    _store, github, job, external = make_fences()
    await job.admit("adm-1")

    async def cancel_during_arm() -> None:
        # Kill lands after ship intent is durable, before arm applies.
        await external.request_cancel("adm-1")

    github.on_arm = cancel_during_arm
    with pytest.raises(AdmissionRefusedError):
        await job.arm_auto_merge("adm-1", repo=REPO, pr_number=PR, head_sha=HEAD)

    assert github.pr().armed is False
    github.complete_requirements()
    assert github.pr().merged is False


async def test_late_arm_after_terminal_is_caught_by_reconcile_audit() -> None:
    """Arm lands after cancel terminalized and the armer died before re-checking."""
    store, github, job, external = make_fences()
    await job.admit("adm-1")
    # Ship intent durable, then cancel wins before the arm call applies.
    record = await store.get("adm-1")
    assert record is not None
    await store.put(
        FenceRecord(
            admission_id="adm-1",
            state=FenceState.ARMING,
            repo=REPO,
            pr_number=PR,
            head_sha=HEAD,
            version=record.version,
        ),
        expected_version=record.version,
    )
    outcome = await external.request_cancel("adm-1")
    assert outcome.state is FenceState.DISARMED_VERIFIED
    await github.arm_auto_merge(REPO, PR, HEAD)  # the in-flight arm lands late
    assert github.pr().armed is True

    outcomes = await external.reconcile()
    assert [o.state for o in outcomes] == [FenceState.DISARMED_VERIFIED]
    assert github.pr().armed is False
    github.complete_requirements()
    assert github.pr().merged is False


async def test_late_arm_that_merged_is_corrected_not_silent() -> None:
    store, github, job, external = make_fences()
    await job.admit("adm-1")
    record = await store.get("adm-1")
    assert record is not None
    await store.put(
        FenceRecord(
            admission_id="adm-1",
            state=FenceState.ARMING,
            repo=REPO,
            pr_number=PR,
            head_sha=HEAD,
            version=record.version,
        ),
        expected_version=record.version,
    )
    await external.request_cancel("adm-1")
    await github.arm_auto_merge(REPO, PR, HEAD)
    github.complete_requirements()  # late arm merged before the audit sweep
    assert github.pr().merged is True

    outcomes = await external.reconcile()
    assert [o.state for o in outcomes] == [FenceState.ALREADY_MERGED]
    stored = await store.get("adm-1")
    assert stored is not None and stored.state is FenceState.ALREADY_MERGED


async def test_closed_unmerged_is_terminal() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    github.pr().closed = True
    github.pr().armed = False

    outcome = await external.request_cancel("adm-1")
    assert outcome.state is FenceState.CLOSED_UNMERGED


async def test_global_stop_refuses_admission_and_arm() -> None:
    _store, github, job, external = make_fences()
    await job.admit("adm-1")
    await external.request_global_stop()

    with pytest.raises(AdmissionRefusedError):
        await job.admit("adm-2")
    with pytest.raises(AdmissionRefusedError):
        await job.arm_auto_merge("adm-1", repo=REPO, pr_number=PR, head_sha=HEAD)
    assert github.arm_calls == 0


async def test_cancel_is_idempotent_after_terminal() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)
    first = await external.request_cancel("adm-1")
    calls = github.disarm_calls
    second = await external.request_cancel("adm-1")
    assert first.state is second.state is FenceState.DISARMED_VERIFIED
    assert github.disarm_calls == calls  # verified once; audit read only


class FakeFenceTable:
    """SDK-shaped Table fake: etag in TableEntity.metadata on reads,
    header mapping {"etag": ...} from create/update, query_entities
    a plain def returning an async pageable."""

    def __init__(self) -> None:
        self.entities: dict[str, tuple[dict[str, Any], str]] = {}
        self._etag_seq = 0

    def _next_etag(self) -> str:
        self._etag_seq += 1
        return f"etag-{self._etag_seq}"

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

    async def create_entity(self, entity: dict[str, Any]) -> dict[str, Any]:
        if entity["RowKey"] in self.entities:
            raise ResourceExistsError("exists")
        etag = self._next_etag()
        self.entities[entity["RowKey"]] = (dict(entity), etag)
        return {"etag": etag}

    async def update_entity(
        self,
        entity: dict[str, Any],
        *,
        mode: Any = None,
        etag: str,
        match_condition: Any,
    ) -> dict[str, Any]:
        from azure.core.exceptions import ResourceModifiedError
        from azure.data.tables import UpdateMode

        props, current_etag = self.entities[entity["RowKey"]]
        if current_etag != etag:
            raise ResourceModifiedError("etag mismatch")
        # SDK default is MERGE (omitted properties survive); only
        # REPLACE drops them. Production must pass REPLACE.
        merged = dict(entity) if mode is UpdateMode.REPLACE else {**props, **entity}
        new_etag = self._next_etag()
        self.entities[entity["RowKey"]] = (merged, new_etag)
        return {"etag": new_etag}

    def query_entities(
        self, query_filter: str, *, parameters: dict[str, Any]
    ) -> Any:
        async def gen() -> Any:
            for props, etag in list(self.entities.values()):
                yield self._entity(props, etag)

        return gen()


async def test_table_store_cas_round_trip() -> None:
    store = AzureTableFenceStore(FakeFenceTable())
    created = await store.create(
        FenceRecord(admission_id="adm-1", state=FenceState.ACTIVE)
    )
    assert created.version == 1
    with pytest.raises(VersionConflictError):
        await store.create(FenceRecord(admission_id="adm-1", state=FenceState.ACTIVE))

    arming = FenceRecord(
        admission_id="adm-1",
        state=FenceState.ARMING,
        repo=REPO,
        pr_number=PR,
        head_sha=HEAD,
        version=created.version,
    )
    updated = await store.put(arming, expected_version=created.version)
    assert updated.version == 2
    with pytest.raises(VersionConflictError):
        await store.put(arming, expected_version=created.version)  # stale writer

    read = await store.get("adm-1")
    assert read is not None
    assert (read.state, read.repo, read.pr_number, read.head_sha) == (
        FenceState.ARMING,
        REPO,
        PR,
        HEAD,
    )
    assert [r.admission_id for r in await store.list_records()] == ["adm-1"]
    assert await store.get("adm-missing") is None


async def test_global_stop_disarms_armed_arming_and_cancels_active() -> None:
    store, github, job, external = make_fences()
    await armed_admission(job, "adm-armed")
    # ARMING: ship intent durable, arm landed, job died before ARMED.
    await job.admit("adm-arming")
    record = await store.get("adm-arming")
    assert record is not None
    await store.put(
        FenceRecord(
            admission_id="adm-arming",
            state=FenceState.ARMING,
            repo=REPO,
            pr_number=43,
            head_sha=HEAD,
            version=record.version,
        ),
        expected_version=record.version,
    )
    await github.arm_auto_merge(REPO, 43, HEAD)
    await job.admit("adm-active")

    outcomes = await external.request_global_stop()

    by_id = {o.admission_id: o.state for o in outcomes}
    assert by_id == {
        "adm-armed": FenceState.DISARMED_VERIFIED,
        "adm-arming": FenceState.DISARMED_VERIFIED,
        "adm-active": FenceState.DISARMED_VERIFIED,
    }
    assert github.pr(REPO, PR).armed is False
    assert github.pr(REPO, 43).armed is False
    with pytest.raises(AdmissionRefusedError):
        await job.admit("adm-new")
    with pytest.raises(AdmissionRefusedError):
        await job.arm_auto_merge("adm-active", repo=REPO, pr_number=44, head_sha=HEAD)


async def test_reconcile_under_global_stop_drives_arming_and_armed() -> None:
    """Stop driver died after writing the stop row; reconcile finishes."""
    store, github, job, external = make_fences()
    await armed_admission(job, "adm-armed")
    await job.admit("adm-arming")
    record = await store.get("adm-arming")
    assert record is not None
    await store.put(
        FenceRecord(
            admission_id="adm-arming",
            state=FenceState.ARMING,
            repo=REPO,
            pr_number=43,
            head_sha=HEAD,
            version=record.version,
        ),
        expected_version=record.version,
    )
    await github.arm_auto_merge(REPO, 43, HEAD)
    await store.create(
        FenceRecord(admission_id=GLOBAL_STOP_ID, state=FenceState.CANCEL_REQUESTED)
    )

    outcomes = await external.reconcile()

    assert {o.admission_id: o.state for o in outcomes} == {
        "adm-armed": FenceState.DISARMED_VERIFIED,
        "adm-arming": FenceState.DISARMED_VERIFIED,
    }
    assert github.pr(REPO, PR).armed is False
    assert github.pr(REPO, 43).armed is False


async def test_reconcile_without_kill_intent_leaves_live_ship_armed() -> None:
    _store, github, job, external = make_fences()
    await armed_admission(job)

    outcomes = await external.reconcile()

    assert outcomes == []
    assert github.pr().armed is True
    assert github.disarm_calls == 0


async def test_late_rearm_exhausted_retries_is_nonterminal_not_verified() -> None:
    """Issue #7: stored DISARMED_VERIFIED + read-back armed + disarm
    keeps failing must end CANCEL_REQUESTED, never false terminal."""
    store, github, job, external = make_fences()
    await armed_admission(job)
    outcome = await external.request_cancel("adm-1")
    assert outcome.state is FenceState.DISARMED_VERIFIED
    await github.arm_auto_merge(REPO, PR, HEAD)  # late arm lands
    github.fail_disarm_times = 99

    outcomes = await external.reconcile(attempts=2)

    assert [o.state for o in outcomes] == [FenceState.CANCEL_REQUESTED]
    assert not outcomes[0].terminal
    stored = await store.get("adm-1")
    assert stored is not None and stored.state is FenceState.CANCEL_REQUESTED
    assert github.pr().armed is True

    github.fail_disarm_times = 0
    outcomes = await external.reconcile()
    assert [o.state for o in outcomes] == [FenceState.DISARMED_VERIFIED]
    assert github.pr().armed is False


async def test_global_stop_one_github_failure_does_not_block_others() -> None:
    class FlakyGitHub(FakeGitHub):
        async def get_pull_request(
            self, repo: str, pr_number: int
        ) -> PullRequestState:
            if pr_number == 43:
                raise RuntimeError("github 503")
            return await super().get_pull_request(repo, pr_number)

    store = InMemoryFenceStore()
    github = FlakyGitHub()
    job = KillFence(store, github)
    external = KillFence(store, github)
    await armed_admission(job, "adm-ok")
    await job.admit("adm-flaky")
    record = await store.get("adm-flaky")
    assert record is not None
    await store.put(
        FenceRecord(
            admission_id="adm-flaky",
            state=FenceState.ARMED,
            repo=REPO,
            pr_number=43,
            head_sha=HEAD,
            version=record.version,
        ),
        expected_version=record.version,
    )
    github.pr(REPO, 43).armed = True

    outcomes = await external.request_global_stop()

    by_id = {o.admission_id: o for o in outcomes}
    assert by_id["adm-ok"].state is FenceState.DISARMED_VERIFIED
    assert github.pr(REPO, PR).armed is False
    assert by_id["adm-flaky"].state is FenceState.CANCEL_REQUESTED
    assert not by_id["adm-flaky"].terminal


async def test_cancel_github_unreachable_is_nonterminal_not_exception() -> None:
    store, github, job, external = make_fences()
    await armed_admission(job)
    github.fail_get_times = 99

    outcome = await external.request_cancel("adm-1", attempts=2)

    assert outcome.state is FenceState.CANCEL_REQUESTED
    assert not outcome.terminal
    stored = await store.get("adm-1")
    assert stored is not None and stored.state is FenceState.CANCEL_REQUESTED

    github.fail_get_times = 0
    outcomes = await external.reconcile()
    assert [o.state for o in outcomes] == [FenceState.DISARMED_VERIFIED]
    assert github.pr().armed is False


async def test_disarmed_audit_unreachable_reverts_to_nonterminal() -> None:
    store, github, job, external = make_fences()
    await armed_admission(job)
    assert (await external.request_cancel("adm-1")).terminal
    github.fail_get_times = 99

    outcome = await external.request_cancel("adm-1", attempts=2)

    # Stale DISARMED_VERIFIED is not reported while GitHub cannot be read.
    assert outcome.state is FenceState.CANCEL_REQUESTED
    assert not outcome.terminal
    stored = await store.get("adm-1")
    assert stored is not None and stored.state is FenceState.CANCEL_REQUESTED
