"""Sandbox FastAPI server + HTTP RPC transport (scale-to-zero app).

Task POSTs signed session-create (Ed25519, private key task-only,
public key sandbox config) carrying the checkout archive inline,
then bearer-authenticated RPC. Shell run is start + WebSocket
stream so commands outlive 240s ingress cap; the status endpoint
remains as the one-shot recovery fetch for a broken stream
(issue #311). HTTP is the only sandbox transport;
the legacy blob transport is deleted (issue #206).
Sandbox holds no identity/secrets; public key is not a secret.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import hashlib
import hmac
import json
import logging
import os
import secrets
import shlex
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit, urlunsplit
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from pydantic_ai.workspaces import WorkspaceUnavailableError

from varsity.durations import SESSION_TTL_SECONDS as SESSION_TTL_SECONDS
from varsity.failures import redact
from varsity.isolation import builder_env
from varsity.logsetup import (
    admission_log_context,
    configure_logging,
    set_admission_id,
)
from varsity.sandbox_rpc import (
    MAX_MESSAGE_BYTES,
    VIRTUAL_ROOT,
    RpcRequest,
    RpcResponse,
    RunRequest,
    RunResult,
    decode_request,
    encode_request,
)
from varsity.sandbox_worker import (
    RunControl,
    SandboxWorker,
    extract_tree_archive,
    git_config_has_credentials,
    is_archive_excluded_path,
    remove_stray_env_files,
    _is_secret_filename,
)

_LOG = logging.getLogger("varsity.sandbox_http")
# Hang/resource safety only, not spend enforcement: session TTL
# (derived from the configured task limit in varsity/durations.py,
# issue #243) bounds a squatted/wedged sandbox, shell-job count
# bounds threads. Caller-chosen shell timeouts are hang safety;
# no ceiling on them.
SIGNATURE_EXPIRY_SECONDS = 300
KEEPALIVE_INTERVAL_SECONDS = 60
RPC_TIMEOUT_SECONDS = 120
_FULL_SUITE_PYTEST_REFUSAL = (
    "Full-suite pytest is owned by the test gate; "
    "in a builder session, run it concurrently: uv run pytest -q -n auto."
)
_PYTEST_OPTIONS_WITH_VALUES = {
    "-c", "--config-file", "--rootdir", "--confcutdir", "--basetemp",
    "-k", "-m", "-W", "--pythonwarnings", "--deselect", "--ignore", "--ignore-glob",
    "--override-ini", "-o", "--import-mode", "--capture", "--tb",
    "--doctest-glob", "--doctest-report",
    "--color", "--code-highlight", "--maxfail", "--max-warnings", "--junitxml",
    "--junit-prefix", "--durations", "--durations-min", "--log-level",
    "--log-format", "--log-date-format", "--log-file",
    "--log-file-level", "--log-file-format", "--log-file-date-format",
    "--log-cli-level", "--log-cli-format", "--log-cli-date-format",
    "--log-file-mode", "--log-auto-indent", "--log-disable",
    "-p", "-n", "--numprocesses", "--dist", "--tx", "--px",
    "--maxschedchunk", "--rsyncdir", "--rsyncignore",
    "-r", "--report-chars", "--assert", "--verbosity", "--show-capture",
    "--pdbcls", "--pastebin", "--anyio-mode",
}
# Options that take no value, derived from `pytest --help`. An option in
# neither table is unknown: its following token cannot be told apart from
# a target, so the invocation is refused (fail closed) rather than letting
# an unlisted value-taking option smuggle the full suite past the fence.
_PYTEST_FLAGS = {
    "-x", "--exitfirst", "-q", "--quiet", "-v", "--verbose", "-s",
    "-l", "--showlocals", "--no-showlocals",
    "--strict-config", "--strict-markers", "--strict",
    "--pdb", "--trace", "--runxfail",
    "--lf", "--last-failed", "--ff", "--failed-first",
    "--nf", "--new-first", "--cache-clear",
    "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
    "--sw-reset", "--stepwise-reset",
    "--disable-warnings", "--disable-pytest-warnings",
    "--no-header", "--no-summary", "--no-fold-skipped",
    "--force-short-summary", "--xfail-tb", "--full-trace",
    "--markers", "--fixtures", "--funcargs", "--fixtures-per-test",
    "--pyargs", "--noconftest", "--keep-duplicates",
    "--collect-in-virtualenv", "--continue-on-collection-errors",
    "--doctest-modules", "--doctest-ignore-import-errors",
    "--doctest-continue-on-failure",
    "-V", "--version", "-h", "--help",
    "--disable-plugin-autoload", "--trace-config",
    "--setup-only", "--setup-show", "--setup-plan",
    "--collect-only", "--co", "--forked",
}
_PYTEST_SHORT_OPTIONS_WITH_VALUES = frozenset(
    option[1] for option in _PYTEST_OPTIONS_WITH_VALUES
    if option.startswith("-") and not option.startswith("--") and len(option) == 2
)
_PYTEST_SHORT_FLAGS = frozenset(
    option[1] for option in _PYTEST_FLAGS
    if option.startswith("-") and not option.startswith("--") and len(option) == 2
)
_SHELL_BOUNDARIES = {
    ";", "&&", "||", "|", "&", "\n", "(", ")",
    "if", "then", "elif", "else", "fi", "do", "done",
}
_SHELL_REDIRECTIONS = {"<", ">", "<<", ">>", "<&", ">&", "&>", "&>>", ">|"}


def sandbox_app_name_from_url(base_url: str) -> str:
    """Read the Container App name from its internal environment URL."""
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("sandbox app URL must have an http(s) host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("sandbox app URL must not contain credentials")
    return parsed.hostname.split(".", 1)[0]


def route_sandbox_app(base_url: str, app_name: str) -> str:
    """Route to another Container App in the same internal environment."""
    if not app_name or any(
        char not in "abcdefghijklmnopqrstuvwxyz0123456789-" for char in app_name
    ) or app_name[0] == "-" or app_name[-1] == "-":
        raise ValueError("sandbox app name must be a DNS label")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("sandbox app URL must have an http(s) host")
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("sandbox app URL must not contain credentials or query data")
    host = parsed.hostname
    if "." not in host:
        if host != app_name:
            raise ValueError("cannot route a bare sandbox host to another app")
        target_host = host
    else:
        target_host = f"{app_name}.{host.split('.', 1)[1]}"
    netloc = target_host + (f":{parsed.port}" if parsed.port is not None else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
MAX_SHELL_JOBS = 64
CLOSE_TIMEOUT_SECONDS = 10.0


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionCreate(_Model):
    admission_id: str
    session_id: str
    session_role: Literal["builder", "gate"] = "builder"
    # Checkout archive inline (issue #206): base64 tar.gz, with its
    # sha256 covered by the signature so the archive cannot be
    # swapped under a valid signature.
    checkout_archive_b64: str
    checkout_sha256: str
    token_hash: str
    expires_at: float
    signature_b64: str

    def signed_bytes(self) -> bytes:
        payload = {
            "admission_id": self.admission_id,
            "session_id": self.session_id,
            "session_role": self.session_role,
            "checkout_sha256": self.checkout_sha256,
            "token_hash": self.token_hash,
            "expires_at": self.expires_at,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def generate_signing_keypair() -> tuple[str, str]:
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    public = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    return private, public


def sign_session(private_pem: str, create: SessionCreate) -> SessionCreate:
    key = load_pem_private_key(private_pem.encode(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("session signing key must be Ed25519")
    sig = key.sign(create.signed_bytes())
    return create.model_copy(update={"signature_b64": base64.b64encode(sig).decode()})


@dataclass
class _ShellJob:
    response: RpcResponse | None = None
    thread: threading.Thread | None = None
    control: RunControl = field(default_factory=RunControl)
    done: threading.Event = field(default_factory=threading.Event)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)
    _queue: asyncio.Queue[dict[str, Any]] | None = field(default=None, repr=False)
    _buffer: list[dict[str, Any]] = field(default_factory=list, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _decoders: dict[str, codecs.IncrementalDecoder] = field(
        default_factory=dict, repr=False
    )

    def attach(
        self,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[dict[str, Any]],
    ) -> None:
        # Replay what already streamed so a late subscriber sees the
        # run's output from the start, in order, before live chunks.
        # The lock orders the replay against the worker's chunk emits:
        # a chunk lands in the buffer before the snapshot (replayed)
        # or after the subscriber is set (pushed live), never both.
        with self._lock:
            self._loop = loop
            self._queue = queue
            replay = list(self._buffer)
        for frame in replay:
            queue.put_nowait(frame)

    def detach(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        if self._queue is queue:
            self._loop = None
            self._queue = None

    def _push(self, frame: dict[str, Any]) -> None:
        loop, queue = self._loop, self._queue
        if loop is None or queue is None:
            return
        loop.call_soon_threadsafe(queue.put_nowait, frame)

    def _emit_text(self, stream: str, text: str) -> None:
        # The subscriber is captured under the lock, with the buffer
        # append: a chunk appended before attach() is delivered by
        # the replay alone, and one appended after goes only to the
        # subscriber captured here. Reading the subscriber after the
        # lock would deliver the first kind twice.
        frame = {"type": "output", "stream": stream, "data": text}
        with self._lock:
            self._buffer.append(frame)
            loop, queue = self._loop, self._queue
        if loop is not None and queue is not None:
            loop.call_soon_threadsafe(queue.put_nowait, frame)

    def emit_chunk(self, stream: str, data: bytes) -> None:
        # Called from the worker's drain threads. Chunk text is the
        # live view only; the result frame carries the authoritative
        # full output, decoded whole. Decoding is incremental per
        # stream: a pipe read can split a multi-byte character, and
        # a per-chunk decode would corrupt it in the live view.
        decoder = self._decoders.get(stream)
        if decoder is None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            self._decoders[stream] = decoder
        text = decoder.decode(data)
        if text:
            self._emit_text(stream, text)

    def emit_result(self) -> None:
        if self.response is not None:
            for stream, decoder in self._decoders.items():
                tail = decoder.decode(b"", final=True)
                if tail:
                    self._emit_text(stream, tail)
            self._push(
                {
                    "type": "result",
                    "response": json.loads(self.response.model_dump_json()),
                }
            )


@dataclass
class _Session:
    session_id: str
    admission_id: str
    session_role: Literal["builder", "gate"]
    token_hash: str
    worker: SandboxWorker
    created: float = field(default_factory=time.monotonic)
    shells: dict[str, _ShellJob] = field(default_factory=dict)
    closing: bool = False
    releasing: bool = False


def _is_env_assignment(token: str) -> bool:
    name, separator, _value = token.partition("=")
    return bool(
        separator
        and name
        and not name[0].isdigit()
        and name.replace("_", "a").isalnum()
    )


# shortcut: recognizes pytest/python -m pytest/uv run pytest launchers
# behind environment assignments and the prefix wrappers below; other
# command runners (sudo, xargs, bash -c) are not seen through — the fence
# is a guardrail against drift, not a security boundary. Upgrade to a
# full shell grammar if a builder ever routes around the supported forms.
_SIMPLE_WRAPPERS = {"!", "time", "command", "builtin", "exec"}


def _skip_env_options(tokens: list[str], i: int) -> int:
    """Skip env's own options and assignments; return the command index."""
    while i < len(tokens):
        token = tokens[i]
        if _is_env_assignment(token):
            i += 1
        elif token in {"-i", "--ignore-environment", "-0", "--null", "--default-signal"}:
            i += 1
        elif token in {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}:
            i += 2
        elif token.startswith(("-u", "-C")) and token not in {"-u", "-C"}:
            i += 1  # attached argument to env's unset or chdir option
        elif token.startswith("--") and "=" in token:
            i += 1
        else:
            break
    return i


