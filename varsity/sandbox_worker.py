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
(``.git``, ``.env*``, ``secrets``) are read-only through this RPC.
The shell itself is unrestricted *inside the sandbox container* --
that is the point of the separate job; the container is the
boundary, not this code.
"""

import base64
import io
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Protocol

from varsity.isolation import SANDBOX_ENV_ALLOWLIST
from varsity.sandbox_rpc import (
    MAX_MESSAGE_BYTES,
    MAX_OUTPUT_BYTES,
    VIRTUAL_ROOT,
    CopyRequest,
    CopyResult,
    ErrorKind,
    ExistsResult,
    ExportTreeResult,
    FileEntryModel,
    ListDirResult,
    MakeDirResult,
    MoveRequest,
    MoveResult,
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


def _is_protected(parts: tuple[str, ...]) -> bool:
    return any(
        part in _PROTECTED_NAMES or part == ".env" or part.startswith(".env.")
        for part in parts
    )


class SandboxWorker:
    """Handles RPC requests against one checkout directory."""

    def __init__(self, root: Path, env: Mapping[str, str] | None = None) -> None:
        self._root = root.resolve()
        self._env = shell_env(os.environ if env is None else env)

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
        # Symlink escape: the resolved location (or nearest existing
        # ancestor, for not-yet-created paths) must stay in the root.
        probe = target
        while not probe.exists() and probe != self._root:
            probe = probe.parent
        resolved_probe = probe.resolve()
        if resolved_probe != self._root and self._root not in resolved_probe.parents:
            raise _Refused("permission", f"path escapes workspace: {path!r}")
        if target.exists() or target.is_symlink():
            resolved = target.resolve()
            if resolved != self._root and self._root not in resolved.parents:
                raise _Refused("permission", f"path escapes workspace: {path!r}")
        return target

    def _virtual(self, target: Path) -> str:
        rel = target.resolve().relative_to(self._root)
        return VIRTUAL_ROOT if str(rel) == "." else f"{VIRTUAL_ROOT}/{rel.as_posix()}"

    def _entry(self, target: Path) -> FileEntryModel:
        is_dir = target.is_dir()
        return FileEntryModel(
            name=target.name or PurePosixPath(VIRTUAL_ROOT).name,
            path=self._virtual(target),
            is_dir=is_dir,
            size=None if is_dir else target.stat().st_size,
        )

    # -- dispatch -----------------------------------------------------

    def handle(self, request: RpcRequest) -> RpcResponse:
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
        except PermissionError as exc:
            return self._error(request, "permission", str(exc))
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
                if target.is_dir():
                    raise IsADirectoryError(request.path)
                if target.stat().st_size > MAX_MESSAGE_BYTES * 3 // 4:
                    raise _Refused("output_limit", "file too large for one RPC message")
                return ReadBytesResult(
                    data_b64=base64.b64encode(target.read_bytes()).decode()
                )
            case "write_bytes":
                target = self._resolve(request.path, for_write=True)
                if target.is_dir():
                    raise IsADirectoryError(request.path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(base64.b64decode(request.data_b64))
                return WriteBytesResult()
            case "stat":
                return StatResult(entry=self._entry(self._resolve(request.path)))
            case "list_dir":
                target = self._resolve(request.path)
                if not target.is_dir():
                    raise NotADirectoryError(request.path)
                entries = [self._entry(child) for child in sorted(target.iterdir())]
                return ListDirResult(entries=entries)
            case "make_dir":
                self._resolve(request.path, for_write=True).mkdir(
                    parents=True, exist_ok=True
                )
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
                target = self._resolve(request.path)
                return RealpathResult(path=self._virtual(target))
            case "move":
                return self._move(request)
            case "copy":
                return self._copy(request)
            case "run":
                return self._run(request)
            case "export_tree":
                archive = export_tree_archive(self._root)
                if len(archive) > MAX_MESSAGE_BYTES * 3 // 4:
                    raise _Refused("output_limit", "tree too large for one RPC message")
                return ExportTreeResult(
                    archive_b64=base64.b64encode(archive).decode()
                )

    def _move(self, request: MoveRequest) -> MoveResult:
        src = self._resolve(request.src, for_write=True)
        dst = self._resolve(request.dst, for_write=True)
        if not src.exists() and not src.is_symlink():
            raise FileNotFoundError(request.src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return MoveResult()

    def _copy(self, request: CopyRequest) -> CopyResult:
        src = self._resolve(request.src)
        dst = self._resolve(request.dst, for_write=True)
        if not src.exists():
            raise FileNotFoundError(request.src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        return CopyResult()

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
        try:
            out, err = proc.communicate(timeout=request.timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            out, err = proc.communicate()
            raise _Refused(
                "timeout",
                "command timed out",
                stdout=_decode(out),
                stderr=_decode(err),
            ) from None
        duration_ms = int((time.monotonic() - started) * 1000)
        if len(out) > MAX_OUTPUT_BYTES or len(err) > MAX_OUTPUT_BYTES:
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
# credential-free tree and returns the worked tree the same way.

_ARCHIVE_SKIP_DIRS = frozenset({".venv", "__pycache__", ".mypy_cache", ".pytest_cache"})
_CREDENTIAL_URL = re.compile(r"(https?://)[^/@\s]+@")


def sanitize_git_config(text: str) -> str:
    """Strip credentials from a .git/config: URL userinfo, auth headers."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip().lower()
        if stripped.startswith("extraheader") or "authorization:" in stripped:
            continue
        lines.append(_CREDENTIAL_URL.sub(r"\1", line))
    return "\n".join(lines) + "\n"


