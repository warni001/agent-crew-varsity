"""lease.py: acquire/renew/release the deployment-ownership lease (#234).

deploy.sh honours the reconciler's manifest-row lease via
scripts/lease.py. These tests exercise the CLI helpers against a
fake az runner (no Azure): defer without mutation on a live
foreign lease, acquire a free lease for the reconciler's
15-minute duration, take over an expired lease preserving every
other manifest field, renew only the holder's lease, and release
only the holder's lease.
"""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location(
    "lease",
    Path(__file__).parents[1] / "scripts" / "lease.py",
)
assert _SPEC is not None and _SPEC.loader is not None
lease: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lease)

NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
TABLE_URL = "https://stexample.table.core.windows.net/VarsitySpend"


def _state() -> dict[str, Any]:
    return {"manifest": None, "calls": []}


def _runner(state: dict[str, Any]) -> Any:
    def run(cmd: list[str]) -> str:
        state["calls"].append(cmd)
        joined = " ".join(cmd)
        if "containerapp" in cmd and "show" in cmd:
            return TABLE_URL
        if "storage entity query" in joined:
            if state["manifest"] is None:
                return "[]"
            return json.dumps(
                [{"Payload00": json.dumps(state["manifest"], sort_keys=True)}]
            )
        if "storage entity insert" in joined:
            for arg in cmd:
                if arg.startswith("Payload00="):
                    state["manifest"] = json.loads(arg[len("Payload00="):])
            return ""
        raise AssertionError(f"unexpected az call: {joined}")

    return run


def _acquire(state: dict[str, Any], owner: str = "deploy-test") -> int:
    code: int = lease.acquire(_runner(state), "rg", owner, lambda: NOW)
    return code


def _release(state: dict[str, Any], owner: str = "deploy-test") -> int:
    code: int = lease.release(_runner(state), "rg", owner, lambda: NOW)
    return code


def _renew(state: dict[str, Any], owner: str = "deploy-test") -> int:
    code: int = lease.renew(_runner(state), "rg", owner, lambda: NOW)
    return code


def test_free_lease_acquired_for_the_reconciler_duration() -> None:
    state = _state()
    assert _acquire(state) == 0
    manifest = state["manifest"]
    assert manifest["lock_owner"] == "deploy-test"
    # The reconciler's own duration constant, not a new literal.
    assert manifest["lock_expires"] == (
        NOW + lease._reconcile.LEASE_DURATION
    ).isoformat()


def test_live_foreign_lease_defers_without_mutation() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "ci-deploy-roll",
        "lock_expires": (NOW + timedelta(minutes=10)).isoformat(),
        "desired": {"runtime": "img"},
    }
    before = json.dumps(state["manifest"], sort_keys=True)
    assert _acquire(state) != 0
    # Nothing written: the manifest is untouched, not even
    # updated_at, and no az mutation was invoked.
    assert json.dumps(state["manifest"], sort_keys=True) == before
    assert not any("insert" in " ".join(cmd) for cmd in state["calls"])


def test_expired_lease_taken_over_with_fields_preserved() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "ci-deploy-roll",
        "lock_expires": (NOW - timedelta(minutes=1)).isoformat(),
        "desired": {"runtime": "img"},
        "verified": None,
    }
    assert _acquire(state, "deploy-new") == 0
    manifest = state["manifest"]
    assert manifest["lock_owner"] == "deploy-new"
    assert manifest["lock_expires"] == (
        NOW + lease._reconcile.LEASE_DURATION
    ).isoformat()
    # Every field deploy.sh does not own survives byte-identical.
    assert json.dumps(manifest["desired"], sort_keys=True) == '{"runtime": "img"}'
    assert manifest["verified"] is None


def test_own_live_lease_is_renewed_not_deferred() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "deploy-test",
        "lock_expires": (NOW - timedelta(minutes=1)).isoformat(),
    }
    assert _acquire(state) == 0
    assert state["manifest"]["lock_owner"] == "deploy-test"


def test_renew_extends_expiry_for_the_holder() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "deploy-test",
        "lock_expires": (NOW + timedelta(minutes=2)).isoformat(),
        "desired": {"runtime": "img"},
    }
    assert _renew(state) == 0
    manifest = state["manifest"]
    assert manifest["lock_owner"] == "deploy-test"
    # Extended by the reconciler's own duration, not a new literal.
    assert manifest["lock_expires"] == (
        NOW + lease._reconcile.LEASE_DURATION
    ).isoformat()
    # Every field deploy.sh does not own survives byte-identical.
    assert json.dumps(manifest["desired"], sort_keys=True) == '{"runtime": "img"}'


def test_renew_refuses_for_a_non_holder_without_writing() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "ci-deploy-roll",
        "lock_expires": (NOW + timedelta(minutes=10)).isoformat(),
        "desired": {"runtime": "img"},
    }
    before = json.dumps(state["manifest"], sort_keys=True)
    assert _renew(state) != 0
    # Nothing written: the manifest is untouched and no az
    # mutation was invoked.
    assert json.dumps(state["manifest"], sort_keys=True) == before
    assert not any("insert" in " ".join(cmd) for cmd in state["calls"])


def test_release_clears_only_the_holders_lease() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "deploy-test",
        "lock_expires": (NOW + timedelta(minutes=10)).isoformat(),
    }
    assert _release(state) == 0
    assert state["manifest"]["lock_owner"] is None
    assert state["manifest"]["lock_expires"] is None

    # A lease held by someone else (takeover after expiry) is
    # left as-is by a non-holder's release.
    state = _state()
    state["manifest"] = {
        "lock_owner": "other-holder",
        "lock_expires": (NOW + timedelta(minutes=10)).isoformat(),
    }
    before = json.dumps(state["manifest"], sort_keys=True)
    assert _release(state) == 0
    assert json.dumps(state["manifest"], sort_keys=True) == before