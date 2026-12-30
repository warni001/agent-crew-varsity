"""Queue handoff + consumer for the scale-to-zero task app.

Design: docs/scale-to-zero-apps-design.md sections 3.1, 4, 5.1, 6, 9
(branch docs/scale-to-zero-apps-design). The receiver enqueues
``{admission_id, generation, start_attempt}`` -- nothing else: no
issue body, no
secrets, no env override -- and the task app reads the admission
from the journal, exactly as task main reads it today. The message
stays in the queue for the whole run (visibility renewed, deleted
only after settlement is journaled), so the KEDA azure-queue scaler
counting visible + invisible messages holds exactly one replica
while work is in flight and scales to zero when the queue empties.

Owner-approved numbers (Dec 15, 2026), fixed here, not env knobs:
visibility timeout 600s, renewal every 240s, consumer poll 30s.
minReplicas 0 / maxReplicas 1 / cooldownPeriod 300s / KEDA
pollingInterval 30s / queueLength 1 are infra numbers (bicep, a
separate slice); nothing in this module can change them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

from varsity.canary_issue import format_marker
from varsity.control import AdmissionRecord

__all__ = [
    "AdmissionQueue",
    "AzureAdmissionQueue",
    "QueueMessage",
    "QueueTaskStarter",
    "TaskQueueConsumer",
    "wipe_and_verify",
]

_LOG = logging.getLogger(__name__)

# Owner-approved (see module docstring); do not tune without his word.
VISIBILITY_TIMEOUT_SECONDS = 600
RENEWAL_INTERVAL_SECONDS = 240.0
POLL_INTERVAL_SECONDS = 30.0

# Dispositions after which the queue message has done its job and is
# deleted: settlement journaled (settled / settlement_pending --
# reconcile drives pending effects), or the CAS claim was lost /
# the admission is already terminal, so this delivery must run
# nothing and spend nothing (design sections 3.1, 9). Anything else
# leaves the message for redelivery / reconcile.
_DELETE_DISPOSITIONS = frozenset(
    {
        "settled",
        "settlement_pending",
        "duplicate_execution",
        "already_settled",
        "unknown_admission",
        "generation_mismatch",
        "refused",
        "cancelled",
    }
)


@dataclass
class QueueMessage:
    """One dequeued admission message; pop_receipt rotates on renew."""

    message_id: str
    pop_receipt: str
    content: str


class AdmissionQueue(Protocol):
    """The queue surface the starter and consumer need. Fake-tested."""

    async def enqueue(self, content: str) -> str:
        """Enqueue one message; return its message id."""
        ...

    async def receive(self) -> QueueMessage | None:
        """Dequeue at most one message, hidden for the visibility
        timeout, or None when the queue is empty."""
        ...

    async def renew(self, message: QueueMessage) -> None:
        """Extend visibility by a full timeout; rotates pop_receipt
        on ``message`` in place."""
        ...

    async def delete(self, message: QueueMessage) -> None: ...

    async def close(self) -> None: ...


class AzureAdmissionQueue:
    """Azure Storage Queue via managed identity; no connection string.

    ``queue_url`` is the full queue URL
    (``https://<account>.queue.core.windows.net/varsity-admissions``),
    wired by infra as ``VARSITY_ADMISSION_QUEUE_URL``. Scaler and
    data-plane RBAC are the infra slice; the task identity needs
    Storage Queue Data Contributor on that queue (its messages/write
    dataAction is what ``update_message`` visibility renewal
    requires, issue #76) plus Message Sender, and the receiver
    needs Message Sender.
    """

    def __init__(self, queue_url: str, *, client: Any | None = None) -> None:
        self._credential: Any | None = None
        if client is None:
            from azure.identity.aio import DefaultAzureCredential
            from azure.storage.queue.aio import QueueClient

            self._credential = DefaultAzureCredential()
            client = QueueClient.from_queue_url(
                queue_url, credential=self._credential
            )
        self._client = client

    async def enqueue(self, content: str) -> str:
        sent = await self._client.send_message(content)
        return str(sent.id)

    async def receive(self) -> QueueMessage | None:
        async for message in self._client.receive_messages(
            messages_per_page=1,
            visibility_timeout=VISIBILITY_TIMEOUT_SECONDS,
        ):
            return QueueMessage(
                message_id=str(message.id),
                pop_receipt=str(message.pop_receipt),
                content=str(message.content),
            )
        return None

    async def renew(self, message: QueueMessage) -> None:
        updated = await self._client.update_message(
            message.message_id,
            pop_receipt=message.pop_receipt,
            visibility_timeout=VISIBILITY_TIMEOUT_SECONDS,
        )
        message.pop_receipt = str(updated.pop_receipt)

    async def delete(self, message: QueueMessage) -> None:
        await self._client.delete_message(
            message.message_id, pop_receipt=message.pop_receipt
        )

    async def close(self) -> None:
        try:
            await self._client.close()
        finally:
            if self._credential is not None:
                await self._credential.close()


class QueueTaskStarter:
    """Receiver-side TaskStarter: enqueue instead of ARM job start.

    Plugs into the existing ReceiverService seam unchanged: the
    journal commit, fence check, spend gate, crew-slot claim and
    start-attempt CAS all happen before this is called, and a raise
    here lands exactly where a failed ARM start lands today
    (``start_failed``, reconcile re-drives). Enqueue retries a few
    times first (design section 9); the journal already committed,
    so enqueue failure is never an admission rejection.
    """

    def __init__(
        self,
        queue: AdmissionQueue,
        *,
        attempts: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._queue = queue
        self._attempts = attempts
        self._sleep = sleep

    async def start_task(self, admission: AdmissionRecord) -> str:
        # admission_id + generation + start_attempt cross the
        # queue. The attempt binds the message to the start that
        # minted it: a stale/redelivered message must not adopt a
        # newer attempt from the journal row.
        if not admission.start_attempt:
            raise ValueError("enqueue requires a start attempt")
        content = json.dumps(
            {
                "admission_id": admission.admission_id,
                "generation": admission.generation,
                "start_attempt": admission.start_attempt,
            }
        )
        last_error: Exception | None = None
        for attempt in range(self._attempts):
            try:
                message_id = await self._queue.enqueue(content)
            except Exception as exc:
                last_error = exc
                _LOG.warning(
                    "admission %s enqueue attempt %d/%d failed: %s",
                    admission.admission_id,
                    attempt + 1,
                    self._attempts,
                    exc,
                )
                if attempt + 1 < self._attempts:
                    await self._sleep(float(2**attempt))
            else:
                return f"queue:{message_id}"
        assert last_error is not None
        raise last_error


def _parse_message(content: str) -> tuple[str, str, str] | None:
    """Strict trust-boundary check: exactly the three bound fields.

    Anything else is poison -- it can never become runnable -- so
    the consumer deletes it loud rather than redelivering forever.
    """
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    if not isinstance(payload, dict) or set(payload) != {
        "admission_id",
        "generation",
        "start_attempt",
    }:
        return None
    values = (
        payload["admission_id"],
        payload["generation"],
        payload["start_attempt"],
    )
    if not all(isinstance(v, str) and v.strip() for v in values):
        return None
    return values


# Roots the wipe must never touch, whatever the caller passes: the
# app code and the filesystem root are not work areas.
_FORBIDDEN_WIPE_ROOTS = frozenset({Path("/"), Path("/app")})


def wipe_and_verify(roots: Sequence[Path]) -> bool:
    """Wipe work areas and verify empty; False refuses the admission.

    Design section 6 rank 1: a warm replica is reused, so fresh
    state is enforced in app code -- wipe before claiming, wipe
    after settling, refuse on doubt. A dirty replica stalls loud
    (message left for redelivery/reconcile); it never silently
    serves the next task on residue. Symlinked roots are refused,
    never followed.
    """
    for root in roots:
        try:
            if root in _FORBIDDEN_WIPE_ROOTS or root.is_symlink():
                _LOG.error("wipe refused for unsafe root %s", root)
                return False
            root.mkdir(parents=True, exist_ok=True)
            for child in root.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            if any(root.iterdir()):
                _LOG.error("wipe verification failed: %s not empty", root)
                return False
        except OSError:
            _LOG.exception("wipe failed for %s", root)
            return False
    return True


# (admission_id, generation, start_attempt, message_id, on_claim).
# on_claim is called synchronously with the exact claim ID the
# moment run_admission's CAS claim lands (issue #80), so the
# SIGTERM path can journal a stall for this runner's claim only --
# never another runner's admission on duplicate delivery/rollover.
RunOne = Callable[[str, str, str, str, Callable[[str], None]], Awaitable[str]]
# Best-effort stall journal for the in-flight admission on SIGTERM,
# conditional on the exact claim ID + RUNNING (issue #80).
JournalStall = Callable[[str, str], Awaitable[None]]

# SIGTERM budget for cancel + stall journal (issue #80).
# shortcut: the platform terminationGracePeriodSeconds default/max
# are unverified (docs/scale-to-zero-apps-design.md section 13), so
# this is an internal best-effort bound, not a platform number;
# upgrade to a value derived from the verified grace once the
# spike in section 13 lands.
STOP_GRACE_SECONDS = 20.0


class TaskQueueConsumer:
    """One admission at a time: dequeue, wipe, claim+run, settle, delete.

    Sequential by construction -- while a pipeline runs the consumer
    does not dequeue a second message; it stays visible to KEDA,
    holding the replica (design sections 4, 5.1). The CAS claim
    itself lives in the existing ``run_admission`` seam behind
    ``run_one``; this loop owns only queue lifetime.
    """

    def __init__(
        self,
        queue: AdmissionQueue,
        run_one: RunOne,
        *,
        wipe_roots: Sequence[Path],
        journal_stall: JournalStall | None = None,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        renewal_interval: float = RENEWAL_INTERVAL_SECONDS,
        stop_grace_seconds: float = STOP_GRACE_SECONDS,
    ) -> None:
        self._queue = queue
        self._run_one = run_one
        self._wipe_roots = tuple(wipe_roots)
        self._journal_stall = journal_stall
        self._poll_interval = poll_interval
        self._renewal_interval = renewal_interval
        self._stop_grace_seconds = stop_grace_seconds
        self._stopping = asyncio.Event()

    def request_stop(self) -> None:
        """SIGTERM: stop dequeuing; in-flight handling cancels the
        runner, journals a claim-conditional stall best-effort
        within the stop grace, and exits (design sections 4, 9)."""
        self._stopping.set()

    async def run_forever(self) -> None:
        while not self._stopping.is_set():
            try:
                message = await self._queue.receive()
            except Exception:
                # A queue outage must not kill the replica: the
                # message (if any) still holds it via KEDA, and
                # reconcile remains the garbage collector.
                _LOG.exception("queue receive failed; backing off")
                message = None
            if message is None:
                await self._wait_poll()
                continue
            await self._handle(message)

    async def _wait_poll(self) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), self._poll_interval)
        except TimeoutError:
            pass

    async def _handle(self, message: QueueMessage) -> None:
        parsed = _parse_message(message.content)
        if parsed is None:
            _LOG.error(
                "deleting malformed admission message %s", message.message_id
            )
            await self._delete_quietly(message)
            return
        admission_id, generation, start_attempt = parsed
        _LOG.info(
            "%s",
            format_marker(
                "dequeue", admission=admission_id, message=message.message_id
            ),
        )
        if not await asyncio.to_thread(wipe_and_verify, self._wipe_roots):
            # Refuse on doubt: leave the message; redelivery after
            # the visibility timeout (or reconcile) retries on a
            # replica that can prove fresh state.
            _LOG.error(
                "admission %s refused: wipe-verify failed, message left",
                admission_id,
            )
            return
        _LOG.info("%s", format_marker("pre_wipe", admission=admission_id))
        renewal = asyncio.create_task(self._renew_forever(message))
        claim: list[str] = []

        async def run_coro() -> str:
            return await self._run_one(
                admission_id,
                generation,
                start_attempt,
                message.message_id,
                claim.append,
            )

        run: asyncio.Task[str] = asyncio.create_task(run_coro())
        stop_wait = asyncio.create_task(self._stopping.wait())
        try:
            done, _ = await asyncio.wait(
                {run, stop_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            if run not in done:
                # SIGTERM mid-run (issue #80): cancel and await the
                # runner FIRST -- journaling a stall while the
                # pipeline still works settles an admission that may
                # yet spend or arm -- then journal conditional on
                # this runner's exact claim. The whole sequence is
                # bounded to the stop grace; past it the platform
                # kill is imminent and redelivery + claim staleness
                # is the recovery grammar, same as a hard job death.
                # The message is NOT deleted.
                _LOG.warning(
                    "stop requested during admission %s; cancelling runner",
                    admission_id,
                )
                deadline = time.monotonic() + self._stop_grace_seconds
                run.cancel()
                # Half the grace for cancellation, half reserved
                # for the journal.
                done, _ = await asyncio.wait(
                    {run}, timeout=self._stop_grace_seconds / 2
                )
                if run not in done:
                    # Journal ordering (issue #220): no terminal
                    # entry while the runner is still alive -- it
                    # may yet spend, push, or arm, and a stall
                    # record would settle work that never finished.
                    # Claim staleness is the recovery grammar, same
                    # as a hard job death.
                    _LOG.error(
                        "admission %s runner ignored cancellation past "
                        "the stop grace; no stall journaled while it "
                        "is still running",
                        admission_id,
                    )
                    return
                # Retrieve cancellation/exception; the stall
                # journal below is the record, not the raise.
                await asyncio.gather(run, return_exceptions=True)
                if self._journal_stall is not None and claim:
                    try:
                        await asyncio.wait_for(
                            self._journal_stall(admission_id, claim[-1]),
                            timeout=max(0.0, deadline - time.monotonic()),
                        )
                    except Exception:
                        _LOG.exception(
                            "stall journal failed for %s", admission_id
                        )
                elif self._journal_stall is not None:
                    # No claim landed (pre-claim stop, or the claim
                    # CAS committed as cancellation landed): there
                    # is no claim of ours to settle, and journaling
                    # by admission ID alone could settle another
                    # runner's admission. Leave it to redelivery +
                    # claim staleness.
                    _LOG.warning(
                        "admission %s stopped before claim; "
                        "no stall journaled",
                        admission_id,
                    )
                return
            try:
                disposition = run.result()
            except Exception:
                # Pre-claim failure (journal/store): leave the
                # message for redelivery. Pipeline failures never
                # reach here -- run_admission journals them as a
                # stalled outcome and settles.
                _LOG.exception(
                    "admission %s run raised before settlement; "
                    "message left for redelivery",
                    admission_id,
                )
                return
            _LOG.info("admission %s: %s", admission_id, disposition)
            if disposition in _DELETE_DISPOSITIONS:
                # Stop and await renewal BEFORE deleting (issue
                # #86): a concurrent update_message rotates the pop
                # receipt, and deleting with the stale receipt
                # leaves a settled message to redeliver. Awaiting
                # the renewal task retains the latest receipt --
                # an in-flight renewal is shielded to completion
                # in _renew_forever, never cancelled mid-update.
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
                await self._delete_quietly(message, admission_id=admission_id)
            else:
                _LOG.warning(
                    "admission %s disposition %s; message left",
                    admission_id,
                    disposition,
                )
        finally:
            stop_wait.cancel()
            renewal.cancel()
            await asyncio.gather(stop_wait, renewal, return_exceptions=True)
            if not run.done():
                # Runner outlived the stop grace: wiping under a
                # live pipeline corrupts its checkout. The process
                # is exiting; the next admission's pre-wipe on a
                # fresh replica refuses on residue.
                _LOG.error(
                    "post-run wipe skipped for %s: runner still live",
                    admission_id,
                )
            elif not await asyncio.to_thread(
                wipe_and_verify, self._wipe_roots
            ):
                # Wipe again after work ends (design 6); failure is
                # loud and the next admission's pre-wipe refuses.
                _LOG.error("post-run wipe-verify failed for %s", admission_id)
            else:
                _LOG.info(
                    "%s", format_marker("post_wipe", admission=admission_id)
                )

    async def _renew_forever(self, message: QueueMessage) -> None:
        while True:
            await asyncio.sleep(self._renewal_interval)
            renewing: asyncio.Task[None] = asyncio.ensure_future(
                self._queue.renew(message)
            )
            try:
                await asyncio.shield(renewing)
            except asyncio.CancelledError:
                # Stop requested mid-renewal (issue #86): let the
                # in-flight update_message finish so the rotated
                # pop receipt lands on ``message`` before anyone
                # deletes with it, then honour the cancellation.
                await asyncio.gather(renewing, return_exceptions=True)
                raise
            except Exception:
                # Logged loud, loop continues: if renewal is truly
                # dead the message reappears, a second runner may
                # dequeue it, and the CAS claim refuses the double
                # run (design 5.1, 9). The fence/journal are truth.
                _LOG.exception(
                    "visibility renewal failed for message %s",
                    message.message_id,
                )

    async def _delete_quietly(
        self, message: QueueMessage, *, admission_id: str | None = None
    ) -> None:
        try:
            await self._queue.delete(message)
        except Exception:
            # Redelivery of a settled/claim-lost message is deleted
            # by whoever dequeues it next; never fatal here.
            _LOG.exception(
                "queue delete failed for message %s", message.message_id
            )
        else:
            _LOG.info(
                "%s",
                format_marker(
                    "message_deleted",
                    admission=admission_id,
                    message=message.message_id,
                ),
            )


def task_app_handler() -> type[BaseHTTPRequestHandler]:
    """GET /healthz and POST /wake; no endpoint accepts an admission.

    The queue is the only handoff (design section 4), so there is no
    receiver-to-task auth to design or leak. The task app's scale
    rules are queue-only, so /wake does NOT wake it from zero and
    cannot hold a replica up: unauthenticated HTTP must not keep the
    privileged app awake. It only answers (and logs, distinct from a
    real run) when a replica is already running; operator exec
    happens during a queue-held run or after a manual scale-up.
    Config validation happens before the server binds, so /healthz
    never reports ready for an unconfigured replica.
    """

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return None

        def _send(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/healthz", "/health"):
                self._send(HTTPStatus.OK, {"status": "ok"})
            else:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            # Drain any body so keep-alive framing stays sane.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if 0 < length <= 65536:
                self.rfile.read(length)
            if self.path == "/wake":
                _LOG.info("wake: operator (no admission, no work started)")
                self._send(HTTPStatus.OK, {"status": "awake"})
            else:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler


def serve_task_app_http(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), task_app_handler())
    server.daemon_threads = True
    return server
