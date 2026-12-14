"""Entrypoint shells for receiver, task, and sandbox (Phase 2 wave 1).

Wave 2 fills these with pipeline logic. Until then they are honest
stubs: unconfigured configuration fails loud naming the missing
variables (never their values), and even fully configured they
refuse to pretend to work. A revision that crash-loops on a clear
message is the correct state for code that does not exist yet;
a placeholder that looks alive is how a dead crew gets mistaken
for a running one.

Configuration contract (wired by infra/main.bicep, stored by
infra/deploy.sh, created per docs/github-app-setup.md):

- ``VARSITY_GITHUB_APP_ID`` / ``VARSITY_GITHUB_INSTALLATION_ID``:
  GitHub App identity, plain env on receiver and task.
- ``VARSITY_GITHUB_APP_PRIVATE_KEY``: the App PEM, Key Vault
  secretRef on receiver and task only. Wave-2 code mints
  short-lived installation tokens from these three; there is no
  static ``GITHUB_TOKEN`` anywhere in the system.
- The sandbox gets none of this (spike #3): no identity, no
  secrets, allowlisted env only.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence

# Env every pipeline process needs before wave-2 logic may run.
_GITHUB_APP_ENV = (
    "VARSITY_GITHUB_APP_ID",
    "VARSITY_GITHUB_INSTALLATION_ID",
    "VARSITY_GITHUB_APP_PRIVATE_KEY",
)

RECEIVER_REQUIRED_ENV = (
    *_GITHUB_APP_ENV,
    "VARSITY_WEBHOOK_SECRET",
    "VARSITY_SPEND_TABLE_URL",
    "VARSITY_TASK_JOB_NAME",
    "VARSITY_AZURE_SUBSCRIPTION_ID",
    "VARSITY_AZURE_RESOURCE_GROUP",
    "AZURE_CLIENT_ID",
)

TASK_REQUIRED_ENV = (
    *_GITHUB_APP_ENV,
    "VARSITY_SPEND_TABLE_URL",
    "VARSITY_SANDBOX_JOB_NAME",
    "VARSITY_AZURE_SUBSCRIPTION_ID",
    "VARSITY_AZURE_RESOURCE_GROUP",
    "FOUNDRY_ENDPOINT",
    "AZURE_CLIENT_ID",
)

# Secret-looking names that must never appear in the sandbox env.
# Mirrors varsity.isolation's markers; duplicated as a plain tuple
# so the sandbox shell stays importable without pipeline deps.
_SANDBOX_SECRET_MARKERS = (
    "TOKEN",
    "SECRET",
    "KEY",
    "PASSWORD",
    "CREDENTIAL",
    "CONNECTION_STRING",
)


class ConfigurationError(Exception):
    """Required configuration is absent or malformed."""


def require_env(
    names: Sequence[str], environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return the named env values or fail loud naming what is missing.

    Values are never included in the error: a missing-variable
    message must be safe to log next to a PEM.
    """
    env = os.environ if environ is None else environ
    missing = [name for name in names if not env.get(name, "").strip()]
    if missing:
        raise ConfigurationError(
            "missing required environment: " + ", ".join(missing)
        )
    return {name: env[name] for name in names}


def _validate_github_app_env(values: Mapping[str, str]) -> None:
    for name in ("VARSITY_GITHUB_APP_ID", "VARSITY_GITHUB_INSTALLATION_ID"):
        value = values[name].strip()
        if not value.isdigit() or int(value) <= 0:
            raise ConfigurationError(f"{name} must be a positive numeric ID")
    pem = values["VARSITY_GITHUB_APP_PRIVATE_KEY"]
    if "PRIVATE KEY-----" not in pem:
        raise ConfigurationError(
            "VARSITY_GITHUB_APP_PRIVATE_KEY does not look like a PEM private key"
        )


def _stub_main(
    role: str,
    required: Sequence[str],
    environ: Mapping[str, str] | None = None,
) -> int:
    try:
        values = require_env(required, environ)
        _validate_github_app_env(values)
    except ConfigurationError as exc:
        print(f"varsity {role}: {exc}", file=sys.stderr)
        return 2
    # Configured but not built: refuse rather than fake success.
    print(
        f"varsity {role}: configuration present, but the wave-2 "
        "pipeline is not implemented yet; refusing to run as a stub",
        file=sys.stderr,
    )
    return 2


def receiver_main(environ: Mapping[str, str] | None = None) -> int:
    """Receiver shell: webhook admission lands here in wave 2."""
    return _stub_main("receiver", RECEIVER_REQUIRED_ENV, environ)


def task_main(environ: Mapping[str, str] | None = None) -> int:
    """Task shell: the deterministic pipeline lands here in wave 2."""
    return _stub_main("task", TASK_REQUIRED_ENV, environ)


def sandbox_main(environ: Mapping[str, str] | None = None) -> int:
    """Sandbox shell: remote builder backend lands here in wave 2.

    The sandbox must hold no authority (spike #3), so a
    secret-looking env name is a boundary violation, not config.
    """
    env = os.environ if environ is None else environ
    leaked = [
        name
        for name in env
        if any(marker in name for marker in _SANDBOX_SECRET_MARKERS)
    ]
    if leaked:
        print(
            "varsity sandbox: refusing to run with secret-looking "
            "environment present: " + ", ".join(sorted(leaked)),
            file=sys.stderr,
        )
        return 2
    print(
        "varsity sandbox: the wave-2 remote builder backend is not "
        "implemented yet; refusing to run as a stub",
        file=sys.stderr,
    )
    return 2
