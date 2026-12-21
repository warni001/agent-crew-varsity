"""Remote sandbox workspace backend (pipeline side).

Transport choice: blob mailbox, ported from the old crew. The
sandbox is a Container Apps *Job* -- it has no ingress endpoint, so
direct HTTP would mean converting it to a Container App (always-on
or scale-to-zero ingress, plus an auth secret the builder could
read and reuse). The mailbox needs no new resource shape: the
pipeline overwrites a request blob, the worker overwrites a
response blob, ids correlate, and the worker's only credentials are
single-blob, direction-scoped, short-TTL user-delegation SAS URLs
(request read-only, response write-only, checkout read-only).
Builder-readable by construction; scope is the protection. Polling
latency (~1s) is acceptable for builder tool calls.

Boundary (docs/spike-3-builder-isolation.md): builder agent loop in
the task job, builder tools here, proxied to the sandbox job.
``Coder`` attaches this backend -- never ``LocalWorkspace`` -- in
production. No GitHub/Azure authority is ever brokered into the
sandbox; clone/push/PR are pipeline acts, the sandbox receives a
checkout archive sanitized for known credential shapes and returns
the worked tree.
"""

import asyncio
import base64
import binascii
import logging
import shlex
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from pydantic_ai.workspaces import (
    CommandResult,
    FileEntry,
    SupportsCommands,
    SupportsFilesystem,
    SupportsRealpath,
    SupportsRunInDirectory,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceOutputLimitError,
    WorkspaceReadOnlyError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)
from pydantic_ai.workspaces.protocol import validate_timeout

from varsity.failures import redact
from varsity.isolation import SandboxSpec, builder_env, validate_sandbox_spec

if TYPE_CHECKING:
    from azure.storage.blob import UserDelegationKey
from varsity.sandbox_rpc import (
    MAX_MESSAGE_BYTES,
    MAX_OUTPUT_BYTES,
    VIRTUAL_ROOT,
    ExistsRequest,
    ExportTreeRequest,
    ListDirRequest,
    MakeDirRequest,
    PingRequest,
    ReadBytesRequest,
    RealpathRequest,
    RemoveRequest,
    RpcRequest,
    RpcResponse,
    RunRequest,
    StatRequest,
    WriteBytesRequest,
    decode_response,
    encode_request,
)

_LOG = logging.getLogger("varsity.sandbox.shell")

WORKER_COMMAND: tuple[str, ...] = ("python", "-m", "varsity.sandbox_worker")

# Hang/liveness safety only, not spend enforcement (see pipeline).
TASK_LIMIT = timedelta(minutes=59)
READY_LIMIT = timedelta(minutes=5)
MAILBOX_MARGIN = timedelta(minutes=11)
# shortcut: mailbox SAS is not renewed, upgrade to renewal before
# expiry if tasks can start long after minting or run past 59 minutes;
# mint immediately before launch or pass task_deadline meanwhile.
DEFAULT_MAILBOX_TTL = READY_LIMIT + TASK_LIMIT + MAILBOX_MARGIN


@dataclass(frozen=True, kw_only=True)
class ShellAudit:
    """One builder shell execution, for the ledger/trace (section 2.4)."""

    command: str
    shell: bool
    exit_code: int | None  # None when it timed out / hit the output cap
    duration_ms: int


AuditSink = Callable[[ShellAudit], None]


def _log_audit(audit: ShellAudit) -> None:
    _LOG.info(
        "sandbox shell exit=%s duration_ms=%d command=%r",
        audit.exit_code,
        audit.duration_ms,
        redact(audit.command),
    )


class SandboxTransport(Protocol):
    """One request/response exchange with the sandbox worker."""

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse: ...


class BlobDownloadLike(Protocol):
    """The slice of StorageStreamDownloader the mailbox uses."""

    def readall(self) -> bytes: ...


