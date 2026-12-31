#!/usr/bin/env python3
"""Roll Container Apps to the Job-template images when no work is live.

Issue #183: a merge deploy updates Job templates immediately
(running executions untouched) and records the pending release
there -- runtime image on ca-varsity-task, sandbox image on
ca-varsity-sandbox, rust image in the task Job's
VARSITY_SANDBOX_RUST_IMAGE env. This reconciler is the only app
roller: invoked inline by the merge deploy and again by the
repository_dispatch a settlement sends. It derives targets and
liveness from trusted Azure/Table state, never from a dispatch
payload, so duplicate or lost wake-ups are safe: a lost dispatch
self-heals on the next settlement or merge.

Liveness is the admission journal (control partition, admission:*
rows): STARTING/RUNNING/OUTCOME_RECORDED block the roll (an
execution exists a roll could SIGTERM), except STARTING older
than 5 minutes and RUNNING past the claim-stale bound (the
configured task limit plus its margin, varsity/durations.py --
the same bound admission.py uses to presume a start/claim dead;
the configured limit is discovered from the live task-job env,
never re-typed here). Queued statuses
(PENDING_FENCE/ADMITTED/START_FAILED) do
not block: nothing has started, the journal survives the roll,
and blocking on them deadlocks queue against roll. The
spend-unresolved flag alone does not block: it marks
a model request, and a wedged flag with no live admission must
not freeze deploys. If liveness cannot be read, the roll defers
-- never roll blind.

Exit codes: 0 rolled / already current / deferred (pending stays
in the Job templates for the next wake-up), 1 smoke failed and
the previous release was restored, 2 cannot verify (smoke Job
could not start or be read; no rollback on an unverifiable
signal, matching rollback_watch.py).

Release manifest (Wave 0 deployment slice, manifest first): a
control-partition row in the spend table records desired,
verified, in-progress, and rejected (smoke-failed) target sets.
The reconciler writes in-progress before rolling, verified only
after smoke succeeds, and rejected after a rollback, so an
interrupted or failed roll is visible state instead of folklore
and a rejected release is not re-rolled on the next wake-up.
If the manifest cannot be read or written, the roll defers:
never roll unrecorded. Deployment ownership is a lease on the
same row (lock_owner/lock_expires, 15 minutes): a second
reconciler defers while a live lease stands, and an expired
lease is taken over. shortcut: lease acquisition is
read-then-write without ETag compare-and-swap; upgrade to
--if-match conditional merge if two reconcilers ever race
inside the same second.

shortcut: an admission claimed between the last liveness check
and an app update can still be rolled under; upgrade to a
claim-side fence (admission refuses to claim while a roll is
recorded pending) if that race ever bites.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

# varsity/durations.py is the one definition of the task-duration
# stack (issue #243) and is stdlib-only; file-load it because this
# script runs standalone (no varsity package installed, and
# varsity/__init__ pulls the full runtime).
_DURATIONS_SPEC = importlib.util.spec_from_file_location(
    "varsity_durations",
    Path(__file__).resolve().parents[1] / "varsity" / "durations.py",
)
assert _DURATIONS_SPEC is not None and _DURATIONS_SPEC.loader is not None
_durations = importlib.util.module_from_spec(_DURATIONS_SPEC)
_DURATIONS_SPEC.loader.exec_module(_durations)

EXIT_OK = 0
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


TASK_JOB = _name("task")
RECONCILE_JOB = _name("reconcile")
SANDBOX_JOB = _name("sandbox")
SMOKE_JOB = _name("smoke")
TASK_APP = _name("task-app")
SANDBOX_APP = _name("sandbox-app")
RUST_SANDBOX_APP = _name("sandbox-rust-app")
RECEIVER = _name("receiver")
SMOKE_WATCH_SECONDS = 600
SMOKE_POLL_SECONDS = 10

# App -> which pending target it rolls to. Order matters only for
# the mid-roll race: task-app (admissions) and receiver (webhooks)
# roll last.
APPS = (
    (RUST_SANDBOX_APP, "rust"),
    (SANDBOX_APP, "sandbox"),
    (TASK_APP, "runtime"),
    (RECEIVER, "runtime"),
)

# Only statuses with an execution a roll could SIGTERM block.
# pending_fence/admitted/start_failed are durable journal queue
# state with nothing started; the journal survives the roll and
# the new consumer drives them (control.py AdmissionStatus).
# Counting queued work as live would deadlock: the queue waits
# for the roll, the roll waits for the queue.
_ACTIVE = frozenset({"starting", "running", "outcome_recorded"})
# Every status control.py AdmissionStatus can write. Anything
# else is unknown state and fails closed: treated as live work
# (Wave 0 deployment slice, issue #218).
_KNOWN = _ACTIVE | frozenset(
    {"pending_fence", "admitted", "start_failed", "refused", "settled"}
)
_STARTING_STALE = timedelta(minutes=5)
# Deployment-ownership lease duration (lock_owner/lock_expires on
# the release-manifest row). scripts/lease.py imports this so
# deploy.sh and the reconciler share the one duration (issue #234).
LEASE_DURATION = timedelta(minutes=15)
# Default claim-stale (configured task limit unset); reconcile()
# discovers the live configured limit and derives from it instead.
_CLAIM_STALE = _durations.CLAIM_STALE_AFTER
_IMAGE_RE = re.compile(r"^[\w./-]+(?::[\w.-]+)?@sha256:[0-9a-f]{64}$")
_IMAGE_QUERY = "properties.template.containers[0].image"


def _run(cmd: list[str], env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, **(env or {})},
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"{proc.stderr.strip()}"
        )
    return proc.stdout


def _show(runner, rg: str, kind: str, name: str, query: str) -> str:
    cmd = ["az", "containerapp"]
    if kind == "job":
        cmd.append("job")
    cmd += ["show", "-g", rg, "-n", name, "--query", query, "-o", "tsv"]
    return runner(cmd).strip()


def _env_value(runner, rg: str, kind: str, name: str, var: str) -> str:
    return _show(
        runner,
        rg,
        kind,
        name,
        "properties.template.containers[0].env"
        f"[?name=='{var}'].value | [0]",
    )


def _claim_stale(runner, rg: str) -> timedelta:
    """Claim-stale derived from the live configured task limit.

    The task Job template env carries VARSITY_TASK_LIMIT_MINUTES
    (bicep-wired); absent (pre-#243 template) means the durations
    default. An invalid live value raises, and the caller defers:
    never roll on a guessed bound.
    """
    raw = _env_value(
        runner, rg, "job", "ca-varsity-task",
        _durations.TASK_LIMIT_ENV,
    )
    if not raw:
        return _CLAIM_STALE
    limit = _durations.task_limit_from_env({_durations.TASK_LIMIT_ENV: raw})
    return _durations.claim_stale_after(limit)


def pending_targets(runner, rg: str) -> dict[str, str]:
    """Target images from the Job templates (the pending record)."""
    targets = {
        "runtime": _show(runner, rg, "job", TASK_JOB, _IMAGE_QUERY),
        "sandbox": _show(runner, rg, "job", SANDBOX_JOB, _IMAGE_QUERY),
        "rust": _env_value(
            runner, rg, "job", TASK_JOB, "VARSITY_SANDBOX_RUST_IMAGE"
        ),
    }
    for key in ("runtime", "sandbox"):
        if not _IMAGE_RE.match(targets[key]):
            raise RuntimeError(
                f"pending {key} target is not digest-pinned: {targets[key]!r}"
            )
    if targets["rust"] and not _IMAGE_RE.match(targets["rust"]):
        raise RuntimeError(
            f"pending rust target is not digest-pinned: {targets['rust']!r}"
        )
    return targets


def current_apps(runner, rg: str) -> dict[str, str]:
    """App -> current image. Optional apps absent are skipped."""
    apps: dict[str, str] = {}
    for name, _key in APPS:
        try:
            image = _show(runner, rg, "app", name, _IMAGE_QUERY)
        except RuntimeError as exc:
            if name != RECEIVER and "(ResourceNotFound)" in str(exc):
                print(f"warning: {name} absent; skipping", file=sys.stderr)
                continue
            raise
        if not image:
            raise RuntimeError(f"{name} reported no image")
        apps[name] = image
    return apps


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def live_admissions(
    payloads: list[str], now: datetime,
    claim_stale: timedelta = _CLAIM_STALE,
) -> list[str]:
    """Admission ids whose journal status means work may be live."""
    live = []
    for payload in payloads:
        try:
            record = json.loads(payload)
        except (TypeError, ValueError):
            live.append("<unparseable admission row>")
            continue
        if not isinstance(record, dict):
            live.append("<incomplete admission row>")
            continue
        status = record.get("status")
        if status not in _KNOWN:
            live.append(
                f"<unknown status {status!r} "
                f"{record.get('admission_id') or ''}>".strip()
            )
            continue
        if status not in _ACTIVE:
            continue
        if status == "starting":
            updated = _parse_time(record.get("updated_at"))
            if updated is not None and now - updated >= _STARTING_STALE:
                continue
        if status == "running":
            since = _parse_time(record.get("claimed_at")) or _parse_time(
                record.get("updated_at")
            )
            if since is not None and now - since >= claim_stale:
                continue
        live.append(str(record.get("admission_id") or "<unknown>"))
    return live


def _table(runner, rg: str) -> tuple[str, str]:
    table_url = _env_value(
        runner, rg, "job", TASK_JOB, "VARSITY_SPEND_TABLE_URL"
    )
    parsed = urlparse(table_url)
    account = (parsed.hostname or "").split(".")[0]
    table = parsed.path.strip("/")
    if not account or not table:
        raise RuntimeError(f"cannot derive spend table from {table_url!r}")
    return account, table


def _table_cmd(runner, rg: str, base: list[str]) -> str:
    # Login auth only (deploy SP holds Storage Table Data
    # Contributor on the table via bicep). No account-key
    # fallback: key auth is disabled on the storage account,
    # and the dead fallback masked the real manifest-write
    # failure Dec 29, 2026. Errors surface to the caller,
    # which defers the roll.
    return runner([*base, "--auth-mode", "login"])


def _admission_payloads(runner, rg: str) -> list[str]:
    account, table = _table(runner, rg)
    out = _table_cmd(runner, rg, [
        "az", "storage", "entity", "query",
        "--account-name", account,
        "--table-name", table,
        "--filter",
        "PartitionKey eq 'control' and RowKey ge 'admission:' "
        "and RowKey lt 'admission;'",
        "--query", "items",
        "-o", "json",
    ])
    entities = json.loads(out)
    if not isinstance(entities, list):
        raise RuntimeError(f"admission query returned {type(entities).__name__}")
    # Journal payloads are 30k-char PayloadNN chunks (control.py
    # _entity/_from_entity); legacy rows carry a single "payload".
    return [
        "".join(
            str(entity[k]) for k in sorted(entity) if k.startswith("Payload")
        )
        or str(entity.get("payload") or "")
        for entity in entities
        if isinstance(entity, dict)
    ]


_MANIFEST_ROW = "release-manifest"


def manifest_read(runner, rg: str) -> dict:
    account, table = _table(runner, rg)
    out = _table_cmd(runner, rg, [
        "az", "storage", "entity", "query",
        "--account-name", account, "--table-name", table,
        "--filter",
        f"PartitionKey eq 'control' and RowKey eq '{_MANIFEST_ROW}'",
        "--query", "items", "-o", "json",
    ])
    entities = json.loads(out)
    if not isinstance(entities, list):
        # Only an empty list means no row; anything else is a
        # malformed response and must not bypass the
        # never-roll-unrecorded guard (Copilot review, Dec 29).
        raise RuntimeError("release manifest query not a list")
    if not entities:
        return {}
    entity = entities[0]
    payload = "".join(
        str(entity[k]) for k in sorted(entity) if k.startswith("Payload")
    ) or str(entity.get("payload") or "")
    record = json.loads(payload)
    if not isinstance(record, dict):
        raise RuntimeError("release manifest is not an object")
    return record


def manifest_write(runner, rg: str, record: dict, now) -> None:
    account, table = _table(runner, rg)
    record = {**record, "updated_at": now().isoformat()}
    # insert --if-exists merge: merge alone fails on the first
    # write, when no manifest row exists yet (Dec 29, 2026).
    _table_cmd(runner, rg, [
        "az", "storage", "entity", "insert", "--if-exists", "merge",
        "--account-name", account, "--table-name", table,
        "--entity", "PartitionKey=control", f"RowKey={_MANIFEST_ROW}",
        f"Payload00={json.dumps(record, sort_keys=True)}",
    ])



def _receiver_revision(runner, rg: str) -> str:
    revision = runner(
        ["az", "containerapp", "revision", "list",
         "-g", rg, "-n", RECEIVER,
         "--query",
         "sort_by([?properties.active==`true`], &properties.createdTime)[-1].name",
         "-o", "tsv"]
    ).strip()
    if not revision:
        raise RuntimeError("receiver has no active revision")
    return revision


def _active_revisions(runner, rg: str) -> list[str]:
    return runner(
        ["az", "containerapp", "revision", "list",
         "-g", rg, "-n", RECEIVER,
         "--query", "[?properties.active==`true`].name",
         "-o", "tsv"]
    ).split()


def _update_app(runner, rg: str, name: str, image: str, suffix: str,
                sandbox_image: str = "") -> None:
    cmd = ["az", "containerapp", "update", "-g", rg, "-n", name,
           "--image", image]
    if name == RECEIVER:
        cmd += ["--revision-suffix", suffix]
    if sandbox_image:
        cmd += ["--set-env-vars", f"VARSITY_SANDBOX_IMAGE={sandbox_image}"]
    runner(cmd)


def _restore(runner, rg: str, previous: dict[str, str],
             previous_revision: str, new_revision: str) -> None:
    """Restore apps and Jobs to the previous release, then verify.

    Previous Job images derive from the previous app images: the
    deploy sets task/reconcile/smoke Jobs and receiver/task-app
    to one runtime image, sandbox Job/app/env to one sandbox
    image, rust env to the rust app image.
    """
    errors: list[str] = []

    def attempt(label: str, cmd: list[str]) -> None:
        try:
            runner(cmd)
        except RuntimeError as exc:
            if "deactivate" in cmd and (
                "(ResourceNotFound)" in str(exc)
                or "(RevisionAlreadyInRequestedState)" in str(exc)
            ):
                # New revision never created or already inactive:
                # that is the desired end state for the new one.
                return
            # An activate conflict is never swallowed: in the
            # observed sequence (issue #259) it meant the
            # previous revision was NOT active,
            # deactivating the new one then left the receiver
            # with zero active revisions, and the verify loop
            # skipped the receiver, so the rollback reported
            # verified. Already-active is proven by the read
            # below, not assumed from the conflict.
            errors.append(f"{label}: {exc}")

    # Deactivate the new revision before activating the
    # previous one: in Single active-revision mode activating
    # the previous while the new one is active conflicts, and
    # that conflict must not be the thing standing between the
    # receiver and zero active revisions.
    attempt("deactivate new receiver revision",
            ["az", "containerapp", "revision", "deactivate",
             "-g", rg, "-n", RECEIVER, "--revision", new_revision])
    try:
        active = _active_revisions(runner, rg)
    except RuntimeError as exc:
        errors.append(f"read receiver active revisions: {exc}")
        active = []
    if active != [previous_revision]:
        # Receiver was not rolled, or a concurrent restore
        # already put the previous revision back: active is
        # already exactly the previous revision and activating
        # it would conflict for no reason. Anything else --
        # including zero active -- gets the activate attempt,
        # whose failure is a rollback error, and the verify
        # below is the authority either way.
        attempt("activate previous receiver revision",
                ["az", "containerapp", "revision", "activate",
                 "-g", rg, "-n", RECEIVER,
                 "--revision", previous_revision])
    prev_runtime = previous.get(TASK_APP) or previous[RECEIVER]
    prev_sandbox = previous.get(SANDBOX_APP, "")
    prev_rust = previous.get(RUST_SANDBOX_APP, "")
    for name, image in previous.items():
        if name == RECEIVER:
            continue  # revision activation above is the restore
        cmd = ["az", "containerapp", "update", "-g", rg, "-n", name,
               "--image", image]
        if name == TASK_APP and prev_sandbox:
            cmd += ["--set-env-vars",
                    f"VARSITY_SANDBOX_IMAGE={prev_sandbox}"]
        attempt(name, cmd)
    for job in (TASK_JOB, RECONCILE_JOB, SMOKE_JOB):
        cmd = ["az", "containerapp", "job", "update", "-g", rg, "-n", job,
               "--image", prev_runtime]
        env = []
        if prev_sandbox:
            env.append(f"VARSITY_SANDBOX_IMAGE={prev_sandbox}")
        if job == TASK_JOB and prev_rust:
            env.append(f"VARSITY_SANDBOX_RUST_IMAGE={prev_rust}")
        if env:
            cmd += ["--set-env-vars", *env]
        attempt(job, cmd)
    if prev_sandbox:
        attempt(SANDBOX_JOB,
                ["az", "containerapp", "job", "update", "-g", rg,
                 "-n", SANDBOX_JOB, "--image", prev_sandbox])
    for name, image in previous.items():
        if name == RECEIVER:
            continue
        try:
            got = _show(runner, rg, "app", name, _IMAGE_QUERY)
            if got != image:
                errors.append(f"verify {name}: {got!r} != previous {image!r}")
        except RuntimeError as exc:
            errors.append(f"verify {name}: {exc}")
    try:
        active = _active_revisions(runner, rg)
        if set(active) != {previous_revision}:
            errors.append(
                f"verify {RECEIVER}: active revisions {active} "
                f"!= previous [{previous_revision!r}]"
            )
    except RuntimeError as exc:
        errors.append(f"verify {RECEIVER}: {exc}")
    if errors:
        raise RuntimeError("rollback incomplete: " + "; ".join(errors))


def _smoke(runner, rg: str, sleep, now) -> str:
    """Start the smoke Job; return Succeeded/Failed/timed-out."""
    out = runner(
        ["az", "containerapp", "job", "start",
         "-g", rg, "-n", SMOKE_JOB, "-o", "json"]
    )
    execution = json.loads(out).get("name") if out.strip() else None
    if not isinstance(execution, str) or not execution:
        raise RuntimeError(f"smoke Job start returned no execution: {out!r}")
    print(f"smoke Job execution {execution} started.")
    deadline = now() + timedelta(seconds=SMOKE_WATCH_SECONDS)
    while True:
        status = runner(
            ["az", "containerapp", "job", "execution", "show",
             "-g", rg, "-n", SMOKE_JOB,
             "--job-execution-name", execution,
             "--query", "properties.status", "-o", "tsv"]
        ).strip()
        if status in {"Succeeded", "Failed", "Cancelled"}:
            return status
        if now() >= deadline:
            return "timed-out"
        sleep(SMOKE_POLL_SECONDS)


def reconcile(runner, rg: str, suffix: str, sleep=time.sleep,
              now=lambda: datetime.now(timezone.utc)) -> int:
    targets = pending_targets(runner, rg)
    apps = current_apps(runner, rg)
    if not targets["rust"] and RUST_SANDBOX_APP in apps:
        # Pre-#183 Job templates carry no rust record; the rust
        # app is already wherever it is. First merge deploy with
        # this code records it.
        targets["rust"] = apps[RUST_SANDBOX_APP]
    pending = [
        (name, targets[key])
        for name, key in APPS
        if name in apps and apps[name] != targets[key]
    ]
    if not pending:
        print("apps already run the Job-template images; no-op.")
        return EXIT_OK
    try:
        manifest = manifest_read(runner, rg)
    except Exception as exc:
        print(f"DEFERRED: cannot read release manifest ({exc}); "
              "never roll unrecorded.", file=sys.stderr)
        return EXIT_OK
    lock_expires = _parse_time(manifest.get("lock_expires"))
    if (manifest.get("lock_owner") not in (None, suffix)
            and lock_expires is not None and lock_expires > now()):
        print(f"DEFERRED: deployment owned by "
              f"{manifest['lock_owner']} until {lock_expires}.")
        return EXIT_OK
    if manifest.get("rejected") == targets:
        print("DEFERRED: desired release was rejected by smoke; "
              "a new merge must supersede it.")
        return EXIT_OK
    if manifest.get("in_progress") not in (None, targets):
        print(f"note: interrupted roll of {manifest['in_progress']} "
              "superseded by current desired release.")
    manifest = {**manifest, "desired": targets,
                "in_progress": targets, "lock_owner": suffix,
                "lock_expires": (now() + LEASE_DURATION).isoformat()}
    try:
        manifest_write(runner, rg, manifest, now)
    except Exception as exc:
        print(f"DEFERRED: cannot write release manifest ({exc}); "
              "never roll unrecorded.", file=sys.stderr)
        return EXIT_OK
    def defer(message: str) -> int:
        # Release the lease: settlement dispatch wakes a new
        # reconciler that must not be blocked by this deferral
        # (Copilot review, Dec 29, 2026).
        print(message, file=sys.stderr)
        try:
            manifest_write(runner, rg, {**manifest, "lock_owner": None,
                                        "lock_expires": None}, now)
        except Exception as exc:
            # Deferral stands; lease expires on its own
            # (Copilot review, Dec 29, 2026).
            print(f"note: lease release failed ({exc}); "
                  "lease expires naturally.", file=sys.stderr)
        return EXIT_OK

    try:
        claim_stale = _claim_stale(runner, rg)
        live = live_admissions(
            _admission_payloads(runner, rg), now(), claim_stale
        )
    except Exception as exc:
        return defer(
            f"DEFERRED: cannot read admission liveness ({exc}); "
            f"pending {[n for n, _ in pending]} stays in Job templates."
        )
    if live:
        return defer(
            f"DEFERRED: live admission(s) {live}; pending "
            f"{[n for n, _ in pending]} stays in Job templates "
            "until settlement dispatch."
        )
    previous_revision = _receiver_revision(runner, rg)
    new_revision = f"{RECEIVER}--{suffix}"
    rolled: list[str] = []
    for name, image in pending:
        # Recheck immediately before each app update; work that
        # started mid-roll stops the rest (next settlement
        # continues from state).
        try:
            live = live_admissions(
                _admission_payloads(runner, rg), now(), claim_stale
            )
        except Exception as exc:
            print(f"DEFERRED mid-roll: liveness unreadable ({exc}).",
                  file=sys.stderr)
            manifest = {**manifest, "lock_owner": None,
                        "lock_expires": None}
            manifest_write(runner, rg, manifest, now)
            return EXIT_OK
        if live:
            print(
                f"DEFERRED mid-roll: live admission(s) {live}; "
                f"rolled {rolled}, remaining "
                f"{[n for n, _ in pending if n not in rolled]} deferred."
            )
            manifest = {**manifest, "lock_owner": None,
                        "lock_expires": None}
            manifest_write(runner, rg, manifest, now)
            return EXIT_OK
        _update_app(
            runner, rg, name, image, suffix,
            sandbox_image=targets["sandbox"]
            if name == TASK_APP else "",
        )
        got = _show(runner, rg, "app", name, _IMAGE_QUERY)
        if got != image:
            raise RuntimeError(
                f"{name} image after update {got!r} != target {image!r}"
            )
        rolled.append(name)
        print(f"rolled {name} to {image}")
    try:
        verdict = _smoke(runner, rg, sleep, now)
    except Exception as exc:
        print(f"cannot verify rolled apps: {exc}", file=sys.stderr)
        manifest = {**manifest, "lock_owner": None,
                    "lock_expires": None}
        manifest_write(runner, rg, manifest, now)
        return EXIT_CANNOT_VERIFY
    if verdict == "Succeeded":
        manifest = {**manifest, "verified": targets,
                    "in_progress": None, "rejected": None,
                    "lock_owner": None, "lock_expires": None}
        manifest_write(runner, rg, manifest, now)
        print(f"apps rolled {rolled}; smoke succeeded.")
        return EXIT_OK
    print(f"smoke {verdict}; rolling back to previous release.",
          file=sys.stderr)
    _restore(runner, rg, apps, previous_revision, new_revision)
    manifest = {**manifest, "in_progress": None, "rejected": targets,
                "lock_owner": None, "lock_expires": None}
    manifest_write(runner, rg, manifest, now)
    print("rolled back; restoration verified.", file=sys.stderr)
    return EXIT_ROLLED_BACK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource-group", default=DEFAULT_RESOURCE_GROUP)
    parser.add_argument(
        "--revision-suffix", required=True,
        help="receiver revision suffix for this roll attempt",
    )
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,35}", args.revision_suffix):
        parser.error("--revision-suffix must be lowercase alnum/hyphen")
    return reconcile(_run, args.resource_group, args.revision_suffix)


if __name__ == "__main__":
    raise SystemExit(main())
