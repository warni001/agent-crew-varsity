"""Rollback watch verdicts, with a fake az runner (no Azure).

Copied semantics from agent-crew: smoke success stands, smoke
failure rolls back, unverifiable fails loud with NO rollback.
"""

import importlib.util
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location(
    "rollback_watch",
    Path(__file__).parents[1] / "scripts" / "rollback_watch.py",
)
assert _SPEC is not None and _SPEC.loader is not None
rollback_watch: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rollback_watch)


def _runner(status: str, calls: list[list[str]]) -> Callable[[list[str]], str]:
    def run(cmd: list[str]) -> str:
        calls.append(cmd)
        if cmd[3] == "start":
            return json.dumps({"name": "ca-varsity-smoke-abc"})
        if "execution" in cmd:
            return status
        return ""

    return run


def _watch(status: str, calls: list[list[str]], previous: str = "rev-old") -> int:
    code: int = rollback_watch.watch(
        "rg-agent-crew-varsity",
        "ca-varsity-receiver",
        "rev-new",
        previous,
        watch_seconds=0,
        poll_seconds=0,
        runner=_runner(status, calls),
        sleep=lambda _: None,
    )
    return code


def test_smoke_success_stands() -> None:
    calls: list[list[str]] = []
    assert _watch("Succeeded", calls) == rollback_watch.EXIT_HEALTHY
    assert not any("activate" in cmd or "deactivate" in cmd for cmd in calls)


def test_smoke_failure_rolls_back() -> None:
    calls: list[list[str]] = []
    assert _watch("Failed", calls) == rollback_watch.EXIT_ROLLED_BACK
    verbs = [cmd[3] for cmd in calls if cmd[2] == "revision"]
    assert verbs == ["activate", "deactivate"]


def test_rollback_restores_smoke_sandbox_image() -> None:
    calls: list[list[str]] = []
    code: int = rollback_watch.watch(
        "rg-agent-crew-varsity",
        "ca-varsity-receiver",
        "rev-new",
        "rev-old",
        watch_seconds=0,
        poll_seconds=0,
        runner=_runner("Failed", calls),
        sleep=lambda _: None,
        previous_sandbox_image="ghcr.io/example/sandbox@sha256:old",
    )
    assert code == rollback_watch.EXIT_ROLLED_BACK
    updates = [cmd for cmd in calls if cmd[2:4] == ["job", "update"]]
    assert updates == [[
        "az", "containerapp", "job", "update",
        "-g", "rg-agent-crew-varsity", "-n", "ca-varsity-smoke",
        "--set-env-vars",
        "VARSITY_SANDBOX_IMAGE=ghcr.io/example/sandbox@sha256:old",
    ]]


def test_unverifiable_never_rolls_back() -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> str:
        calls.append(cmd)
        raise RuntimeError("smoke Job not found")

    code = rollback_watch.watch(
        "rg-agent-crew-varsity",
        "ca-varsity-receiver",
        "rev-new",
        "rev-old",
        runner=run,
        sleep=lambda _: None,
    )
    assert code == rollback_watch.EXIT_CANNOT_VERIFY
    assert not any("activate" in cmd or "deactivate" in cmd for cmd in calls)


def test_no_previous_revision_is_unverifiable() -> None:
    calls: list[list[str]] = []
    assert _watch("Succeeded", calls, previous="") == rollback_watch.EXIT_CANNOT_VERIFY
    assert calls == []


def _workload_runner(
    state: dict[str, tuple[str, str]],
    calls: list[list[str]],
    *,
    absent: set[str] | None = None,
    stuck: set[str] | None = None,
) -> Callable[[list[str]], str]:
    """Fake az over a mutable workload state: name -> (image, sandbox env)."""

    def run(cmd: list[str]) -> str:
        calls.append(cmd)
        if cmd[2] == "revision" and cmd[3] == "list":
            return "rev-old"
        if cmd[2] == "revision":
            return ""
        name = cmd[cmd.index("-n") + 1]
        if absent and name in absent:
            raise RuntimeError(f"ERROR: (ResourceNotFound) The Resource {name} was not found.")
        if "start" in cmd:
            return json.dumps({"name": "ca-varsity-smoke-abc"})
        if "execution" in cmd:
            return "Failed"
        if "show" in cmd:
            image, sandbox = state[name]
            return sandbox if "VARSITY_SANDBOX_IMAGE" in cmd[-3] else image
        if "update" in cmd:
            if stuck and name in stuck:
                return ""  # update accepted, state never moves
            image = cmd[cmd.index("--image") + 1] if "--image" in cmd else state[name][0]
            sandbox = state[name][1]
            if "--remove-env-vars" in cmd:
                sandbox = ""
            for part in cmd:
                if part.startswith("VARSITY_SANDBOX_IMAGE="):
                    sandbox = part.split("=", 1)[1]
            state[name] = (image, sandbox)
            return ""
        return ""

    return run


