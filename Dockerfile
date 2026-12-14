# Agent Crew Varsity images — one codebase, role targets.
#
#   runtime   crew image: receiver + task share it; the bicep
#             template picks the role argv explicitly
#             (python -m varsity.receiver / varsity.task).
#   receiver  runtime + receiver CMD (local/manual runs).
#   task      runtime + task CMD (local/manual runs).
#   sandbox   runtime + builder toolchain. The sandbox job gets
#             NO identity and NO secrets (spike #3); this image
#             contains code and tools only, no credentials.
#
# Published to GHCR by .github/workflows/images.yml on push to
# main, tagged by commit SHA only (never :latest — an unchanged
# image string mints no new Container Apps revision). Packages
# must be public: no registry credentials are wired in bicep.
#
# uv is pinned to the version that generated uv.lock locally;
# dependencies install frozen from the lockfile, no dev group.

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

COPY --chown=varsity:varsity pyproject.toml uv.lock README.md ponytail.md ./
COPY --chown=varsity:varsity varsity ./varsity

RUN pip install uv==0.13.7 \
    && uv sync --frozen --no-dev \
    && chown -R varsity:varsity /app /home/varsity

USER varsity

# No default CMD that looks alive: an unconfigured crew image
# refuses. Bicep always sets the role argv explicitly.
CMD ["python", "-m", "varsity.task"]

FROM runtime AS receiver
CMD ["python", "-m", "varsity.receiver"]

FROM runtime AS task
CMD ["python", "-m", "varsity.task"]

FROM runtime AS sandbox
# Builder shell environment. The job template defaults to
# `false`; wave-2 pipeline code starts executions with an
# explicit command override validated by
# varsity.isolation.validate_sandbox_spec. This CMD is only for
# manual/local runs and is an honest stub.
CMD ["python", "-m", "varsity.sandbox"]
