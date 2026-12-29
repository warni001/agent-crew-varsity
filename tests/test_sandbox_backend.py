"""Sandbox remote backend: fakes only, no live Azure/GitHub/model.

The fake transport serializes through the real RPC models into a
real SandboxWorker over a temp checkout, so round-trip, path
scoping, protected paths, and audit are exercised end to end minus
the HTTP hop (covered in test_sandbox_http.py).
"""

import asyncio
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from pydantic_ai.workspaces import (
    WorkspaceOutputLimitError,
    WorkspaceReadOnlyError,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite

from varsity.sandbox import RemoteSandboxBackend, ShellAudit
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


async def test_shell_env_has_no_secrets(backend: RemoteSandboxBackend) -> None:
    result = await backend.run("env", shell=True)
    assert "GITHUB_TOKEN" not in result.stdout
    assert "must-not-reach-shell" not in result.stdout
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


async def test_wait_ready_retries_non_unavailable_ping_failures() -> None:
    transport = FlakyPingTransport(failures=2)
    backend = RemoteSandboxBackend(transport, execution_id="exec-flaky")
    await backend.wait_ready(timeout=10.0)
    assert transport.calls == 3


async def test_wait_ready_persistent_ping_failure_records_redacted_cause() -> None:
    transport = FlakyPingTransport(failures=10**9)
    backend = RemoteSandboxBackend(transport, execution_id="exec-dead")
    with pytest.raises(WorkspaceUnavailableError) as raised:
        await backend.wait_ready(timeout=0.05)
    message = str(raised.value)
    assert "ValueError" in message
    assert "supersecretsignaturevalue" not in message
    assert "sig=[redacted]" in message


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
            "HTTP RPC has no cancel channel; cancelling abandons "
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
