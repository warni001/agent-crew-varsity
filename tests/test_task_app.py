"""Scale-to-zero task app: queue handoff, consumer, flag, healthz.

Fake queue only -- no Azure. The CAS claim itself is proven in
test_settlement_receiver.py against run_admission; here the seam is
the disposition the consumer acts on.
"""

from decimal import Decimal
import asyncio
import json
import threading
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.admission import ReceiverService
from varsity.control import (
    AdmissionRecord,
    AdmissionStatus,
    ControlJournal,
    DeliveryRecord,
    InMemoryControlStore,
)
from varsity.entrypoints import (
    RECEIVER_REQUIRED_ENV,
    TASK_APP_REQUIRED_ENV,
    receiver_main,
    task_app_main,
)
from varsity.fence import InMemoryFenceStore, KillFence
from varsity.gate import SpendGate
from varsity.github import GitHubEffects, Issue
from varsity.prices import PriceTable
from varsity.task_queue import (
    QueueMessage,
    QueueTaskStarter,
    TaskQueueConsumer,
    serve_task_app_http,
    wipe_and_verify,
)

from price_fixture import price_table
REPO = "warni001/agent-crew-varsity"


@dataclass
class FakeQueue:
    messages: list[QueueMessage] = field(default_factory=list)
    enqueued: list[str] = field(default_factory=list)
    deleted: list[tuple[str, str]] = field(default_factory=list)
    renewals: int = 0
    receives: int = 0
    fail_enqueues: int = 0

    async def enqueue(self, content: str) -> str:
        if self.fail_enqueues:
            self.fail_enqueues -= 1
            raise RuntimeError("queue unavailable")
        self.enqueued.append(content)
        return f"msg-{len(self.enqueued)}"

    async def receive(self) -> QueueMessage | None:
        self.receives += 1
        return self.messages.pop(0) if self.messages else None

    async def renew(self, message: QueueMessage) -> None:
        self.renewals += 1
        message.pop_receipt = f"receipt-{self.renewals}"

    async def delete(self, message: QueueMessage) -> None:
        self.deleted.append((message.message_id, message.pop_receipt))

    async def close(self) -> None:
        return None


def _message(
    admission_id: str = "adm-1",
    generation: str = "gen",
    start_attempt: str = "attempt-1",
) -> QueueMessage:
    return QueueMessage(
        message_id=f"msg-{admission_id}",
        pop_receipt="receipt-0",
        content=json.dumps(
            {
                "admission_id": admission_id,
                "generation": generation,
                "start_attempt": start_attempt,
            }
        ),
    )


def _consumer(
    queue: FakeQueue,
    run_one: object,
    root: Path,
    **kwargs: object,
) -> TaskQueueConsumer:
    return TaskQueueConsumer(
        queue,
        run_one,  # type: ignore[arg-type]
        wipe_roots=[root],
        poll_interval=0.01,
        renewal_interval=0.01,
        **kwargs,  # type: ignore[arg-type]
    )


async def test_starter_enqueues_bound_attempt_fields() -> None:
    queue = FakeQueue(fail_enqueues=2)
    starter = QueueTaskStarter(queue, sleep=lambda _: asyncio.sleep(0))
    admission = AdmissionRecord(
        admission_id="adm-1",
        repo=REPO,
        issue_number=7,
        delivery_id="d-1",
        generation="gen",
        start_attempt="attempt-secret-ish",
    )
    assert await starter.start_task(admission) == "queue:msg-1"
    # Exactly the three bound fields: no repo or issue body.
    assert json.loads(queue.enqueued[0]) == {
        "admission_id": "adm-1",
        "generation": "gen",
        "start_attempt": "attempt-secret-ish",
    }


async def test_starter_raises_after_retries() -> None:
    queue = FakeQueue(fail_enqueues=99)
    starter = QueueTaskStarter(queue, sleep=lambda _: asyncio.sleep(0))
    admission = AdmissionRecord(
        admission_id="adm-1",
        repo=REPO,
        issue_number=7,
        delivery_id="d-1",
        generation="gen",
        start_attempt="attempt-1",
    )
    with pytest.raises(RuntimeError, match="queue unavailable"):
        await starter.start_task(admission)


