"""Operator tools run by hand with the operator's Azure identity.

clear-unresolved: the honest path out of a stuck
spend-unresolved/current flag (Dec 15, 2026: a 404 planner request
left the flag standing and every later admission refused, with no
clear path but a raw table delete). Prints the flag first, refuses
without an explicit --yes and a reconciliation --note, clears only
the exact request_id it printed (etag-guarded in the store), and
writes a durable audit row carrying the note. No silent clear.

Usage:
    python -m varsity.operator clear-unresolved \
        --table-url https://<account>.table.core.windows.net/VarsitySpend \
        --note "404 ModelNotFound, no usage billed, outcome cost_unknown" \
        --yes

Authentication is DefaultAzureCredential: the operator's own az
login locally, managed identity in Azure. The table URL may also
come from VARSITY_SPEND_TABLE_URL.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from varsity.store import AzureTableUnresolvedRequestStore


def _table_client(table_url: str) -> Any:
    from azure.data.tables.aio import TableClient
    from azure.identity.aio import DefaultAzureCredential

    credential: Any = DefaultAzureCredential()
    return TableClient.from_table_url(table_url, credential=credential)


async def clear_unresolved(
    table_client: Any, *, note: str, confirmed: bool
) -> int:
    """Print the flag; clear it only on explicit confirmation."""
    store = AzureTableUnresolvedRequestStore(table_client)
    flag = await store.current()
    if flag is None:
        print("varsity operator: no unresolved-request flag standing")
        return 0
    print(
        "varsity operator: unresolved flag: "
        f"request_id={flag.request_id} admission_id={flag.admission_id} "
        f"role={flag.role} since={flag.created_at.isoformat()}"
    )
    if not confirmed or not note.strip():
        print(
            "varsity operator: refusing to clear without --yes and a "
            "reconciliation --note; flag left standing",
            file=sys.stderr,
        )
        return 2
    if not await store.clear(flag.request_id):
        print(
            "varsity operator: clear refused -- flag changed under us; "
            "re-read and reconcile the new flag",
            file=sys.stderr,
        )
        return 1
    # Durable audit row: who cleared what, and the reconciliation.
    await table_client.create_entity(
        {
            "PartitionKey": "spend-unresolved-clear",
            "RowKey": f"{datetime.now(UTC).isoformat()}-{uuid.uuid4().hex[:8]}",
            "request_id": flag.request_id,
            "admission_id": flag.admission_id,
            "role": flag.role,
            "flag_since": flag.created_at,
            "note": note.strip(),
        }
    )
    print(f"varsity operator: cleared {flag.request_id}; note: {note.strip()}")
    return 0


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    _table_client_factory: Any = None,
) -> int:
    env = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(prog="varsity.operator")
    sub = parser.add_subparsers(dest="command", required=True)
    clear = sub.add_parser(
        "clear-unresolved", help="clear a stuck spend-unresolved flag"
    )
    clear.add_argument(
        "--table-url",
        default=env.get("VARSITY_SPEND_TABLE_URL", ""),
        help="spend table URL (default: VARSITY_SPEND_TABLE_URL)",
    )
    clear.add_argument(
        "--note",
        default="",
        help="reconciliation note, recorded in the audit row",
    )
    clear.add_argument(
        "--yes",
        action="store_true",
        help="explicit confirmation to clear the printed flag",
    )
    args = parser.parse_args(argv)
    if not args.table_url.strip():
        print(
            "varsity operator: --table-url or VARSITY_SPEND_TABLE_URL required",
            file=sys.stderr,
        )
        return 2
    factory = _table_client_factory or _table_client
    client = factory(args.table_url)
    return asyncio.run(
        clear_unresolved(client, note=args.note, confirmed=args.yes)
    )


if __name__ == "__main__":
    raise SystemExit(main())
