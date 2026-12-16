"""Sandbox remote backend: fakes only, no live Azure/GitHub/model.

The fake transport serializes through the real RPC models into a
real SandboxWorker over a temp checkout, so round-trip, path
scoping, protected paths, and audit are exercised end to end minus
the blob hop (covered separately with fake blobs).
"""

import asyncio
import io
import os
import subprocess
import sys
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from azure.core.exceptions import ServiceRequestError
from pydantic import ValidationError
from pydantic_ai.workspaces import (
    WorkspaceOutputLimitError,
    WorkspaceReadOnlyError,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite

from varsity.isolation import BoundaryViolation, SandboxSpec
from varsity.sandbox import (
    DEFAULT_MAILBOX_TTL,
    MAILBOX_MARGIN,
    BlobMailbox,
    BlobMailboxTransport,
    MailboxUrls,
    RemoteSandboxBackend,
    SandboxLaunchError,
    ShellAudit,
    build_sandbox_spec,
    launch_sandbox,
)
from varsity.sandbox_rpc import (
    MAX_MESSAGE_BYTES,
    MAX_OUTPUT_BYTES,
    PingRequest,
    PingResult,
    ReadBytesResult,
    RpcError,
    RpcRequest,
    RpcResponse,
    RunRequest,
    RunResult,
    WriteBytesRequest,
    decode_request,
    encode_request,
    encode_response,
)
from varsity.sandbox_worker import (
    FINGERPRINT_SCRIPT,
    MailboxServer,
    main as sandbox_worker_main,
    SandboxWorker,
    export_tree_archive,
    extract_tree_archive,
    git_config_has_credentials,
    is_archive_excluded_path,
    make_checkout_archive,
    remove_stray_env_files,
    shell_env,
    tree_fingerprint,
)

IMAGE = "example.azurecr.io/varsity-sandbox@sha256:" + "a" * 64
URLS = MailboxUrls(
    request="https://acct.blob.core.windows.net/m/r?sig=r",
    response="https://acct.blob.core.windows.net/m/w?sig=w",
    checkout="https://acct.blob.core.windows.net/m/c?sig=c",
)


class FakeTransport:
    """JSON round-trip into a real worker; no blob hop."""

    def __init__(self, worker: SandboxWorker) -> None:
        self._worker = worker

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        from varsity.sandbox_rpc import decode_response, encode_request

        decoded = decode_request(encode_request(request))
        response = await asyncio.to_thread(self._worker.handle, decoded)
        return decode_response(encode_response(response))


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[remote \"origin\"]\n\turl = https://github.com/x/y\n")
    (root / ".env").write_text("SECRET=1\n")
    return root


@pytest.fixture
def audits() -> list[ShellAudit]:
    return []


@pytest.fixture
def backend(checkout: Path, audits: list[ShellAudit]) -> RemoteSandboxBackend:
    worker = SandboxWorker(
        checkout,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/sandbox",
            "VARSITY_MAILBOX_REQUEST_URL": URLS.request,
            "GITHUB_TOKEN": "must-not-reach-shell",
        },
    )
    return RemoteSandboxBackend(
        FakeTransport(worker), execution_id="exec-1", audit=audits.append
    )


async def test_rpc_round_trip_file_ops(backend: RemoteSandboxBackend) -> None:
    assert await backend.working_dir() == "/workspace"
    assert await backend.read_bytes("/workspace/src/app.py") == b"print('hi')\n"
    await backend.write_bytes("/workspace/src/new.py", b"x = 1\n")
    assert await backend.read_bytes("/workspace/src/new.py") == b"x = 1\n"
    entry = await backend.stat("/workspace/src/app.py")
    assert entry.name == "app.py" and not entry.is_dir and entry.size == 12
    names = [e.name for e in await backend.list_dir("/workspace/src")]
    assert names == ["app.py", "new.py"]
    await backend.make_dir("/workspace/pkg/sub")
    await backend.write_bytes("/workspace/pkg/moved.py", b"print('hi')\n")
    assert await backend.exists("/workspace/pkg/moved.py")
    await backend.remove("/workspace/pkg/moved.py")
    assert not await backend.exists("/workspace/pkg/moved.py")
    assert await backend.realpath("/workspace/src/app.py") == "/workspace/src/app.py"
    with pytest.raises(FileNotFoundError):
        await backend.read_bytes("/workspace/nope.py")
    with pytest.raises(IsADirectoryError):
        await backend.read_bytes("/workspace/src")


async def test_path_escape_refused(backend: RemoteSandboxBackend, checkout: Path) -> None:
    for path in ("/etc/passwd", "/workspace/../etc/passwd", "/workspace/src/../../etc"):
        with pytest.raises(PermissionError):
            await backend.read_bytes(path)
    # Symlink out of the workspace is refused too.
    (checkout / "escape").symlink_to("/etc")
    with pytest.raises(PermissionError):
        await backend.read_bytes("/workspace/escape/passwd")
    with pytest.raises(PermissionError):
        await backend.write_bytes("/workspace/escape/pwned", b"x")