def _pytest_arguments(tokens: list[str]) -> list[str] | None:
    """Return pytest arguments for the supported direct launch forms."""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _is_env_assignment(token):
            i += 1  # shell environment assignment
            continue
        if token in _SIMPLE_WRAPPERS:
            i += 1
            continue
        name = Path(token).name
        if name == "env":
            env_index = i + 1
            while env_index < len(tokens):
                env_token = tokens[env_index]
                split_string: str | None = None
                split_args = 0
                if env_token in {"-S", "--split-string"}:
                    if env_index + 1 < len(tokens):
                        split_string = tokens[env_index + 1]
                        split_args = 2
                elif env_token.startswith("--split-string="):
                    split_string = env_token.partition("=")[2]
                    split_args = 1
                elif env_token.startswith("-S") and env_token != "-S":
                    split_string = env_token[2:]
                    split_args = 1
                if split_string is not None:
                    rest = tokens[env_index + split_args :]
                    try:
                        split_tokens = shlex.split(split_string)
                    except ValueError:
                        split_tokens = None
                    if (
                        split_tokens is None
                        or "\\" in split_string
                        or "#" in split_string
                        or (split_tokens and split_tokens[0].startswith("-"))
                    ):
                        # env -S applies its own grammar -- backslash
                        # escapes (\_, \c), # comments -- that shlex
                        # does not model, and a split string leading
                        # with an env option is consumed by env before
                        # the command. What env would execute cannot
                        # be proven from shlex's reading, so judge the
                        # provable worst cases instead: the trailing
                        # argv standing alone (what runs if env
                        # discards the string), and a bare pytest if
                        # pytest appears in the string at all.
                        trailing = _pytest_arguments(rest)
                        if trailing is not None:
                            return trailing
                        return [] if "pytest" in split_string else None
                    return _pytest_arguments(split_tokens + rest)
                if _is_env_assignment(env_token) or env_token in {
                    "-i", "--ignore-environment", "-0", "--null",
                    "--default-signal",
                }:
                    env_index += 1
                elif env_token in {"-u", "--unset", "-C", "--chdir"}:
                    env_index += 2
                elif env_token.startswith(("-u", "-C")) and env_token not in {"-u", "-C"}:
                    env_index += 1
                elif env_token.startswith("--") and "=" in env_token:
                    env_index += 1
                else:
                    break
            i = _skip_env_options(tokens, i + 1)
            continue
        if name == "nice":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 2 if tokens[i] in {"-n", "--adjustment"} else 1
            continue
        if name == "stdbuf":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += (
                    2
                    if tokens[i] in {"-i", "-o", "-e", "--input", "--output", "--error"}
                    else 1
                )
            continue
        break
    if i == len(tokens):
        return None
    executable = Path(tokens[i]).name
    if executable == "pytest":
        return tokens[i + 1 :]
    python_version = executable.removeprefix("python")
    is_python = executable == "python" or (
        python_version and python_version.replace(".", "").isdigit()
    )
    if is_python and tokens[i + 1 : i + 3] == ["-m", "pytest"]:
        return tokens[i + 3 :]
    if executable == "uv" and tokens[i + 1 : i + 2] == ["run"]:
        pytest_index = i + 2
        if tokens[pytest_index : pytest_index + 1] == ["--"]:
            pytest_index += 1
        if tokens[pytest_index : pytest_index + 1] == ["pytest"]:
            return tokens[pytest_index + 1 :]
    return None


