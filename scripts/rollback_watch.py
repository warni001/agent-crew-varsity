#!/usr/bin/env python3
"""Watch a new Container Apps revision after deploy; roll it back if unhealthy.

Adapted from agent-crew's scripts/rollback_watch.py (the working
model: auto-deploy Nov 19, 2026; rollback on failed smoke verified
live Dec 2, 2026). Varsity's smoke Job writes no ledger event, so
health is the smoke execution alone:

- the smoke Job execution Succeeded means healthy.
- the execution Failed/Cancelled, or never finishes inside the
  watch window, means the new image cannot prove itself: roll back
  to the previous revision, deactivate the new one, exit 1 loud.
- the Job cannot be started or its status cannot be read means
  unverifiable: exit 2 loud, NO rollback. Rolling back on an
  unverifiable signal would revert healthy deploys (e.g. the smoke
  Job does not exist yet because deploy.sh has not created it, or
  the deploy SP lacks a permission).

The deploy updates every workload, so rollback restores every
workload (issue #83): before any update, ``--capture-previous``
records the receiver's previous revision plus each app/job's
image and VARSITY_SANDBOX_IMAGE env; rollback reactivates the
receiver revision, restores every other workload's image/env,
and verifies the whole set by reading it back. A workload absent
at capture (smoke/task-app/sandbox-app before deploy.sh creates
them) is skipped by both deploy and rollback; a required workload
that cannot be captured fails the capture before anything moves.

Exit codes: 0 healthy (deploy stands), 1 unhealthy and rolled
back, 2 cannot verify (no previous revision, smoke Job could not
be started, status unreadable) — no rollback happens on 2.

Prerequisite: the deploy service principal is Contributor on the
resource group (deploy.sh ensures it), which covers Job start,
status, and revision activate/deactivate.

Limitations (shortcut: one level of rollback): if the previous
revision is also bad, this does not help — a human still has to
intervene.
"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

EXIT_HEALTHY = 0
EXIT_ROLLED_BACK = 1
EXIT_CANNOT_VERIFY = 2

# Deployment names derive from BASE_NAME / RESOURCE_GROUP (or RG)
# config (issue #247); unset preserves the live deployment exactly.
# Standalone script: same derivation as varsity/deployment.py,
# carried locally because workflows run this file directly.
BASE_NAME = os.environ.get("BASE_NAME", "").strip() or "varsity"
DEFAULT_RESOURCE_GROUP = (
    os.environ.get("RESOURCE_GROUP", "").strip()
    or os.environ.get("RG", "").strip()
    or "rg-agent-crew-varsity"
)


def _name(suffix: str) -> str:
    return f"ca-{BASE_NAME}-{suffix}"


DEFAULT_APP = _name("receiver")
DEFAULT_JOB = _name("smoke")
DEFAULT_WATCH_SECONDS = 600  # 10 minutes: the smoke Job should finish in one or two
DEFAULT_POLL_SECONDS = 10

# Every workload the images.yml deploy updates besides the receiver
# revision itself: (kind, name, required). Required workloads are
# updated unconditionally, so capture must read them or fail before
# the deploy moves anything; optional ones are warn-skipped by the
# deploy when absent, so capture records them absent and rollback
# skips them.
WORKLOADS = (
    ("job", _name("task"), True),
    ("job", _name("reconcile"), True),
    ("job", _name("sandbox"), True),
    ("job", _name("smoke"), False),
    ("app", _name("task-app"), False),
    ("app", _name("sandbox-app"), False),
    ("app", _name("sandbox-rust-app"), False),
)

# Workloads the deploy sets VARSITY_SANDBOX_IMAGE on (images.yml
# "Update the Jobs"). If the env was absent at capture, rollback
# must remove the value the deploy added -- restoring only the
# image would leave the old release launching the new sandbox.
# The sandbox workloads themselves never get the env from deploy,
# so an absent captured value there is left untouched.
_SANDBOX_ENV_WORKLOADS = frozenset(
    {_name("task"), _name("reconcile"), _name("smoke"), _name("task-app")}
)

_IMAGE_QUERY = "properties.template.containers[0].image"


def _env_query(var: str) -> str:
    return (
        "properties.template.containers[0].env"
        f"[?name=='{var}'].value | [0]"
    )


# Env vars the deploy records on workloads (issue #183: the task
# Job's rust env is the pending rust-app target). Capture/restore
# must move them with the images or a rollback leaves the pending
# record pointing at the failed release.
_ENV_VARS = (
    ("VARSITY_SANDBOX_IMAGE", "sandbox_image", _SANDBOX_ENV_WORKLOADS),
    (
        "VARSITY_SANDBOX_RUST_IMAGE",
        "sandbox_rust_image",
        frozenset({_name("task")}),
    ),
)


def _run(cmd: list[str]) -> str:
    """Run a command (no shell), return stdout, raise on failure."""
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc.stdout


def _show(runner, resource_group: str, kind: str, name: str, query: str) -> str:
    cmd = ["az", "containerapp"]
    if kind == "job":
        cmd.append("job")
    cmd += ["show", "-g", resource_group, "-n", name, "--query", query, "-o", "tsv"]
    return runner(cmd).strip()


def capture_previous(runner, resource_group: str, app: str = DEFAULT_APP) -> dict:
    """Pre-deploy state for every workload the deploy will move.

    Receiver: newest active revision (latestReadyRevisionName is
    null at scale-to-zero; sort active revisions by createdTime).
    Each other workload: image + VARSITY_SANDBOX_IMAGE env.
    """
    # Independent reads, run concurrently: 13 serial az calls
    # measured 22s of deploy time (Dec 21, 2026). Results and
    # error precedence stay in the original order.
    def read_revision() -> str:
        return runner(
            ["az", "containerapp", "revision", "list",
             "-g", resource_group, "-n", app,
             "--query",
             "sort_by([?properties.active==`true`], &properties.createdTime)[-1].name",
             "-o", "tsv"]
        ).strip()

    def read_workload(kind: str, name: str) -> tuple[str, dict]:
        return (
            _show(runner, resource_group, kind, name, _IMAGE_QUERY),
            {
                field: _show(runner, resource_group, kind, name, _env_query(var))
                for var, field, _workloads in _ENV_VARS
            },
        )

    with ThreadPoolExecutor(max_workers=1 + len(WORKLOADS)) as pool:
        revision_future = pool.submit(read_revision)
        workload_futures = [
            pool.submit(read_workload, kind, name)
            for kind, name, _required in WORKLOADS
        ]
        previous_revision = revision_future.result()
        if not previous_revision:
            # No active revision to roll back to: fail capture, before
            # the deploy moves anything, instead of deploying into a
            # state the watch can only report unverifiable (exit 2,
            # no rollback) after the whole set has moved.
            raise RuntimeError("capture: receiver has no active revision")
        workloads = []
        for (kind, name, required), future in zip(
            WORKLOADS, workload_futures, strict=True
        ):
            try:
                image, env_values = future.result()
            except RuntimeError as exc:
                # Only an explicit not-found means absent (issue #93):
                # an auth/transient CLI failure must fail capture before
                # anything moves, or rollback silently skips a workload
                # the deploy then updates.
                if required or "(ResourceNotFound)" not in str(exc):
                    raise
                print(
                    f"warning: {name} absent at capture; rollback will skip it",
                    file=sys.stderr,
                )
                continue
            if not image:
                # The workload exists (show succeeded) but its image is
                # unreadable: deploy will still update it, so skipping
                # it here would leave it out of the rollback set.
                raise RuntimeError(f"capture: {name} reported no image")
            workloads.append(
                {
                    "kind": kind,
                    "name": name,
                    "image": image,
                    # az tsv prints an empty line for a missing env var;
                    # the sandbox workloads carry no sandbox env.
                    **env_values,
                }
            )
    return {"receiver_revision": previous_revision, "workloads": workloads}


def start_smoke_job(runner, resource_group: str, job: str) -> str:
    """Start one smoke Job execution; return its ARM execution name."""
    out = runner(
        ["az", "containerapp", "job", "start",
         "-g", resource_group, "-n", job, "-o", "json"]
    )
    execution = json.loads(out).get("name") if out.strip() else None
    if not isinstance(execution, str) or not execution:
        raise RuntimeError(f"smoke Job start returned no execution name: {out!r}")
    return execution


def job_execution_status(runner, resource_group: str, job: str, execution: str) -> str:
    """Status of one Job execution: Running, Succeeded, Failed."""
    out = runner(
        ["az", "containerapp", "job", "execution", "show",
         "-g", resource_group, "-n", job,
         "--job-execution-name", execution,
         "--query", "properties.status", "-o", "tsv"]
    ).strip()
    if not out:
        raise RuntimeError(f"no status for Job execution {execution}")
    return out


def _restore_workload(runner, resource_group: str, workload: dict) -> None:
    cmd = ["az", "containerapp"]
    if workload["kind"] == "job":
        cmd.append("job")
    cmd += [
        "update", "-g", resource_group, "-n", workload["name"],
        "--image", workload["image"],
    ]
    set_vars = [
        f"{var}={workload[field]}"
        for var, field, _workloads in _ENV_VARS
        if workload.get(field)
    ]
    remove_vars = [
        var
        for var, field, workloads in _ENV_VARS
        if not workload.get(field) and workload["name"] in workloads
    ]
    # Absent before deploy, set by deploy: remove it, or the
    # restored release still launches the failed sandbox / keeps
    # the failed pending rust target.
    if set_vars:
        cmd += ["--set-env-vars", *set_vars]
    if remove_vars:
        cmd += ["--remove-env-vars", *remove_vars]
    runner(cmd)


def _verify_workload(runner, resource_group: str, workload: dict) -> None:
    image = _show(
        runner, resource_group, workload["kind"], workload["name"], _IMAGE_QUERY
    )
    if image != workload["image"]:
        raise RuntimeError(
            f"rollback verify: {workload['name']} image {image!r} "
            f"!= previous {workload['image']!r}"
        )
    for var, field, workloads in _ENV_VARS:
        if not (workload.get(field) or workload["name"] in workloads):
            continue
        # Exact env, including absent: a leftover new env on a
        # restored workload is a mixed deployment.
        got = _show(
            runner,
            resource_group,
            workload["kind"],
            workload["name"],
            _env_query(var),
        )
        if got != (workload.get(field) or ""):
            raise RuntimeError(
                f"rollback verify: {workload['name']} {var} {got!r} "
                f"!= previous {workload.get(field)!r}"
            )


def rollback(
    runner,
    resource_group: str,
    app: str,
    previous: str,
    new: str,
    job: str = DEFAULT_JOB,
    previous_sandbox_image: str = "",
    previous_state: dict | None = None,
) -> None:
    """Restore the whole pre-deploy set, then verify it by reading.

    Receiver revision reactivated, new one deactivated; every
    captured workload's image/env restored. Every restore is
    attempted even if one fails, and verification reads the whole
    set back: a reported rollback must not leave the queue
    consumer, HTTP sandbox, reconcile, or smoke on the failed
    release (issue #83). Failures aggregate into one loud error.
    Without captured state, the legacy smoke-env restore applies.
    """
    errors: list[str] = []
    workloads = list((previous_state or {}).get("workloads") or [])
    for cmd in (
        ["az", "containerapp", "revision", "activate",
         "-g", resource_group, "-n", app, "--revision", previous],
        ["az", "containerapp", "revision", "deactivate",
         "-g", resource_group, "-n", app, "--revision", new],
    ):
        try:
            runner(cmd)
        except RuntimeError as exc:
            # Deploy-step failure can precede the new revision
            # existing (issue #92); deactivating a nonexistent
            # revision is already the desired state, and the
            # active-revision verify below still proves it.
            if cmd[3] == "deactivate" and "(ResourceNotFound)" in str(exc):
                continue
            errors.append(str(exc))
    for workload in workloads:
        try:
            _restore_workload(runner, resource_group, workload)
        except RuntimeError as exc:
            errors.append(f"{workload['name']}: {exc}")
    if previous_sandbox_image and not any(
        workload["name"] == job for workload in workloads
    ):
        try:
            runner(
                ["az", "containerapp", "job", "update",
                 "-g", resource_group, "-n", job,
                 "--set-env-vars",
                 f"VARSITY_SANDBOX_IMAGE={previous_sandbox_image}"]
            )
        except RuntimeError as exc:
            errors.append(f"{job}: {exc}")
    for workload in workloads:
        try:
            _verify_workload(runner, resource_group, workload)
        except RuntimeError as exc:
            errors.append(str(exc))
    if previous_state is not None:
        try:
            active = runner(
                ["az", "containerapp", "revision", "list",
                 "-g", resource_group, "-n", app,
                 "--query", "[?properties.active==`true`].name",
                 "-o", "tsv"]
            ).split()
            if previous not in active or new in active:
                errors.append(
                    f"rollback verify: {app} active revisions {active} "
                    f"do not show {previous} active and {new} inactive"
                )
        except RuntimeError as exc:
            errors.append(str(exc))
    if errors:
        raise RuntimeError("rollback incomplete: " + "; ".join(errors))


def rollback_only(
    runner,
    resource_group: str,
    app: str,
    previous_revision: str,
    new_revision: str,
    previous_state: dict | None = None,
) -> int:
    """Roll back without smoke (issue #92): a deploy step failed.

    The workflow's update steps can fail partway, skipping the
    smoke watch; this restores the captured set directly and
    verifies it. Exit 0 means restoration verified (the original
    step failure still fails the job); exit 1 means rollback
    itself failed loud; exit 2 means no captured state to restore.
    """
    if not previous_revision and previous_state:
        previous_revision = str(previous_state.get("receiver_revision") or "")
    if not previous_revision:
        print("cannot roll back: no captured previous revision", file=sys.stderr)
        return EXIT_CANNOT_VERIFY
    try:
        rollback(
            runner, resource_group, app, previous_revision, new_revision,
            previous_state=previous_state,
        )
    except RuntimeError as exc:
        print(f"rollback failed: {exc}", file=sys.stderr)
        return EXIT_ROLLED_BACK
    print(f"rolled back to {previous_revision}; restoration verified.")
    return EXIT_HEALTHY


def watch(
    resource_group: str,
    app: str,
    new_revision: str,
    previous_revision: str,
    watch_seconds: int = DEFAULT_WATCH_SECONDS,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
    runner=_run,
    sleep=time.sleep,
    now=lambda: datetime.now(timezone.utc),
    job: str = DEFAULT_JOB,
    previous_sandbox_image: str = "",
    previous_state: dict | None = None,
) -> int:
    """Start the smoke Job; roll back unless it succeeds.

    Returns an exit code: 0 healthy, 1 rolled back, 2 cannot verify.
    """
    if not previous_revision and previous_state:
        previous_revision = str(previous_state.get("receiver_revision") or "")
    if not previous_revision or previous_revision == new_revision:
        print(
            "cannot roll back: no usable previous revision "
            f"(previous={previous_revision!r}, new={new_revision!r})",
            file=sys.stderr,
        )
        return EXIT_CANNOT_VERIFY
    try:
        execution = start_smoke_job(runner, resource_group, job)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        print(f"cannot verify new revision: {exc}", file=sys.stderr)
        return EXIT_CANNOT_VERIFY

    print(f"smoke Job execution {execution} started for revision {new_revision}.")
    deadline = now() + timedelta(seconds=watch_seconds)
    verdict = "smoke-timed-out"
    while True:
        try:
            status = job_execution_status(runner, resource_group, job, execution)
        except Exception as exc:
            print(f"cannot verify new revision: {exc}", file=sys.stderr)
            return EXIT_CANNOT_VERIFY
        if status == "Succeeded":
            print(
                f"revision {new_revision} is healthy "
                f"(smoke Job {execution} succeeded)."
            )
            return EXIT_HEALTHY
        if status in {"Failed", "Cancelled"}:
            verdict = "smoke-failed"
            break
        if now() >= deadline:
            break
        sleep(poll_seconds)

    print(f"revision {new_revision} is unhealthy: {verdict}. Rolling back to {previous_revision}.")
    try:
        rollback(
            runner, resource_group, app, previous_revision, new_revision,
            job=job, previous_sandbox_image=previous_sandbox_image,
            previous_state=previous_state,
        )
    except RuntimeError as exc:
        print(f"rollback failed: {exc}", file=sys.stderr)
        return EXIT_ROLLED_BACK
    print(f"rolled back to {previous_revision}; new revision {new_revision} deactivated.")
    return EXIT_ROLLED_BACK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource-group", default=DEFAULT_RESOURCE_GROUP)
    parser.add_argument("--app", default=DEFAULT_APP)
    parser.add_argument("--job", default=DEFAULT_JOB)
    parser.add_argument("--new-revision", default="")
    parser.add_argument("--previous-revision", default="")
    parser.add_argument("--previous-sandbox-image", default="")
    parser.add_argument(
        "--capture-previous",
        default="",
        help="capture pre-deploy state for every workload to this JSON path",
    )
    parser.add_argument(
        "--previous-state",
        default="",
        help="JSON captured by --capture-previous; rollback restores it all",
    )
    parser.add_argument(
        "--rollback-only",
        action="store_true",
        help="restore captured state without smoke (deploy step failed)",
    )
    parser.add_argument("--watch-seconds", type=int, default=DEFAULT_WATCH_SECONDS)
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    args = parser.parse_args(argv)
    if args.capture_previous:
        state = capture_previous(_run, args.resource_group, args.app)
        with open(args.capture_previous, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
        print(
            f"captured previous state: receiver revision "
            f"{state['receiver_revision']!r}, "
            f"{len(state['workloads'])} workloads"
        )
        return EXIT_HEALTHY
    if not args.new_revision:
        parser.error("--new-revision is required unless --capture-previous")
    previous_state = None
    if args.previous_state:
        with open(args.previous_state, encoding="utf-8") as handle:
            previous_state = json.load(handle)
    if args.rollback_only:
        return rollback_only(
            _run,
            args.resource_group,
            args.app,
            args.previous_revision,
            args.new_revision,
            previous_state=previous_state,
        )
    return watch(
        args.resource_group,
        args.app,
        args.new_revision,
        args.previous_revision,
        watch_seconds=args.watch_seconds,
        poll_seconds=args.poll_seconds,
        job=args.job,
        previous_sandbox_image=args.previous_sandbox_image,
        previous_state=previous_state,
    )


if __name__ == "__main__":
    raise SystemExit(main())
