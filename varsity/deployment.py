"""Deployment naming: one BASE_NAME config, every name derived.

Issue #247: app/job names are ``ca-<BASE_NAME>-<suffix>`` (the
pattern infra/main.bicep and infra/deploy.sh already use), never
literals scattered through code. Unset BASE_NAME preserves the
live deployment's names exactly. Scripts under scripts/ run
standalone in workflows and carry the same three-line derivation
locally instead of importing the package.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

# Designated defaults: the live deployment (issue #247).
DEFAULT_BASE_NAME = "varsity"
DEFAULT_RESOURCE_GROUP = "rg-agent-crew-varsity"


def base_name(env: Mapping[str, str] | None = None) -> str:
    values = os.environ if env is None else env
    return values.get("BASE_NAME", "").strip() or DEFAULT_BASE_NAME


def resource_group(env: Mapping[str, str] | None = None) -> str:
    values = os.environ if env is None else env
    return (
        values.get("RESOURCE_GROUP", "").strip()
        or values.get("RG", "").strip()
        or DEFAULT_RESOURCE_GROUP
    )


def deployment_name(
    suffix: str, env: Mapping[str, str] | None = None
) -> str:
    return f"ca-{base_name(env)}-{suffix}"


def sandbox_app_name(env: Mapping[str, str] | None = None) -> str:
    return deployment_name("sandbox-app", env)
