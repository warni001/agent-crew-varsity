"""Task-duration stack: one configured limit, derived dependents.

Hang/liveness safety only, not spend enforcement: these bounds
keep a wedged task/session from holding the sandbox, queue, or a
claim forever. The dollar gate alone enforces spending; changing
the task limit changes no gate, per-admission cap, or total stop.

The one configured number is VARSITY_TASK_LIMIT_MINUTES (deploy
config: .env -> deploy.sh -> bicep param taskLimitMinutes -> env
on receiver/task/sandbox; default preserves today's 59 minutes).
Every dependent bound derives from it by its existing margin, so
changing the limit moves the whole stack by construction:

- claim-stale = limit + 6 minutes (65m today): a claim older
  than that is presumed dead.
- sandbox session TTL = limit + 60 seconds (3600s today): a
  session must outlive the task it serves, then die.

Stdlib only: scripts/reconcile_apps.py file-loads this module
(it runs standalone, without the varsity package installed) and
discovers the configured limit from the live task-job env.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import timedelta

TASK_LIMIT_ENV = "VARSITY_TASK_LIMIT_MINUTES"
_DEFAULT_TASK_LIMIT_MINUTES = 59

# Existing margins, preserved exactly (issue #243).
_CLAIM_STALE_MARGIN = timedelta(minutes=6)
_SESSION_TTL_MARGIN_SECONDS = 60


def task_limit_from_env(env: Mapping[str, str] | None = None) -> timedelta:
    """Configured task limit; invalid values refuse loud, never guess."""
    values = os.environ if env is None else env
    raw = values.get(TASK_LIMIT_ENV)
    if raw is None:
        return timedelta(minutes=_DEFAULT_TASK_LIMIT_MINUTES)
    try:
        minutes = int(raw.strip())
    except ValueError:
        minutes = 0
    if minutes <= 0:
        raise ValueError(
            f"{TASK_LIMIT_ENV} must be a positive whole number of "
            f"minutes, got {raw!r}"
        )
    return timedelta(minutes=minutes)


def claim_stale_after(task_limit: timedelta) -> timedelta:
    """Claim presumed dead this long after it was claimed."""
    return task_limit + _CLAIM_STALE_MARGIN


def session_ttl_seconds(task_limit: timedelta) -> int:
    """Sandbox session TTL: outlives its task by the margin."""
    return int(task_limit.total_seconds()) + _SESSION_TTL_MARGIN_SECONDS


TASK_LIMIT = task_limit_from_env()
CLAIM_STALE_AFTER = claim_stale_after(TASK_LIMIT)
SESSION_TTL_SECONDS = session_ttl_seconds(TASK_LIMIT)

# Explicitly separate settings, not derived from the task limit
# (issue #243): the test-suite cap bounds one suite run inside a
# task (the pipeline also mins it with the time remaining, so a
# smaller configured task limit still bounds it), and the canary
# cap bounds the scripted, no-spend builder workflow (its sandbox
# session deadline is TASK_LIMIT). Both sit well under today's
# task limit; neither is a second copy of it.
TEST_TIMEOUT_SECONDS = 1800.0
CANARY_TIMEOUT_SECONDS = 900.0
