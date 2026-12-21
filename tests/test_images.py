"""Image/workflow guards for issues #74 and #84.

The real proof is the images workflow running the built images;
these static checks exist because both regressions are silent:
a runtime image without /workspace only fails in production,
and a docker run without -i exits 0 having run nothing, so CI
alone cannot catch its own smoke being disarmed.
"""

from pathlib import Path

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