class BlobLike(Protocol):
    """The slice of azure.storage.blob.BlobClient the mailbox uses."""

    @property
    def url(self) -> str: ...

    @property
    def blob_name(self) -> str: ...

    def upload_blob(self, data: bytes, *, overwrite: bool) -> object: ...

    def download_blob(
        self, offset: int | None = None, length: int | None = None
    ) -> BlobDownloadLike: ...

    def delete_blob(self) -> object: ...


class BlobServiceLike(Protocol):
    """The slice of BlobServiceClient BlobMailbox.create uses."""

    @property
    def account_name(self) -> str | None: ...

    def get_user_delegation_key(
        self, key_start_time: datetime, key_expiry_time: datetime
    ) -> "UserDelegationKey": ...

    def get_blob_client(self, container: str, blob: str) -> BlobLike: ...


def _is_transient_azure_error(exc: AzureError) -> bool:
    if isinstance(exc, (ServiceRequestError, ServiceResponseError)):
        return True
    return isinstance(exc, HttpResponseError) and exc.status_code in {
        408,
        429,
        500,
        502,
        503,
        504,
    }


class BlobMailboxTransport:
    """RpcTransport over two blobs: request overwritten, response polled."""

    def __init__(
        self,
        request_blob: BlobLike,
        response_blob: BlobLike,
        *,
        poll_interval: float = 1.0,
    ) -> None:
        self._request_blob = request_blob
        self._response_blob = response_blob
        self._poll_interval = poll_interval
        self._lock = asyncio.Lock()

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        async with self._lock:
            data = encode_request(request)
            deadline = time.monotonic() + timeout
            await self._upload_request(data, deadline)
            while True:
                response = await self._poll_once(request.id)
                if response is not None:
                    return response
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WorkspaceUnavailableError(
                        "sandbox worker did not respond before timeout"
                    )
                await asyncio.sleep(min(self._poll_interval, remaining))

    async def _upload_request(self, data: bytes, deadline: float) -> None:
        backoff = 0.1
        while True:
            try:
                await asyncio.to_thread(
                    self._request_blob.upload_blob, data, overwrite=True
                )
                return
            except (AzureError, OSError) as exc:
                if isinstance(exc, AzureError) and not _is_transient_azure_error(exc):
                    raise WorkspaceUnavailableError(
                        "sandbox mailbox request upload failed"
                    ) from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WorkspaceUnavailableError(
                        "sandbox mailbox request upload did not complete before timeout"
                    ) from exc
                await asyncio.sleep(min(backoff, remaining))
                backoff = min(backoff * 2, 2.0)

    async def _poll_once(self, request_id: str) -> RpcResponse | None:
        try:
            downloader = await asyncio.to_thread(
                self._response_blob.download_blob, offset=0, length=MAX_MESSAGE_BYTES + 1
            )
            data = await asyncio.to_thread(downloader.readall)
        except ResourceNotFoundError:
            return None
        except (AzureError, OSError) as exc:
            if isinstance(exc, AzureError) and not _is_transient_azure_error(exc):
                raise WorkspaceUnavailableError(
                    "sandbox mailbox response download failed"
                ) from exc
            return None
        if not data:
            return None
        if len(data) > MAX_MESSAGE_BYTES:
            raise WorkspaceUnavailableError("sandbox worker response exceeds size limit")
        try:
            response = decode_response(data)
        except ValueError as exc:
            raise WorkspaceUnavailableError("sandbox worker response is invalid") from exc
        return response if response.id == request_id else None


@dataclass(frozen=True, kw_only=True)
class MailboxUrls:
    """Worker-facing SAS URLs; each is one blob, one direction, short TTL."""

    request: str
    response: str
    checkout: str