async def test_protected_paths_read_only(backend: RemoteSandboxBackend) -> None:
    for path in (
        "/workspace/.git/config",
        "/workspace/.env",
        "/workspace/secrets/key",
        "/workspace/.github/workflows/ci.yml",
        "/workspace/cert.pem",
    ):
        with pytest.raises(WorkspaceReadOnlyError):
            await backend.write_bytes(path, b"x")
        with pytest.raises(WorkspaceReadOnlyError):
            await backend.remove(path)
    # Reads still work; the checkout config is credential-free.
    assert b"github.com" in await backend.read_bytes("/workspace/.git/config")


async def test_shell_run_and_audit(
    backend: RemoteSandboxBackend, audits: list[ShellAudit]
) -> None:
    result = await backend.run([sys.executable, "-c", "print('ok')"])
    assert result.exit_code == 0 and result.stdout == "ok\n"
    result = await backend.run("echo shell && exit 3", shell=True)
    assert result.exit_code == 3 and "shell" in result.stdout
    result = await backend.run(["definitely-not-a-program-xyz"])
    assert result.exit_code == 127
    assert [a.exit_code for a in audits] == [0, 3, 127]
    assert audits[0].command.startswith(sys.executable)
    assert all(a.duration_ms >= 0 for a in audits)


async def test_shell_env_has_no_secrets_or_mailbox(backend: RemoteSandboxBackend) -> None:
    result = await backend.run("env", shell=True)
    assert "GITHUB_TOKEN" not in result.stdout
    assert "must-not-reach-shell" not in result.stdout
    assert "VARSITY_MAILBOX" not in result.stdout
    assert "sig=" not in result.stdout
    with pytest.raises(PermissionError):
        await backend.run("true", shell=True, env={"GITHUB_TOKEN": "x"})


async def test_shell_timeout_audited(
    backend: RemoteSandboxBackend, audits: list[ShellAudit]
) -> None:
    with pytest.raises(WorkspaceTimeoutError):
        await backend.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)
    assert audits[-1].exit_code is None


def test_shell_env_allowlist() -> None:
    env = shell_env(
        {
            "PATH": "/usr/bin",
            "VARSITY_MAILBOX_REQUEST_URL": URLS.request,
            "AZURE_CLIENT_SECRET": "x",
            "IDENTITY_ENDPOINT": "http://169.254.169.254",
        }
    )
    assert env == {"PATH": "/usr/bin"}


def test_checkout_archive_strips_credentials_and_secrets(
    checkout: Path, tmp_path: Path
) -> None:
    (checkout / ".git" / "config").write_text(
        '[remote "origin"]\n'
        "\turl = https://x-access-token:ghp_secret@github.com/x/y.git\n"
        '[http]\n\textraheader = AUTHORIZATION: basic abc\n'
    )
    (checkout / "secrets").mkdir()
    (checkout / "secrets" / "key.pem").write_text("key")
    archive = make_checkout_archive(checkout)
    dest = tmp_path / "delivered"
    extract_tree_archive(archive, dest)
    config = (dest / ".git" / "config").read_text()
    assert not git_config_has_credentials(config)
    assert "ghp_secret" not in config and "AUTHORIZATION" not in config
    assert not (dest / ".env").exists()
    assert not (dest / "secrets").exists()
    assert (dest / "src" / "app.py").exists()


def test_tree_fingerprint_measures_materialized_tree(
    checkout: Path, tmp_path: Path
) -> None:
    # The checkout fixture carries a tracked-style .env the archive
    # drops: candidate and materialized fingerprints must differ,
    # so the test gate can refuse proof it never measured (#9).
    dest = tmp_path / "delivered"
    extract_tree_archive(make_checkout_archive(checkout), dest)
    assert tree_fingerprint(checkout) != tree_fingerprint(dest)
    # The pipeline-supplied script measures the same fingerprint
    # inside the sandbox as tree_fingerprint does locally.
    measured = subprocess.run(
        [sys.executable, "-c", FINGERPRINT_SCRIPT],
        cwd=dest,
        capture_output=True,
        text=True,
        check=True,
    )
    assert measured.stdout.strip() == tree_fingerprint(dest)
    # Without the filtered file, archive delivery is exact:
    # .git/config sanitization does not move the fingerprint.
    (checkout / ".env").unlink()
    clean = tmp_path / "clean"
    extract_tree_archive(make_checkout_archive(checkout), clean)
    assert tree_fingerprint(checkout) == tree_fingerprint(clean)


