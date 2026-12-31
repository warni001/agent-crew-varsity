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
  numbers: region westus3, model capacity Sol/Astra 500, Luna
  2000, App Insights / Log Analytics workspace uncapped since
  #288 (Dec 31, 2026); ingestion bills pay-as-you-go at $2.30/GB
  past the 5 GB/month per-account free allowance, $190
  stop line, $3 admission cap (deploy config
  VARSITY_TASK_CAP_USD, required, no code default). Cutoff is deploy config
  (VARSITY_CUTOFF_AT, tied to credit expiry), no code default.
- Hand PR merges need the owner's word. Crew ship is distinct: with
  auto-merge arming on, the ship step arms after collaborator
  approval at the reviewed head (approval poll, CI green, kill
  fence); with arming off it stops at READY for manual merge. No
  admin bypass, ever. Branch sync is merge-based: merge main into
  the task branch, run the suite, verify CI green, then merge plain.
- `infra/deploy.sh` is run by the owner from his Mac; the assistant
  never runs it. It is required for any bicep or env change, not just
  bootstrap — the images workflow rolls images and does not apply
  bicep. Teardown is manual and enumerated, never automated; no
  resource group auto-deletes.
- Secrets only in Key Vault / proper secret storage. Never in chat,
  files, argv, or logs. Secret-touching commands run with `-o none`.
- Builder isolation is proven necessary (docs/spike-3-builder-isolation.md):
  builder tools run in the sandbox app over HTTP, the only
  transport (legacy blob transport deleted, issue #206), never
  in-process. No GitHub or Azure authority is brokered into the
  sandbox.
- Tooling never enforces spending; the dollar gate alone does.
  A no-result run wastes everything spent on it. Hang/resource
  safety bounds are not spend enforcement and must say so where
  they live.
- Branch protection on `main` (verified live Dec 20, 2026): strict
  required checks `test`, `build (runtime)`, `build (sandbox)`
  (bicep compile runs but is not required), 1 approving review with
  stale-dismissal, admins enforced, force-push and deletions off —
  no direct-push path to main. Approval model: crew PRs are
  App-authored (`agent-crew-varsity[bot]`); muse-code-agent reviews
  atop the crew verdict and its approval is the merge gate. Hand
  PRs are muse-code-agent-authored; the owner approves merges.
  Tagging an issue `crew-task` in an allowlisted repo
  (`VARSITY_REPO_CONFIGS` central allowlist; no in-repo config) is
  admission; an untagged issue is a record only. Resume a stalled
  task by editing its body (the receiver clears `stalled` itself);
  label removal alone does nothing. Merge deploys update Job
  templates immediately and roll Container Apps only when no
  admission is live (issue #183 app-roll: pending images in Job
  templates, settlement repository_dispatch wakes the
  reconciler); no SIGTERM-accommodation code for deploy rollover.
- Test guards (`tests/conftest.py`): `ALLOW_MODEL_REQUESTS=False`
  and `HarnessDeprecationWarning` as error — tests stay offline and
  deprecated harness usage fails the suite.
- Never hardcode in config what should be auto-configured: derive
  values from their live source (digests, IDs, endpoints) at use
  time; manual config is override only, never the required path
  (owner, Dec 25, 2026).
