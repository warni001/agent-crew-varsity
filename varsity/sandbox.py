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
credential-free checkout archive and returns the worked tree.
"""

import asyncio
import base64
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import uuid4

from pydantic_ai.workspaces import (
    CommandResult,
    FileEntry,
    SupportsCommands,
    SupportsCopy,
    SupportsFilesystem,
    SupportsMove,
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

from varsity.isolation import SandboxSpec, builder_env, validate_sandbox_spec
from varsity.sandbox_rpc import (
    VIRTUAL_ROOT,
    CopyRequest,
    ExistsRequest,
    ExportTreeRequest,
    ListDirRequest,
    MakeDirRequest,
    MoveRequest,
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
        audit.command,
    )


class SandboxTransport(Protocol):
    """One request/response exchange with the sandbox worker."""

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse: ...


class BlobLike(Protocol):
    """The slice of azure.storage.blob.BlobClient the mailbox uses."""

    def upload_blob(self, data: bytes, *, overwrite: bool) -> Any: ...

    def download_blob(self) -> Any: ...

    def delete_blob(self) -> Any: ...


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
            await asyncio.to_thread(
                self._request_blob.upload_blob, data, overwrite=True
            )
            deadline = time.monotonic() + timeout
            while True:
                response = await self._poll_once(request.id)
                if response is not None:
                    return response
                if time.monotonic() >= deadline:
                    raise WorkspaceUnavailableError(
                        "sandbox worker did not respond before timeout"
                    )
                await asyncio.sleep(self._poll_interval)

    async def _poll_once(self, request_id: str) -> RpcResponse | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            downloader = await asyncio.to_thread(self._response_blob.download_blob)
            data: bytes = await asyncio.to_thread(downloader.readall)
        except ResourceNotFoundError:
            return None
        if not data:
            return None
        response = decode_response(data)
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
        transport: BlobMailboxTransport,
        blobs: Sequence[BlobLike],
    ) -> None:
        self.urls = urls
        self.transport = transport
        self._blobs = blobs

    @classmethod
    async def create(
        cls,
        service: Any,
        container: str,
        checkout_archive: bytes,
        *,
        ttl: timedelta = timedelta(hours=1),
    ) -> "BlobMailbox":
        """Mint per-blob user-delegation SAS URLs and upload the checkout.

        ``service`` is an azure.storage.blob.BlobServiceClient
        authenticated as the task identity (which needs blob data
        contributor on the mailbox container -- infra, wave 2).
        Not live-tested; fake-tested at the transport seam.
        """
        from azure.storage.blob import BlobSasPermissions, generate_blob_sas

        def _create() -> BlobMailbox:
            now = datetime.now(UTC)
            expiry = now + ttl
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
                blobs[name] = cast(BlobLike, blob)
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


class RemoteSandboxBackend(
    WorkspaceBackend,
    SupportsCommands,
    SupportsFilesystem,
    SupportsRealpath,
    SupportsMove,
    SupportsCopy,
    SupportsRunInDirectory,
):
    """WorkspaceBackend proxying every operation to the sandbox job."""

    def __init__(
        self,
        transport: SandboxTransport,
        *,
        execution_id: str,
        audit: AuditSink = _log_audit,
        call_timeout: float = 3600.0,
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

    async def wait_ready(self, *, timeout: float = 300.0) -> None:
        """Poll ping until the worker has its checkout and is serving."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkspaceUnavailableError("sandbox worker never became ready")
            try:
                await self._call(PingRequest(id=uuid4().hex), timeout=min(10.0, remaining))
                return
            except WorkspaceUnavailableError:
                await asyncio.sleep(1.0)

    async def export_tree(self) -> bytes:
        """Worked tree (tar.gz, no .git) for the pipeline to commit/push."""
        result = await self._call(ExportTreeRequest(id=uuid4().hex))
        assert result.op == "export_tree"
        return base64.b64decode(result.archive_b64)

    async def _call(self, request: RpcRequest, *, timeout: float | None = None) -> Any:
        response = await self._transport.call(
            request, timeout=self._call_timeout if timeout is None else timeout
        )
        if response.error is not None:
            raise _map_error(response)
        assert response.result is not None
        return response.result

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
        audit_command = command if isinstance(command, str) else " ".join(command)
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
        except (WorkspaceTimeoutError, WorkspaceOutputLimitError):
            self._audit(
                ShellAudit(
                    command=audit_command,
                    shell=shell,
                    exit_code=None,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
            raise
        assert result.op == "run"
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
        assert result.op == "read_bytes"
        return base64.b64decode(result.data_b64)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self._call(
            WriteBytesRequest(
                id=uuid4().hex, path=path, data_b64=base64.b64encode(data).decode()
            )
        )

    async def stat(self, path: str) -> FileEntry:
        result = await self._call(StatRequest(id=uuid4().hex, path=path))
        assert result.op == "stat"
        entry = result.entry
        return FileEntry(
            name=entry.name, path=entry.path, is_dir=entry.is_dir, size=entry.size
        )

    async def list_dir(self, path: str) -> Sequence[FileEntry]:
        result = await self._call(ListDirRequest(id=uuid4().hex, path=path))
        assert result.op == "list_dir"
        return [
            FileEntry(name=e.name, path=e.path, is_dir=e.is_dir, size=e.size)
            for e in result.entries
        ]

    async def make_dir(self, path: str) -> None:
        await self._call(MakeDirRequest(id=uuid4().hex, path=path))

    async def remove(self, path: str) -> None:
        await self._call(RemoveRequest(id=uuid4().hex, path=path))

    async def exists(self, path: str) -> bool:
        result = await self._call(ExistsRequest(id=uuid4().hex, path=path))
        assert result.op == "exists"
        return bool(result.exists)

    async def realpath(self, path: str) -> str:
        result = await self._call(RealpathRequest(id=uuid4().hex, path=path))
        assert result.op == "realpath"
        return str(result.path)

    async def move(self, src: str, dst: str) -> None:
        await self._call(MoveRequest(id=uuid4().hex, src=src, dst=dst))

    async def copy(self, src: str, dst: str) -> None:
        await self._call(CopyRequest(id=uuid4().hex, src=src, dst=dst))


def _map_error(response: RpcResponse) -> Exception:
    error = response.error
    assert error is not None
    match error.kind:
        case "not_found":
            return FileNotFoundError(error.message)
        case "is_dir":
            return IsADirectoryError(error.message)
        case "not_dir":
            return NotADirectoryError(error.message)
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
            from varsity.sandbox_rpc import MAX_OUTPUT_BYTES

            return WorkspaceOutputLimitError(
                error.message,
                limit=MAX_OUTPUT_BYTES,
                stdout=error.stdout,
                stderr=error.stderr,
            )
        case "unavailable":
            return WorkspaceUnavailableError(error.message)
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


# Wave 2 supplies the ARM start call; it receives only a validated spec.
SandboxStarter = Callable[[SandboxSpec], Awaitable[str]]


@dataclass(frozen=True, kw_only=True)
class SandboxLaunch:
    backend: RemoteSandboxBackend
    spec: SandboxSpec
    execution_id: str


async def launch_sandbox(
    *,
    image: str,
    admission_id: str,
    env_source: Mapping[str, str],
    mailbox: BlobMailbox,
    starter: SandboxStarter,
    audit: AuditSink = _log_audit,
    ready_timeout: float = 300.0,
) -> SandboxLaunch:
    """Validate, start, wait ready. An invalid spec cannot start:
    validation runs (and raises) before ``starter`` is ever called."""
    spec = build_sandbox_spec(
        image=image, admission_id=admission_id, env_source=env_source, urls=mailbox.urls
    )
    execution_id = await starter(spec)
    backend = RemoteSandboxBackend(
        mailbox.transport, execution_id=execution_id, audit=audit
    )
    await backend.wait_ready(timeout=ready_timeout)
    return SandboxLaunch(backend=backend, spec=spec, execution_id=execution_id)