_OLD_STATE = {
    "ca-varsity-task": ("runtime:old", "sandbox@sha256:old"),
    "ca-varsity-reconcile": ("runtime:old", "sandbox@sha256:old"),
    "ca-varsity-sandbox": ("sandbox:old", ""),
    "ca-varsity-smoke": ("runtime:old", "sandbox@sha256:old"),
    "ca-varsity-task-app": ("runtime:old", "sandbox@sha256:old"),
    "ca-varsity-sandbox-app": ("sandbox:old", ""),
    "ca-varsity-sandbox-rust-app": ("sandbox-rust:old", ""),
}


def test_capture_and_rollback_restore_every_workload() -> None:
    """#83: rollback restores + verifies the whole deployed set."""
    state = dict(_OLD_STATE)
    calls: list[list[str]] = []
    runner = _workload_runner(state, calls)
    previous = rollback_watch.capture_previous(runner, "rg-agent-crew-varsity")
    assert previous["receiver_revision"] == "rev-old"
    assert rollback_watch.DEFAULT_APP == "ca-varsity-receiver"
    captured_apps = {
        workload["name"]
        for workload in previous["workloads"]
        if workload["kind"] == "app"
    }
    assert captured_apps == {
        "ca-varsity-task-app",
        "ca-varsity-sandbox-app",
        "ca-varsity-sandbox-rust-app",
    }
    assert {w["name"] for w in previous["workloads"]} == set(_OLD_STATE)

    # Deploy moves everything to the failed release.
    for name in state:
        image, sandbox = state[name]
        state[name] = (
            image.replace("old", "new"),
            sandbox.replace("old", "new"),
        )
    code = rollback_watch.watch(
        "rg-agent-crew-varsity",
        "ca-varsity-receiver",
        "rev-new",
        "",
        watch_seconds=0,
        poll_seconds=0,
        runner=runner,
        sleep=lambda _: None,
        previous_state=previous,
    )
    assert code == rollback_watch.EXIT_ROLLED_BACK
    assert state == _OLD_STATE  # nothing left on the failed release
    updates = [cmd for cmd in calls if "update" in cmd]
    assert {cmd[cmd.index("-n") + 1] for cmd in updates} == set(_OLD_STATE)


def test_rollback_verify_mismatch_is_loud() -> None:
    state = {name: (image.replace("old", "new"), sandbox.replace("old", "new"))
             for name, (image, sandbox) in _OLD_STATE.items()}
    calls: list[list[str]] = []
    runner = _workload_runner(state, calls, stuck={"ca-varsity-task-app"})
    previous = {
        "receiver_revision": "rev-old",
        "workloads": [
            {"kind": kind, "name": name, "image": image, "sandbox_image": sandbox}
            for (kind, name, _required), (image, sandbox) in zip(
                rollback_watch.WORKLOADS, _OLD_STATE.values(), strict=True
            )
        ],
    }
    try:
        rollback_watch.rollback(
            runner, "rg-agent-crew-varsity", "ca-varsity-receiver",
            "rev-old", "rev-new", previous_state=previous,
        )
    except RuntimeError as exc:
        assert "ca-varsity-task-app" in str(exc)
        assert "verify" in str(exc)
    else:
        raise AssertionError("unverified rollback must fail loud")
    # Every other workload was still restored despite the stuck one.
    assert state["ca-varsity-task"] == _OLD_STATE["ca-varsity-task"]


def test_capture_absent_optional_skipped_required_fails() -> None:
    state = dict(_OLD_STATE)
    calls: list[list[str]] = []
    runner = _workload_runner(
        state, calls, absent={"ca-varsity-smoke", "ca-varsity-sandbox-app"}
    )
    previous = rollback_watch.capture_previous(runner, "rg-agent-crew-varsity")
    names = {w["name"] for w in previous["workloads"]}
    assert "ca-varsity-smoke" not in names
    assert "ca-varsity-task" in names

    runner = _workload_runner(state, calls, absent={"ca-varsity-task"})
    try:
        rollback_watch.capture_previous(runner, "rg-agent-crew-varsity")
    except RuntimeError:
        pass
    else:
        raise AssertionError("required workload capture failure must fail loud")


def test_images_workflow_captures_and_restores_all() -> None:
    workflow = (
        Path(__file__).parents[1] / ".github" / "workflows" / "images.yml"
    ).read_text()
    assert "--capture-previous previous-state.json" in workflow
    assert "--previous-state previous-state.json" in workflow
    # Deploy speed (Dec 21, 2026): workload updates run
    # concurrently, every pid waited, failures named.
    assert 'wait "${pids[$i]}"' in workflow
    assert "updates failed:" in workflow
    assert rollback_watch.DEFAULT_POLL_SECONDS == 10