def git_config_has_credentials(text: str) -> bool:
    return bool(_CREDENTIAL_URL.search(text)) or "authorization:" in text.lower()


def make_checkout_archive(checkout: Path) -> bytes:
    """Tar.gz of a pipeline checkout, safe to hand the sandbox.

    .git travels (the builder may diff/commit locally) but its config
    is sanitized -- no credential in a remote URL, no auth header.
    .env* and secrets paths never ship.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(checkout.rglob("*")):
            rel = path.relative_to(checkout)
            parts = rel.parts
            if any(part in _ARCHIVE_SKIP_DIRS for part in parts):
                continue
            if _is_protected(parts) and parts[0] != ".git":
                continue
            if rel == Path(".git/config"):
                data = sanitize_git_config(path.read_text()).encode()
                info = tarfile.TarInfo(".git/config")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif path.is_dir() and not path.is_symlink():
                continue  # tarfile recreates parents from file entries
            else:
                tar.add(path, arcname=rel.as_posix(), recursive=False)
    return buffer.getvalue()


def export_tree_archive(root: Path) -> bytes:
    """Tar.gz of the worked tree, .git excluded (pipeline owns git)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            # Protected paths never travel back: a builder-planted
            # .env must not land in the pipeline checkout.
            if _is_protected(rel.parts) or any(
                part in _ARCHIVE_SKIP_DIRS for part in rel.parts
            ):
                continue
            if path.is_dir() and not path.is_symlink():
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

    def get(self, url: str) -> bytes | None:
        """Blob contents, or None when it does not exist yet."""
        ...

    def put(self, url: str, data: bytes) -> None:
        """Overwrite the blob."""
        ...


class UrllibMailboxHttp:
    def get(self, url: str) -> bytes | None:
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                data: bytes = response.read()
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
            headers={"x-ms-blob-type": "BlockBlob"},
        )
        with urllib.request.urlopen(request, timeout=30):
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

    def serve_once(self) -> bool:
        data = self._http.get(self._request_url)
        if not data:
            return False
        request = decode_request(data)
        if request.id == self._last_id:
            return False
        self._last_id = request.id
        response = self._worker.handle(request)
        self._http.put(self._response_url, encode_response(response))
        return True


def main() -> None:
    """Sandbox job entrypoint: fetch checkout, verify, serve mailbox."""
    env = os.environ
    request_url = env["VARSITY_MAILBOX_REQUEST_URL"]
    response_url = env["VARSITY_MAILBOX_RESPONSE_URL"]
    checkout_url = env["VARSITY_CHECKOUT_URL"]
    root = Path(env.get("HOME", "/tmp")) / "workspace"
    http = UrllibMailboxHttp()
    archive = http.get(checkout_url)
    if archive is None:
        raise SystemExit("checkout archive missing")
    extract_tree_archive(archive, root)
    config = root / ".git" / "config"
    if config.exists() and git_config_has_credentials(config.read_text()):
        raise SystemExit("checkout .git/config carries credentials; refusing to serve")
    for stray in root.glob(".env*"):
        stray.unlink()
    server = MailboxServer(SandboxWorker(root), http, request_url, response_url)
    while True:
        if not server.serve_once():
            time.sleep(0.5)


if __name__ == "__main__":
    main()
