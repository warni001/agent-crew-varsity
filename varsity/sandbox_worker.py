"""Sandbox worker: serves the RPC inside the sandbox app.

This process is the builder's whole world. It holds no identity, no
secrets, and no authority (docs/spike-3-builder-isolation.md): the
checkout archive arrives inline in the signed session-create
(varsity/sandbox_http.py), and shell commands run with an
allowlisted env.

File operations are workspace-scoped: virtual paths under
``/workspace`` map onto the checkout, escapes (``..``, absolute
paths elsewhere, symlinks out) are refused, and protected paths
(see ``is_protected_path``) are read-only through this RPC,
including when reached through an in-workspace symlink. Removing a
symlink itself does not modify its protected target.
The shell itself is unrestricted *inside the sandbox container* --
that is the point of the separate app; the container is the
boundary, not this code.
"""

import base64
import binascii
import hashlib
import io
import logging
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from varsity.isolation import SANDBOX_ENV_ALLOWLIST, BoundaryViolation, builder_env
from varsity.logsetup import configure_logging
from varsity.sandbox_rpc import (
    MAX_LIST_ENTRIES,
    MAX_MESSAGE_BYTES,
    MAX_OUTPUT_BYTES,
    VIRTUAL_ROOT,
    ErrorKind,
    ExistsResult,
    ExportTreeResult,
    FileEntryModel,
    ListDirResult,
    MakeDirResult,
    PingResult,
    ReadBytesResult,
    ReadManyEntry,
    ReadManyRequest,
    ReadManyResult,
    RealpathResult,
    RemoveResult,
    RpcError,
    RpcRequest,
    RpcResponse,
    RpcResult,
    RunRequest,
    RunResult,
    StatResult,
    TreeRequest,
    TreeResult,
    WriteBytesResult,
    decode_request,
    encode_response,
)

_PROTECTED_NAMES = frozenset({".git", "secrets", ".secrets"})
_SECRET_FILENAMES = frozenset(
    {".npmrc", ".netrc", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}
)
_LOG = logging.getLogger("varsity.sandbox_worker")


