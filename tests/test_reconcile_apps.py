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
        "manifest": None,
        "smoke": "Succeeded",
        "calls": [],
        # Receiver revisions, Single active-revision mode.
        "active_revisions": ["ca-varsity-receiver--old"],
        "known_revisions": {"ca-varsity-receiver--old"},
        "activate_conflict": False,
    }


def _runner(state: dict[str, Any]) -> Any:
    def run(cmd: list[str], env: dict[str, str] | None = None) -> str:
        state["calls"].append(cmd)
        joined = " ".join(cmd)
        if "storage entity query" in joined:
            if "release-manifest" in joined:
                if state.get("manifest_raw") is not None:
                    return str(state["manifest_raw"])
                if state["manifest"] is None:
                    return "[]"
                return json.dumps(
                    [{"Payload00": json.dumps(state["manifest"])}]
                )
            # Real journal shape: PayloadNN chunks (control.py).
            return json.dumps(
                [{"Payload00": json.dumps(a)} for a in state["admissions"]]
            )
        if "storage entity insert" in joined:
            for arg in cmd:
                if arg.startswith("Payload00="):
                    state["manifest"] = json.loads(arg[len("Payload00="):])
            return ""
        if "revision list" in joined:
            if "sort_by" in joined:
                active = state["active_revisions"]
                return f"{active[-1]}\n" if active else ""
            return "".join(
                f"{rev}\n" for rev in state["active_revisions"]
            )
        if "revision activate" in joined:
            if state["activate_conflict"]:
                raise RuntimeError(
                    "command failed (1): az containerapp revision "
                    "activate\n(RevisionAlreadyInRequestedState) "
                    "revision is already in the requested state"
                )
            rev = cmd[cmd.index("--revision") + 1]
            state["known_revisions"].add(rev)
            state["active_revisions"] = [rev]
            return ""
        if "revision deactivate" in joined:
            rev = cmd[cmd.index("--revision") + 1]
            if rev not in state["known_revisions"]:
                raise RuntimeError(
                    "command failed (1): az containerapp revision "
                    "deactivate\n(ResourceNotFound) revision "
                    f"{rev} not found"
                )
            if rev not in state["active_revisions"]:
                raise RuntimeError(
                    "command failed (1): az containerapp revision "
                    "deactivate\n(RevisionAlreadyInRequestedState) "
                    "revision is already in the requested state"
                )
            state["active_revisions"].remove(rev)
            return ""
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
            if "VARSITY_TASK_LIMIT_MINUTES" in query:
                return str(state["env"].get("VARSITY_TASK_LIMIT_MINUTES", ""))
            pool = state["jobs"] if "job" in cmd else state["apps"]
            return str(pool[name])
        if "update" in cmd:
            image = cmd[cmd.index("--image") + 1]
            pool = state["jobs"] if "job" in cmd else state["apps"]
            pool[name] = image
            if "--revision-suffix" in cmd:
                rev = f"{name}--{cmd[cmd.index('--revision-suffix') + 1]}"
                state["known_revisions"].add(rev)
                state["active_revisions"] = [rev]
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


def test_configured_task_limit_moves_claim_stale() -> None:
    # Issue #243: claim-stale derives from the configured limit
    # discovered in the live task-job env (120m + 6m margin), so
    # a claim 100m old is live work, not presumed dead at 65m.
    state = _state()
    state["env"]["VARSITY_TASK_LIMIT_MINUTES"] = "120"
    state["admissions"] = [{
        "admission_id": "adm-long",
        "status": "running",
        "claimed_at": (NOW - timedelta(minutes=100)).isoformat(),
        "updated_at": NOW.isoformat(),
    }]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(OLD in image for image in state["apps"].values())
    assert not any("update" in cmd for cmd in state["calls"])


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
    assert state["active_revisions"] == ["ca-varsity-receiver--old"]
    assert all(OLD in image for image in state["jobs"].values())


def test_activate_conflict_rollback_fails_loud_not_verified() -> None:
    # Issue #259: activate-previous conflicted with
    # RevisionAlreadyInRequestedState and was swallowed, then
    # deactivate-new succeeded, leaving zero active receiver
    # revisions -- and verify skipped the receiver, so the
    # rollback reported verified. Deactivate must come first,
    # the activate conflict must surface, and the active-set
    # verify must catch the zero-active receiver.
    state = _state()
    state["smoke"] = "Failed"
    state["activate_conflict"] = True
    try:
        _reconcile(state)
    except RuntimeError as exc:
        assert "rollback incomplete" in str(exc)
        assert "RevisionAlreadyInRequestedState" in str(exc)
        assert "active revisions []" in str(exc)
    else:
        raise AssertionError("activate conflict was swallowed")
    verbs = [
        cmd[3] for cmd in state["calls"]
        if cmd[2] == "revision" and cmd[3] in ("activate", "deactivate")
    ]
    assert verbs == ["deactivate", "activate"]
    assert state["active_revisions"] == []