async def test_consumer_wipes_runs_and_deletes_after_settle(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "residue.txt").write_text("previous admission")
    queue = FakeQueue(messages=[_message()])
    seen: list[tuple[str, str, str, str]] = []

    async def run_one(admission_id: str, generation: str, start_attempt: str, message_id: str, on_claim: object) -> str:
        seen.append((admission_id, generation, start_attempt, message_id))
        assert list(root.iterdir()) == []  # pre-wipe verified
        (root / "checkout").mkdir()
        return "settled"

    consumer = _consumer(queue, run_one, root)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.sleep(0.05)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert seen == [("adm-1", "gen", "attempt-1", "msg-adm-1")]
    assert queue.deleted == [("msg-adm-1", "receipt-0")]
    assert list(root.iterdir()) == []  # post-wipe verified


@pytest.mark.parametrize(
    "disposition,deleted",
    [
        ("settled", True),
        ("settlement_pending", True),
        ("duplicate_execution", True),  # claim lost: delete, spend nothing
        ("already_settled", True),
        ("unknown_admission", True),
        ("generation_mismatch", True),
        ("refused", True),
    ],
)
async def test_consumer_delete_dispositions(
    tmp_path: Path, disposition: str, deleted: bool
) -> None:
    queue = FakeQueue(messages=[_message()])

    async def run_one(*_: object) -> str:
        return disposition

    consumer = _consumer(queue, run_one, tmp_path)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.sleep(0.03)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert bool(queue.deleted) is deleted


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"admission_id": "adm-1"}),
        # Two-key (pre-binding) message: malformed, deleted.
        json.dumps({"admission_id": "adm-1", "generation": "gen"}),
        json.dumps(
            {
                "admission_id": "adm-1",
                "generation": "gen",
                "start_attempt": "attempt-1",
                "env": {"X": "y"},
            }
        ),
        json.dumps(
            {"admission_id": "", "generation": "gen", "start_attempt": "a"}
        ),
        json.dumps(
            {"admission_id": "adm-1", "generation": "gen", "start_attempt": ""}
        ),
        json.dumps(
            {"admission_id": "adm-1", "generation": "gen", "start_attempt": 7}
        ),
    ],
)
async def test_malformed_message_deleted_never_run(
    tmp_path: Path, content: str
) -> None:
    queue = FakeQueue(
        messages=[QueueMessage("msg-bad", "receipt-0", content)]
    )
    runs = 0

    async def run_one(*_: object) -> str:
        nonlocal runs
        runs += 1
        return "settled"

    consumer = _consumer(queue, run_one, tmp_path)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.sleep(0.03)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert runs == 0
    assert queue.deleted == [("msg-bad", "receipt-0")]


