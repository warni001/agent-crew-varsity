"""Spike #3 evidence (FEATURE-MAP.md section 5): builder isolation.

The first three tests assert that the leak EXISTS under
Coder/LocalWorkspace in-process execution. They are the spike's
negative result, pinned: if a future harness version confines the
shell, these fail and the verdict gets revisited instead of silently
staying "proven". The rest pin the boundary the pipeline enforces
for the separate sandbox job (varsity/isolation.py).

Offline only: tmp dirs, a loopback listener, no live calls.
"""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic_ai.workspaces import Workspace
from pydantic_ai.workspaces.local import LocalWorkspaceBackend

from varsity.isolation import (
    BoundaryViolation,
    SandboxSpec,
    builder_env,
    validate_sandbox_spec,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="LocalWorkspaceBackend is POSIX; /proc is Linux")


def local_workspace(tmp_path: Path) -> Workspace:
    work = tmp_path / "workspace"
    work.mkdir()
    return Workspace(LocalWorkspaceBackend(work))


async def test_shell_reads_absolute_path_outside_workspace(tmp_path: Path) -> None:
    pipeline = tmp_path / "pipeline"
    pipeline.mkdir()
    (pipeline / "token.txt").write_text("pipeline-secret")
    result = await local_workspace(tmp_path).run(f"cat {pipeline}/token.txt", shell=True)
    assert result.exit_code == 0
    assert result.stdout.strip() == "pipeline-secret"