def test_smoke_failure_without_receiver_roll_restores() -> None:
    # Only the sandbox app is pending: the receiver never
    # rolled, so the new revision does not exist and the
    # previous revision is already the only active one.
    # Rollback must not manufacture an activate conflict.
    state = _state()
    state["smoke"] = "Failed"
    for name in ("ca-varsity-receiver", "ca-varsity-task-app",
                 "ca-varsity-sandbox-rust-app"):
        state["apps"][name] = state["apps"][name].replace(OLD, NEW)
    state["active_revisions"] = ["ca-varsity-receiver--prev"]
    state["known_revisions"] = {"ca-varsity-receiver--prev"}
    assert _reconcile(state) == reconcile_apps.EXIT_ROLLED_BACK
    assert not any("activate" in cmd for cmd in state["calls"])
    assert state["active_revisions"] == ["ca-varsity-receiver--prev"]


def _targets(digest: str) -> dict[str, str]:
    return {
        "runtime": _img("agent-crew-varsity", digest),
        "sandbox": _img("agent-crew-varsity-sandbox", digest),
        "rust": _img("agent-crew-varsity-sandbox-rust", digest),
    }


def test_manifest_records_verified_after_smoke() -> None:
    state = _state()
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert state["manifest"]["desired"] == _targets(NEW)
    assert state["manifest"]["verified"] == _targets(NEW)
    assert state["manifest"]["in_progress"] is None


def test_smoke_failure_records_rejected_and_blocks_reroll() -> None:
    state = _state()
    state["smoke"] = "Failed"
    assert _reconcile(state) == reconcile_apps.EXIT_ROLLED_BACK
    assert state["manifest"]["rejected"] == _targets(NEW)
    assert state["manifest"]["in_progress"] is None
    # Rollback restored Job templates to OLD; if a later deploy
    # re-points them at the rejected release, refuse the roll.
    for name in state["jobs"]:
        state["jobs"][name] = state["jobs"][name].replace(OLD, NEW)
    state["env"]["VARSITY_SANDBOX_RUST_IMAGE"] = _targets(NEW)["rust"]
    calls = len(state["calls"])
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert not any(
        "update" in cmd for cmd in state["calls"][calls:]
    )


def test_interrupted_roll_superseded_by_new_desired() -> None:
    state = _state()
    state["manifest"] = {
        "desired": _targets(OLD),
        "in_progress": _targets(OLD),
        "verified": None,
        "rejected": None,
    }
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert state["manifest"]["verified"] == _targets(NEW)


def test_live_deployment_lease_defers_second_reconciler() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "other-roll",
        "lock_expires": (NOW + timedelta(minutes=10)).isoformat(),
    }
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(OLD in image for image in state["apps"].values())
    assert not any("update" in cmd for cmd in state["calls"])


def test_expired_deployment_lease_is_taken_over() -> None:
    state = _state()
    state["manifest"] = {
        "lock_owner": "dead-roll",
        "lock_expires": (NOW - timedelta(minutes=1)).isoformat(),
    }
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert state["manifest"]["verified"] == _targets(NEW)
    assert state["manifest"]["lock_owner"] is None


def test_unknown_admission_status_fails_closed() -> None:
    state = _state()
    state["admissions"] = [{
        "admission_id": "adm-weird",
        "status": "some_future_status",
        "updated_at": NOW.isoformat(),
    }]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(OLD in image for image in state["apps"].values())
    assert not any("update" in cmd for cmd in state["calls"])


def test_missing_admission_status_fails_closed() -> None:
    state = _state()
    state["admissions"] = [{"admission_id": "adm-blank"}]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(OLD in image for image in state["apps"].values())


def test_live_admission_deferral_releases_lease() -> None:
    state = _state()
    state["admissions"] = [{
        "admission_id": "adm-live", "status": "running",
        "claimed_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
    }]
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert state["manifest"]["lock_owner"] is None


def test_malformed_manifest_response_fails_closed() -> None:
    state = _state()
    state["manifest_raw"] = '{"unexpected": true}'
    assert _reconcile(state) == reconcile_apps.EXIT_OK
    assert all(OLD in image for image in state["apps"].values())


def test_table_login_failure_surfaces_no_account_key_fallback() -> None:
    # Dec 29, 2026: key auth is disabled on the storage
    # account; the account-key fallback was dead and masked
    # the real manifest-write failure. Login failure must
    # surface, and no key fetch may be attempted.
    calls: list[list[str]] = []

    def run(cmd: list[str], env: dict[str, str] | None = None) -> str:
        calls.append(cmd)
        joined = " ".join(cmd)
        if "VARSITY_SPEND_TABLE_URL" in joined:
            return "https://stexample.table.core.windows.net/VarsitySpend"
        raise RuntimeError("login auth failed")

    for read in (reconcile_apps.manifest_read,
                 reconcile_apps._admission_payloads):
        try:
            read(run, "rg")
        except RuntimeError as exc:
            assert "login auth failed" in str(exc)
        else:
            raise AssertionError("login failure did not surface")
    assert not any("keys" in cmd for cmd in calls)
    assert all(
        "--auth-mode" in cmd and "login" in cmd
        for cmd in calls if "storage" in cmd
    )