class BlobMailbox:
    """A minted mailbox: transport for the pipeline, URLs for the worker."""

    def __init__(
        self,
        urls: MailboxUrls,
        transport: SandboxTransport,
        blobs: Sequence[BlobLike],
    ) -> None:
        self.urls = urls
        self.transport = transport
        self._blobs = blobs

    @classmethod
    async def create(
        cls,
        service: BlobServiceLike,
        container: str,
        checkout_archive: bytes,
        *,
        ttl: timedelta | None = None,
        task_deadline: datetime | None = None,
    ) -> "BlobMailbox":
        """Mint per-blob user-delegation SAS URLs and upload the checkout.

        ``service`` is an azure.storage.blob.BlobServiceClient
        authenticated as the task identity. Expiry derives from
        ``task_deadline`` plus margin when supplied; otherwise the
        default covers readiness, the 59-minute task limit, and
        cleanup margin from minting time.
        """
        if ttl is not None and task_deadline is not None:
            raise ValueError("pass ttl or task_deadline, not both")
        if ttl is not None and ttl <= timedelta(0):
            raise ValueError("mailbox ttl must be positive")
        from azure.storage.blob import BlobSasPermissions, generate_blob_sas

        def _create() -> BlobMailbox:
            now = datetime.now(UTC)
            if task_deadline is not None:
                if task_deadline.tzinfo is None:
                    raise ValueError("task_deadline must be timezone-aware")
                expiry = task_deadline + MAILBOX_MARGIN
            else:
                expiry = now + (ttl if ttl is not None else DEFAULT_MAILBOX_TTL)
            if expiry <= now:
                raise ValueError("mailbox expiry must be in the future")
            if not service.account_name:
                raise ValueError("blob service has no account name")
            key = service.get_user_delegation_key(now - timedelta(minutes=5), expiry)
            prefix = uuid4().hex
            blobs: dict[str, BlobLike] = {}
            urls: dict[str, str] = {}
            permissions = {
                "request": BlobSasPermissions(read=True),
                "response": BlobSasPermissions(create=True, write=True),
                "checkout": BlobSasPermissions(read=True),
            }
            for name, permission in permissions.items():
                blob = service.get_blob_client(container, f"{prefix}/{name}")
                blobs[name] = blob
                sas = generate_blob_sas(
                    service.account_name,
                    container,
                    blob.blob_name,
                    user_delegation_key=key,
                    permission=permission,
                    expiry=expiry,
                    protocol="https",
                )
                urls[name] = f"{blob.url}?{sas}"
            blobs["checkout"].upload_blob(checkout_archive, overwrite=False)
            return cls(
                urls=MailboxUrls(
                    request=urls["request"],
                    response=urls["response"],
                    checkout=urls["checkout"],
                ),
                transport=BlobMailboxTransport(blobs["request"], blobs["response"]),
                blobs=list(blobs.values()),
            )

        return await asyncio.to_thread(_create)

    async def delete(self) -> None:
        """Best-effort mailbox cleanup; SAS expiry is the backstop."""
        for blob in self._blobs:
            try:
                await asyncio.to_thread(blob.delete_blob)
            except Exception:
                _LOG.warning("could not delete sandbox mailbox blob")


def _request_summary(request: RpcRequest) -> str:
    """Redacted arg summary: paths/commands, never file contents."""
    path = getattr(request, "path", None)
    if isinstance(path, str):
        return redact(path)
    command = getattr(request, "command", None)
    if command is not None:
        text = command if isinstance(command, str) else shlex.join(command)
        return redact(text)
    return "-"


def _result_summary(result: Any) -> str:
    """Result shape only: exit/counts/sizes, never content."""
    exit_code = getattr(result, "exit_code", None)
    if exit_code is not None:
        return f"exit={exit_code}"
    entries = getattr(result, "entries", None)
    if entries is not None:
        return f"entries={len(entries)}"
    data = getattr(result, "data_b64", None)
    if isinstance(data, str):
        return f"bytes~{len(data) * 3 // 4}"
    exists = getattr(result, "exists", None)
    if exists is not None:
        return f"exists={exists}"
    return "ok"