async def test_wipe_failure_refuses_and_leaves_message(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.write_text("a file squats the workspace root")
    queue = FakeQueue(messages=[_message()])
    runs = 0

    async def run_one(*_: object) -> str:
        nonlocal runs
        runs += 1
        return "settled"

    consumer = _consumer(queue, run_one, root)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.sleep(0.03)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert runs == 0
    assert queue.deleted == []
    assert wipe_and_verify([Path("/")]) is False
    assert wipe_and_verify([Path("/app")]) is False


async def test_renewal_rotates_receipt_and_one_at_a_time(
    tmp_path: Path,
) -> None:
    queue = FakeQueue(messages=[_message("adm-1"), _message("adm-2")])
    active = 0
    max_active = 0
    order: list[str] = []

    async def run_one(admission_id: str, *_: object) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        order.append(admission_id)
        await asyncio.sleep(0.05)  # long enough for renewals
        active -= 1
        return "settled"

    consumer = _consumer(queue, run_one, tmp_path)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.sleep(0.2)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert order == ["adm-1", "adm-2"]
    assert max_active == 1
    assert queue.renewals >= 2
    # Delete used a rotated receipt, not the dequeue receipt.
    assert all(receipt != "receipt-0" for _, receipt in queue.deleted)


async def test_stop_mid_run_cancels_before_claim_journal(
    tmp_path: Path,
) -> None:
    # Issue #80: cancel+await the runner first, then journal
    # conditional on this runner's exact claim -- never journal a
    # stall while the pipeline still works.
    queue = FakeQueue(messages=[_message()])
    order: list[str] = []
    started = asyncio.Event()

    async def run_one(
        admission_id: str,
        generation: str,
        start_attempt: str,
        message_id: str,
        on_claim: object,
    ) -> str:
        assert callable(on_claim)
        on_claim("claim-1")
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            order.append("cancelled")
            raise
        return "settled"

    async def journal_stall(admission_id: str, claim_id: str) -> None:
        order.append(f"journal:{admission_id}:{claim_id}")

    consumer = _consumer(queue, run_one, tmp_path, journal_stall=journal_stall)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.wait_for(started.wait(), 1)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert order == ["cancelled", "journal:adm-1:claim-1"]
    assert queue.deleted == []


async def test_stop_before_claim_journals_nothing(tmp_path: Path) -> None:
    # Issue #80: no claim of ours landed, so there is nothing this
    # runner may settle; journaling by admission ID alone could
    # settle another runner's admission.
    queue = FakeQueue(messages=[_message()])
    stalls: list[tuple[str, str]] = []
    started = asyncio.Event()

    async def run_one(*_: object) -> str:
        started.set()
        await asyncio.sleep(60)
        return "settled"

    async def journal_stall(admission_id: str, claim_id: str) -> None:
        stalls.append((admission_id, claim_id))

    consumer = _consumer(queue, run_one, tmp_path, journal_stall=journal_stall)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.wait_for(started.wait(), 1)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert stalls == []
    assert queue.deleted == []


async def test_stop_grace_bounds_cancellation_ignoring_runner(
    tmp_path: Path,
) -> None:
    # Issue #80/#220: a runner that ignores cancellation cannot
    # hold shutdown past the stop grace, and no terminal journal
    # entry is written while it is still alive; claim staleness
    # recovers it, same as a hard job death.
    queue = FakeQueue(messages=[_message()])
    stalls: list[tuple[str, str]] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def run_one(
        admission_id: str,
        generation: str,
        start_attempt: str,
        message_id: str,
        on_claim: object,
    ) -> str:
        assert callable(on_claim)
        on_claim("claim-1")
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return "settled"

    async def journal_stall(admission_id: str, claim_id: str) -> None:
        stalls.append((admission_id, claim_id))

    consumer = _consumer(
        queue,
        run_one,
        tmp_path,
        journal_stall=journal_stall,
        stop_grace_seconds=0.05,
    )
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.wait_for(started.wait(), 1)
    consumer.request_stop()
    await asyncio.wait_for(task, 2)
    assert stalls == []  # runner still alive: nothing journaled
    assert queue.deleted == []
    release.set()
    await asyncio.sleep(0.05)


async def test_delete_waits_for_inflight_renewal(tmp_path: Path) -> None:
    # Issue #86: delete must stop+await renewal first and use the
    # latest (rotated) pop receipt, never race update_message.
    renew_started = asyncio.Event()
    renew_release = asyncio.Event()

    @dataclass
    class BlockingQueue(FakeQueue):
        async def renew(self, message: QueueMessage) -> None:
            renew_started.set()
            await renew_release.wait()
            self.renewals += 1
            message.pop_receipt = "receipt-rotated"

    queue = BlockingQueue(messages=[_message()])

    async def run_one(*_: object) -> str:
        await asyncio.wait_for(renew_started.wait(), 1)
        return "settled"

    consumer = _consumer(queue, run_one, tmp_path)
    task = asyncio.create_task(consumer.run_forever())
    await asyncio.sleep(0.1)
    # Renewal is in flight: the settled message is not yet deleted.
    assert queue.deleted == []
    renew_release.set()
    await asyncio.sleep(0.1)
    consumer.request_stop()
    await asyncio.wait_for(task, 1)
    assert queue.deleted == [("msg-adm-1", "receipt-rotated")]


def test_bicep_grants_queue_message_write() -> None:
    # Issue #76: update_message (visibility renewal) needs the
    # messages/write dataAction; Storage Queue Data Contributor is
    # the built-in role carrying it, scoped to the admission queue
    # for the task identity. Processor/Reader lacked write.
    bicep = (
        Path(__file__).parent.parent / "infra" / "main.bicep"
    ).read_text()
    assert "queueContributorRoleId" in bicep
    assert "Storage Queue Data Contributor" in bicep
    assert "taskQueueContributorAccess" in bicep


class _FakeGitHub:
    async def get_issue(self, repo: str, number: int) -> Issue:
        return Issue(
            number=number,
            title="Do the thing",
            body="Task body",
            state="open",
            labels=["crew-task"],
        )

    async def list_issues(
        self, repo: str, *, label: str, state: str = "open"
    ) -> list[Issue]:
        return []

    async def remove_label(self, repo: str, number: int, label: str) -> None:
        return None


async def test_receiver_queue_mode_stays_starting_until_claim() -> None:
    # Enqueue is not a claim: the row must stay STARTING so a stale
    # start is re-driven (re-enqueued) by reconcile instead of
    # stranding RUNNING-but-unclaimed.
    journal = ControlJournal(InMemoryControlStore())
    await journal.claim_admission(
        AdmissionRecord(
            admission_id="adm-1",
            repo=REPO,
            issue_number=7,
            delivery_id="d-1",
            generation="gen",
            status=AdmissionStatus.ADMITTED,
        ),
        DeliveryRecord(
            delivery_id="d-1",
            repo=REPO,
            issue_number=7,
            generation="gen",
            disposition="admitted",
            admission_id="adm-1",
        ),
        expected_issue=None,
    )
    queue = FakeQueue()
    github = _FakeGitHub()
    receiver = ReceiverService(
        journal,
        KillFence(InMemoryFenceStore(), github),  # type: ignore[arg-type]
        cast(GitHubEffects, github),
        QueueTaskStarter(queue),
        gate=SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3")),
        repo=REPO,
        webhook_secret="secret",
        defer_running_to_claim=True,
    )
    admission = await journal.get_admission("adm-1")
    assert admission is not None
    assert await receiver.drive_admission(admission) == "enqueued"
    after = await journal.get_admission("adm-1")
    assert after is not None
    assert after.status is AdmissionStatus.STARTING
    assert after.start_attempt
    assert after.claim_id is None
    assert json.loads(queue.enqueued[0]) == {
        "admission_id": "adm-1",
        "generation": "gen",
        "start_attempt": after.start_attempt,
    }


def test_healthz_and_wake() -> None:
    server = serve_task_app_http(0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/healthz", timeout=5
        ) as response:
            assert response.status == 200
            assert json.loads(response.read()) == {"status": "ok"}
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/wake", data=b"", method="POST"
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.loads(response.read()) == {"status": "awake"}
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/admissions/adm-1/run", timeout=5
            )
        assert excinfo.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n"
    "-----END RSA PRIVATE KEY-----\n"
)
_SANDBOX_IMAGE = "ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:" + "a" * 64


