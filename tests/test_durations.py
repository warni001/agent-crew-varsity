"""Task-duration stack derives from one configured limit (#243).

Defaults pin today's effective values exactly; a changed limit
moves claim-stale and session TTL by their existing margins.
Hang/liveness safety only, not spend enforcement.
"""

import re
from datetime import timedelta
from pathlib import Path

import pytest

from varsity import control, pipeline, sandbox, sandbox_http
from varsity.durations import (
    CANARY_TIMEOUT_SECONDS,
    CLAIM_STALE_AFTER,
    SESSION_TTL_SECONDS,
    TASK_LIMIT,
    TEST_TIMEOUT_SECONDS,
    claim_stale_after,
    session_ttl_seconds,
    task_limit_from_env,
)

_ROOT = Path(__file__).resolve().parents[1]


def test_defaults_preserve_current_values() -> None:
    assert TASK_LIMIT == timedelta(minutes=59)
    assert CLAIM_STALE_AFTER == timedelta(minutes=65)
    assert SESSION_TTL_SECONDS == 3600
    assert TEST_TIMEOUT_SECONDS == 1800.0
    assert CANARY_TIMEOUT_SECONDS == 900.0
    # Consumers read the one definition, not a re-typed copy.
    assert sandbox.TASK_LIMIT is TASK_LIMIT
    assert control.CLAIM_STALE_AFTER is CLAIM_STALE_AFTER
    assert sandbox_http.SESSION_TTL_SECONDS == SESSION_TTL_SECONDS
    assert pipeline._TASK_TIMEOUT_SECONDS == TASK_LIMIT.total_seconds()
    assert pipeline._TEST_TIMEOUT_SECONDS == TEST_TIMEOUT_SECONDS


def test_changed_limit_moves_dependents() -> None:
    limit = task_limit_from_env({"VARSITY_TASK_LIMIT_MINUTES": "120"})
    assert limit == timedelta(minutes=120)
    assert claim_stale_after(limit) == timedelta(minutes=126)
    assert session_ttl_seconds(limit) == 7260
    assert task_limit_from_env({}) == timedelta(minutes=59)


@pytest.mark.parametrize("raw", ["", "0", "-5", "abc", "59.5"])
def test_invalid_limit_refuses_loud(raw: str) -> None:
    with pytest.raises(ValueError, match="VARSITY_TASK_LIMIT_MINUTES"):
        task_limit_from_env({"VARSITY_TASK_LIMIT_MINUTES": raw})


def test_no_second_literal_copy_in_consumers() -> None:
    consumers = [
        "varsity/pipeline.py",
        "varsity/sandbox.py",
        "varsity/control.py",
        "varsity/sandbox_http.py",
        "varsity/canary.py",
        "scripts/reconcile_apps.py",
    ]
    literal = re.compile(
        r"minutes=(59|65)\b|59 \* 60|SESSION_TTL_SECONDS = 3600"
        r"|_TEST_TIMEOUT_SECONDS = 1800|timeout=900\b"
    )
    for consumer in consumers:
        text = (_ROOT / consumer).read_text()
        assert not literal.search(text), consumer


def test_bicep_and_deploy_wiring() -> None:
    bicep = (_ROOT / "infra/main.bicep").read_text()
    assert "param taskLimitMinutes int = 59" in bicep
    # Session TTL / sandbox-job replicaTimeout derive with the
    # same +60s margin as varsity/durations.py (3600s today).
    assert "var sessionTtlSeconds = taskLimitMinutes * 60 + 60" in bicep
    assert "replicaTimeout: sessionTtlSeconds" in bicep
    assert "replicaTimeout: 3600" not in bicep
    # Separate replicaTimeouts keep today's values, named.
    assert "var taskJobReplicaTimeoutSeconds = 86400" in bicep
    assert "var reconcileJobReplicaTimeoutSeconds = 600" in bicep
    assert "var smokeJobReplicaTimeoutSeconds = 600" in bicep
    # Wired to shared env (receiver/task) and both sandbox apps.
    assert bicep.count("VARSITY_TASK_LIMIT_MINUTES") >= 4
    param = (_ROOT / "infra/main.bicepparam").read_text()
    assert (
        "param taskLimitMinutes = int(readEnvironmentVariable("
        "'VARSITY_TASK_LIMIT_MINUTES', '59'))" in param
    )
    deploy = (_ROOT / "infra/deploy.sh").read_text()
    assert "VARSITY_TASK_LIMIT_MINUTES" in deploy
    example = (_ROOT / ".env.example").read_text()
    assert "VARSITY_TASK_LIMIT_MINUTES=59" in example.splitlines()