def test_env_example_travels_but_other_env_files_do_not(
    checkout: Path, tmp_path: Path
) -> None:
    # Issue #75: this repo tracks a non-secret .env.example. It
    # must travel checkout -> sandbox -> export and be included
    # in the fingerprint on both sides, or the tested-tree gate
    # can never pass. Every other .env* name stays excluded.
    for path in [".env.example", "src/.env.example"]:
        assert not is_archive_excluded_path(path), path
    for path in [
        ".env",
        ".env.local",
        "src/.env.production",
        "secrets/.env.example",
        ".env.example/secret.txt",
        ".env.local/.env.example",
    ]:
        assert is_archive_excluded_path(path), path
    (checkout / ".env.example").write_text("KEY=placeholder\n")
    (checkout / "src" / ".env.example").write_text("OTHER=placeholder\n")
    (checkout / ".env.local").write_text("SECRET=<redacted>\n")
    (checkout / ".env").unlink()
    dest = tmp_path / "delivered"
    extract_tree_archive(make_checkout_archive(checkout), dest)
    assert (dest / ".env.example").read_text() == "KEY=placeholder\n"
    assert (dest / "src" / ".env.example").read_text() == "OTHER=placeholder\n"
    assert not (dest / ".env.local").exists()
    # The gate comparison itself: with no secret file in the
    # candidate, candidate == materialized despite .env.example.
    (checkout / ".env.local").unlink()
    assert tree_fingerprint(checkout) == tree_fingerprint(dest)
    # Stray cleanup keeps the template, removes planted secrets,
    # and leaves the fingerprint where the gate measured it.
    (dest / ".env").write_text("SECRET=<redacted>\n")
    (dest / ".env.local").write_text("SECRET=<redacted>\n")
    remove_stray_env_files(dest)
    assert (dest / ".env.example").exists()
    assert not (dest / ".env").exists()
    assert not (dest / ".env.local").exists()
    assert tree_fingerprint(checkout) == tree_fingerprint(dest)
    # Export carries it back (importer rejects changes/deletion);
    # a builder-planted .env still never travels back.
    (dest / ".env").write_text("SECRET=<redacted>\n")
    exported = tmp_path / "exported"
    extract_tree_archive(export_tree_archive(dest), exported)
    assert (exported / ".env.example").read_text() == "KEY=placeholder\n"
    assert not (exported / ".env").exists()


def test_extract_refuses_escaping_member(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = b"pwned"
        info = tarfile.TarInfo("../pwned")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="escapes"):
        extract_tree_archive(buffer.getvalue(), tmp_path / "dest")


async def test_export_tree_excludes_git_and_protected(
    backend: RemoteSandboxBackend, checkout: Path, tmp_path: Path
) -> None:
    await backend.write_bytes("/workspace/src/app.py", b"print('changed')\n")
    archive = await backend.export_tree()
    dest = tmp_path / "exported"
    extract_tree_archive(archive, dest)
    assert (dest / "src" / "app.py").read_text() == "print('changed')\n"
    assert not (dest / ".git").exists()
    assert not (dest / ".env").exists()


def test_build_sandbox_spec_validates() -> None:
    spec = build_sandbox_spec(
        image=IMAGE,
        admission_id="adm-1",
        env_source={"PATH": "/usr/bin", "HOME": "/home/sandbox"},
        urls=URLS,
    )
    assert spec.identity is None and spec.secrets == ()
    assert spec.command == ("python", "-m", "varsity.sandbox_worker")
    assert spec.env["VARSITY_MAILBOX_REQUEST_URL"] == URLS.request
    with pytest.raises(BoundaryViolation):
        build_sandbox_spec(
            image="example.azurecr.io/varsity-sandbox:latest",  # not digest-pinned
            admission_id="adm-1",
            env_source={},
            urls=URLS,
        )
    with pytest.raises(BoundaryViolation):
        build_sandbox_spec(
            image=IMAGE,
            admission_id="adm-1",
            env_source={"GITHUB_TOKEN": "x"},
            urls=URLS,
        )


class FakeBlob:
    def __init__(self, name: str = "blob") -> None:
        self.blob_name = name
        self.url = f"https://acct.blob.core.windows.net/mailbox/{name}"
        self.data: bytes | None = None
        self.deleted = False
        self.download_lengths: list[int | None] = []
        self.upload_failures = 0
        self.download_failures = 0
        self._download_length: int | None = None

    def upload_blob(self, data: bytes, *, overwrite: bool) -> None:
        if self.upload_failures:
            self.upload_failures -= 1
            raise ServiceRequestError("transient upload failure")
        self.data = data

    def download_blob(
        self, offset: int | None = None, length: int | None = None
    ) -> "FakeBlob":
        # Real SDK validation: length without offset raises
        # ValueError("Offset value must not be None if length is
        # set") -- the attempt 3/4/5 ping failure. The old fake
        # accepted length alone, so CI stayed green.
        if length is not None and offset is None:
            raise ValueError("Offset value must not be None if length is set")
        self.download_lengths.append(length)
        self._download_offset = offset or 0
        self._download_length = length
        if self.download_failures:
            self.download_failures -= 1
            raise ServiceRequestError("transient download failure")
        if self.data is None:
            from azure.core.exceptions import ResourceNotFoundError

            raise ResourceNotFoundError("missing")
        return self

    def readall(self) -> bytes:
        assert self.data is not None
        start = getattr(self, "_download_offset", 0)
        if self._download_length is None:
            return self.data[start:]
        return self.data[start : start + self._download_length]

    def delete_blob(self) -> None:
        self.deleted = True
        self.data = None


