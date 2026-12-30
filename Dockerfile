# Agent Crew Varsity images — one codebase, three published targets.
#
#   runtime       crew image: receiver + task share it; the bicep
#                 template picks the role argv explicitly
#                 (python -m varsity.receiver / varsity.task).
#   sandbox       runtime plus this repo's locked dev toolchain
#                 (pytest/mypy) for the builder shell and test gate.
#                 The sandbox job gets NO identity and NO secrets
#                 (spike #3); this image contains code and tools
#                 only, no credentials.
#   sandbox-rust  sandbox plus the Rust toolchain, for repos whose
#                 test gate is cargo.
#
# Published to GHCR by .github/workflows/images.yml on push to
# main, tagged by commit SHA only (never :latest — an unchanged
# image string mints no new Container Apps revision). Packages
# must be public: no registry credentials are wired in bicep.
#
# uv is pinned to the version that generated uv.lock locally;
# dependencies install frozen from the lockfile. Runtime excludes
# the dev group; sandbox includes it for builder/test tooling.
#
# Layer order (owner rule, Dec 25 2026): layer dependencies so
# whatever is most likely to change stays as close to the final
# layer as possible. Ranked by change frequency, most volatile
# last: base image < apt/toolchain < lockfile deps < config/docs
# < source code. Every expensive layer below is keyed only on
# inputs at its own rank or stabler:
#   base          apt git/ca-certificates, user, uv pin
#   deps          pyproject.toml + uv.lock (runtime venv)
#   dev-deps      pyproject.toml + uv.lock (dev venv)
#   sandbox-tools apt shell tools + dev venv + manifests
#   rust-tools    apt compiler + rustup/clippy/rustfmt + warm build
#   final targets source COPY, then project install (+ sandbox
#                 mypy cache bake), then ponytail docs COPY
# A code-only change reuses every apt, toolchain, and package
# layer in all three targets; only the project install (and the
# mypy bake, which is keyed on the code by construction) re-runs.
# sandbox-rust must never build FROM sandbox: that put the whole
# rustup layer downstream of the code COPY and reinstalled the
# toolchain on every code change (~2m34s measured, PR #180).
# Final-stage installs run as varsity, not root + chown -R: a
# recursive chown over the venv/toolchain duplicates it into a
# new layer and re-runs on every code change.

# Pinned by digest (Dec 29, 2026): a floating tag busts every
# layer below it whenever Docker Hub republishes, rustup
# included. Bump deliberately.
ARG SEED_IMAGE=python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/home/varsity \
    PATH="/app/.venv/bin:$PATH"

# git: the task pipeline clones/pushes; the builder needs it too.
# ca-certificates: outbound TLS to GitHub/Azure.
# /app and /workspace varsity-owned (non-recursive, stable layer):
# the task app wipe_and_verify(/workspace) before claiming an
# admission, and non-root cannot create it under / (issue #74);
# final stages install as varsity into /app without chown -R.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system varsity \
    && useradd --system --gid varsity --home-dir /home/varsity --create-home varsity \
    && pip install uv==0.13.7 \
    && mkdir -p /app /workspace \
    && chown varsity:varsity /app /workspace

WORKDIR /app

# Dependency venv, keyed only on the manifests. --no-install-
# project: the varsity package itself installs in the final
# targets after the code copy, so code changes never bust this.
FROM base AS deps

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Sandbox venv: deps plus the locked dev group, same keying.
FROM deps AS dev-deps

RUN uv sync --frozen --no-install-project

FROM base AS runtime

COPY --from=deps --chown=varsity:varsity /app/.venv ./.venv
COPY --chown=varsity:varsity pyproject.toml uv.lock ./
COPY --chown=varsity:varsity varsity ./varsity

USER varsity

# Install the project itself (entrypoints); dependencies are
# already in the copied venv, so this downloads nothing but the
# build backend. Runs as varsity: everything it writes is
# varsity-owned without a recursive chown layer.
RUN uv sync --frozen --no-dev

# Docs the roles load verbatim at runtime; copied after the
# install so a docs-only edit busts nothing but this layer.
COPY --chown=varsity:varsity ponytail.md ponytail-review.md README.md ./

# No default CMD that looks alive: an unconfigured crew image
# refuses. Bicep always sets the role argv explicitly.
CMD ["python", "-m", "varsity.task"]

# Sandbox toolchain, no varsity code: apt shell tools + dev venv
# + manifests. Both sandbox targets build on this, so neither
# toolchain layer ever sits downstream of the code COPY.
FROM base AS sandbox-tools

