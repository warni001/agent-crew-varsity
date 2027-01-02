"""Remote sandbox workspace backend (pipeline side).

Transport: HTTP RPC to the scale-to-zero sandbox app
(varsity/sandbox_http.py) -- signed session-create carrying the
checkout archive inline, then bearer-authenticated RPC. The legacy
blob transport is deleted (issue #206); HTTP is the only path.

Boundary (docs/spike-3-builder-isolation.md): builder agent loop in
the task app, builder tools here, proxied to the sandbox app.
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
from datetime import timedelta
from typing import Any, Protocol
from uuid import uuid4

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

from varsity.durations import TASK_LIMIT as TASK_LIMIT
from varsity.failures import redact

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
    ReadManyRequest,
    TreeRequest,
    RealpathRequest,
    RemoveRequest,
    RpcRequest,
    RpcResponse,
    RunRequest,
    StatRequest,
    WriteBytesRequest,
    encode_request,
)

_LOG = logging.getLogger("varsity.sandbox.shell")

# The deadline raise's message, shared so callers can tell it
# apart from a worker-reported command timeout: both surface as
# WorkspaceTimeoutError, but the deadline is fatal while a
# command timeout returns as a failed result (issue #324).
DEADLINE_EXCEEDED_MESSAGE = "admission deadline exceeded before sandbox call"

# TASK_LIMIT (hang/liveness safety, not spend enforcement) is
# configured/derived in varsity/durations.py (issue #243).
READY_LIMIT = timedelta(minutes=5)


@dataclass(frozen=True, kw_only=True)
class ShellAudit:
    """One builder shell execution, for the ledger/trace (section 2.4)."""

    command: str
    shell: bool
    exit_code: int | None  # None when it timed out / hit the output cap
    duration_ms: int


@dataclass(frozen=True, kw_only=True)
class ReadFileResult:
    """One file of a read_files batch: data, or a per-file error."""

    path: str
    data: bytes | None = None
    error: str | None = None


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
        deadline: float | None = None,
    ) -> None:
        self._transport = transport
        self._ref = WorkspaceRef(provider="varsity-sandbox", id=execution_id)
        self._audit = audit
        self._call_timeout = call_timeout
        # One admission deadline (monotonic, issue #220): every
        # call derives its timeout from the time remaining, never
        # resets it. None keeps the per-call hang bound only
        # (canary/tests without an admission clock).
        self._deadline = deadline

    def _remaining(self) -> float | None:
        if self._deadline is None:
            return None
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise WorkspaceTimeoutError(DEADLINE_EXCEEDED_MESSAGE)
        return remaining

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
        remaining = self._remaining()
        if remaining is not None:
            timeout = min(timeout, remaining)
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
        effective = self._call_timeout if timeout is None else timeout
        remaining = self._remaining()
        if remaining is not None:
            # Transport may outlive the command timeout by the
            # existing +30s verdict margin (run_in_directory);
            # the command itself is capped at the deadline there.
            margin = 30.0 if request.op == "run" else 0.0
            effective = min(effective, remaining + margin)
        try:
            response = await self._transport.call(request, timeout=effective)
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
        # shortcut: cancelling a run abandons the HTTP poll while the
        # worker command runs to its timeout, upgrade to a cancel RPC
        # the worker can receive while a command is in flight.
        audit_command = command if isinstance(command, str) else shlex.join(command)
        remaining = self._remaining()
        if remaining is not None:
            # Command timeout derives from the admission
            # deadline (issue #220): an unbounded or over-long
            # shell cannot reset the clock.
            timeout = remaining if timeout is None else min(timeout, remaining)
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

    async def tree(self, path: str = VIRTUAL_ROOT) -> Sequence[FileEntry]:
        """The whole tree under path in one call (issue #311):
        discovery without per-directory round trips."""
        result = await self._call(TreeRequest(id=uuid4().hex, path=path))
        return [
            FileEntry(name=e.name, path=e.path, is_dir=e.is_dir, size=e.size)
            for e in result.entries
        ]

    async def read_files(self, paths: Sequence[str]) -> list[ReadFileResult]:
        """Many files in one call (issue #311); a path that fails is
        a per-file error in its slot, never a failed call."""
        result = await self._call(
            ReadManyRequest(id=uuid4().hex, paths=list(paths))
        )
        return [
            ReadFileResult(
                path=entry.path,
                data=(
                    _decode_b64(entry.data_b64)
                    if entry.data_b64 is not None
                    else None
                ),
                error=entry.error,
            )
            for entry in result.files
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