class FakeMailboxHttp:
    """Worker-side HTTP over the same fake blobs the pipeline writes."""

    def __init__(self, request: FakeBlob, response: FakeBlob) -> None:
        self._blobs = {URLS.request: request, URLS.response: response}

    def get(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        data = self._blobs[url].data
        if data is None or max_bytes is None:
            return data
        return data[: max_bytes + 1]

    def put(self, url: str, data: bytes) -> None:
        self._blobs[url].data = data


async def test_blob_mailbox_round_trip(checkout: Path) -> None:
    request_blob, response_blob = FakeBlob(), FakeBlob()
    worker = SandboxWorker(checkout, env={"PATH": "/usr/bin:/bin"})
    server = MailboxServer(
        worker, FakeMailboxHttp(request_blob, response_blob), URLS.request, URLS.response
    )
    transport = BlobMailboxTransport(request_blob, response_blob, poll_interval=0.01)
    backend = RemoteSandboxBackend(transport, execution_id="exec-2")

    async def serve() -> None:
        for _ in range(200):
            if server.serve_once():
                return
            await asyncio.sleep(0.01)

    task = asyncio.create_task(serve())
    assert await backend.read_bytes("/workspace/src/app.py") == b"print('hi')\n"
    await task
    # Same request id is not re-served.
    assert server.serve_once() is False


async def test_launch_refuses_invalid_spec_before_start(checkout: Path) -> None:
    mailbox = BlobMailbox(
        urls=URLS,
        transport=BlobMailboxTransport(FakeBlob(), FakeBlob()),
        blobs=[],
    )
    started: list[object] = []

    async def starter(spec: SandboxSpec) -> str:
        started.append(spec)
        return "exec-x"

    with pytest.raises(BoundaryViolation):
        await launch_sandbox(
            image="not-digest-pinned",
            admission_id="adm-1",
            env_source={},
            mailbox=mailbox,
            starter=starter,
        )
    assert started == []


async def test_launch_starts_and_waits_ready(checkout: Path) -> None:
    request_blob, response_blob = FakeBlob(), FakeBlob()
    worker = SandboxWorker(checkout, env={"PATH": "/usr/bin:/bin"})
    server = MailboxServer(
        worker, FakeMailboxHttp(request_blob, response_blob), URLS.request, URLS.response
    )
    mailbox = BlobMailbox(
        urls=URLS,
        transport=BlobMailboxTransport(request_blob, response_blob, poll_interval=0.01),
        blobs=[request_blob, response_blob],
    )
    specs: list[object] = []

    async def starter(spec: SandboxSpec) -> str:
        specs.append(spec)
        return "exec-9"

    async def serve() -> None:
        for _ in range(500):
            server.serve_once()
            await asyncio.sleep(0.01)

    task = asyncio.create_task(serve())
    try:
        launch = await launch_sandbox(
            image=IMAGE,
            admission_id="adm-1",
            env_source={"PATH": "/usr/bin"},
            mailbox=mailbox,
            starter=starter,
            ready_timeout=10.0,
        )
    finally:
        task.cancel()
    assert launch.execution_id == "exec-9"
    assert launch.backend.ref.id == "exec-9"
    assert len(specs) == 1


def test_backend_conforms_to_workspace_protocols(backend: RemoteSandboxBackend) -> None:
    from pydantic_ai.workspaces import (
        SupportsCommands,
        SupportsFilesystem,
        SupportsRealpath,
        SupportsRunInDirectory,
        )

    for protocol in (
            SupportsCommands,
        SupportsFilesystem,
        SupportsRealpath,
        SupportsRunInDirectory,
    ):
        assert isinstance(backend, protocol), protocol


async def test_protected_paths_through_symlinks_refused(
    backend: RemoteSandboxBackend, checkout: Path
) -> None:
    (checkout / "gitlink").symlink_to(".git", target_is_directory=True)
    (checkout / "envlink").symlink_to(".env")
    (checkout / "srclink").symlink_to("src", target_is_directory=True)
    original = (checkout / ".git" / "config").read_text()
    for operation in (
        backend.write_bytes("/workspace/gitlink/config", b"pwned"),
        backend.remove("/workspace/gitlink/config"),
        backend.make_dir("/workspace/gitlink/sub"),
        backend.write_bytes("/workspace/envlink", b"pwned"),
    ):
        with pytest.raises(WorkspaceReadOnlyError):
            await operation
    assert (checkout / ".git" / "config").read_text() == original
    await backend.write_bytes("/workspace/srclink/through.py", b"x = 1\n")
    assert (checkout / "src" / "through.py").exists()
    await backend.remove("/workspace/envlink")
    assert (checkout / ".env").exists() and not (checkout / "envlink").exists()


async def test_list_dir_symlink_children_are_lexical(
    backend: RemoteSandboxBackend, checkout: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside")
    (checkout / "outlink").symlink_to(outside, target_is_directory=True)
    (checkout / "dangling").symlink_to("missing")
    (checkout / "loop").symlink_to("loop")
    (checkout / "srclink").symlink_to("src", target_is_directory=True)
    entries = {entry.name: entry for entry in await backend.list_dir("/workspace")}
    assert entries["outlink"].path == "/workspace/outlink"
    assert entries["outlink"].is_dir
    assert not entries["dangling"].is_dir and not entries["loop"].is_dir
    assert entries["srclink"].is_dir
    assert all(str(tmp_path) not in entry.path for entry in entries.values())
    stat = await backend.stat("/workspace/srclink")
    assert stat.path == "/workspace/srclink" and stat.is_dir


async def test_list_dir_cap(
    backend: RemoteSandboxBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("varsity.sandbox_worker.MAX_LIST_ENTRIES", 2)
    with pytest.raises(WorkspaceOutputLimitError):
        await backend.list_dir("/workspace")


async def test_read_fifo_and_invalid_write_base64(
    backend: RemoteSandboxBackend, checkout: Path
) -> None:
    os.mkfifo(checkout / "fifo")
    with pytest.raises(WorkspaceUnavailableError):
        await backend.read_bytes("/workspace/fifo")
    worker = SandboxWorker(checkout, env={"PATH": "/usr/bin:/bin"})
    response = worker.handle(
        WriteBytesRequest(id="bad-b64", path="/workspace/new/file", data_b64="***")
    )
    assert response.error is not None and response.error.kind == "value"
    assert not (checkout / "new").exists()


def test_worker_spew_and_timeout_output_truncated(checkout: Path) -> None:
    worker = SandboxWorker(checkout, env={"PATH": "/usr/bin:/bin"})
    spew = worker.handle(
        RunRequest(
            id="spew",
            command=[
                sys.executable,
                "-c",
                "import sys,time; sys.stdout.write('x'*2000000); sys.stdout.flush(); time.sleep(30)",
            ],
            timeout=5.0,
        )
    )
    assert spew.error is not None and spew.error.kind == "output_limit"
    assert len(spew.error.stdout) <= MAX_OUTPUT_BYTES
    timed = worker.handle(
        RunRequest(
            id="timed",
            command=[
                sys.executable,
                "-c",
                "import sys,time; sys.stdout.write('y'*100000); sys.stdout.flush(); time.sleep(30)",
            ],
            timeout=0.2,
        )
    )
    assert timed.error is not None and timed.error.kind == "timeout"
    assert len(timed.error.stdout) == 100_000


class FlakyMailboxHttp:
    def __init__(self, request: bytes) -> None:
        self.request = request
        self.puts: list[bytes] = []
        self.get_failures = 0
        self.put_failures = 0

    def get(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        if self.get_failures:
            self.get_failures -= 1
            raise OSError("transient get")
        return self.request

    def put(self, url: str, data: bytes) -> None:
        if self.put_failures:
            self.put_failures -= 1
            raise OSError("transient put")
        self.puts.append(data)


def test_mailbox_server_bad_message_and_cached_response(checkout: Path) -> None:
    worker = SandboxWorker(checkout, env={"PATH": "/usr/bin:/bin"})
    http = FlakyMailboxHttp(b"not json")
    server = MailboxServer(worker, http, URLS.request, URLS.response)
    assert server.serve_once() is False

    http.request = encode_request(PingRequest(id="ping-1"))
    http.put_failures = 1
    with pytest.raises(OSError):
        server.serve_once()
    assert server.serve_once() is True
    assert server.serve_once() is False
    assert len(http.puts) == 1

    class HugeWorker:
        def handle(self, request: RpcRequest) -> RpcResponse:
            return RpcResponse(
                id=request.id,
                result=RunResult(
                    exit_code=0,
                    stdout="x" * (MAX_MESSAGE_BYTES + 1),
                    stderr="",
                    duration_ms=1,
                ),
            )

    http.request = encode_request(PingRequest(id="huge"))
    huge_server = MailboxServer(HugeWorker(), http, URLS.request, URLS.response)  # type: ignore[arg-type]
    assert huge_server.serve_once() is True
    from varsity.sandbox_rpc import decode_response

    response = decode_response(http.puts[-1])
    assert response.error is not None and response.error.kind == "output_limit"


def test_mailbox_server_serve_forever_retries_transient(checkout: Path) -> None:
    worker = SandboxWorker(checkout, env={"PATH": "/usr/bin:/bin"})
    http = FlakyMailboxHttp(encode_request(PingRequest(id="ping-2")))
    http.get_failures = 1
    delays: list[float] = []

    def sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 2:
            raise KeyboardInterrupt

    server = MailboxServer(worker, http, URLS.request, URLS.response)
    with pytest.raises(KeyboardInterrupt):
        server.serve_forever(sleep=sleep)
    assert delays[0] >= 0.5 and len(http.puts) == 1


async def test_blob_transport_bounded_and_transient() -> None:
    request_blob, response_blob = FakeBlob("request"), FakeBlob("response")
    response_blob.data = b"x" * (MAX_MESSAGE_BYTES + 1)
    transport = BlobMailboxTransport(request_blob, response_blob, poll_interval=0.01)
    with pytest.raises(WorkspaceUnavailableError, match="exceeds size"):
        await transport.call(PingRequest(id="oversized"), timeout=1.0)
    assert response_blob.download_lengths == [MAX_MESSAGE_BYTES + 1]

    request_blob.upload_failures = 1
    response_blob.download_failures = 1
    response_blob.data = encode_response(
        RpcResponse(id="ping-3", result=PingResult())
    )
    response = await transport.call(PingRequest(id="ping-3"), timeout=2.0)
    assert response.result is not None and response.result.op == "ping"

    response_blob.data = b"not json"
    with pytest.raises(WorkspaceUnavailableError, match="invalid"):
        await transport.call(PingRequest(id="bad"), timeout=1.0)


def test_rpc_response_exactly_one_outcome() -> None:
    with pytest.raises(ValidationError):
        RpcResponse(id="neither")
    with pytest.raises(ValidationError):
        RpcResponse(
            id="both",
            result=PingResult(),
            error=RpcError(kind="internal", message="boom"),
        )


async def test_backend_rejects_mismatched_or_invalid_response() -> None:
    class StaticTransport:
        def __init__(self, response: RpcResponse) -> None:
            self.response = response

        async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
            return self.response

    wrong_id = RemoteSandboxBackend(
        StaticTransport(RpcResponse(id="other", result=PingResult())),
        execution_id="exec",
    )
    with pytest.raises(WorkspaceUnavailableError, match="id mismatch"):
        await wrong_id.read_bytes("/workspace/src/app.py")
    # The backend mints request ids; echo the id but return wrong op.
    class WrongOpTransport:
        async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
            return RpcResponse(id=request.id, result=PingResult())

    wrong_op = RemoteSandboxBackend(WrongOpTransport(), execution_id="exec")
    with pytest.raises(WorkspaceUnavailableError, match="op mismatch"):
        await wrong_op.read_bytes("/workspace/src/app.py")

    class BadB64Transport:
        async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
            return RpcResponse(
                id=request.id, result=ReadBytesResult(data_b64="***")
            )

    bad_b64 = RemoteSandboxBackend(BadB64Transport(), execution_id="exec")
    with pytest.raises(WorkspaceUnavailableError, match="invalid base64"):
        await bad_b64.read_bytes("/workspace/src/app.py")


async def test_shell_audit_failure_modes_and_quoting(
    backend: RemoteSandboxBackend, audits: list[ShellAudit]
) -> None:
    with pytest.raises(PermissionError):
        await backend.run("true", shell=True, env={"GITHUB_TOKEN": "x"})
    assert audits[-1].exit_code is None
    await backend.run([sys.executable, "-c", "print('a b')"])
    assert "'print" in audits[-1].command and "a b" in audits[-1].command

    class DownTransport:
        async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
            raise WorkspaceUnavailableError("down")

    down = RemoteSandboxBackend(
        DownTransport(), execution_id="exec", audit=audits.append
    )
    with pytest.raises(WorkspaceUnavailableError):
        await down.run(["true"])
    assert audits[-1].exit_code is None


def test_checkout_archive_submodule_config_and_secret_files(
    checkout: Path, tmp_path: Path
) -> None:
    module_config = checkout / ".git" / "modules" / "sub" / "config"
    module_config.parent.mkdir(parents=True)
    module_config.write_text(
        '[remote "origin"]\n'
        "\turl = https://x-access-token:ghp_secret@github.com/x/sub.git\n"
        '[credential]\n\thelper = !f() { echo password=hunter2; }; f\n'
    )
    for name in (".npmrc", ".netrc", "id_rsa"):
        (checkout / name).write_text("secret")
    (checkout / "empty").mkdir()
    (checkout / "abslink").symlink_to("/etc")
    dest = tmp_path / "delivered"
    extract_tree_archive(make_checkout_archive(checkout), dest)
    config = (dest / ".git" / "modules" / "sub" / "config").read_text()
    assert not git_config_has_credentials(config)
    assert "ghp_secret" not in config and "hunter2" not in config
    for name in (".npmrc", ".netrc", "id_rsa", "abslink"):
        assert not (dest / name).exists()
    assert (dest / "empty").is_dir()


async def test_export_archive_secret_files_empty_and_absolute_symlink(
    backend: RemoteSandboxBackend, checkout: Path, tmp_path: Path
) -> None:
    (checkout / ".npmrc").write_text("secret")
    (checkout / "empty-export").mkdir()
    (checkout / "abslink").symlink_to("/etc")
    dest = tmp_path / "exported"
    extract_tree_archive(await backend.export_tree(), dest)
    assert not (dest / ".npmrc").exists()
    assert not (dest / "abslink").exists()
    assert (dest / "empty-export").is_dir()


async def test_blob_mailbox_create_sas_scoping_and_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from azure.storage.blob import UserDelegationKey

    class FakeService:
        account_name = "acct"

        def __init__(self) -> None:
            self.blobs: dict[str, FakeBlob] = {}
            self.key_window: tuple[datetime, datetime] | None = None

        def get_user_delegation_key(
            self, key_start_time: datetime, key_expiry_time: datetime
        ) -> UserDelegationKey:
            self.key_window = (key_start_time, key_expiry_time)
            return cast(UserDelegationKey, object())

        def get_blob_client(self, container: str, blob: str) -> FakeBlob:
            fake = FakeBlob(blob)
            self.blobs[blob] = fake
            return fake

    calls: list[dict[str, Any]] = []

    def fake_generate_blob_sas(*args: Any, **kwargs: Any) -> str:
        calls.append({"args": args, **kwargs})
        return f"sig-{args[2].rsplit('/', 1)[-1]}"

    monkeypatch.setattr("azure.storage.blob.generate_blob_sas", fake_generate_blob_sas)
    service = FakeService()
    deadline = datetime.now(UTC) + timedelta(minutes=59)
    mailbox = await BlobMailbox.create(
        service, "mailbox", b"archive", task_deadline=deadline
    )
    assert mailbox.urls.request.endswith("?sig-request")
    assert mailbox.urls.response.endswith("?sig-response")
    assert mailbox.urls.checkout.endswith("?sig-checkout")
    assert service.key_window is not None
    assert service.key_window[1] == deadline + MAILBOX_MARGIN
    assert {call["protocol"] for call in calls} == {"https"}
    assert {call["expiry"] for call in calls} == {deadline + MAILBOX_MARGIN}
    permissions = {
        call["args"][2].rsplit("/", 1)[-1]: call["permission"] for call in calls
    }
    assert permissions["request"].read and not permissions["request"].write
    assert permissions["response"].create and permissions["response"].write
    assert not permissions["response"].read
    assert permissions["checkout"].read and not permissions["checkout"].write
    checkout_blob = next(
        blob for name, blob in service.blobs.items() if name.endswith("/checkout")
    )
    assert checkout_blob.data == b"archive"

    calls.clear()
    before = datetime.now(UTC)
    await BlobMailbox.create(service, "mailbox", b"archive")
    after = datetime.now(UTC)
    assert before + DEFAULT_MAILBOX_TTL <= calls[0]["expiry"] <= after + DEFAULT_MAILBOX_TTL


async def test_launch_ready_failure_stops_and_deletes_mailbox() -> None:
    request_blob, response_blob = FakeBlob("request"), FakeBlob("response")
    mailbox = BlobMailbox(
        urls=URLS,
        transport=BlobMailboxTransport(request_blob, response_blob, poll_interval=0.01),
        blobs=[request_blob, response_blob],
    )
    stopped: list[str] = []

    async def starter(spec: SandboxSpec) -> str:
        return "exec-orphan"

    async def stopper(execution_id: str) -> None:
        stopped.append(execution_id)

    with pytest.raises(SandboxLaunchError) as raised:
        await launch_sandbox(
            image=IMAGE,
            admission_id="adm-1",
            env_source={"PATH": "/usr/bin"},
            mailbox=mailbox,
            starter=starter,
            stopper=stopper,
            ready_timeout=0.01,
        )
    assert raised.value.execution_id == "exec-orphan"
    assert "did not become ready" in str(raised.value)
    assert "WorkspaceUnavailableError" in str(raised.value)
    assert stopped == ["exec-orphan"]
    assert request_blob.deleted and response_blob.deleted


class FlakyPingTransport:
    """Raises non-WorkspaceUnavailableError ping failures, then serves.

    Live shape Dec 15, 2026: SDK deserialization errors are ValueError,
    not AzureError/WorkspaceUnavailableError, and escaped wait_ready
    ~2s after ARM start instead of retrying to the ready deadline.
    """

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def call(self, request: RpcRequest, *, timeout: float) -> RpcResponse:
        self.calls += 1
        if self.calls <= self.failures:
            raise ValueError(
                "bad blob https://acct.blob.core.windows.net/m/w"
                "?sig=supersecretsignaturevalue&se=2026-12-15"
            )
        return RpcResponse(id=request.id, result=PingResult())


async def test_launch_retries_non_unavailable_ping_failures() -> None:
    transport = FlakyPingTransport(failures=2)
    mailbox = BlobMailbox(urls=URLS, transport=transport, blobs=[])

    async def starter(spec: SandboxSpec) -> str:
        return "exec-flaky"

    launch = await launch_sandbox(
        image=IMAGE,
        admission_id="adm-1",
        env_source={"PATH": "/usr/bin"},
        mailbox=mailbox,
        starter=starter,
        ready_timeout=10.0,
    )
    assert launch.execution_id == "exec-flaky"
    assert transport.calls == 3


async def test_launch_persistent_ping_failure_records_redacted_cause() -> None:
    transport = FlakyPingTransport(failures=10**9)
    mailbox = BlobMailbox(urls=URLS, transport=transport, blobs=[])

    async def starter(spec: SandboxSpec) -> str:
        return "exec-dead"

    with pytest.raises(SandboxLaunchError) as raised:
        await launch_sandbox(
            image=IMAGE,
            admission_id="adm-1",
            env_source={"PATH": "/usr/bin"},
            mailbox=mailbox,
            starter=starter,
            ready_timeout=0.05,
        )
    message = str(raised.value)
    assert "ValueError" in message
    assert "supersecretsignaturevalue" not in message
    assert "sig=[redacted]" in message


def test_sandbox_worker_refuses_secret_env_before_serving() -> None:
    with pytest.raises(SystemExit, match="GITHUB_TOKEN"):
        sandbox_worker_main({"GITHUB_TOKEN": "secret"})



class TestRemoteSandboxBackendConformance(WorkspaceBackendSuite):
    @pytest.fixture
    def backend(
        self, checkout: Path, audits: list[ShellAudit]
    ) -> RemoteSandboxBackend:
        worker = SandboxWorker(
            checkout,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": "/home/sandbox",
                "VARSITY_MAILBOX_REQUEST_URL": URLS.request,
                "GITHUB_TOKEN": "must-not-reach-shell",
            },
        )
        return RemoteSandboxBackend(
            FakeTransport(worker), execution_id="exec-conformance", audit=audits.append
        )

    @pytest.fixture
    def can_detect_exit_with_inherited_output_pipes(self) -> bool:
        # _collect_output joins pipe-drain threads, so a background
        # child holding stdout/stderr delays run completion.
        return False

    # Deliberate deviations from the generic backend contract. These
    # overrides assert the sandbox boundary as designed; they are not
    # conformance passes and must not be read as ones.

    async def test_env_is_added(self, backend: RemoteSandboxBackend) -> None:  # type: ignore[override]
        # Per-call env is allowlist-only (isolation boundary): an
        # allowlisted name is added, anything else is refused.
        result = await backend.run(
            ["sh", "-c", 'printf %s "$LANG"'], env={"LANG": "C.UTF-8"}
        )
        assert result.stdout == "C.UTF-8"
        with pytest.raises(PermissionError):
            await backend.run(
                ["sh", "-c", 'printf %s "$CONFORMANCE"'],
                env={"CONFORMANCE": "value"},
            )

    async def test_working_dir_is_canonical(  # type: ignore[override]
        self, backend: RemoteSandboxBackend
    ) -> None:
        # File paths are virtual (/workspace/...); the shell starts in
        # the real checkout directory, whose path is not the virtual
        # root. Relative paths are the shared namespace.
        assert await backend.working_dir() == "/workspace"
        result = await backend.run(["sh", "-c", "pwd -P"])
        assert result.stdout.strip() != "/workspace"
        assert result.stdout.strip().endswith("/checkout")

    async def test_run_starts_in_cwd(  # type: ignore[override]
        self, backend: RemoteSandboxBackend
    ) -> None:
        await backend.make_dir("/workspace/conformance-cwd")
        result = await backend.run_in_directory(
            ["sh", "-c", "pwd -P"], cwd="/workspace/conformance-cwd"
        )
        assert result.stdout.strip().endswith("/checkout/conformance-cwd")

    async def test_commands_and_files_share_one_environment(  # type: ignore[override]
        self, backend: RemoteSandboxBackend
    ) -> None:
        await backend.write_bytes("/workspace/shared.txt", b"in\n")
        result = await backend.run(
            "IFS= read -r value < shared.txt && [ \"$value\" = in ] "
            "&& printf 'out\\n' > shared.txt",
            shell=True,
        )
        assert result.exit_code == 0
        assert await backend.read_bytes("/workspace/shared.txt") == b"out\n"

    async def test_cancellation_stops_foreground_work(  # type: ignore[override]
        self, backend: RemoteSandboxBackend, has_real_posix_shell: bool
    ) -> None:
        pytest.skip(
            "mailbox RPC has no cancel channel; cancelling abandons "
            "polling while the worker command runs to its timeout"
        )

    async def test_permission_denied_uses_builtin_error(  # type: ignore[override]
        self, backend: RemoteSandboxBackend
    ) -> None:
        # Upstream chmods the backend path through the shell; file
        # paths here are virtual (/workspace/...) and do not exist on
        # the worker filesystem. Relative paths are the shared
        # namespace, so chmod relative, then assert the same contract:
        # reading an unreadable file raises builtin PermissionError.
        if os.geteuid() == 0:
            pytest.skip("root bypasses filesystem permissions")
        await backend.write_bytes("/workspace/unreadable", b"data")
        result = await backend.run(["chmod", "000", "unreadable"])
        assert result.exit_code == 0
        try:
            with pytest.raises(PermissionError):
                await backend.read_bytes("/workspace/unreadable")
        finally:
            await backend.run(["chmod", "644", "unreadable"])
