"""Canonical queue-canary issue: exact text, generation pin, markers.

Stdlib only, deliberately: ``scripts/queue-canary.sh`` runs this
file directly with the operator's bare ``python3`` (no venv, no
pydantic -- importing the ``varsity`` package would pull both) to
create the issue, and the deployed entrypoints import it to
recognise the admission. One source for the exact title/body, so
the script, the generation pin, and the pipeline check cannot drift.

Recognition is exact-match only. The generation is the admission
journal's digest of ``title + "\\x00" + body`` (see
``varsity.control.generation_digest``); pinning it here lets the
entrypoints select scripted models from the journaled admission
record alone, before any issue fetch. Any edit to the issue text
changes the generation and the canary no longer recognises itself:
a near-copy runs as a normal crew task, never as a scripted canary,
and the pipeline refuses the exact canonical text on any
non-scripted wiring, so this text can never spend model money.

The body carries no trailing newline: GitHub may strip one on
write, and a stripped byte would change the generation and silently
un-canonicalise the issue.
"""

from __future__ import annotations

import hashlib
import hmac

__all__ = [
    "QUEUE_CANARY_BODY",
    "QUEUE_CANARY_CONTENT",
    "QUEUE_CANARY_GENERATION",
    "QUEUE_CANARY_PATH",
    "QUEUE_CANARY_TITLE",
    "format_marker",
    "is_canonical_generation",
    "is_canonical_issue",
]

QUEUE_CANARY_TITLE = "Varsity queue canary (scripted, do not edit)"
QUEUE_CANARY_PATH = ".varsity-queue-canary.txt"
QUEUE_CANARY_CONTENT = "varsity queue canary\n"
QUEUE_CANARY_BODY = (
    "Queue canary probe, generation queue-canary-v1. Do not edit: "
    "the exact title and body are the recognition key.\n"
    "\n"
    "Adding the `crew-task` label admits this issue through the "
    "normal receiver -> queue -> task-app path, but every role "
    "runs a scripted local model: no provider calls, model cost "
    "$0 known, auto-merge arming forced off, and the PR is left "
    "draft for the operator script to verify and clean up "
    "(close PR, delete branch, close this issue).\n"
    "\n"
    f"The scripted builder writes `{QUEUE_CANARY_PATH}` containing "
    "`varsity queue canary` and nothing else; the pipeline test "
    "gate, review, and settlement run for real."
)

# sha256(f"{title}\x00{body}") -- pinned, not computed at import, so
# an accidental text edit fails the pin test instead of silently
# re-pinning itself to the new text.
QUEUE_CANARY_GENERATION = (
    "3eac5f42b014ab2ed146c0df906eaa4e4faf01ed80170802cfeec5fa23729a5d"
)


def is_canonical_issue(title: str, body: str) -> bool:
    """Exact title+body match; anything else is a normal issue."""
    return title == QUEUE_CANARY_TITLE and body == QUEUE_CANARY_BODY


def is_canonical_generation(generation: str) -> bool:
    """Journaled generation equals the pinned canonical digest."""
    return hmac.compare_digest(generation, QUEUE_CANARY_GENERATION)


def generation_digest(title: str, body: str) -> str:
    """The journal's digest shape, for the pin test and the script."""
    return hashlib.sha256(f"{title}\x00{body}".encode()).hexdigest()


def format_marker(marker: str, **fields: str | int | None) -> str:
    """One parseable marker line for the operator script's log poll.

    ``varsity marker=<stage> admission=<id> issue=<repo>#<n> ...``
    Field values are ids/refs the callers already trust; spaces are
    flattened so one marker stays one log line with stable tokens.
    """
    parts = [f"varsity marker={marker}"]
    for name, value in fields.items():
        if value is None or value == "":
            continue
        parts.append(f"{name}={str(value).replace(' ', '_')}")
    return " ".join(parts)


if __name__ == "__main__":
    # Operator script entry: write exact title/body files (no
    # trailing newline added) and print the pinned generation.
    # argv: TITLE_FILE BODY_FILE. No pathlib import here: running
    # this file puts varsity/ on sys.path, where operator.py
    # shadows the stdlib module pathlib pulls in.
    import sys

    with open(sys.argv[1], "w", encoding="utf-8") as fh:
        fh.write(QUEUE_CANARY_TITLE)
    with open(sys.argv[2], "w", encoding="utf-8") as fh:
        fh.write(QUEUE_CANARY_BODY)
    print(QUEUE_CANARY_GENERATION)