class _Refused(Exception):
    def __init__(self, kind: ErrorKind, message: str, stdout: str = "", stderr: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.stdout = stdout
        self.stderr = stderr


def shell_env(source: Mapping[str, str]) -> dict[str, str]:
    """Env for builder shell commands: allowlist only."""
    return {
        name: value
        for name, value in source.items()
        if name in SANDBOX_ENV_ALLOWLIST
    }


def is_protected_path(path: str) -> bool:
    """Paths the crew may never plan, change, or stage, at any depth.

    The one definition, shared by this worker (RPC read-only) and
    the pipeline (plan/commit/import checks): two divergent sets
    are what made archive import reject unchanged workflow files
    the exporter had legitimately carried back (issue #6).

    One explicit exception: a file whose basename is exactly
    ``.env.example`` is config, not secret -- a tracked template --
    so it is not protected and may be planned, changed, and staged
    like any config file (owner directive, Dec 16, 2026; archive
    treatment already exempted it, issue #75). Every other
    ``.env*`` name, anything under a ``.env*`` directory, and an
    ``.env.example`` under a protected directory stay protected.
    """
    parts = PurePosixPath(path).parts
    return (
        any(
            part in _PROTECTED_NAMES
            or part in {".env", ".envrc"}
            or (
                part.startswith(".env.")
                and not (part == ".env.example" and index == len(parts) - 1)
            )
            for index, part in enumerate(parts)
        )
        or any(
            parts[i : i + 2] == (".github", "workflows")
            for i in range(len(parts) - 1)
        )
        or path.endswith((".pem", ".key"))
    )


def _is_protected(parts: tuple[str, ...]) -> bool:
    return is_protected_path("/".join(parts))


class RunControl:
    """Out-of-band control for one streamed run (issue #311).

    The WebSocket handler signals interrupt/terminate; a watcher
    thread inside ``_run`` applies it to the process group. The
    run's result still arrives through the normal completion path.
    """

    def __init__(self) -> None:
        self.interrupt_event = threading.Event()
        self.terminate_event = threading.Event()

    def interrupt(self) -> None:
        self.interrupt_event.set()

    def terminate(self) -> None:
        self.terminate_event.set()


class SandboxWorker:
    """Handles RPC requests against one checkout directory."""

    def __init__(self, root: Path, env: Mapping[str, str] | None = None) -> None:
        self._root = root.resolve()
        self._env = shell_env(os.environ if env is None else env)
        self._active: set[subprocess.Popen[bytes]] = set()
        self._active_lock = threading.Lock()
        self._cond = threading.Condition(self._active_lock)
        self._closed = False
        self._inflight = 0

    def terminate_active(self, timeout: float = 10.0) -> bool:
        """Close the worker and kill/reap every shell process group.

        Shutdown is atomic with process registration: ``_closed`` is
        set under the same lock ``_run`` holds across Popen+register,
        so a shell either registers before the snapshot (and is
        killed) or sees the closed flag and never starts. Returns
        True only when every in-flight handler has actually stopped;
        False means the workspace must not be released or reused.
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            self._closed = True
            procs = list(self._active)
        # Terminate, bounded grace, kill, reap (issue #220): a
        # shell that handles SIGTERM gets to exit cleanly; one
        # that ignores it is SIGKILLed inside the same bound.
        # Grace is half the caller's existing timeout, no new
        # number. wait() reaps: no zombie survives either path.
        for proc in procs:
            _terminate_tree(proc)
        grace_deadline = time.monotonic() + timeout / 2
        for proc in procs:
            try:
                proc.wait(
                    timeout=max(0.0, grace_deadline - time.monotonic())
                )
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                try:
                    proc.wait(
                        timeout=max(0.0, deadline - time.monotonic())
                    )
                except subprocess.TimeoutExpired:
                    return False
        with self._cond:
            return self._cond.wait_for(
                lambda: self._inflight == 0,
                timeout=max(0.0, deadline - time.monotonic()),
            )

    # -- path mapping -------------------------------------------------

    def _parts(self, path: str) -> tuple[str, ...]:
        pure = PurePosixPath(path)
        if not pure.is_absolute():
            raise _Refused("value", f"path must be absolute: {path!r}")
        parts = pure.parts[1:]  # drop leading '/'
        root_parts = PurePosixPath(VIRTUAL_ROOT).parts[1:]
        if parts[: len(root_parts)] != root_parts:
            raise _Refused("permission", f"path escapes workspace: {path!r}")
        rest = parts[len(root_parts) :]
        if ".." in rest:
            raise _Refused("permission", f"path escapes workspace: {path!r}")
        return rest

    def _resolve(self, path: str, *, for_write: bool = False) -> Path:
        parts = self._parts(path)
        if for_write and _is_protected(parts):
            raise _Refused("read_only", f"protected path is read-only: {path!r}")
        target = self._root.joinpath(*parts) if parts else self._root
        try:
            resolved = target.resolve(strict=False)
        except RuntimeError:
            raise _Refused("permission", f"symlink loop in workspace path: {path!r}") from None
        if resolved != self._root and self._root not in resolved.parents:
            raise _Refused("permission", f"path escapes workspace: {path!r}")
        if for_write and resolved != self._root:
            resolved_parts = resolved.relative_to(self._root).parts
            if _is_protected(resolved_parts):
                raise _Refused("read_only", f"protected path is read-only: {path!r}")
        return target

    @staticmethod
    def _virtual_parts(parts: tuple[str, ...]) -> str:
        return VIRTUAL_ROOT if not parts else f"{VIRTUAL_ROOT}/{'/'.join(parts)}"

    def _entry(self, target: Path, virtual_path: str) -> FileEntryModel:
        try:
            is_dir = target.is_dir()
        except OSError:
            is_dir = False
        size: int | None = None
        if not is_dir:
            try:
                size = (target.lstat() if target.is_symlink() else target.stat()).st_size
            except OSError:
                size = None
        return FileEntryModel(
            name=PurePosixPath(virtual_path).name or PurePosixPath(VIRTUAL_ROOT).name,
            path=virtual_path,
            is_dir=is_dir,
            size=size,
        )

    # -- dispatch -----------------------------------------------------

    def handle(
        self,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        with self._cond:
            if self._closed:
                return self._error(request, "permission", "sandbox session closed")
            self._inflight += 1
        try:
            return self._handle(request, on_chunk=on_chunk, control=control)
        finally:
            with self._cond:
                self._inflight -= 1
                self._cond.notify_all()

    def _handle(
        self,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResponse:
        try:
            result = self._dispatch(request, on_chunk=on_chunk, control=control)
        except _Refused as refused:
            return RpcResponse(
                id=request.id,
                error=RpcError(
                    kind=refused.kind,
                    message=str(refused),
                    stdout=refused.stdout,
                    stderr=refused.stderr,
                ),
            )
        except FileNotFoundError as exc:
            return self._error(request, "not_found", str(exc))
        except IsADirectoryError as exc:
            return self._error(request, "is_dir", str(exc))
        except NotADirectoryError as exc:
            return self._error(request, "not_dir", str(exc))
        except FileExistsError as exc:
            return self._error(request, "file_exists", str(exc))
        except PermissionError as exc:
            return self._error(request, "permission", str(exc))
        except OSError as exc:
            return self._error(request, "internal", f"{type(exc).__name__}: {exc}")
        except ValueError as exc:
            return self._error(request, "value", str(exc))
        except Exception as exc:  # never leak a traceback shape to the pipeline
            return self._error(request, "internal", f"{type(exc).__name__}: {exc}")
        return RpcResponse(id=request.id, result=result)

    @staticmethod
    def _error(request: RpcRequest, kind: ErrorKind, message: str) -> RpcResponse:
        return RpcResponse(id=request.id, error=RpcError(kind=kind, message=message))

    def _dispatch(
        self,
        request: RpcRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RpcResult:
        match request.op:
            case "ping":
                return PingResult()
            case "read_bytes":
                target = self._resolve(request.path)
                return ReadBytesResult(data_b64=base64.b64encode(_read_file(target)).decode())
            case "write_bytes":
                target = self._resolve(request.path, for_write=True)
                if target.is_dir():
                    raise IsADirectoryError(request.path)
                try:
                    data = base64.b64decode(request.data_b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError("write_bytes data is not valid base64") from exc
                _mkdir_parents(target.parent)
                target.write_bytes(data)
                return WriteBytesResult()
            case "stat":
                parts = self._parts(request.path)
                target = self._resolve(request.path)
                if not target.exists() and not target.is_symlink():
                    raise FileNotFoundError(request.path)
                return StatResult(entry=self._entry(target, self._virtual_parts(parts)))
            case "list_dir":
                parts = self._parts(request.path)
                target = self._resolve(request.path)
                if not target.exists() and not target.is_symlink():
                    raise FileNotFoundError(request.path)
                if not target.is_dir():
                    raise NotADirectoryError(request.path)
                base = self._virtual_parts(parts)
                entries: list[FileEntryModel] = []
                with os.scandir(target) as children:
                    for child in children:
                        if len(entries) >= MAX_LIST_ENTRIES:
                            # shortcut: list_dir refuses over 10,000 entries, upgrade to paginated RPC when a real tree needs it.
                            raise _Refused(
                                "output_limit", "directory has too many entries for one RPC message"
                            )
                        entries.append(
                            self._entry(Path(child.path), f"{base}/{child.name}")
                        )
                entries.sort(key=lambda entry: entry.name)
                return ListDirResult(entries=entries)
            case "make_dir":
                target = self._resolve(request.path, for_write=True)
                if target.is_dir():
                    return MakeDirResult()
                if target.exists() or target.is_symlink():
                    raise FileExistsError(request.path)
                _mkdir_parents(target)
                return MakeDirResult()
            case "remove":
                # A symlink is removed itself, even one pointing out;
                # protected-path refusal still applies first.
                parts = self._parts(request.path)
                lexical = self._root.joinpath(*parts) if parts else self._root
                if lexical.is_symlink() and not _is_protected(parts):
                    lexical.unlink()
                    return RemoveResult()
                target = self._resolve(request.path, for_write=True)
                if target == self._root:
                    raise ValueError("refusing to remove the working directory")
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                return RemoveResult()
            case "exists":
                try:
                    target = self._resolve(request.path)
                except _Refused:
                    return ExistsResult(exists=False)
                return ExistsResult(exists=target.exists())
            case "realpath":
                if request.path == "/":
                    return RealpathResult(path="/")
                target = self._resolve(request.path)
                resolved = target.resolve(strict=False)
                return RealpathResult(
                    path=self._virtual_parts(resolved.relative_to(self._root).parts)
                )
            case "run":
                return self._run(request, on_chunk=on_chunk, control=control)
            case "export_tree":
                archive = export_tree_archive(self._root)
                if len(archive) > MAX_MESSAGE_BYTES * 3 // 4:
                    raise _Refused("output_limit", "tree too large for one RPC message")
                return ExportTreeResult(
                    archive_b64=base64.b64encode(archive).decode()
                )
            case "tree":
                return self._tree(request)
            case "read_many":
                return self._read_many(request)

    def _run(
        self,
        request: RunRequest,
        *,
        on_chunk: Callable[[str, bytes], None] | None = None,
        control: RunControl | None = None,
    ) -> RunResult:
        cwd = self._resolve(request.cwd)
        if not cwd.is_dir():
            raise NotADirectoryError(request.cwd)
        env = dict(self._env)
        for name, value in request.env.items():
            if name not in SANDBOX_ENV_ALLOWLIST:
                raise _Refused("permission", f"env {name} is not allowed in the sandbox")
            env[name] = value
        started = time.monotonic()
        # Popen + registration under the shutdown lock: terminate_active
        # either snapshots this proc or _closed refuses it first. No
        # window where a live shell is unregistered.
        with self._active_lock:
            if self._closed:
                raise _Refused("permission", "sandbox session closed")
            try:
                proc = subprocess.Popen(
                    request.command,
                    shell=request.shell,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except FileNotFoundError:
                return RunResult(
                    exit_code=127,
                    stdout="",
                    stderr="command not found",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            except PermissionError:
                return RunResult(
                    exit_code=126,
                    stdout="",
                    stderr="command not executable",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            self._active.add(proc)
        finished = threading.Event()
        watcher: threading.Thread | None = None
        if control is not None:

            def watch() -> None:
                # Applies controls until the run completes: an
                # interrupt is consumed once (the process may catch
                # SIGINT and keep running, and a later terminate must
                # still land), a terminate is never overwritten, and
                # the thread exits with the run instead of waiting
                # forever on a signal that may never come.
                while not finished.is_set():
                    if control.terminate_event.is_set():
                        _terminate_tree(proc)
                        return
                    if control.interrupt_event.is_set():
                        control.interrupt_event.clear()
                        try:
                            os.killpg(proc.pid, signal.SIGINT)
                        except (ProcessLookupError, PermissionError):
                            pass
                    finished.wait(0.05)

            watcher = threading.Thread(target=watch, daemon=True)
            watcher.start()
        try:
            out, err, overflow, timed_out = _collect_output(
                proc, request.timeout, on_chunk=on_chunk
            )
        finally:
            finished.set()
            if watcher is not None:
                watcher.join(timeout=5)
            with self._active_lock:
                self._active.discard(proc)
        duration_ms = int((time.monotonic() - started) * 1000)
        if timed_out:
            raise _Refused(
                "timeout",
                "command timed out",
                stdout=_decode(out[:MAX_OUTPUT_BYTES]),
                stderr=_decode(err[:MAX_OUTPUT_BYTES]),
            )
        if overflow:
            raise _Refused(
                "output_limit",
                "command output exceeds limit",
                stdout=_decode(out[:MAX_OUTPUT_BYTES]),
                stderr=_decode(err[:MAX_OUTPUT_BYTES]),
            )
        exit_code = proc.returncode
        if exit_code < 0:  # shells report signal deaths as 128+N
            exit_code = 128 - exit_code
        return RunResult(
            exit_code=exit_code,
            stdout=_decode(out),
            stderr=_decode(err),
            duration_ms=duration_ms,
        )

    def _tree(self, request: TreeRequest) -> TreeResult:
        parts = self._parts(request.path)
        target = self._resolve(request.path)
        if not target.exists() and not target.is_symlink():
            raise FileNotFoundError(request.path)
        if not target.is_dir():
            raise NotADirectoryError(request.path)
        base = self._virtual_parts(parts)
        entries: list[FileEntryModel] = []
        # Generated dirs are pruned with the archive skip set, plus
        # .git, which never travels either. Symlinked dirs are listed
        # but not descended: the walk never leaves the workspace.
        stack: list[tuple[Path, str]] = [(target, base)]
        while stack:
            directory, virtual = stack.pop()
            # Iterated in place, cap checked per entry: a directory
            # past the cap is refused without materializing or
            # sorting all of it first. The final sort below orders
            # the whole response.
            with os.scandir(directory) as children:
                for child in children:
                    if len(entries) >= MAX_LIST_ENTRIES:
                        # Same bound and refusal as list_dir: one RPC
                        # message carries the whole tree.
                        raise _Refused(
                            "output_limit",
                            "tree has too many entries for one RPC message",
                        )
                    entries.append(
                        self._entry(Path(child.path), f"{virtual}/{child.name}")
                    )
                    if (
                        child.name not in _ARCHIVE_SKIP_DIRS
                        and child.name != ".git"
                        and child.is_dir(follow_symlinks=False)
                    ):
                        stack.append((Path(child.path), f"{virtual}/{child.name}"))
        entries.sort(key=lambda entry: entry.path)
        return TreeResult(entries=entries)

    def _read_many(self, request: ReadManyRequest) -> ReadManyResult:
        files: list[ReadManyEntry] = []
        total = 0
        for path in request.paths:
            try:
                data = _read_file(self._resolve(path))
            except (_Refused, OSError) as exc:
                # A bad path is a per-file error, never a failed
                # call: the rest of the batch still lands.
                files.append(ReadManyEntry(path=path, error=str(exc)))
                continue
            encoded = base64.b64encode(data)
            # The budget is the serialized response, not the raw
            # bytes: base64 inflates by a third, and each entry also
            # carries its path and JSON framing (the fixed slack).
            cost = len(encoded) + len(path) + 64
            if total + cost > MAX_MESSAGE_BYTES:
                # The batch rides one RPC message; past the message
                # cap the file reports per-file instead of failing
                # the call, and later smaller files still fit.
                files.append(
                    ReadManyEntry(
                        path=path,
                        error="read_many batch exceeds one RPC message; "
                        "read this file on its own",
                    )
                )
                continue
            total += cost
            files.append(ReadManyEntry(path=path, data_b64=encoded.decode()))
        return ReadManyResult(files=files)


def _mkdir_parents(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        raise NotADirectoryError(str(path)) from None


def _read_file(target: Path) -> bytes:
    """Read one regular file with the RPC cap enforced while reading."""
    fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise IsADirectoryError(str(target))
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {target}")
        limit = MAX_MESSAGE_BYTES * 3 // 4
        chunks: list[bytes] = []
        total = 0
        while total <= limit:
            chunk = os.read(fd, min(1024 * 1024, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > limit:
            raise _Refused("output_limit", "file too large for one RPC message")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _collect_output(
    proc: subprocess.Popen[bytes],
    timeout: float | None,
    *,
    on_chunk: Callable[[str, bytes], None] | None = None,
) -> tuple[bytes, bytes, bool, bool]:
    """Drain both pipes with bounded memory; kill on overflow/timeout."""
    buffers = [bytearray(), bytearray()]
    overflow = threading.Event()

    def drain(
        stream: io.BufferedReader | None, buffer: bytearray, name: str
    ) -> None:
        if stream is None:
            return
        while True:
            chunk = stream.read1(64 * 1024)
            if not chunk:
                return
            room = MAX_OUTPUT_BYTES + 1 - len(buffer)
            if room > 0:
                buffer.extend(chunk[:room])
                if on_chunk is not None:
                    on_chunk(name, chunk[:room])
            if len(buffer) > MAX_OUTPUT_BYTES and not overflow.is_set():
                overflow.set()
                _kill_tree(proc)

    threads = [
        threading.Thread(
            target=drain, args=(proc.stdout, buffers[0], "stdout"), daemon=True
        ),
        threading.Thread(
            target=drain, args=(proc.stderr, buffers[1], "stderr"), daemon=True
        ),
    ]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    if timed_out:
        # Terminate, bounded grace, kill, reap (issue #220).
        # Grace reuses the drain bound below; a TERM-ignoring
        # command delays its timeout verdict by at most that.
        _terminate_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
    else:
        # Shell exit does not end the command's process group:
        # background children may hold pipes and write later.
        # Kill group always, then bounded drain joins.
        _kill_tree(proc)
    proc.wait()
    deadline = time.monotonic() + 5
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return bytes(buffers[0]), bytes(buffers[1]), overflow.is_set(), timed_out


def _decode(data: bytes) -> str:
    return data.decode(errors="replace")


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.terminate()


# -- tree archives ------------------------------------------------------
#
# Checkout delivery and export are tar.gz of the tree. The pipeline
# owns git (clone/push are pipeline acts); the sandbox receives a
# checkout sanitized for known credential shapes and returns the
# worked tree the same way.

# shortcut: generated dirs (.venv/__pycache__/.mypy_cache/
# .pytest_cache, cargo target, node_modules, dist) never travel in
# either direction, upgrade to an explicit include policy when a task
# needs generated contents preserved. A tracked file under one of
# these names is archive-excluded too: builder changes to it do not
# import, same as __pycache__ before.
_ARCHIVE_SKIP_DIRS = frozenset(
    {
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".pydantic-ai-harness",
        "target",
        "node_modules",
        "dist",
    }
)
_CREDENTIAL_URL = re.compile(r"(https?://)[^/@\s]+@")


def _is_secret_filename(parts: tuple[str, ...]) -> bool:
    return bool(parts) and parts[-1] in _SECRET_FILENAMES


def is_archive_excluded_path(path: str) -> bool:
    """Paths tree archives never carry back to the pipeline.

    Exporter and importer share this set, so absence from an export
    is never read as a deletion: ``.git``/``secrets``/``.secrets``/
    ``.env*``, known secret filenames, and cache/venv dirs stay in
    the pipeline checkout untouched. Protected paths outside this
    set (``.github/workflows/*``, ``.envrc``, ``*.pem``, ``*.key``)
    do travel, so the importer can tell unchanged from changed.

    One explicit exception (issue #75): a file whose basename is
    exactly ``.env.example`` is a tracked, non-secret template, so
    it travels like any config file -- not protected either
    (``is_protected_path``), so plan/commit/import treat a changed,
    created, or deleted one as ordinary config, and
    ``tree_fingerprint`` includes it on both sides of the test
    gate. Every other ``.env*`` name, and anything under a
    ``.env*`` directory, stays excluded.
    """
    parts = PurePosixPath(path).parts
    return (
        any(
            part in _PROTECTED_NAMES or part in _ARCHIVE_SKIP_DIRS
            for part in parts
        )
        or any(
            part == ".env" or part.startswith(".env.") for part in parts[:-1]
        )
        or (
            bool(parts)
            and (
                parts[-1] == ".env"
                or (
                    parts[-1].startswith(".env.")
                    and parts[-1] != ".env.example"
                )
            )
        )
        or _is_secret_filename(parts)
    )


def remove_stray_env_files(root: Path) -> None:
    """Delete top-level ``.env*`` strays after checkout extraction.

    Defense in depth behind the archive filter. ``.env.example`` is exempt (issue #75): it is the
    tracked non-secret template the archive deliberately carries,
    and deleting it here would diverge the sandbox tree from the
    candidate fingerprint exactly as excluding it did.
    """
    for stray in root.glob(".env*"):
        if stray.name != ".env.example":
            stray.unlink()


def _is_git_config(parts: tuple[str, ...]) -> bool:
    return len(parts) >= 2 and parts[0] == ".git" and parts[-1] == "config"


def _is_credential_helper_line(stripped_lower: str) -> bool:
    return stripped_lower.startswith("helper =") or stripped_lower.startswith("helper=")


def sanitize_git_config(text: str) -> str:
    """Strip known credentials: URL userinfo, auth headers, helpers."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip().lower()
        if (
            stripped.startswith("extraheader")
            or "authorization:" in stripped
            or _is_credential_helper_line(stripped)
        ):
            continue
        lines.append(_CREDENTIAL_URL.sub(r"\1", line))
    return "\n".join(lines) + "\n"


def git_config_has_credentials(text: str) -> bool:
    lowered = text.lower()
    return (
        bool(_CREDENTIAL_URL.search(text))
        or "authorization:" in lowered
        or any(_is_credential_helper_line(line.strip()) for line in lowered.splitlines())
    )


def is_safe_archive_symlink(root: Path, path: Path) -> bool:
    target = os.readlink(path)
    if os.path.isabs(target):
        return False
    try:
        resolved = path.resolve(strict=False)
    except RuntimeError:
        return False
    root = root.resolve()
    return resolved == root or root in resolved.parents


def tree_fingerprint(root: Path) -> str:
    """Fingerprint the exact tree at ``root`` (issue #9).

    Old-crew convention (``crew/tools.py`` candidate fingerprint):
    every file's path, git mode, and content hash, sorted, hashed
    together. ``.git`` and the archive skip dirs are excluded --
    neither is part of the shipped tree -- but protected files
    (``.env*``, ``secrets``, secret filenames) are *included*: the
    checkout archive drops them, so a candidate carrying one
    fingerprints differently from the materialized sandbox tree
    and the test gate refuses instead of asserting proof it never
    measured. ``.env.example`` is the one ``.env*`` file the
    archive carries (issue #75), so it is included on both sides
    and the gate can pass for a checkout that tracks it. Empty
    directories carry no content and are ignored,
    as git ignores them.
    """
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in _ARCHIVE_SKIP_DIRS or part == ".git" for part in rel.parts):
            continue
        if path.is_symlink():
            mode, blob = "120000", os.readlink(path).encode()
        elif path.is_file():
            mode = "100755" if os.access(path, os.X_OK) else "100644"
            blob = path.read_bytes()
        elif path.is_dir():
            continue
        else:
            raise ValueError(f"cannot fingerprint special file: {rel.as_posix()}")
        entry = f"{rel.as_posix()}\0{mode} {hashlib.sha256(blob).hexdigest()}\n"
        digest.update(entry.encode())
    return digest.hexdigest()


# The same fingerprint as a standalone stdlib script, run by the
# pipeline inside the test sandbox to measure the materialized tree
# before the suite runs. Pipeline-supplied code, never candidate
# code: importing the candidate's own module to vouch for itself
# would rebuild the tautology issue #9 removes. A test pins this
# script's output to tree_fingerprint on the same tree.
FINGERPRINT_SCRIPT = """
import hashlib, os, pathlib, sys
root = pathlib.Path.cwd()
skip = {".venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".git", ".pydantic-ai-harness", "target", "node_modules", "dist"}
digest = hashlib.sha256()
for path in sorted(root.rglob("*")):
    rel = path.relative_to(root)
    if any(part in skip for part in rel.parts):
        continue
    if path.is_symlink():
        mode, blob = "120000", os.readlink(path).encode()
    elif path.is_file():
        mode = "100755" if os.access(path, os.X_OK) else "100644"
        blob = path.read_bytes()
    elif path.is_dir():
        continue
    else:
        sys.exit(f"cannot fingerprint special file: {rel.as_posix()}")
    entry = f"{rel.as_posix()}\\0{mode} {hashlib.sha256(blob).hexdigest()}\\n"
    digest.update(entry.encode())
print(digest.hexdigest())
"""


def _tree_archive(root: Path, *, include_git: bool) -> bytes:
    """The one archive/symlink/.env policy (issue #225).

    Checkout delivery and export both build through here, so a
    path cannot be excluded one way and included the other:
    archive-excluded paths (.env* except the tracked non-secret
    .env.example, issue #75; secrets paths; known secret
    filenames; generated dirs) never travel either direction, and
    absolute/escaping symlinks are dropped either direction.
    The single deliberate asymmetry is ``include_git``: checkout
    delivery carries .git (the builder may diff/commit locally)
    with every .git/**/config sanitized for known credential
    shapes; export excludes .git because the pipeline owns git.
    Protected paths outside the excluded set (.github/workflows/*,
    .envrc, *.pem, *.key) travel both ways so the importer can
    tell unchanged from changed.

    shortcut: archives are built whole in memory and export is
    capped by one RPC message, upgrade to streamed/chunked
    transfer when a real tree exceeds the message cap.
    shortcut: absolute/escaping symlinks are dropped from
    archives, upgrade to a deletion/rename manifest when a task
    must preserve them explicitly.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            parts = rel.parts
            if is_archive_excluded_path(rel.as_posix()) and not (
                include_git and parts[0] == ".git"
            ):
                continue
            if path.is_symlink() and not is_safe_archive_symlink(root, path):
                continue
            if _is_git_config(parts) and path.is_file() and not path.is_symlink():
                data = sanitize_git_config(path.read_text()).encode()
                info = tarfile.TarInfo(rel.as_posix())
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.add(path, arcname=rel.as_posix(), recursive=False)
    return buffer.getvalue()


def make_checkout_archive(checkout: Path) -> bytes:
    """Tar.gz of a pipeline checkout, safe to hand the sandbox."""
    return _tree_archive(checkout, include_git=True)


def export_tree_archive(root: Path) -> bytes:
    """Tar.gz of the worked tree, .git excluded (pipeline owns git)."""
    return _tree_archive(root, include_git=False)


def extract_tree_archive(data: bytes, dest: Path) -> None:
    """Extract a tree archive, refusing members that escape dest."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            parts = PurePosixPath(member.name).parts
            if PurePosixPath(member.name).is_absolute() or ".." in parts:
                raise ValueError(f"archive member escapes destination: {member.name!r}")
            if member.issym() or member.islnk():
                # Same verdict as the exporter's is_safe_archive_symlink
                # (issue #225): a link is safe iff it resolves inside
                # the tree. Symlink targets are relative to the
                # member's directory (a/b -> ../c stays inside);
                # hardlink targets are archive-root relative.
                link = PurePosixPath(member.linkname)
                base = (
                    PurePosixPath(member.name).parent
                    if member.issym()
                    else PurePosixPath(".")
                )
                resolved = posixpath.normpath(str(base / link))
                if link.is_absolute() or resolved == ".." or resolved.startswith("../"):
                    raise ValueError(f"archive link escapes destination: {member.name!r}")
            target = root.joinpath(*parts)
            if root not in target.resolve().parents and target.resolve() != root:
                # resolve() follows existing symlinks in dest; a member
                # landing outside through one is an escape.
                if target.exists() or target.parent.exists():
                    raise ValueError(
                        f"archive member escapes destination: {member.name!r}"
                    )
        tar.extractall(root, filter="data")