def _is_provable_target(argument: str) -> bool:
    """A positional only proves a targeted run if the shell passes it to
    pytest unchanged: no variable/command expansion or glob expansion."""
    return (
        "$" not in argument
        and "`" not in argument
        and not any(character in argument for character in "*?[]")
    )


def _is_full_suite_target(target: str) -> bool:
    # A node id is a targeted selection even when it starts at tests/.
    if "::" in target:
        return False
    normalized = os.path.normpath(target)
    return normalized in {".", "tests", "/workspace", "/workspace/tests"}


def _pytest_runs_full_suite(arguments: list[str]) -> bool:
    has_target = False
    i = 0
    while i < len(arguments):
        argument = arguments[i]
        if argument == "--":
            positional = arguments[i + 1 :]
            if any(not _is_provable_target(item) for item in positional):
                return True
            if any(_is_full_suite_target(item) for item in positional):
                return True
            return not (has_target or positional)
        if argument.startswith("-") and argument != "-":
            option, separator, _value = argument.partition("=")
            if separator:
                i += 1  # --option=value carries its value inline
                continue
            if option in _PYTEST_OPTIONS_WITH_VALUES:
                i += 2  # the next token is the option's value
                continue
            if option in _PYTEST_FLAGS:
                i += 1
                continue
            if not argument.startswith("--") and len(argument) > 1:
                # Compact short forms: -kEXPR (attached value) and -qsv
                # (a cluster of flags).
                if argument[1] in _PYTEST_SHORT_OPTIONS_WITH_VALUES:
                    i += 1 if len(argument) > 2 else 2
                    continue
                if all(char in _PYTEST_SHORT_FLAGS for char in argument[1:]):
                    i += 1
                    continue
            # Unknown option: whether the next token is its value or a
            # target is unprovable, so the invocation cannot be proven
            # targeted. Fail closed.
            return True
        if not _is_provable_target(argument):
            # Any unresolved expansion may add a full-suite target, so a
            # proven positional elsewhere cannot make the invocation safe.
            return True
        has_target = True
        if _is_full_suite_target(argument):
            return True
        i += 1
    return not has_target