# Builder shell tools, proven set from agent-crew's Dockerfile
# (curl/file/findutils/diffutils/nodejs/npm/gh) plus ripgrep/jq/
# openssh-client/unzip for general shell work. The shell is
# unrestricted inside the sandbox (varsity/sandbox_worker.py), so
# a missing binary is a builder stall, not a policy decision --
# issue #33 attempt 6 died on exactly that class. gh comes from
# its official apt repository, as in agent-crew. No compiler:
# uv sync installs wheels; add build-essential when a target
# repo actually needs an sdist build. (sandbox-rust adds it in
# rust-tools, where cargo actually needs a linker.)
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

COPY --from=dev-deps --chown=varsity:varsity /app/.venv ./.venv
COPY --chown=varsity:varsity pyproject.toml uv.lock ./

# Mypy cache seed (Dec 29, 2026): previous published sandbox
# image, resolved by the workflow from the latest successful
# images run on main and passed as SEED_IMAGE. Cache mounts do
# not survive ephemeral runners; seeding from the registry
# makes the bake incremental instead of cold.
FROM ${SEED_IMAGE} AS mypy-seed
# Seed images published before the bake left its cache mount
# carry no .mypy_cache in the image; create it so the copy
# below works across the transition.
RUN mkdir -p /app/.mypy_cache

FROM sandbox-tools AS sandbox

COPY --chown=varsity:varsity varsity ./varsity
COPY --from=mypy-seed --chown=varsity:varsity /app/.mypy_cache ./.mypy_cache

USER varsity

# shortcut: toolchain is this repo's locked dev group plus the
# shell tools above; arbitrary target repos may need tools not
# in this image, upgrade when the pipeline supports per-repo
# toolchain images or pinned installs. The pipeline test gate
# defaults to `uv run pytest -q`, so pytest/mypy must be present
# rather than merely claimed. Mypy cache baked: cold mypy on
# 0.5 CPU outlives the smoke replica timeout (canary Dec 15).
# The bake is keyed on the code by construction — it is the one
# expensive-ish layer a code change legitimately re-runs.
RUN --mount=type=cache,target=/home/varsity/.cache/uv,uid=999,gid=999 \
    uv sync --frozen
RUN .venv/bin/mypy --strict varsity

COPY --chown=varsity:varsity ponytail.md ponytail-review.md README.md ./

# Image default is the boundary shell, not the backend module:
# secret-looking env is refused before any worker code runs
# (varsity.entrypoints.sandbox_main).
CMD ["varsity-sandbox"]

# Rust toolchain in its own stage off base (Dec 29, 2026):
# branching off sandbox-tools put rustup downstream of the
# pyproject/uv.lock COPY, so any lockfile change reinstalled
# the toolchain. Off base, only a base digest bump does.
# Registry index and a std-only build are pre-warmed so the
# first admission does not pay cold-toolchain costs; per-repo
# dependency pre-warm is a shortcut: no target repo yet,
# upgrade when one is onboarded (bake its Cargo.lock fetch +
# target/ here). rustup installs as varsity directly — no
# root install + chown -R duplicating the toolchain layer.
FROM base AS rust-tools

ENV RUSTUP_HOME=/home/varsity/.rustup \
    CARGO_HOME=/home/varsity/.cargo \
    PATH="/home/varsity/.cargo/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential pkg-config curl \
    && rm -rf /var/lib/apt/lists/*

USER varsity

RUN curl -fsSL https://sh.rustup.rs \
      | sh -s -- -y --profile minimal --default-toolchain stable \
        --component clippy --component rustfmt \
    && cargo new --bin /tmp/warm \
    && cargo build --manifest-path /tmp/warm/Cargo.toml \
    && rm -rf /tmp/warm

# Final rust image keeps the full sandbox-tools environment
# (shell tools, gh, dev venv) and copies the toolchain in;
# lockfile changes bust only this copy, never the install.
FROM sandbox-tools AS sandbox-rust

ENV RUSTUP_HOME=/home/varsity/.rustup \
    CARGO_HOME=/home/varsity/.cargo \
    PATH="/home/varsity/.cargo/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY --from=rust-tools --chown=varsity:varsity /home/varsity/.rustup /home/varsity/.rustup
COPY --from=rust-tools --chown=varsity:varsity /home/varsity/.cargo /home/varsity/.cargo

USER varsity

COPY --chown=varsity:varsity varsity ./varsity
COPY --from=mypy-seed --chown=varsity:varsity /app/.mypy_cache ./.mypy_cache

# Same final layers as sandbox: project install + mypy bake,
# keyed on the code only. Toolchain layers above stay cached.
RUN --mount=type=cache,target=/home/varsity/.cache/uv,uid=999,gid=999 \
    uv sync --frozen
RUN .venv/bin/mypy --strict varsity

COPY --chown=varsity:varsity ponytail.md ponytail-review.md README.md ./

CMD ["varsity-sandbox"]
