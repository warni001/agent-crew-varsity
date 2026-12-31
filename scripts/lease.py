#!/usr/bin/env python3
"""Acquire/renew/release the deployment-ownership lease for deploy.sh (#234).

deploy.sh honours the same manifest-row lease (lock_owner/
lock_expires) the reconciler uses: acquire before any Azure
mutation, defer (exit nonzero) while a live foreign lease stands,
take over an expired lease, renew while this run still holds it,
release on exit. The manifest read/write and the
defer/takeover/release semantics live in reconcile_apps.py --
nothing restated here, and the 15-minute duration is
reconcile_apps.LEASE_DURATION, the reconciler's own.

Exit codes: 0 acquired / renewed / released / nothing to
release, 1 deferred or failed. Fail closed: an unreadable
manifest defers, never assumes free.

shortcut: lease is advisory, no CAS; upgrade to ETag CAS when a
second manual deployer exists.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# reconcile_apps.py is standalone (scripts run without the varsity
# package installed and the same directory); file-load it the same
# way it file-loads varsity/durations.py.
_SPEC = importlib.util.spec_from_file_location(
    "reconcile_apps",
    Path(__file__).resolve().parent / "reconcile_apps.py",
)
assert _SPEC is not None and _SPEC.loader is not None
_reconcile: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_reconcile)

Runner = Callable[..., str]
Now = Callable[[], datetime]
# Same token contract as reconcile_apps.py --revision-suffix: the
# lease owner is the caller's runtime token, never a new constant.
_OWNER_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,35}")


def acquire(runner: Runner, rg: str, owner: str, now: Now) -> int:
    try:
        manifest = _reconcile.manifest_read(runner, rg)
    except Exception as exc:
        print(f"DEFERRED: cannot read release manifest ({exc}); "
              "fail closed -- assuming a lease may stand.",
              file=sys.stderr)
        return 1
    lock_owner = manifest.get("lock_owner")
    lock_expires = _reconcile._parse_time(manifest.get("lock_expires"))
    if (lock_owner not in (None, owner)
            and lock_expires is not None and lock_expires > now()):
        print(f"DEFERRED: deployment lease held by {lock_owner} "
              f"until {lock_expires}.", file=sys.stderr)
        print("No Azure state was touched; re-run when the lease "
              "stands no more.", file=sys.stderr)
        return 1
    if lock_owner not in (None, owner):
        print(f"note: taking over the expired lease from {lock_owner} "
              f"(expired {lock_expires}).", file=sys.stderr)
    record = {**manifest, "lock_owner": owner,
              "lock_expires": (now() + _reconcile.LEASE_DURATION).isoformat()}
    try:
        _reconcile.manifest_write(runner, rg, record, now)
    except Exception as exc:
        print(f"DEFERRED: cannot write release manifest ({exc}); "
              "no Azure state was touched.", file=sys.stderr)
        return 1
    print(f"deployment lease acquired: {owner} until "
          f"{record['lock_expires']}")
    return 0


def renew(runner: Runner, rg: str, owner: str, now: Now) -> int:
    # Only the current holder renews: a takeover after expiry
    # belongs to the new holder, and a non-holder writes nothing.
    try:
        manifest = _reconcile.manifest_read(runner, rg)
    except Exception as exc:
        print(f"error: cannot read release manifest ({exc}); "
              "fail closed -- lease not renewed.", file=sys.stderr)
        return 1
    if manifest.get("lock_owner") != owner:
        print(f"error: lease not held by {owner}; not renewed.",
              file=sys.stderr)
        return 1
    record = {**manifest,
              "lock_expires": (now() + _reconcile.LEASE_DURATION).isoformat()}
    try:
        _reconcile.manifest_write(runner, rg, record, now)
    except Exception as exc:
        print(f"error: cannot write release manifest ({exc}); "
              "lease not renewed.", file=sys.stderr)
        return 1
    print(f"deployment lease renewed: {owner} until "
          f"{record['lock_expires']}")
    return 0


def release(runner: Runner, rg: str, owner: str, now: Now) -> int:
    # Only this owner clears the lease: a takeover after expiry
    # belongs to the new holder.
    try:
        manifest = _reconcile.manifest_read(runner, rg)
    except Exception as exc:
        print(f"note: cannot read release manifest ({exc}); the "
              "lease expires on its own.", file=sys.stderr)
        return 1
    if manifest.get("lock_owner") != owner:
        print(f"note: lease not held by {owner}; left as-is.")
        return 0
    _reconcile.manifest_write(
        runner, rg,
        {**manifest, "lock_owner": None, "lock_expires": None}, now)
    print(f"deployment lease released: {owner}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("acquire", "renew", "release"):
        subparser = sub.add_parser(name)
        subparser.add_argument(
            "--resource-group", default=_reconcile.DEFAULT_RESOURCE_GROUP)
        subparser.add_argument("--owner", required=True)
    args = parser.parse_args(argv)
    if not _OWNER_RE.fullmatch(args.owner):
        parser.error(
            "--owner must be lowercase alnum/hyphen, at most 36 chars")
    now: Now = lambda: datetime.now(timezone.utc)
    runner: Runner = _reconcile._run
    try:
        if args.command == "acquire":
            return acquire(runner, args.resource_group, args.owner, now)
        if args.command == "renew":
            return renew(runner, args.resource_group, args.owner, now)
        return release(runner, args.resource_group, args.owner, now)
    except Exception as exc:
        print(f"error: lease {args.command} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())