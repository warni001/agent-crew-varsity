"""Sandbox worker: serves the RPC inside the sandbox job.

This process is the builder's whole world. It holds no identity, no
secrets, and no authority (docs/spike-3-builder-isolation.md): the
only credentials it ever sees are single-blob, direction-scoped,
short-TTL mailbox SAS URLs in its environment, which are
builder-readable by construction -- their scope, not secrecy, is
the protection. Shell commands run with an allowlisted env that
excludes even those.

File operations are workspace-scoped: virtual paths under
``/workspace`` map onto the checkout, escapes (``..``, absolute
paths elsewhere, symlinks out) are refused, and protected paths
(see ``is_protected_path``) are read-only through this RPC,
including when reached through an in-workspace symlink. Removing a
symlink itself does not modify its protected target.
The shell itself is unrestricted *inside the sandbox container* --
that is the point of the separate job; the container is the
boundary, not this code.
"""

import base64
import binascii
import hashlib
import io
import logging
import os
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
    RealpathResult,
    RemoveResult,
    RpcError,
    RpcRequest,
    RpcResponse,
    RpcResult,
    RunRequest,
    RunResult,
    StatResult,
    WriteBytesResult,
    decode_request,
    encode_response,
)

# Mailbox coordinates live in the worker env (exact-name allowlisted
# in varsity/isolation.py) but never reach shell commands.
MAILBOX_ENV_NAMES = frozenset(
    {"VARSITY_MAILBOX_REQUEST_URL", "VARSITY_MAILBOX_RESPONSE_URL", "VARSITY_CHECKOUT_URL"}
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
    """Env for builder shell commands: allowlist minus mailbox URLs."""
    return {
        name: value
        for name, value in source.items()
        if name in SANDBOX_ENV_ALLOWLIST and name not in MAILBOX_ENV_NAMES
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
        for proc in procs:
            _kill_tree(proc)
        for proc in procs:
            try:
                proc.wait(timeout=max(0.0, min(5.0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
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

    def handle(self, request: RpcRequest) -> RpcResponse:
        with self._cond:
            if self._closed:
                return self._error(request, "permission", "sandbox session closed")
            self._inflight += 1
        try:
            return self._handle(request)
        finally:
            with self._cond:
                self._inflight -= 1
                self._cond.notify_all()

    def _handle(self, request: RpcRequest) -> RpcResponse:
        try:
            result = self._dispatch(request)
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

    def _dispatch(self, request: RpcRequest) -> RpcResult:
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
                return self._run(request)
            case "export_tree":
                archive = export_tree_archive(self._root)
                if len(archive) > MAX_MESSAGE_BYTES * 3 // 4:
                    raise _Refused("output_limit", "tree too large for one RPC message")
                return ExportTreeResult(
                    archive_b64=base64.b64encode(archive).decode()
                )

    def _run(self, request: RunRequest) -> RunResult:
        cwd = self._resolve(request.cwd)
        if not cwd.is_dir():
            raise NotADirectoryError(request.cwd)
        env = dict(self._env)
        for name, value in request.env.items():
            if name not in SANDBOX_ENV_ALLOWLIST or name in MAILBOX_ENV_NAMES:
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
        try:
            out, err, overflow, timed_out = _collect_output(proc, request.timeout)
        finally:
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
    proc: subprocess.Popen[bytes], timeout: float | None
) -> tuple[bytes, bytes, bool, bool]:
    """Drain both pipes with bounded memory; kill on overflow/timeout."""
    buffers = [bytearray(), bytearray()]
    overflow = threading.Event()

    def drain(stream: io.BufferedReader | None, buffer: bytearray) -> None:
        if stream is None:
            return
        while True:
            chunk = stream.read1(64 * 1024)
            if not chunk:
                return
            room = MAX_OUTPUT_BYTES + 1 - len(buffer)
            if room > 0:
                buffer.extend(chunk[:room])
            if len(buffer) > MAX_OUTPUT_BYTES and not overflow.is_set():
                overflow.set()
                _kill_tree(proc)

    threads = [
        threading.Thread(target=drain, args=(proc.stdout, buffers[0]), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, buffers[1]), daemon=True),
    ]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    # Shell exit does not end the command's process group: background
    # children may hold pipes and write later. Kill group always,
    # then bounded drain joins (timeout is a real bound).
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

    Defense in depth behind the archive filter, shared by the
    mailbox worker and the HTTP sandbox so the two cleanups cannot
    diverge. ``.env.example`` is exempt (issue #75): it is the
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


def make_checkout_archive(checkout: Path) -> bytes:
    """Tar.gz of a pipeline checkout, safe to hand the sandbox.

    .git travels (the builder may diff/commit locally), but every
    .git/**/config is sanitized for known credential shapes.
    .env* (except the tracked non-secret .env.example, issue #75),
    secrets paths, and known secret filenames never ship.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(checkout.rglob("*")):
            rel = path.relative_to(checkout)
            parts = rel.parts
            # Archive-excluded paths never ship, except top-level
            # .git, which travels sanitized (see docstring).
            if is_archive_excluded_path(rel.as_posix()) and parts[0] != ".git":
                continue
            if path.is_symlink() and not is_safe_archive_symlink(checkout, path):
                # shortcut: absolute/escaping symlinks are dropped from
                # archives, upgrade to a deletion/rename manifest when a
                # task must preserve them explicitly.
                continue
            if _is_git_config(parts) and path.is_file() and not path.is_symlink():
                data = sanitize_git_config(path.read_text()).encode()
                info = tarfile.TarInfo(rel.as_posix())
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.add(path, arcname=rel.as_posix(), recursive=False)
    return buffer.getvalue()


def export_tree_archive(root: Path) -> bytes:
    """Tar.gz of the worked tree, .git excluded (pipeline owns git).

    # shortcut: archives are built whole in memory and export is
    # capped by one RPC message, upgrade to streamed/chunked transfer
    # when a real tree exceeds the message cap.

    Archive-excluded paths never travel back (a builder-planted
    .env must not land in the pipeline checkout, and their absence
    is not a deletion). Protected paths travel so the importer can
    accept them unchanged and reject changes or deletions;
    .env.example travels as ordinary config (issue #75).
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if is_archive_excluded_path(rel.as_posix()):
                continue
            if path.is_symlink() and not is_safe_archive_symlink(root, path):
                # shortcut: absolute/escaping symlinks are dropped from
                # archives, upgrade to a deletion/rename manifest when a
                # task must preserve them explicitly.
                continue
            tar.add(path, arcname=rel.as_posix(), recursive=False)
    return buffer.getvalue()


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
                link = PurePosixPath(member.linkname)
                if link.is_absolute() or ".." in link.parts:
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


# -- mailbox serving ----------------------------------------------------


class MailboxHttp(Protocol):
    """The worker's slice of blob REST over SAS URLs (stdlib in prod)."""

    def get(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        """Blob contents, or None when it does not exist yet."""
        ...

    def put(self, url: str, data: bytes) -> None:
        """Overwrite the blob."""
        ...


class UrllibMailboxHttp:
    """Blob REST over SAS URLs, agent-crew worker shape
    (crew/sandbox_worker.py:223): x-ms-version pinned on every
    request, no environment proxies (httpx trust_env=False there;
    an empty ProxyHandler here) so a stray *_PROXY in the sandbox
    env cannot route SAS traffic elsewhere."""

    def __init__(self, opener: Any = None) -> None:
        self._opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )

    def get(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        request = urllib.request.Request(
            url, headers={"x-ms-version": "2023-11-03"}
        )
        try:
            with self._opener.open(request, timeout=10) as response:
                data: bytes = response.read(
                    -1 if max_bytes is None else max_bytes + 1
                )
                return data
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 409):
                return None
            raise

    def put(self, url: str, data: bytes) -> None:
        request = urllib.request.Request(
            url,
            data=data,
            method="PUT",
            headers={
                "x-ms-blob-type": "BlockBlob",
                "x-ms-version": "2023-11-03",
            },
        )
        with self._opener.open(request, timeout=30):
            pass


class MailboxServer:
    """Polls the request blob; answers each new request id once."""

    def __init__(
        self,
        worker: SandboxWorker,
        http: MailboxHttp,
        request_url: str,
        response_url: str,
    ) -> None:
        self._worker = worker
        self._http = http
        self._request_url = request_url
        self._response_url = response_url
        self._last_id: str | None = None
        self._last_response: bytes | None = None
        self._response_confirmed = True

    def serve_once(self) -> bool:
        data = self._http.get(self._request_url, max_bytes=MAX_MESSAGE_BYTES)
        if not data:
            return False
        if len(data) > MAX_MESSAGE_BYTES:
            _LOG.warning("sandbox mailbox request exceeds size limit; ignoring")
            return False
        try:
            request = decode_request(data)
        except ValueError:
            _LOG.warning("sandbox mailbox request is invalid; ignoring")
            return False
        if request.id == self._last_id and self._last_response is not None:
            if self._response_confirmed:
                return False
            self._http.put(self._response_url, self._last_response)
            self._response_confirmed = True
            return True
        started = time.monotonic()
        try:
            response = self._worker.handle(request)
        except Exception as exc:  # handle() should map errors; never die here
            response = RpcResponse(
                id=request.id,
                error=RpcError(
                    kind="internal", message=f"{type(exc).__name__}: {exc}"
                ),
            )
        try:
            payload = encode_response(response)
        except ValueError:
            payload = encode_response(
                RpcResponse(
                    id=request.id,
                    error=RpcError(
                        kind="output_limit",
                        message="sandbox worker response exceeds size limit",
                    ),
                )
            )
        _LOG.info(
            "sandbox op=%s duration_ms=%d error=%s",
            request.op,
            int((time.monotonic() - started) * 1000),
            response.error.kind if response.error else "-",
        )
        self._last_id = request.id
        self._last_response = payload
        self._response_confirmed = False
        self._http.put(self._response_url, payload)
        self._response_confirmed = True
        return True

    def serve_forever(
        self, *, poll_interval: float = 0.5, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        failures = 0
        while True:
            try:
                served = self.serve_once()
            except OSError:
                failures += 1
                _LOG.warning("sandbox mailbox transient failure; retrying", exc_info=True)
                sleep(min(30.0, 0.5 * (2 ** min(failures, 6))))
                continue
            failures = 0
            if not served:
                sleep(poll_interval)


def _fetch_checkout(http: MailboxHttp, url: str) -> bytes:
    delay = 0.5
    for attempt in range(5):
        try:
            archive = http.get(url)
        except OSError:
            if attempt == 4:
                raise
            time.sleep(delay)
            delay *= 2
            continue
        if archive is not None:
            return archive
        if attempt < 4:
            time.sleep(delay)
            delay *= 2
    raise SystemExit("checkout archive missing")


def main(environ: Mapping[str, str] | None = None) -> None:
    """Sandbox job entrypoint: refuse secret env, fetch, verify, serve."""
    configure_logging()
    env = os.environ if environ is None else environ
    try:
        builder_env(env)
    except BoundaryViolation as exc:
        raise SystemExit(f"refusing to serve: {exc}") from None
    request_url = env["VARSITY_MAILBOX_REQUEST_URL"]
    response_url = env["VARSITY_MAILBOX_RESPONSE_URL"]
    checkout_url = env["VARSITY_CHECKOUT_URL"]
    # Virtual root must be the real root: harness grep/shell scripts
    # `cd /workspace` inside the sandbox (attempt 7 exit 2 when the
    # checkout lived at $HOME/workspace). Image creates it varsity-owned.
    root = Path(VIRTUAL_ROOT)
    http = UrllibMailboxHttp()
    extract_tree_archive(_fetch_checkout(http, checkout_url), root)
    for config in root.glob(".git/**/config"):
        if config.is_file() and git_config_has_credentials(config.read_text()):
            raise SystemExit(
                "checkout git config carries credentials; refusing to serve"
            )
    remove_stray_env_files(root)
    for path in root.rglob("*"):
        if path.is_file() and _is_secret_filename(path.relative_to(root).parts):
            path.unlink()
    _LOG.info("sandbox worker ready root=%s", root)
    MailboxServer(SandboxWorker(root), http, request_url, response_url).serve_forever()


if __name__ == "__main__":
    main()
