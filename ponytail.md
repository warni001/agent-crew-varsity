# Ponytail

The coding rules for this repo. Short version: stop at the first rung that fully works, and never build for later.

## The rungs
Work through them in order. Stop at the first rung that fully works:
1. Does it need to exist? If the problem goes away by deleting code, deleting a feature, or doing nothing — do that.
2. Reuse the codebase. If something in the repo already does it (or almost does it), use it or extend it.
3. Stdlib / native platform. Prefer the standard library and what the platform already provides over a new dependency.
4. Installed dep. If a dependency already in the project does it, use it. Do not add a new dependency to save a few lines.
5. One line. The smallest change that works is the right change.
6. Minimum that works. Build the smallest thing that satisfies the requirement — nothing more.

## Never cut
No rung justifies cutting: trust-boundary validation; data-loss handling; security (secrets, auth, scope checks); accessibility; anything explicitly asked for.

## No building for later
- No abstraction, config, or boilerplate "for later". If it is not needed now, it does not exist now.
- Deletion beats addition.
- Leave one small test for non-trivial logic.
- Mark shortcuts explicitly, in code and PR description: `shortcut: <limit>, <when to upgrade>`.

## Convention first
Follow established convention first; a new pattern only when convention fails. When a pattern name exists, reuse it instead of re-describing the behaviour.

## End every coding reply / PR description with
What was skipped / not checked, plus the risk.
