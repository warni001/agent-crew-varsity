"""Image/workflow guards for issues #74 and #84.

The real proof is the images workflow running the built images;
these static checks exist because both regressions are silent:
a runtime image without /workspace only fails in production,
and a docker run without -i exits 0 having run nothing, so CI
alone cannot catch its own smoke being disarmed.
"""

from pathlib import Path

from varsity.agents import PONYTAIL_PATH, PONYTAIL_REVIEW_PATH

ROOT = Path(__file__).resolve().parents[1]


def test_runtime_image_creates_writable_workspace() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    runtime = dockerfile.split("FROM base AS runtime", 1)[1].split(
        "FROM base AS sandbox", 1
    )[0]
    sandbox = dockerfile.split("FROM base AS sandbox", 1)[1]
    # Created and chowned before dropping to the varsity user in
    # both final targets; sandbox no longer inherits from runtime.
    for target in (runtime, sandbox):
        assert "mkdir -p /workspace" in target
        assert "chown -R varsity:varsity /app /home/varsity /workspace" in target
        assert target.index("mkdir -p /workspace") < target.index("USER varsity")
        # Both ponytail files load verbatim at runtime; a missing
        # copy only fails when a role is constructed in production.
        assert "ponytail.md ponytail-review.md" in target


def test_dockerfile_layers_stable_first_code_last() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    # Dependency venvs key only on the manifests: no code copy may
    # appear before the deps syncs, or every code change busts
    # the package layers.
    deps = dockerfile.split("FROM base AS deps", 1)[1].split(
        "FROM base AS runtime", 1
    )[0]
    assert "COPY varsity" not in deps
    assert "uv sync --frozen --no-dev --no-install-project" in deps
    assert "uv sync --frozen --no-install-project" in deps
    # Sandbox apt layer sits above the code copy, not below it.
    sandbox = dockerfile.split("FROM base AS sandbox", 1)[1]
    assert sandbox.index("apt-get install") < sandbox.index("COPY --chown")


def test_runtime_smoke_attaches_stdin_and_probes_workspace() -> None:
    images = (ROOT / ".github" / "workflows" / "images.yml").read_text()
    # -i attaches the heredoc; without it python reads EOF and
    # the smoke passes having executed no assertions (issue #84).
    assert "docker run --rm -i varsity-runtime:ci python -" in images
    assert "docker run --rm varsity-runtime:ci python -" not in images
    # The smoke proves /workspace varsity-owned and the production
    # wipe succeeding as varsity (issue #74), not just writable.
    assert 'pwd.getpwuid(os.getuid()).pw_name == "varsity"' in images
    assert 'os.stat("/workspace").st_uid' in images
    assert "wipe_and_verify([Path(\"/workspace\")])" in images
    # Success markers are asserted by the workflow, not merely
    # printed: a smoke that never ran (or died mid-script) cannot
    # pass on exit 0 alone.
    assert "echo sandbox-builder-smoke-ok" in images
    assert "grep -qx sandbox-builder-smoke-ok" in images
    assert "grep -qx 'runtime role smoke ok'" in images
    assert images.count("set -o pipefail") >= 2


def test_runtime_image_copies_runtime_loaded_repo_files() -> None:
    # Reviewer construction reads ponytail-review.md at runtime;
    # PR #123 added the file but not the COPY, so the deployed
    # image crashed with FileNotFoundError and stalled issue #126.
    # Every repo file agents.py loads by path must be COPYed into
    # the runtime image, or this fails in CI instead of production.
    dockerfile = (ROOT / "Dockerfile").read_text()
    runtime = dockerfile.split("FROM base AS runtime", 1)[1].split(
        "FROM runtime AS sandbox", 1
    )[0]
    copy_lines = [
        line for line in runtime.splitlines() if line.startswith("COPY ")
    ]
    for path in (PONYTAIL_PATH, PONYTAIL_REVIEW_PATH):
        assert any(path.name in line for line in copy_lines), path.name


def test_sandbox_smoke_uses_baked_venv_no_download() -> None:
    images = (ROOT / ".github" / "workflows" / "images.yml").read_text()
    smoke = images.split("Sandbox image builder smoke", 1)[1].split(
        "Runtime image role smoke", 1
    )[0]
    # uv sync in /workspace downloads into a fresh venv and proves
    # nothing about the shipped /app/.venv; --no-sync --project
    # /app runs the baked env, so a dep missing from the image
    # fails import/collection instead of being fetched.
    assert "uv sync" not in smoke.replace("# uv sync here", "")
    assert smoke.count("uv run --no-sync --project /app") == 2
    assert "UV_OFFLINE=1" in smoke


def test_rust_sandbox_target_and_conditional_app() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    rust = dockerfile.split("FROM sandbox AS sandbox-rust", 1)[1]
    # Toolchain + clippy present, boundary user restored.
    assert "--component clippy" in rust
    assert rust.rstrip().endswith("USER varsity")
    bicep = (ROOT / "infra" / "main.bicep").read_text()
    # Rust app absent until owner flips the switch: creating a
    # billed app is never a merge side effect.
    assert "param deployRustSandbox bool = false" in bicep
    assert "if (deployRustSandbox)" in bicep
    assert "sandbox-rust-app" in bicep
    images = (ROOT / ".github" / "workflows" / "images.yml").read_text()
    assert "sandbox-rust" in images
    assert "rust-sandbox-smoke-ok" in images