def _pytest_concurrent_auto(arguments: list[str]) -> bool:
    """True when the invocation sets xdist workers to `auto` -- the one
    concurrent form a builder session may run the full suite in. A scan
    false positive can only come from `-n`/`--numprocesses` appearing
    where pytest itself would not read it as the option (a value or a
    post-`--` positional), and those invocations are never a serial
    full suite, so the scan is safe against the refusal's purpose."""
    for index, argument in enumerate(arguments):
        if argument in {"-n=auto", "--numprocesses=auto", "-nauto"}:
            return True
        if argument in {"-n", "--numprocesses"}:
            if index + 1 < len(arguments) and arguments[index + 1] == "auto":
                return True
    return False


def _shell_command_tokens(command: str) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n<>()")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    tokens = list(lexer)
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _SHELL_BOUNDARIES:
            segments.append([])
        else:
            segments[-1].append(token)
    return segments


def _without_shell_redirections(tokens: list[str]) -> list[str]:
    result: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] in _SHELL_REDIRECTIONS:
            i += 2  # operator and its destination
        elif (
            tokens[i].isdigit()
            and i + 1 < len(tokens)
            and tokens[i + 1] in _SHELL_REDIRECTIONS
        ):
            i += 3  # file descriptor, operator, and destination
        else:
            result.append(tokens[i])
            i += 1
    return result


def _refuses_full_suite_pytest(command: str | list[str], *, shell: bool) -> bool:
    if isinstance(command, str):
        try:
            segments = (
                _shell_command_tokens(command)
                if shell
                else [shlex.split(command)]
            )
        except ValueError:
            # Malformed input containing pytest cannot run as a valid
            # targeted invocation; fail closed rather than bypassing.
            return "pytest" in command
    else:
        segments = [command]

    return any(
        arguments is not None
        and _pytest_runs_full_suite(arguments)
        and not _pytest_concurrent_auto(arguments)
        for segment in segments
        if (
            arguments := _pytest_arguments(
                _without_shell_redirections(segment) if shell else segment
            )
        ) is not None
    )


