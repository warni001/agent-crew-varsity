# AGENTS.md

Operating rules for anyone — human or agent — working in this repo.

## Coding rules: ponytail

The coding rules for this repo are `ponytail.md` in this directory.
Read it in full before writing, fixing, or reviewing code, and follow
it exactly as written. Reference it; do not paraphrase it, summarize
it, or work from its "substance" — reinterpretation weakens it, and
this repo is the crew itself, where the best code has to live.

Briefs to coding subagents carry ponytail verbatim, copied from
`ponytail.md` at brief-writing time — never from memory, never the
label alone, never its "substance" paraphrased.

## Repo rules

- mypy strict and the full pytest suite green before any merge.
- No number that can spend, delete, kill, or shut anything down goes
  live without the owner's explicit word on that number. Owner
  numbers: region westus3, model capacity 500 each, App Insights /
  Log Analytics cap 0.1 GB/day, $190 stop line, $3 admission cap,
  hard deadline 2026-12-26.
- Merges need the owner's word. No admin bypass, ever. Branch sync
  is merge-based: merge main into the task branch, run the suite,
  verify CI green, then merge plain.
- `infra/deploy.sh` is run by the owner from his Mac; the assistant
  never runs it. Teardown is manual and enumerated, never automated;
  no resource group auto-deletes.
- Secrets only in Key Vault / proper secret storage. Never in chat,
  files, argv, or logs. Secret-touching commands run with `-o none`.
- Builder isolation is proven necessary (docs/spike-3-builder-isolation.md):
  builder tools run in the sandbox job, never in-process; no GitHub
  or Azure authority is brokered into the sandbox.
