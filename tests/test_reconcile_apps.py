"""App-roll reconciler verdicts, with a fake az runner (no Azure).

Issue #183: roll only when no admission is live, defer (pending
stays in Job templates) otherwise, smoke after rolling, restore
the previous release on smoke failure.
"""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location(
    "reconcile_apps",
    Path(__file__).parents[1] / "scripts" / "reconcile_apps.py",
)
assert _SPEC is not None and _SPEC.loader is not None
reconcile_apps: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(reconcile_apps)

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
OLD = "a" * 64
NEW = "b" * 64


def _img(name: str, digest: str) -> str:
    return f"ghcr.io/warni001/{name}:sha@sha256:{digest}"


def _state() -> dict[str, Any]:
    return {
        "jobs": {
            "ca-varsity-task": _img("agent-crew-varsity", NEW),
            "ca-varsity-sandbox": _img("agent-crew-varsity-sandbox", NEW),
            "ca-varsity-reconcile": _img("agent-crew-varsity", NEW),
            "ca-varsity-smoke": _img("agent-crew-varsity", NEW),
        },
        "apps": {
            "ca-varsity-receiver": _img("agent-crew-varsity", OLD),
            "ca-varsity-task-app": _img("agent-crew-varsity", OLD),
            "ca-varsity-sandbox-app": _img("agent-crew-varsity-sandbox", OLD),
            "ca-varsity-sandbox-rust-app": _img(
                "agent-crew-varsity-sandbox-rust", OLD
            ),
        },
        "env": {
            "VARSITY_SANDBOX_RUST_IMAGE": _img(
                "agent-crew-varsity-sandbox-rust", NEW
            ),
            "VARSITY_SPEND_TABLE_URL": (
                "https://stexample.table.core.windows.net/VarsitySpend"
            ),
        },
        "admissions": [],
        "smoke": "Succeeded",
        "calls": [],
    }


def _runner(state: dict[str, Any]) -> Any:
    def run(cmd: list[str], env: dict[str, str] | None = None) -> str:
        state["calls"].append(cmd)
        joined = " ".join(cmd)
        if "storage entity query" in joined:
            # Real journal shape: PayloadNN chunks (control.py).
            return json.dumps(
                [{"Payload00": json.dumps(a)} for a in state["admissions"]]
            )
        if "revision list" in joined:
            return "ca-varsity-receiver--old\n"
        if "job start" in joined:
            return json.dumps({"name": "ca-varsity-smoke-abc"})
        if "execution show" in joined:
            return str(state["smoke"])
        name = cmd[cmd.index("-n") + 1]
        if "show" in cmd:
            query = cmd[cmd.index("--query") + 1]
            if "VARSITY_SANDBOX_RUST_IMAGE" in query:
                return str(state["env"]["VARSITY_SANDBOX_RUST_IMAGE"])
            if "VARSITY_SPEND_TABLE_URL" in query:
                return str(state["env"]["VARSITY_SPEND_TABLE_URL"])
            pool = state["jobs"] if "job" in cmd else state["apps"]
            return str(pool[name])
        if "update" in cmd:
            image = cmd[cmd.index("--image") + 1]
            pool = state["jobs"] if "job" in cmd else state["apps"]
            pool[name] = image
            return ""
        return ""

    return run


def _reconcile(state: dict[str, Any]) -> int:
    code: int = reconcile_apps.reconcile(
        _runner(state), "rg", "roll-test", sleep=lambda _: None,
        now=lambda: NOW,
    )
    return code


def test_idle_rolls_every_app_and_smokes() -> None:
    state = _state()
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert set(state["apps"].values()) == {
        _img("agent-crew-varsity", NEW),
        _img("agent-crew-varsity-sandbox", NEW),
        _img("agent-crew-varsity-sandbox-rust", NEW),
    }


def test_live_admission_defers_without_touching_apps() -> None:
    state = _state()
    state["admissions"] = [{
        "admission_id": "adm-1",
        "status": "running",
        "claimed_at": (NOW - timedelta(minutes=10)).isoformat(),
        "updated_at": NOW.isoformat(),
    }]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(OLD in image for image in state["apps"].values())
    assert not any("update" in cmd for cmd in state["calls"])


def test_queued_admission_does_not_block() -> None:
    # admitted = journaled, not started; nothing to SIGTERM, and
    # blocking on it deadlocks queue against roll.
    state = _state()
    state["admissions"] = [{
        "admission_id": "adm-queued",
        "status": "admitted",
        "updated_at": NOW.isoformat(),
    }]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(NEW in image for image in state["apps"].values())


def test_stale_running_admission_does_not_block() -> None:
    state = _state()
    state["admissions"] = [{
        "admission_id": "adm-dead",
        "status": "running",
        "claimed_at": (NOW - timedelta(minutes=70)).isoformat(),
        "updated_at": NOW.isoformat(),
    }]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(NEW in image for image in state["apps"].values())


def test_already_current_is_noop() -> None:
    state = _state()
    for name in state["apps"]:
        state["apps"][name] = state["apps"][name].replace(OLD, NEW)
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert not any("update" in cmd for cmd in state["calls"])


def test_smoke_failure_restores_previous_release() -> None:
    state = _state()
    state["smoke"] = "Failed"
    assert _reconcile(state) == reconcile_apps.EXIT_ROLLED_BACK
    # Receiver restores by revision activation, not image update.
    assert all(
        OLD in image
        for name, image in state["apps"].items()
        if name != "ca-varsity-receiver"
    )
    assert any(
        "activate" in cmd and "ca-varsity-receiver--old" in cmd
        for cmd in state["calls"]
    )
    assert all(OLD in image for image in state["jobs"].values())