def _configured(names: tuple[str, ...]) -> dict[str, str]:
    env = {name: "x" for name in names}
    env["VARSITY_GITHUB_APP_ID"] = "12345"
    env["VARSITY_GITHUB_INSTALLATION_ID"] = "67890"
    env["VARSITY_GITHUB_APP_PRIVATE_KEY"] = _PEM
    env["VARSITY_SANDBOX_IMAGE"] = _SANDBOX_IMAGE
    env["VARSITY_TASK_CAP_USD"] = "3"
    return env


def test_start_mode_flag_validation(capsys: pytest.CaptureFixture[str]) -> None:
    env = _configured(RECEIVER_REQUIRED_ENV)
    env["VARSITY_TASK_TRANSPORT"] = "carrier-pigeon"
    assert receiver_main(env, _serve=lambda _: 0) == 2
    assert "VARSITY_TASK_TRANSPORT" in capsys.readouterr().err

    env = _configured(RECEIVER_REQUIRED_ENV)
    env["VARSITY_TASK_TRANSPORT"] = "queue"  # no queue URL
    assert receiver_main(env, _serve=lambda _: 0) == 2
    assert "VARSITY_ADMISSION_QUEUE_URL" in capsys.readouterr().err

    # Default is job mode, unchanged; queue mode with URL serves.
    assert receiver_main(_configured(RECEIVER_REQUIRED_ENV), _serve=lambda _: 0) == 0
    env = _configured(RECEIVER_REQUIRED_ENV)
    env["VARSITY_TASK_TRANSPORT"] = "queue"
    env["VARSITY_ADMISSION_QUEUE_URL"] = (
        "https://dummy.queue.core.windows.net/varsity-admissions"
    )
    assert receiver_main(env, _serve=lambda _: 0) == 0


def test_task_app_main_validation(capsys: pytest.CaptureFixture[str]) -> None:
    assert task_app_main({}) == 2
    assert "VARSITY_ADMISSION_QUEUE_URL" in capsys.readouterr().err

    env = _configured(TASK_APP_REQUIRED_ENV)
    env["VARSITY_TASK_TRANSPORT"] = "job"
    assert task_app_main(env, _run=lambda _: 0) == 2
    assert "VARSITY_TASK_TRANSPORT" in capsys.readouterr().err

    seen: list[Mapping[str, str]] = []

    def run(run_env: Mapping[str, str]) -> int:
        seen.append(run_env)
        return 0

    env = _configured(TASK_APP_REQUIRED_ENV)
    env["VARSITY_ADMISSION_ID"] = "stale-job-env"
    assert task_app_main(env, _run=run) == 0
    assert "VARSITY_ADMISSION_ID" not in seen[0]
    assert seen[0]["VARSITY_WORKSPACE_PARENT"] == "/workspace"