def _wipe(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for child in list(root.iterdir()):
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    if any(root.iterdir()):
        raise OSError("workspace wipe verification failed: not empty")


def create_sandbox_app(
    *, public_key_pem: str, root: Path | None = None
) -> FastAPI:
    public = load_pem_public_key(public_key_pem.encode())
    if not isinstance(public, Ed25519PublicKey):
        raise ValueError("session public key must be Ed25519")
    workspace = root or Path(VIRTUAL_ROOT)
    state: dict[str, _Session | None] = {"session": None}
    # Admission whose session setup is in flight off-loop
    # (issue #220): creates refuse busy against it exactly as
    # against a live session, without holding the lock (or the
    # event loop) across archive extraction.
    creating: dict[str, str | None] = {"admission_id": None}
    consumed: set[str] = set()
    lock = threading.Lock()
    app = FastAPI(title="varsity-sandbox", docs_url=None, redoc_url=None, openapi_url=None)

    def expired(session: _Session) -> bool:
        return time.monotonic() - session.created > SESSION_TTL_SECONDS

    def current(
        session_id: str,
        authorization: str | None,
        *,
        allow_expired: bool = False,
    ) -> _Session:
        session = state["session"]
        if session is None or session.session_id != session_id:
            raise HTTPException(404, "no such session")
        if expired(session) and not allow_expired:
            raise HTTPException(410, "session expired")
        token = (authorization or "").removeprefix("Bearer ").strip()
        digest = hashlib.sha256(token.encode()).hexdigest()
        if not token or not hmac.compare_digest(digest, session.token_hash):
            raise HTTPException(401, "bad session token")
        return session

    async def release(session: _Session) -> bool:
        # Cleanup lines carry the admission being released, not
        # whatever admission the caller is creating (issue #326).
        with admission_log_context(session.admission_id):
            return await _release(session)

    async def _release(session: _Session) -> bool:
        """Terminate, join, wipe, and clear ``session``; False refuses reuse.

        Shared by DELETE close and expired-session cleanup (issue
        #79): expiry must free the workspace independent of RPC,
        and a shell thread that will not die keeps the sandbox
        busy rather than handing a live workspace to the next
        admission. Caller claims the release under ``lock``
        (closing + releasing) so concurrent creates/closes cannot
        double-release; on failure ``releasing`` clears so cleanup
        may be retried, but ``closing`` stays set.
        """
        def stop() -> bool:
            stopped = session.worker.terminate_active(timeout=CLOSE_TIMEOUT_SECONDS)
            deadline = time.monotonic() + CLOSE_TIMEOUT_SECONDS
            for job in list(session.shells.values()):
                if job.thread is not None:
                    job.thread.join(timeout=max(0.0, deadline - time.monotonic()))
            return stopped and all(
                job.thread is None or not job.thread.is_alive()
                for job in session.shells.values()
            )

        if not await asyncio.to_thread(stop):
            with lock:
                session.releasing = False
            return False
        try:
            # Wipe off-loop (issue #220): a large tree must not
            # block health/liveness. The session stays installed
            # (busy) until the wipe lands, so no create can race
            # into a half-wiped workspace.
            await asyncio.to_thread(_wipe, workspace)
        except OSError:
            with lock:
                session.releasing = False
            _LOG.exception("workspace wipe failed releasing session")
            return False
        with lock:
            if state["session"] is session:
                state["session"] = None
            session.shells.clear()
            session.releasing = False
        return True

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        busy = state["session"] is not None or creating["admission_id"] is not None
        return {"status": "ok", "busy": str(busy).lower()}

    @app.get("/tools")
    async def tools() -> dict[str, Any]:
        # Discovery for the builder (shell curl localhost:8080/tools):
        # RPC ops + shell binaries actually present on PATH. No
        # secrets, no session needed; inventory from the live image,
        # never a taught list that rots.
        binaries: set[str] = set()
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            directory = Path(entry)
            if directory.is_dir():
                binaries.update(
                    child.name for child in directory.iterdir()
                    if child.is_file() and os.access(child, os.X_OK)
                )
        return {
            "rpc_ops": [
                "ping", "read_bytes", "write_bytes", "stat", "list_dir",
                "make_dir", "remove", "exists", "realpath", "run",
                "export_tree", "tree", "read_many",
            ],
            "shell_binaries": sorted(binaries),
        }

    @app.post("/wake")
    async def wake() -> dict[str, str]:
        _LOG.info("wake: operator")
        return {"status": "awake"}

    @app.post("/sessions", status_code=201)
    async def create_session(body: SessionCreate) -> dict[str, str]:
        # The session's lines carry its admission from here on
        # (issue #326); shell pump tasks spawned under this request
        # inherit the context.
        set_admission_id(body.admission_id)
        if body.expires_at < time.time():
            raise HTTPException(401, "session-create signature expired")
        if body.expires_at > time.time() + SIGNATURE_EXPIRY_SECONDS + 60:
            raise HTTPException(401, "session-create expiry too far")
        try:
            public.verify(base64.b64decode(body.signature_b64, validate=True), body.signed_bytes())
        except (InvalidSignature, ValueError):
            raise HTTPException(401, "bad session-create signature") from None
        # Expired-session cleanup (issue #79), independent of RPC:
        # an abandoned session past its TTL is terminated, joined,
        # wiped, and released here instead of 409ing forever. If
        # cleanup fails the workspace is NOT reused (503, still
        # busy) and a later create retries the release.
        with lock:
            stale = state["session"]
            if stale is not None and expired(stale) and not stale.releasing:
                stale.closing = True
                stale.releasing = True
            else:
                stale = None
        if stale is not None:
            # Stamped with the admission being released, not the
            # one being created (issue #326).
            with admission_log_context(stale.admission_id):
                _LOG.warning(
                    "releasing expired sandbox session admission=%s",
                    stale.admission_id,
                )
                released = await release(stale)
            if not released:
                raise HTTPException(
                    503,
                    "expired session cleanup incomplete: "
                    "workspace not released",
                )
        with lock:
            busy_admission = (
                state["session"].admission_id
                if state["session"] is not None
                else creating["admission_id"]
            )
            if busy_admission is not None:
                raise HTTPException(409, f"busy admission={busy_admission}")
            if body.session_id in consumed:
                raise HTTPException(409, "session id already consumed")
            consumed.add(body.session_id)
            creating["admission_id"] = body.admission_id

        def setup() -> None:
            try:
                _wipe(workspace)
                archive = base64.b64decode(body.checkout_archive_b64, validate=True)
                if len(archive) > MAX_MESSAGE_BYTES * 3 // 4:
                    raise ValueError("checkout archive exceeds size limit")
                if hashlib.sha256(archive).hexdigest() != body.checkout_sha256:
                    raise ValueError("checkout archive hash mismatch")
                extract_tree_archive(archive, workspace)
                for config in workspace.glob(".git/**/config"):
                    if config.is_file() and git_config_has_credentials(config.read_text()):
                        raise ValueError("checkout git config carries credentials")
                remove_stray_env_files(workspace)
                for path in workspace.rglob("*"):
                    if path.is_file() and _is_secret_filename(path.relative_to(workspace).parts):
                        path.unlink()
            except Exception:
                _wipe(workspace)
                raise

        try:
            # Setup awaits off-loop (issue #220): archive
            # extraction must not block health/liveness. The
            # creating reservation above keeps concurrent creates
            # busy-refused while setup runs.
            await asyncio.to_thread(setup)
        except Exception as exc:
            with lock:
                creating["admission_id"] = None
            raise HTTPException(503, f"session setup failed: {redact(str(exc))}") from None
        with lock:
            state["session"] = _Session(
                session_id=body.session_id,
                admission_id=body.admission_id,
                session_role=body.session_role,
                token_hash=body.token_hash,
                worker=SandboxWorker(workspace),
            )
            creating["admission_id"] = None
        _LOG.info("sandbox session created admission=%s", body.admission_id)
        return {"session_id": body.session_id}

    @app.get("/sessions/{session_id}")
    async def get_session(
        session_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, str]:
        # Identity query for create reconciliation (issue #220):
        # bearer token proves possession; the admission id lets
        # the creator verify this is its session before adopting
        # it instead of creating a second one.
        session = current(session_id, authorization, allow_expired=True)
        return {
            "session_id": session.session_id,
            "admission_id": session.admission_id,
        }

    @app.post("/sessions/{session_id}/keepalive")
    async def keepalive(session_id: str, authorization: str | None = Header(default=None)) -> dict[str, str]:
        current(session_id, authorization)
        return {"status": "alive"}

    @app.delete("/sessions/{session_id}")
    async def close_session(session_id: str, authorization: str | None = Header(default=None)) -> dict[str, str]:
        # DELETE accepts an expired session (issue #79): expiry
        # refuses RPC, never cleanup. Auth still required.
        session = current(session_id, authorization, allow_expired=True)
        with lock:
            if session.releasing:
                raise HTTPException(409, "session release in progress")
            session.closing = True
            session.releasing = True
        if not await release(session):
            # Fail closed: a live shell thread may still write, so the
            # session stays busy and the workspace is not wiped or
            # handed to the next admission. Close may be retried.
            raise HTTPException(
                503, "session close incomplete: shell still running, workspace not released"
            )
        return {"status": "closed"}

    @app.post("/sessions/{session_id}/rpc")
    async def rpc(session_id: str, request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        session = current(session_id, authorization)
        # Lines this request emits carry the session's admission
        # (issue #326); the worker thread inherits this context.
        set_admission_id(session.admission_id)
        data = await request.body()
        if len(data) > MAX_MESSAGE_BYTES:
            raise HTTPException(413, "rpc message too large")
        try:
            rpc_request: RpcRequest = decode_request(data)
        except ValueError:
            raise HTTPException(400, "invalid rpc request") from None
        if rpc_request.op == "run":
            raise HTTPException(400, "run uses async shell endpoints")
        with lock:
            if session.closing:
                raise HTTPException(409, "session closing")
        started = time.monotonic()
        response = await asyncio.to_thread(session.worker.handle, rpc_request)
        _LOG.info("sandbox op=%s duration_ms=%d error=%s", rpc_request.op,
                  int((time.monotonic() - started) * 1000),
                  response.error.kind if response.error else "-")
        return JSONResponse(content=json.loads(response.model_dump_json()))

    @app.post("/sessions/{session_id}/shell", status_code=202)
    async def shell_start(session_id: str, request: Request, authorization: str | None = Header(default=None)) -> dict[str, str]:
        session = current(session_id, authorization)
        data = await request.body()
        try:
            rpc_request = decode_request(data)
        except ValueError:
            raise HTTPException(400, "invalid shell request") from None
        if not isinstance(rpc_request, RunRequest):
            raise HTTPException(400, "shell endpoint takes run requests")
        # Closing check, registration, and thread start under the
        # same lock close_session uses to set closing: a shell either
        # registers before close (and close joins it) or is refused.
        with lock:
            if session.closing:
                raise HTTPException(409, "session closing")
            # Evict completed-unpolled results; bound outstanding jobs.
            for shell_id in [k for k, j in session.shells.items() if j.response is not None]:
                del session.shells[shell_id]
            if len(session.shells) >= MAX_SHELL_JOBS:
                raise HTTPException(429, "too many outstanding shell jobs")
            job = _ShellJob()
            if session.session_role == "builder" and _refuses_full_suite_pytest(
                rpc_request.command, shell=rpc_request.shell
            ):
                job.response = RpcResponse(
                    id=rpc_request.id,
                    result=RunResult(
                        exit_code=1,
                        stdout="",
                        stderr=_FULL_SUITE_PYTEST_REFUSAL,
                        duration_ms=0,
                    ),
                )
                job.done.set()
            else:
                def run() -> None:
                    job.response = session.worker.handle(
                        rpc_request,
                        on_chunk=job.emit_chunk,
                        control=job.control,
                    )
                    job.done.set()
                    job.emit_result()
                job.thread = threading.Thread(target=run, daemon=True)
                job.thread.start()
            session.shells[rpc_request.id] = job
        return {"shell_id": rpc_request.id}

    @app.get("/sessions/{session_id}/shell/{shell_id}")
    async def shell_poll(session_id: str, shell_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
        session = current(session_id, authorization)
        job = session.shells.get(shell_id)
        if job is None:
            raise HTTPException(404, "no such shell")
        if job.response is None:
            return JSONResponse(content={"status": "running"})
        del session.shells[shell_id]  # ack: result evicted on delivery
        return JSONResponse(content={"status": "done", "response": json.loads(job.response.model_dump_json())})

    @app.websocket("/sessions/{session_id}/shell/{shell_id}/stream")
    async def shell_stream(websocket: WebSocket, session_id: str, shell_id: str) -> None:
        # Live shell stream (issue #311): output frames are pushed as
        # the command produces them, control frames come back on the
        # same connection, and the result frame + close is the
        # completion signal. A client whose stream breaks recovers
        # the finished result from the status endpoint above.
        try:
            session = current(session_id, websocket.headers.get("authorization"))
        except HTTPException:
            await websocket.close(code=1008)
            return
        job = session.shells.get(shell_id)
        if job is None:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        job.attach(asyncio.get_running_loop(), queue)

        async def send_frames() -> None:
            if job.response is not None:
                await websocket.send_json(
                    {
                        "type": "result",
                        "response": json.loads(job.response.model_dump_json()),
                    }
                )
                return
            while True:
                frame = await queue.get()
                await websocket.send_json(frame)
                if frame.get("type") == "result":
                    return

        async def receive_controls() -> None:
            while True:
                message = await websocket.receive_json()
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "interrupt":
                    job.control.interrupt()
                elif message.get("type") == "terminate":
                    job.control.terminate()

        sender = asyncio.create_task(send_frames())
        receiver = asyncio.create_task(receive_controls())
        try:
            _done, pending = await asyncio.wait(
                {sender, receiver}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
        finally:
            job.detach(queue)
            try:
                await websocket.close()
            except (WebSocketDisconnect, RuntimeError):
                pass

    return app


class HttpSandboxTransport:
    """SandboxTransport over HTTP RPC + async shell + keepalive.

    Keepalive exhaustion latches a transport failure (issue #85):
    after 3 consecutive failures the sandbox is presumed lost
    (scaled in / session gone), and every later call raises
    WorkspaceUnavailableError instead of letting the pipeline pay
    for model work against a dead sandbox. close() raises on a
    failed DELETE and always closes an owned client.
    """

    def __init__(self, *, base_url: str, session_id: str, token: str, client: Any = None,
                 owns_client: bool | None = None,
                 ws_connect: Callable[[str, dict[str, str]], Any] | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._session_id = session_id
        self._token = token
        self._client = client
        self._ws_connect = ws_connect
        # A lazily created client is ours; a supplied one is the
        # caller's unless create_http_session minted it for us.
        self._owns_client = client is None if owns_client is None else owns_client
        self._keepalive_task: asyncio.Task[None] | None = None
        self._keepalive_error: str | None = None
        self._keepalive_lost = asyncio.Event()
        self._lock = asyncio.Lock()

    async def _http(self) -> Any:
        if self._client is None:
            import httpx
            self._client = httpx.AsyncClient(timeout=RPC_TIMEOUT_SECONDS)
            self._owns_client = True
        return self._client

    def _check_keepalive(self) -> None:
        if self._keepalive_error is not None:
            raise WorkspaceUnavailableError(
                f"sandbox keepalive lost: {self._keepalive_error}")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def start_keepalive(self) -> None:
        async def loop() -> None:
            failures = 0
            while True:
                await asyncio.sleep(KEEPALIVE_INTERVAL_SECONDS)
                try:
                    client = await self._http()
                    resp = await client.post(
                        f"{self._base}/sessions/{self._session_id}/keepalive",
                        headers=self._headers(), timeout=30)
                    resp.raise_for_status()
                    failures = 0
                except Exception as exc:
                    failures += 1
                    _LOG.warning("sandbox keepalive failed %d/3: %s", failures, redact(str(exc)))
                    if failures >= 3:
                        # Latch, never return silently (issue #85):
                        # call() checks this before every RPC and
                        # during shell polling.
                        self._keepalive_error = (
                            f"{type(exc).__name__}: {redact(str(exc))}")
                        self._keepalive_lost.set()
                        _LOG.error(
                            "sandbox keepalive exhausted; transport "
                            "latched unavailable")
                        return
        self._keepalive_task = asyncio.create_task(loop())

    async def close(self) -> None:
        """DELETE the session; raise on failure, close owned client.

        A failed close (e.g. 503 shell still running) must not
        look successful (issue #85) -- the next session would 409
        against a workspace nobody released. The owned HTTP client
        is closed in finally either way; a caller-supplied client
        is left to its owner.
        """
        if self._keepalive_task:
            self._keepalive_task.cancel()
            await asyncio.gather(self._keepalive_task, return_exceptions=True)
            self._keepalive_task = None
        try:
            client = await self._http()
            resp = await client.delete(
                f"{self._base}/sessions/{self._session_id}",
                headers=self._headers(), timeout=30)
            resp.raise_for_status()
        finally:
            if self._owns_client and self._client is not None:
                await self._client.aclose()
                self._client = None

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        self._check_keepalive()
        async with self._lock:
            self._check_keepalive()
            client = await self._http()
            data = encode_request(request)
            try:
                if request.op == "run":
                    resp = await client.post(
                        f"{self._base}/sessions/{self._session_id}/shell",
                        content=data, headers=self._headers(),
                        timeout=min(RPC_TIMEOUT_SECONDS, timeout))
                    resp.raise_for_status()
                    return await self._run_streamed(request, timeout=timeout)
                resp = await client.post(
                    f"{self._base}/sessions/{self._session_id}/rpc",
                    content=data, headers=self._headers(),
                    timeout=min(RPC_TIMEOUT_SECONDS, timeout))
                resp.raise_for_status()
                return RpcResponse.model_validate(resp.json())
            except WorkspaceUnavailableError:
                raise
            except Exception as exc:
                raise WorkspaceUnavailableError(
                    f"sandbox HTTP RPC failed: {type(exc).__name__}: {redact(str(exc))}") from exc

    def _ws_url(self, request_id: str) -> str:
        parts = urlsplit(self._base)
        scheme = "wss" if parts.scheme == "https" else "ws"
        return urlunsplit(
            (
                scheme,
                parts.netloc,
                f"/sessions/{self._session_id}/shell/{request_id}/stream",
                "",
                "",
            )
        )

    async def _run_streamed(
        self, request: RpcRequest, *, timeout: float
    ) -> RpcResponse:
        deadline = time.monotonic() + timeout
        while True:
            self._check_keepalive()
            try:
                return await self._stream_once(request, deadline)
            except WorkspaceUnavailableError:
                raise
            except Exception:
                # Dropped stream: the job and its result stay in the
                # sandbox. The status endpoint is the one-shot fetch
                # of a finished job; if the job is still running,
                # re-attach to its stream. The fetch itself paces
                # this loop (issue #311).
                result = await self._fetch_shell_result(request)
                if result is not None:
                    return result
                if time.monotonic() >= deadline:
                    raise WorkspaceUnavailableError(
                        "sandbox shell did not finish before timeout"
                    ) from None

    async def _stream_once(
        self, request: RpcRequest, deadline: float
    ) -> RpcResponse:
        connect = self._ws_connect or _default_ws_connect
        async with connect(self._ws_url(request.id), self._headers()) as ws:
            while True:
                self._check_keepalive()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await self._send_control(ws, "terminate")
                    raise WorkspaceUnavailableError(
                        "sandbox shell did not finish before timeout"
                    )
                # The receive races the keepalive latch: a silent
                # command must not sit in recv() until its deadline
                # when the session lease is already lost.
                recv = asyncio.ensure_future(ws.recv())
                lost = asyncio.ensure_future(self._keepalive_lost.wait())
                done, pending = await asyncio.wait(
                    {recv, lost},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if lost in done:
                    self._check_keepalive()
                if recv not in done:
                    await self._send_control(ws, "terminate")
                    raise WorkspaceUnavailableError(
                        "sandbox shell did not finish before timeout"
                    )
                frame = recv.result()
                message = json.loads(frame)
                if isinstance(message, dict) and message.get("type") == "result":
                    return RpcResponse.model_validate(message["response"])
                # Output frames are the live stream itself; the
                # result frame carries the authoritative full output.

    @staticmethod
    async def _send_control(ws: Any, action: str) -> None:
        try:
            await ws.send(json.dumps({"type": action}))
        except Exception:
            pass

    async def _fetch_shell_result(
        self, request: RpcRequest
    ) -> RpcResponse | None:
        client = await self._http()
        poll = await client.get(
            f"{self._base}/sessions/{self._session_id}/shell/{request.id}",
            headers=self._headers(), timeout=RPC_TIMEOUT_SECONDS)
        poll.raise_for_status()
        payload = poll.json()
        if payload.get("status") == "done":
            return RpcResponse.model_validate(payload["response"])
        return None


def _default_ws_connect(url: str, headers: dict[str, str]) -> Any:
    from websockets.asyncio.client import connect

    # Explicit ping cadence, not the library default: a silent long
    # command must still put frames on the wire well inside the
    # ingress idle window (issue #311 review, adopted).
    return connect(
        url, additional_headers=headers, ping_interval=20, ping_timeout=20
    )


async def create_http_session(
    *, base_url: str, admission_id: str, checkout_archive: bytes,
    private_key_pem: str, client: Any = None, deadline: float | None = None,
    session_role: Literal["builder", "gate"] = "builder",
) -> HttpSandboxTransport:
    import httpx
    # Session identity is minted once for this admission
    # (issue #220): a transport failure does not mint a second
    # identity -- the retry reconciles by querying for this
    # session first and adopts it if the create landed.
    session_id = uuid4().hex
    token = secrets.token_urlsafe(32)
    if len(checkout_archive) > MAX_MESSAGE_BYTES * 3 // 4:
        # shortcut: checkout archive rides one session-create POST,
        # capped like export_tree; upgrade to chunked upload when a
        # real checkout exceeds the cap.
        raise WorkspaceUnavailableError("checkout archive exceeds size limit")
    base = base_url.rstrip("/")
    http = client or httpx.AsyncClient(timeout=180)

    def remaining() -> float:
        # Existing 180s create bound, capped by the admission
        # deadline when one is passed (issue #220).
        if deadline is None:
            return 180.0
        left = deadline - time.monotonic()
        if left <= 0:
            raise WorkspaceUnavailableError(
                "admission deadline exceeded before sandbox session-create"
            )
        return min(180.0, left)

    async def fail(exc: Exception) -> Exception:
        if client is None:
            await http.aclose()
        return exc

    resp = None
    for attempt in range(2):
        create = sign_session(private_key_pem, SessionCreate(
            admission_id=admission_id, session_id=session_id,
            session_role=session_role,
            checkout_archive_b64=base64.b64encode(checkout_archive).decode(),
            checkout_sha256=hashlib.sha256(checkout_archive).hexdigest(),
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=time.time() + SIGNATURE_EXPIRY_SECONDS, signature_b64=""))
        try:
            resp = await http.post(f"{base}/sessions",
                                   json=json.loads(create.model_dump_json()),
                                   timeout=remaining())
            break
        except httpx.TransportError as exc:
            # The create may have landed with its response lost.
            # Query by identity before creating another session:
            # adopt ours, recreate only on a proven 404, and fail
            # loud if the query itself cannot prove either.
            try:
                probe = await http.get(
                    f"{base}/sessions/{session_id}",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=min(30.0, remaining()),
                )
            except Exception:
                raise await fail(WorkspaceUnavailableError(
                    "sandbox session-create transport failed and "
                    "identity reconciliation could not prove whether "
                    f"it landed: {type(exc).__name__}: {redact(str(exc))}"
                )) from None
            adopted = False
            if probe.status_code == 200:
                try:
                    adopted = probe.json().get("admission_id") == admission_id
                except ValueError:
                    adopted = False
            if adopted:
                _LOG.warning(
                    "sandbox session-create response lost; adopted "
                    "existing session admission=%s", admission_id,
                )
                resp = probe
                break
            if probe.status_code != 404 or attempt == 1:
                raise await fail(WorkspaceUnavailableError(
                    "sandbox session-create transport failed; identity "
                    f"query returned {probe.status_code}, not recreating"
                )) from None
            # Proven absent: recreate under the same identity.
        except Exception as exc:
            raise await fail(exc) from None
    assert resp is not None
    if resp.status_code not in (200, 201):
        raise await fail(WorkspaceUnavailableError(
            f"sandbox session-create failed {resp.status_code}: {redact(resp.text[:500])}"
        ))
    # A client minted here is owned by the transport and closed by
    # transport.close(); a caller-supplied client stays the caller's.
    transport = HttpSandboxTransport(base_url=base_url, session_id=session_id, token=token,
                                     client=http, owns_client=client is None)
    await transport.start_keepalive()
    return transport


def main(environ: Mapping[str, str] | None = None) -> None:
    configure_logging()
    env = os.environ if environ is None else environ
    builder_env(env)  # refuse secret-looking env
    public = env.get("VARSITY_SESSION_PUBLIC_KEY", "")
    if not public.strip():
        raise SystemExit("missing VARSITY_SESSION_PUBLIC_KEY")
    import uvicorn
    port = int(env.get("PORT") or env.get("VARSITY_SANDBOX_PORT") or "8080")
    _LOG.info("sandbox FastAPI listening port=%d", port)
    uvicorn.run(create_sandbox_app(public_key_pem=public), host="0.0.0.0", port=port, log_level="warning")


if __name__ == "__main__":
    main()