def test_capture_optional_auth_error_fails_loud() -> None:
    """#93: only ResourceNotFound means absent; auth failure must
    fail capture before the deploy moves anything."""
    state = dict(_OLD_STATE)
    calls: list[list[str]] = []
    base = _workload_runner(state, calls)

    def run(cmd: list[str]) -> str:
        if "ca-varsity-task-app" in cmd and "show" in cmd:
            raise RuntimeError("ERROR: (AuthorizationFailed) no access")
        return base(cmd)

    try:
        rollback_watch.capture_previous(run, "rg-agent-crew-varsity")
    except RuntimeError as exc:
        assert "AuthorizationFailed" in str(exc)
    else:
        raise AssertionError("auth error at capture must fail loud")


def test_rollback_only_restores_without_smoke() -> None:
    """#92: deploy-step failure restores the captured set directly,
    tolerating a new revision that never landed."""
    state = {name: (image.replace("old", "new"), sandbox.replace("old", "new"))
             for name, (image, sandbox) in _OLD_STATE.items()}
    calls: list[list[str]] = []
    base = _workload_runner(state, calls)

    def run(cmd: list[str]) -> str:
        if cmd[2] == "revision" and cmd[3] == "deactivate":
            raise RuntimeError(
                "ERROR: (ResourceNotFound) revision rev-new was not found."
            )
        if cmd[2] == "revision" and cmd[3] == "list":
            return "rev-old"
        return base(cmd)

    previous = {
        "receiver_revision": "rev-old",
        "workloads": [
            {"kind": kind, "name": name, "image": image, "sandbox_image": sandbox}
            for (kind, name, _required), (image, sandbox) in zip(
                rollback_watch.WORKLOADS, _OLD_STATE.values(), strict=True
            )
        ],
    }
    code = rollback_watch.rollback_only(
        run, "rg-agent-crew-varsity", "ca-varsity-receiver",
        "rev-old", "rev-new", previous_state=previous,
    )
    assert code == rollback_watch.EXIT_HEALTHY
    assert state == _OLD_STATE
    assert not any("start" in cmd for cmd in calls)  # no smoke


def test_images_workflow_rolls_back_on_deploy_step_failure() -> None:
    workflow = (
        Path(__file__).parents[1] / ".github" / "workflows" / "images.yml"
    ).read_text()
    assert "--rollback-only" in workflow
    assert "steps.watch.outcome == 'skipped'" in workflow
    assert "steps.last-good.outcome == 'success'" in workflow
    # Optional-workload checks distinguish not-found from other errors.
    assert '"(ResourceNotFound)"' in workflow
    assert ">/dev/null 2>&1; then" not in workflow


def test_rollback_removes_sandbox_env_absent_before_deploy() -> None:
    """Whole set: env absent at capture, set by deploy, must be
    removed on rollback -- restoring only the image would leave
    the old release launching the failed sandbox. The sandbox
    workloads never get the env from deploy, so they are not
    touched for it."""
    old = {
        name: (image, "") for name, (image, _sandbox) in _OLD_STATE.items()
    }
    state = {
        name: (
            image.replace("old", "new"),
            "sandbox@sha256:new"
            if name in rollback_watch._SANDBOX_ENV_WORKLOADS
            else "",
        )
        for name, (image, _sandbox) in old.items()
    }
    calls: list[list[str]] = []
    runner = _workload_runner(state, calls)
    previous = {
        "receiver_revision": "rev-old",
        "workloads": [
            {"kind": kind, "name": name, "image": image, "sandbox_image": sandbox}
            for (kind, name, _required), (image, sandbox) in zip(
                rollback_watch.WORKLOADS, old.values(), strict=True
            )
        ],
    }
    rollback_watch.rollback(
        runner, "rg-agent-crew-varsity", "ca-varsity-receiver",
        "rev-old", "rev-new", previous_state=previous,
    )
    assert state == old
    removals = {
        cmd[cmd.index("-n") + 1]
        for cmd in calls
        if "--remove-env-vars" in cmd
    }
    assert removals == set(rollback_watch._SANDBOX_ENV_WORKLOADS)


def test_capture_no_active_receiver_revision_fails() -> None:
    """No previous revision means no rollback target: capture must
    fail before the deploy moves anything, not after."""
    state = dict(_OLD_STATE)
    calls: list[list[str]] = []
    base = _workload_runner(state, calls)

    def run(cmd: list[str]) -> str:
        if cmd[2] == "revision" and cmd[3] == "list":
            return ""
        return base(cmd)

    try:
        rollback_watch.capture_previous(run, "rg-agent-crew-varsity")
    except RuntimeError as exc:
        assert "no active revision" in str(exc)
    else:
        raise AssertionError("capture without a rollback target must fail")


def test_capture_optional_workload_without_image_fails() -> None:
    """An existing optional workload with an unreadable image is
    still updated by deploy; skipping it at capture would leave
    it out of the rollback set."""
    state = dict(_OLD_STATE)
    state["ca-varsity-smoke"] = ("", "")
    calls: list[list[str]] = []
    runner = _workload_runner(state, calls)
    try:
        rollback_watch.capture_previous(runner, "rg-agent-crew-varsity")
    except RuntimeError as exc:
        assert "ca-varsity-smoke" in str(exc)
    else:
        raise AssertionError("unreadable optional image must fail capture")
