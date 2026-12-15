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
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

EXIT_HEALTHY = 0
EXIT_ROLLED_BACK = 1
EXIT_CANNOT_VERIFY = 2

DEFAULT_RESOURCE_GROUP = "rg-agent-crew-varsity"
DEFAULT_APP = "ca-varsity-receiver"
DEFAULT_JOB = "ca-varsity-smoke"
DEFAULT_WATCH_SECONDS = 600  # 10 minutes: the smoke Job should finish in one or two
DEFAULT_POLL_SECONDS = 30


def _run(cmd: list[str]) -> str:
    """Run a command (no shell), return stdout, raise on failure."""
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc.stdout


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


def rollback(
    runner,
    resource_group: str,
    app: str,
    previous: str,
    new: str,
    job: str = DEFAULT_JOB,
    previous_sandbox_image: str = "",
) -> None:
    """Reactivate the last good revision, then deactivate the new one.

    Also restores the smoke Job's VARSITY_SANDBOX_IMAGE to the
    pre-deploy digest when one was captured, so a rolled-back
    deploy does not leave smoke/canary launching the new sandbox.
    """
    runner(
        ["az", "containerapp", "revision", "activate",
         "-g", resource_group, "-n", app, "--revision", previous]
    )
    runner(
        ["az", "containerapp", "revision", "deactivate",
         "-g", resource_group, "-n", app, "--revision", new]
    )
    if previous_sandbox_image:
        runner(
            ["az", "containerapp", "job", "update",
             "-g", resource_group, "-n", job,
             "--set-env-vars", f"VARSITY_SANDBOX_IMAGE={previous_sandbox_image}"]
        )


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
) -> int:
    """Start the smoke Job; roll back unless it succeeds.

    Returns an exit code: 0 healthy, 1 rolled back, 2 cannot verify.
    """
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
    parser.add_argument("--new-revision", required=True)
    parser.add_argument("--previous-revision", required=True)
    parser.add_argument("--previous-sandbox-image", default="")
    parser.add_argument("--watch-seconds", type=int, default=DEFAULT_WATCH_SECONDS)
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    args = parser.parse_args(argv)
    return watch(
        args.resource_group,
        args.app,
        args.new_revision,
        args.previous_revision,
        watch_seconds=args.watch_seconds,
        poll_seconds=args.poll_seconds,
        job=args.job,
        previous_sandbox_image=args.previous_sandbox_image,
    )


if __name__ == "__main__":
    raise SystemExit(main())
