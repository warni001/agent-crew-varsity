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
        "FROM runtime AS sandbox", 1
    )[0]
    # Created and chowned before dropping to the varsity user;
    # the sandbox target inherits it from runtime.
    assert "mkdir -p /workspace" in runtime
    assert "chown -R varsity:varsity /app /home/varsity /workspace" in runtime
    assert runtime.index("mkdir -p /workspace") < runtime.index("USER varsity")


def test_runtime_smoke_attaches_stdin_and_probes_workspace() -> None:
    images = (ROOT / ".github" / "workflows" / "images.yml").read_text()
    # -i attaches the heredoc; without it python reads EOF and
    # the smoke passes having executed no assertions (issue #84).
    assert "docker run --rm -i varsity-runtime:ci python -" in images
    assert "docker run --rm varsity-runtime:ci python -" not in images
    # The smoke proves /workspace writable as varsity (issue #74).
    assert "/workspace/.smoke-write" in images
