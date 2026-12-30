"""Builder isolation boundary (spike #3).

Spike verdict: FAIL for in-process execution. ``Coder`` +
``LocalWorkspace`` runs shell commands as plain subprocesses of the
pipeline process -- same uid, same filesystem, same network
namespace. The pinned harness says so itself (``LocalWorkspaceBackend``
"isolates nothing"; ``Shell`` "is not a security boundary"), and
tests/test_spike3_isolation.py demonstrates the leaks: absolute-path
reads outside the workspace, the parent process environment via
/proc (env scrubbing does not survive same-uid /proc access), and
loopback reachability (the managed-identity endpoint analogue).

So the separate sandbox app stays, and this module is the env
boundary: the bicep gives the sandbox app no identity and no
secrets, and builder/shell env is built by allowlist here.
Anything the builder environment contains, the
builder can read -- credential brokering (docs/spike-3-builder-
isolation.md) limits scope and lifetime, never confidentiality
from the builder itself.
"""

import re
from collections.abc import Mapping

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
    }
)

SANDBOX_SECRET_MARKERS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "CREDENTIAL", "CONNECTION_STRING")

# Names baked into the python:3.12-slim base image (Dockerfile FROM),
# present in every container's environ whether the pipeline set them
# or not. GPG_KEY is the public CPython release-signing fingerprint;
# it tripped the KEY marker in the worker's whole-environ guard and
# killed issue #33 attempt 4 before serving (Dec 15, 2026). These
# are dropped, never passed: not on the allowlist, absent from
# builder_env output and from shell env. Exact names only -- a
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

# The one image-reference contract, shared by the task entrypoint,
# deploy.sh, and the images workflow summary:
# ``<repository>[:<tag>]@sha256:<64 lowercase hex>``. A commit-SHA
# tag alone is not a pin -- tags are mutable references; the digest
# is the content address. A tag may ride along for humans, the
# digest governs what runs.
_DIGEST_PINNED_IMAGE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


def is_digest_pinned_image(image: str) -> bool:
    """True iff ``image`` is pinned by a full sha256 digest."""
    return _DIGEST_PINNED_IMAGE.match(image) is not None


class BoundaryViolation(Exception):
    """An env would put authority in builder reach."""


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
