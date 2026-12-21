# Agent Crew Varsity images — one codebase, two published targets.
#
#   runtime  crew image: receiver + task share it; the bicep
#            template picks the role argv explicitly
#            (python -m varsity.receiver / varsity.task).
#   sandbox  runtime plus this repo's locked dev toolchain
#            (pytest/mypy) for the builder shell and test gate.
#            The sandbox job gets NO identity and NO secrets
#            (spike #3); this image contains code and tools only,
#            no credentials.
#
# Published to GHCR by .github/workflows/images.yml on push to
# main, tagged by commit SHA only (never :latest — an unchanged
# image string mints no new Container Apps revision). Packages
# must be public: no registry credentials are wired in bicep.
#
# uv is pinned to the version that generated uv.lock locally;
# dependencies install frozen from the lockfile. Runtime excludes
# the dev group; sandbox includes it for builder/test tooling.

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/home/varsity \
    PATH="/app/.venv/bin:$PATH"

# git: the task pipeline clones/pushes; the builder needs it too.
# ca-certificates: outbound TLS to GitHub/Azure.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system varsity \
    && useradd --system --gid varsity --home-dir /home/varsity --create-home varsity

WORKDIR /app

FROM base AS runtime

COPY --chown=varsity:varsity pyproject.toml uv.lock README.md ponytail.md ponytail-review.md ./
COPY --chown=varsity:varsity varsity ./varsity

# /workspace must exist varsity-owned in the runtime image: the
# task app wipe_and_verify(/workspace) before claiming an
# admission, and non-root cannot create it under / (issue #74).
# The sandbox target inherits it from runtime.
RUN pip install uv==0.13.7 \
    && uv sync --frozen --no-dev \
    && mkdir -p /workspace \
    && chown -R varsity:varsity /app /home/varsity /workspace

USER varsity

# No default CMD that looks alive: an unconfigured crew image
# refuses. Bicep always sets the role argv explicitly.
CMD ["python", "-m", "varsity.task"]

FROM runtime AS sandbox

# Builder shell tools, proven set from agent-crew's Dockerfile
# (curl/file/findutils/diffutils/nodejs/npm/gh) plus ripgrep/jq/
# openssh-client/unzip for general shell work. The shell is
# unrestricted inside the sandbox (varsity/sandbox_worker.py), so
# a missing binary is a builder stall, not a policy decision --
# issue #33 attempt 6 died on exactly that class. gh comes from
# its official apt repository, as in agent-crew. No compiler:
# uv sync installs wheels; add build-essential when a target
# repo actually needs an sdist build.
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      curl file findutils diffutils nodejs npm \
      ripgrep jq openssh-client unzip \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      | tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*
USER varsity

# shortcut: toolchain is this repo's locked dev group plus the
# shell tools above; arbitrary target repos may need tools not
# in this image, upgrade when the pipeline supports per-repo
# toolchain images or pinned installs. The pipeline test gate
# defaults to `uv run pytest -q`, so pytest/mypy must be present
# rather than merely claimed. Mypy cache baked: cold mypy on
# 0.5 CPU outlives the smoke replica timeout (canary Dec 15).
RUN uv sync --frozen \
    && .venv/bin/mypy --strict varsity \
    && chown -R varsity:varsity /app /home/varsity

# Image default is the boundary shell, not the backend module:
# secret-looking env is refused before any worker code runs. The
# job template defaults to `false`; production executions use an
# explicit command override validated by
# varsity.isolation.validate_sandbox_spec.
CMD ["varsity-sandbox"]
