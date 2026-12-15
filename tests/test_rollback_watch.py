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
