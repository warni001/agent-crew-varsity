"""Sandbox remote backend: fakes only, no live Azure/GitHub/model.

The fake transport serializes through the real RPC models into a
real SandboxWorker over a temp checkout, so round-trip, path
scoping, protected paths, and audit are exercised end to end minus
the blob hop (covered separately with fake blobs).
"""

import asyncio
import tarfile
import io
from pathlib import Path

import pytest
from pydantic_ai.workspaces import (
    WorkspaceReadOnlyError,
    WorkspaceTimeoutError,
)

from varsity.isolation import BoundaryViolation, SandboxSpec
from varsity.sandbox import (
    BlobMailbox,
    BlobMailboxTransport,
    MailboxUrls,
    RemoteSandboxBackend,
    ShellAudit,
    build_sandbox_spec,
    launch_sandbox,
)
from varsity.sandbox_rpc import RpcRequest, RpcResponse, decode_request, encode_response
from varsity.sandbox_worker import (
    MailboxServer,
    SandboxWorker,
    extract_tree_archive,
    git_config_has_credentials,
    make_checkout_archive,
    shell_env,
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
    await backend.copy("/workspace/src/app.py", "/workspace/pkg/app.py")
    await backend.move("/workspace/pkg/app.py", "/workspace/pkg/moved.py")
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
    for path in ("/workspace/.git/config", "/workspace/.env", "/workspace/secrets/key"):
        with pytest.raises(WorkspaceReadOnlyError):
            await backend.write_bytes(path, b"x")
        with pytest.raises(WorkspaceReadOnlyError):
            await backend.remove(path)
    # Reads still work; the checkout config is credential-free.
    assert b"github.com" in await backend.read_bytes("/workspace/.git/config")


async def test_shell_run_and_audit(
    backend: RemoteSandboxBackend, audits: list[ShellAudit]
) -> None:
    result = await backend.run(["python3", "-c", "print('ok')"])
    assert result.exit_code == 0 and result.stdout == "ok\n"
    result = await backend.run("echo shell && exit 3", shell=True)
    assert result.exit_code == 3 and "shell" in result.stdout
    result = await backend.run(["definitely-not-a-program-xyz"])
    assert result.exit_code == 127
    assert [a.exit_code for a in audits] == [0, 3, 127]
    assert audits[0].command.startswith("python3")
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
        await backend.run(["python3", "-c", "import time; time.sleep(30)"], timeout=0.2)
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
    def __init__(self) -> None:
        self.data: bytes | None = None
        self.deleted = False

    def upload_blob(self, data: bytes, *, overwrite: bool) -> None:
        self.data = data

    def download_blob(self) -> "FakeBlob":
        if self.data is None:
            from azure.core.exceptions import ResourceNotFoundError

            raise ResourceNotFoundError("missing")
        return self

    def readall(self) -> bytes:
        assert self.data is not None
        return self.data

    def delete_blob(self) -> None:
        self.deleted = True
        self.data = None


class FakeMailboxHttp:
    """Worker-side HTTP over the same fake blobs the pipeline writes."""

    def __init__(self, request: FakeBlob, response: FakeBlob) -> None:
        self._blobs = {URLS.request: request, URLS.response: response}

    def get(self, url: str) -> bytes | None:
        return self._blobs[url].data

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
        SupportsCopy,
        SupportsFilesystem,
        SupportsMove,
        SupportsRealpath,
        SupportsRunInDirectory,
        WorkspaceBackend,
    )

    for protocol in (
        WorkspaceBackend,
        SupportsCommands,
        SupportsFilesystem,
        SupportsRealpath,
        SupportsMove,
        SupportsCopy,
        SupportsRunInDirectory,
    ):
        assert isinstance(backend, protocol), protocol
