"""Builder isolation boundary (FEATURE-MAP.md section 5, spike #3).

Spike verdict: FAIL for in-process execution. ``Coder`` +
``LocalWorkspace`` runs shell commands as plain subprocesses of the
pipeline process -- same uid, same filesystem, same network
namespace. The pinned harness says so itself (``LocalWorkspaceBackend``
"isolates nothing"; ``Shell`` "is not a security boundary"), and
tests/test_spike3_isolation.py demonstrates the leaks: absolute-path
reads outside the workspace, the parent process environment via
/proc (env scrubbing does not survive same-uid /proc access), and
loopback reachability (the managed-identity endpoint analogue).

So the separate sandbox Container Apps Job stays, and this module is
the boundary the pipeline must enforce when it starts one. The bicep
already gives the sandbox job no identity, no secrets, and no env;
the risk this guards is the per-execution start request, where ARM
lets the caller override image, command, and env. Pipeline code
builds a :class:`SandboxSpec`, validates it here, and only then
starts the job. Anything the builder environment contains, the
builder can read -- credential brokering (docs/spike-3-builder-
isolation.md) limits scope and lifetime, never confidentiality
from the builder itself.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

# Exact names only. Prefix rules are how GIT_SSH_COMMAND or
# AZURE_CLIENT_SECRET walk in behind GIT_AUTHOR_NAME.
SANDBOX_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        # Commit attribution is not a credential; the pipeline sets
        # these, the builder never mints its own identity.
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        # Admission correlation for logs; carries no authority.
        "VARSITY_ADMISSION_ID",
        # Mailbox coordinates: single-blob, direction-scoped,
        # short-TTL SAS URLs (request read-only, response write-only,
        # checkout read-only). Builder-readable by construction --
        # their scope is the protection, not secrecy. They are not
        # GitHub/Azure authority and grant nothing beyond this
        # execution's own mailbox. The worker strips them from shell
        # env (varsity/sandbox_worker.py).
        "VARSITY_MAILBOX_REQUEST_URL",
        "VARSITY_MAILBOX_RESPONSE_URL",
        "VARSITY_CHECKOUT_URL",
    }
)

SANDBOX_SECRET_MARKERS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "CREDENTIAL", "CONNECTION_STRING")

# Names baked into the python:3.12-slim base image (Dockerfile FROM),
# present in every container's environ whether the pipeline set them
# or not. GPG_KEY is the public CPython release-signing fingerprint;
# it tripped the KEY marker in the worker's whole-environ guard and
# killed issue #33 attempt 4 before serving (Dec 15, 2026). These
# are dropped, never passed: not on the allowlist, absent from
# builder_env output and from shell env, and validate_sandbox_spec
# still rejects them in a start request. Exact names only -- a
# pipeline-injected GPG_TOKEN or API_KEY still fails loud.
BASE_IMAGE_ENV_NAMES: frozenset[str] = frozenset(
    {"GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256"}
)

# Server-only env the sandbox app itself needs: the Ed25519 public
# key that verifies session-create signatures. Public material, not
# authority -- but the name trips the KEY marker, so the whole-env
# guard crash-looped the sandbox app before serving (Dec 16, 2026
# canary ReadTimeout). Dropped, never passed to builder/shell env.
# Exact name only: VARSITY_SESSION_SIGNING_KEY still fails loud.
SERVER_ONLY_ENV_NAMES: frozenset[str] = frozenset(
    {"VARSITY_SESSION_PUBLIC_KEY"}
)

# The one image-reference contract, shared by the spec validator,
# the task entrypoint, deploy.sh, and the images workflow summary:
# ``<repository>[:<tag>]@sha256:<64 lowercase hex>``. A commit-SHA
# tag alone is not a pin -- tags are mutable references; the digest
# is the content address. A tag may ride along for humans, the
# digest governs what runs.
_DIGEST_PINNED_IMAGE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


def is_digest_pinned_image(image: str) -> bool:
    """True iff ``image`` is pinned by a full sha256 digest."""
    return _DIGEST_PINNED_IMAGE.match(image) is not None


class BoundaryViolation(Exception):
    """A sandbox spec or env would put authority in builder reach."""


@dataclass(frozen=True, kw_only=True)
class SandboxSpec:
    """One sandbox-job execution as the pipeline intends to start it."""

    image: str
    command: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    identity: str | None = None
    secrets: tuple[str, ...] = ()


def builder_env(source: Mapping[str, str]) -> dict[str, str]:
    """The only env a sandbox execution may receive, built by allowlist.

    Non-allowlisted names are dropped, except secret-looking ones,
    which fail loud: a pipeline bug that tries to hand the builder a
    credential must surface, not be silently scrubbed into a false
    sense of safety (the old crew's token-in-env lesson).
    """
    env: dict[str, str] = {}
    for name, value in source.items():
        if name in SANDBOX_ENV_ALLOWLIST:
            env[name] = value
        elif name in BASE_IMAGE_ENV_NAMES or name in SERVER_ONLY_ENV_NAMES:
            continue  # base-image/server-only; dropped, never passed
        elif any(marker in name for marker in SANDBOX_SECRET_MARKERS):
            raise BoundaryViolation(f"refusing to pass {name} to the builder sandbox")
    return env


def validate_sandbox_spec(spec: SandboxSpec) -> None:
    """Refuse any sandbox execution that carries pipeline authority.

    No identity (nothing for the identity endpoint to mint), no
    secrets, env by allowlist only, image pinned by digest so the
    start request cannot swap in an unreviewed image.
    """
    violations: list[str] = []
    if spec.identity is not None:
        violations.append(f"sandbox must have no managed identity, got {spec.identity!r}")
    if spec.secrets:
        violations.append(f"sandbox must have no secrets, got {list(spec.secrets)!r}")
    if not is_digest_pinned_image(spec.image):
        violations.append(f"sandbox image must be pinned by digest, got {spec.image!r}")
    if not spec.command:
        violations.append("sandbox command must be explicit, not the image default")
    for name in spec.env:
        if name not in SANDBOX_ENV_ALLOWLIST:
            violations.append(f"env {name} is not on the sandbox allowlist")
    if violations:
        raise BoundaryViolation("; ".join(violations))