def test_env_scrubbing_defeated_by_parent_proc_environ(tmp_path: Path) -> None:
    # Production shape: the pipeline process starts with the token in
    # its env (Container Apps secretRef). The builder shell does NOT
    # inherit it (LocalWorkspace passes only PATH/HOME/locale), but
    # same uid + /proc/$PPID/environ hands it over anyway.
    pipeline = tmp_path / "pipeline.py"
    pipeline.write_text(
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from pydantic_ai.workspaces import Workspace\n"
        "from pydantic_ai.workspaces.local import LocalWorkspaceBackend\n"
        "async def main():\n"
        "    ws = Workspace(LocalWorkspaceBackend(Path(sys.argv[1])))\n"
        "    r = await ws.run(\"tr '\\\\0' '\\\\n' < /proc/$PPID/environ\", shell=True)\n"
        "    print(r.stdout)\n"
        "asyncio.run(main())\n"
    )
    work = tmp_path / "workspace"
    work.mkdir()
    proc = subprocess.run(
        [sys.executable, str(pipeline), str(work)],
        env={**os.environ, "GITHUB_TOKEN": "canary-token-value"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "GITHUB_TOKEN=canary-token-value" in proc.stdout


async def test_shell_reaches_pipeline_loopback(tmp_path: Path) -> None:
    # Shared network namespace: whatever the pipeline can reach on
    # loopback/link-local -- including a managed-identity endpoint --
    # the builder shell can reach too. Env scrubbing removes the
    # pointer, not the route.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(10)
    port = listener.getsockname()[1]
    try:
        result = await local_workspace(tmp_path).run(
            f"python3 -c \"import socket; s=socket.create_connection(('127.0.0.1',{port}));"
            " s.sendall(b'builder-was-here')\"",
            shell=True,
        )
        assert result.exit_code == 0, result.stderr
        conn, _ = listener.accept()
        with conn:
            assert conn.recv(64) == b"builder-was-here"
    finally:
        listener.close()


PINNED = "ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:" + "a" * 64


def clean_spec(
    *,
    image: str = PINNED,
    command: tuple[str, ...] = ("varsity-sandbox-worker",),
    env: dict[str, str] | None = None,
    identity: str | None = None,
    secrets: tuple[str, ...] = (),
) -> SandboxSpec:
    return SandboxSpec(
        image=image,
        command=command,
        env={"PATH": "/usr/bin", "VARSITY_ADMISSION_ID": "issue-1"} if env is None else env,
        identity=identity,
        secrets=secrets,
    )


def test_clean_sandbox_spec_passes() -> None:
    validate_sandbox_spec(clean_spec())


@pytest.mark.parametrize(
    "spec",
    [
        clean_spec(identity="id-varsity-task"),
        clean_spec(secrets=("githubtoken",)),
        clean_spec(image="ghcr.io/warni001/agent-crew-varsity-sandbox:latest"),
        # Commit-SHA tag form (the old deploy output, issue #5).
        clean_spec(
            image="ghcr.io/warni001/agent-crew-varsity-sandbox:" + "b" * 40
        ),
        clean_spec(image="ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:abc"),
        clean_spec(
            image="ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:" + "g" * 64
        ),
        clean_spec(image=PINNED + "-trailing"),
        clean_spec(command=()),
        clean_spec(env={"GITHUB_TOKEN": "x"}),
        clean_spec(env={"AZURE_CLIENT_ID": "x"}),
        clean_spec(env={"GIT_SSH_COMMAND": "x"}),
    ],
)
def test_sandbox_spec_refuses_pipeline_authority(spec: SandboxSpec) -> None:
    with pytest.raises(BoundaryViolation):
        validate_sandbox_spec(spec)


def test_builder_env_allowlist_only() -> None:
    env = builder_env({"PATH": "/usr/bin", "HOME": "/home/builder", "EDITOR": "vi"})
    assert env == {"PATH": "/usr/bin", "HOME": "/home/builder"}


@pytest.mark.parametrize(
    "name", ["GITHUB_TOKEN", "AZURE_CLIENT_SECRET", "OPENAI_API_KEY"]
)
def test_builder_env_fails_loud_on_secret_names(name: str) -> None:
    with pytest.raises(BoundaryViolation):
        builder_env({name: "x"})


def test_builder_env_drops_base_image_names() -> None:
    # python:3.12-slim bakes these into every container's environ;
    # GPG_KEY (public release fingerprint) tripped the KEY marker in
    # the worker guard and killed issue #33 attempt 4 (Dec 15, 2026).
    # Dropped, never passed -- and exact names only, so an injected
    # lookalike still fails loud below.
    env = builder_env(
        {
            "PATH": "/usr/bin",
            "LANG": "C.UTF-8",
            "GPG_KEY": "7169605F62C751356D05476A8D725A4C5E5C31F5",
            "PYTHON_VERSION": "3.12.12",
            "PYTHON_SHA256": "x",
            "CONTAINER_APP_NAME": "ca-varsity-sandbox",
            "HOSTNAME": "sandbox-abc",
        }
    )
    assert env == {"PATH": "/usr/bin", "LANG": "C.UTF-8"}
    for name in ("GPG_TOKEN", "MY_GPG_KEY", "API_KEY"):
        with pytest.raises(BoundaryViolation):
            builder_env({name: "x"})


def test_builder_env_drops_unmarked_non_allowlisted_names() -> None:
    # The marker list only decides loud-vs-quiet; the allowlist is
    # the boundary, so an unmarked authority pointer still never
    # reaches the builder.
    assert builder_env({"IDENTITY_HEADER": "x", "IDENTITY_ENDPOINT": "y"}) == {}


def test_builder_env_drops_session_public_key() -> None:
    # Sandbox app verifies session signatures with this public key;
    # the KEY marker crash-looped it before serving (Dec 16, 2026
    # canary ReadTimeout). Dropped, never passed; private counterpart
    # and lookalikes still fail loud.
    env = builder_env({"PATH": "/usr/bin", "VARSITY_SESSION_PUBLIC_KEY": "-----BEGIN PUBLIC KEY-----"})
    assert env == {"PATH": "/usr/bin"}
    for name in ("VARSITY_SESSION_SIGNING_KEY", "MY_SESSION_PUBLIC_KEY"):
        with pytest.raises(BoundaryViolation):
            builder_env({name: "x"})