class RemoteSandboxBackend(
    WorkspaceBackend,
    SupportsCommands,
    SupportsFilesystem,
    SupportsRealpath,
    SupportsRunInDirectory,
):
    """WorkspaceBackend proxying every operation to the sandbox job."""

    def __init__(
        self,
        transport: SandboxTransport,
        *,
        execution_id: str,
        audit: AuditSink = _log_audit,
        call_timeout: float = TASK_LIMIT.total_seconds(),
    ) -> None:
        self._transport = transport
        self._ref = WorkspaceRef(provider="varsity-sandbox", id=execution_id)
        self._audit = audit
        self._call_timeout = call_timeout

    @property
    def ref(self) -> WorkspaceRef:
        return self._ref

    async def working_dir(self) -> str:
        return VIRTUAL_ROOT

    async def wait_ready(
        self,
        *,
        timeout: float = 300.0,
        status_checker: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        """Poll ping until the worker has its checkout and is serving.

        ``status_checker`` mirrors agent-crew ``Sandbox.receive``
        (crew/sandbox.py:112): a terminal execution status fails
        fast instead of burning the whole ready deadline pinging a
        dead worker (attempts 4-5 waited the full 5 minutes).
        """
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        next_status = time.monotonic() + 10
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cause = (
                    f"; last ping failure: {type(last).__name__}: {redact(str(last))}"
                    if last is not None
                    else ""
                )
                raise WorkspaceUnavailableError(
                    f"sandbox worker never became ready{cause}"
                )
            if status_checker is not None and time.monotonic() >= next_status:
                next_status = time.monotonic() + 10
                try:
                    status = await status_checker()
                except Exception:
                    status = ""  # status read failure is not death evidence
                if status in {"Failed", "Succeeded", "Stopped", "Degraded"}:
                    raise WorkspaceUnavailableError(
                        f"sandbox execution exited before responding (status {status})"
                    )
            try:
                await self._call(PingRequest(id=uuid4().hex), timeout=min(10.0, remaining))
                _LOG.info("sandbox worker ready execution=%s", self._ref.id)
                return
            except Exception as exc:  # CancelledError is BaseException, propagates
                # Any ping failure before the deadline is "not ready
                # yet": image pull/start/checkout take minutes, and a
                # non-WorkspaceUnavailableError escaping here killed
                # attempt 3 ~2s after ARM start (Dec 15, 2026).
                last = exc
                await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))

    async def export_tree(self) -> bytes:
        """Worked tree (tar.gz, no .git) for the pipeline to commit/push."""
        result = await self._call(ExportTreeRequest(id=uuid4().hex))
        return _decode_b64(result.archive_b64)

    async def _call(self, request: RpcRequest, *, timeout: float | None = None) -> Any:
        started = time.monotonic()
        try:
            response = await self._transport.call(
                request, timeout=self._call_timeout if timeout is None else timeout
            )
        except BaseException as exc:
            if request.op != "ping":
                _LOG.warning(
                    "tool op=%s args=%s failed %s: %s duration_ms=%d",
                    request.op,
                    _request_summary(request),
                    type(exc).__name__,
                    redact(str(exc)),
                    int((time.monotonic() - started) * 1000),
                )
            raise
        if response.id != request.id:
            raise WorkspaceUnavailableError("sandbox worker response id mismatch")
        if response.error is not None:
            if request.op != "ping":
                _LOG.warning(
                    "tool op=%s args=%s error=%s duration_ms=%d",
                    request.op,
                    _request_summary(request),
                    response.error.kind,
                    int((time.monotonic() - started) * 1000),
                )
            raise _map_error(response)
        result = response.result
        if result is None or result.op != request.op:
            raise WorkspaceUnavailableError("sandbox worker response op mismatch")
        if request.op != "ping":
            _LOG.info(
                "tool op=%s args=%s result=%s duration_ms=%d",
                request.op,
                _request_summary(request),
                _result_summary(result),
                int((time.monotonic() - started) * 1000),
            )
        return result

    # -- SupportsCommands / SupportsRunInDirectory ---------------------

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        return await self.run_in_directory(
            command, cwd=VIRTUAL_ROOT, shell=shell, env=env, timeout=timeout
        )

    async def run_in_directory(
        self,
        command: WorkspaceCommand,
        *,
        cwd: str,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        validate_timeout(timeout)
        if shell and not isinstance(command, str):
            raise TypeError("shell=True requires a string command")
        if not shell:
            if isinstance(command, str):
                raise TypeError("shell=False requires an argv sequence")
            if not command:
                raise ValueError("command must not be empty")
        # shortcut: cancelling a run abandons mailbox polling while the
        # worker command runs to its timeout, upgrade to a cancel RPC
        # the worker can receive while a command is in flight.
        audit_command = command if isinstance(command, str) else shlex.join(command)
        started = time.monotonic()
        try:
            result = await self._call(
                RunRequest(
                    id=uuid4().hex,
                    command=command if isinstance(command, str) else list(command),
                    shell=shell,
                    cwd=cwd,
                    env=dict(env or {}),
                    timeout=timeout,
                ),
                # Transport must outlive the command timeout so the
                # worker's timeout verdict, not ours, is what surfaces.
                timeout=(timeout + 30.0) if timeout is not None else None,
            )
        except BaseException:
            self._audit(
                ShellAudit(
                    command=audit_command,
                    shell=shell,
                    exit_code=None,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
            raise
        self._audit(
            ShellAudit(
                command=audit_command,
                shell=shell,
                exit_code=result.exit_code,
                duration_ms=result.duration_ms,
            )
        )
        return CommandResult(
            exit_code=result.exit_code, stdout=result.stdout, stderr=result.stderr
        )

    # -- SupportsFilesystem ---------------------------------------------

    async def read_bytes(self, path: str) -> bytes:
        result = await self._call(ReadBytesRequest(id=uuid4().hex, path=path))
        return _decode_b64(result.data_b64)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self._call(
            WriteBytesRequest(
                id=uuid4().hex, path=path, data_b64=base64.b64encode(data).decode()
            )
        )

    async def stat(self, path: str) -> FileEntry:
        result = await self._call(StatRequest(id=uuid4().hex, path=path))
        entry = result.entry
        return FileEntry(
            name=entry.name, path=entry.path, is_dir=entry.is_dir, size=entry.size
        )

    async def list_dir(self, path: str) -> Sequence[FileEntry]:
        result = await self._call(ListDirRequest(id=uuid4().hex, path=path))
        return [
            FileEntry(name=e.name, path=e.path, is_dir=e.is_dir, size=e.size)
            for e in result.entries
        ]

    async def make_dir(self, path: str) -> None:
        await self._call(MakeDirRequest(id=uuid4().hex, path=path))

    async def remove(self, path: str) -> None:
        if path in ("/", VIRTUAL_ROOT):
            raise ValueError("cannot remove the workspace root or its ancestor")
        await self._call(RemoveRequest(id=uuid4().hex, path=path))

    async def exists(self, path: str) -> bool:
        result = await self._call(ExistsRequest(id=uuid4().hex, path=path))
        return bool(result.exists)

    async def realpath(self, path: str) -> str:
        result = await self._call(RealpathRequest(id=uuid4().hex, path=path))
        return str(result.path)


def _decode_b64(data: str) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WorkspaceUnavailableError("sandbox worker returned invalid base64") from exc


def _map_error(response: RpcResponse) -> Exception:
    error = response.error
    if error is None:
        return WorkspaceUnavailableError("sandbox worker response has no error")
    match error.kind:
        case "not_found":
            return FileNotFoundError(error.message)
        case "is_dir":
            return IsADirectoryError(error.message)
        case "not_dir":
            return NotADirectoryError(error.message)
        case "file_exists":
            return FileExistsError(error.message)
        case "read_only":
            return WorkspaceReadOnlyError(error.message)
        case "permission":
            return PermissionError(error.message)
        case "value":
            return ValueError(error.message)
        case "timeout":
            return WorkspaceTimeoutError(
                error.message, stdout=error.stdout, stderr=error.stderr
            )
        case "output_limit":
            return WorkspaceOutputLimitError(
                error.message,
                limit=MAX_OUTPUT_BYTES,
                stdout=error.stdout,
                stderr=error.stderr,
            )
        case "internal":
            return WorkspaceUnavailableError(f"sandbox worker error: {error.message}")


# -- start path -----------------------------------------------------------


def build_sandbox_spec(
    *,
    image: str,
    admission_id: str,
    env_source: Mapping[str, str],
    urls: MailboxUrls,
) -> SandboxSpec:
    """The only spec shape the pipeline may start: validated, no authority."""
    env = builder_env(env_source)
    env["VARSITY_ADMISSION_ID"] = admission_id
    env["VARSITY_MAILBOX_REQUEST_URL"] = urls.request
    env["VARSITY_MAILBOX_RESPONSE_URL"] = urls.response
    env["VARSITY_CHECKOUT_URL"] = urls.checkout
    spec = SandboxSpec(image=image, command=WORKER_COMMAND, env=env)
    validate_sandbox_spec(spec)
    return spec


# Wave 2 supplies the ARM start/stop calls; starter receives only a
# validated spec, stopper receives the execution id it returned.
SandboxStarter = Callable[[SandboxSpec], Awaitable[str]]
SandboxStopper = Callable[[str], Awaitable[None]]


class SandboxLaunchError(WorkspaceUnavailableError):
    """Readiness failed after start; carries the execution to stop."""

    def __init__(self, execution_id: str, message: str) -> None:
        super().__init__(message)
        self.execution_id = execution_id


@dataclass(frozen=True, kw_only=True)
class SandboxLaunch:
    backend: RemoteSandboxBackend
    spec: SandboxSpec | None
    execution_id: str


async def launch_sandbox(
    *,
    image: str,
    admission_id: str,
    env_source: Mapping[str, str],
    mailbox: BlobMailbox,
    starter: SandboxStarter,
    stopper: SandboxStopper | None = None,
    status_checker: Callable[[str], Awaitable[str]] | None = None,
    audit: AuditSink = _log_audit,
    ready_timeout: float = READY_LIMIT.total_seconds(),
) -> SandboxLaunch:
    """Validate, start, wait ready. An invalid spec cannot start:
    validation runs (and raises) before ``starter`` is ever called."""
    spec = build_sandbox_spec(
        image=image, admission_id=admission_id, env_source=env_source, urls=mailbox.urls
    )
    # shortcut: starter failure after ARM accepts a start has no
    # execution id to stop, upgrade when the ARM starter returns a
    # handle before the start call can fail ambiguously.
    execution_id = await starter(spec)
    backend = RemoteSandboxBackend(
        mailbox.transport, execution_id=execution_id, audit=audit
    )
    try:
        await backend.wait_ready(
            timeout=ready_timeout,
            status_checker=(
                (lambda: status_checker(execution_id))
                if status_checker is not None
                else None
            ),
        )
    except BaseException as exc:
        if stopper is not None:
            try:
                await stopper(execution_id)
            except Exception:
                _LOG.exception("could not stop sandbox execution %s", execution_id)
        await mailbox.delete()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise SandboxLaunchError(
            execution_id,
            f"sandbox execution {execution_id} did not become ready: "
            f"{type(exc).__name__}: {redact(str(exc))}",
        ) from exc
    return SandboxLaunch(backend=backend, spec=spec, execution_id=execution_id)
