# Spike #3 — Builder credential isolation

> **Historical record.** Spike dated Dec 14, 2026; verdict held and the boundary is production topology. Current state: [architecture.md](architecture.md), [sandbox-backend.md](sandbox-backend.md).

**Date:** 2026-12-14 · **Scope:** offline only. No live Azure, GitHub,
or model calls; no spend. Evidence is the pinned packages
(`pydantic-ai==2.81.0`, `pydantic-ai-harness==0.81.0`) read as
installed, plus `tests/test_spike3_isolation.py` run locally.

**Outcome (Dec 20, 2026):** the verdict held and the boundary
below is the production topology. Builder tools run in the
separate sandbox — now the scale-to-zero sandbox Container App
over HTTP by default (signed session-create, bearer RPC, async
shell; docs/sandbox-backend.md), with the sandbox job + blob
mailbox retained as the rollback transport. `Coder` attaches
the remote workspace, never `LocalWorkspace`, in production;
the sandbox holds no identity and no secrets, and no GitHub or
Azure authority is brokered into it. The test gate also runs
in a separate fresh sandbox session, so builder-written code
executes sandbox-side, not in the task process. The spike body
below stays as the Dec 14 record.

## Verdict: FAIL (in-process) — separate sandbox job stays

The builder shell **cannot** be proven unable to access pipeline
files, credentials, or identity in the `Coder` + `LocalWorkspace`
model. Stronger: it is disproven by construction and by test. This
is a failed spike in the useful direction — §2.4's restored boundary
was right, and Phase 2 must not drop the sandbox job. Per §7,
Phase 2 was gated on spikes #1–#3 *passing*; read this result as:
the pipeline may proceed only with the sandbox-job topology, not
with in-process builder execution.

## Evidence

The library says it plainly, in the pinned versions:

- `LocalWorkspaceBackend` (pydantic_ai/workspaces/local.py): "runs
  commands as plain host subprocesses — it **isolates nothing**";
  "commands and absolute paths reach anywhere this process can."
- `Shell` capability: "`Shell` is not a security boundary: a command
  reaches whatever the workspace lets it, whatever `FileSystem`'s
  `root_dir` says. Isolate untrusted work with a sandbox workspace."
- `Coder`: "Only the file tools stay inside the workspace root…
  `shell` commands are unrestricted, not confined to the workspace
  root… When you need confinement, use a sandbox workspace."
- `BubblewrappedWorkspace` (the in-host confinement option) disclaims
  itself: "Best effort, not a security boundary… commands can read
  every file the host user can, such as SSH keys and cloud
  credentials, and show them to the model… share the host kernel and
  run as the host user." It also needs user namespaces, unverified
  inside Container Apps.
- The remaining sandbox providers (E2B, Modal, Daytona, …) are paid
  external services — disqualified by the no-real-money constraint.
  Docker/Kubernetes providers need a daemon/cluster the task job
  does not have.

Tests (`tests/test_spike3_isolation.py`, asserting the leak exists so
a future harness fix fails them and forces a re-verdict):

1. Shell reads an absolute path outside the workspace
   (pipeline directory) — file-tool scoping does not confine shell.
2. Env scrubbing defeated: pipeline process started with
   `GITHUB_TOKEN` in its env (the Container Apps secretRef shape);
   the shell does not inherit it, but reads it from
   `/proc/$PPID/environ` — same uid. Scrubbing the child env is not
   a boundary, exactly as §2.4 warned.
3. Shell connects to a pipeline loopback listener — shared network
   namespace. The managed-identity endpoint is the production
   instance of this: any process in the task container can mint
   tokens as the task identity; removing `IDENTITY_ENDPOINT` /
   `AZURE_CLIENT_ID` from the shell env removes the pointer, not
   the route.

No in-process construction fixes same-uid + same-netns + unrestricted
shell. Allowlisted commands don't either (§2.4: `git`/`python` spawn
anything; first-token matching is an accident guardrail).

## The boundary Phase 2 must enforce

Topology: builder **agent loop** runs in the task job (it needs the
model, via the task identity); builder **tools** (shell + file ops)
execute in the separate sandbox job, which the pipeline reaches
through a custom remote `WorkspaceBackend` (the old crew's RPC
mailbox mechanism may be replaced; the separation may not). `Coder`
attaches that workspace — never `LocalWorkspace` — in production.

The sandbox execution environment:

**May contain:** the task checkout (branch `crew/task-N`, no
credentials in `.git/config` — clone/fetch/push are pipeline acts),
the pinned sandbox image's toolchain, allowlisted non-secret env
(`varsity/isolation.py`: PATH/HOME/locale/TZ, git author/committer
attribution, admission ID), scratch space.

**May not contain:** any managed identity (nothing for the identity
endpoint to mint — the bicep already assigns none); any secret or
secretRef; GitHub token/App key, webhook secret, model or Foundry
access, spend-table or vault access, App Insights connection string;
pipeline files or state; the task job's env in any form. Env is
built by exact-name allowlist (`builder_env`), never by scrubbing a
superset — prefix rules are how `GIT_SSH_COMMAND` walks in behind
`GIT_AUTHOR_NAME`, and a secret-looking name in the source fails
loud instead of being silently dropped.

**Start-request guard:** the bicep sandbox job is clean, but ARM
lets the caller override image/command/env per execution — that
override is where the boundary would actually be violated.
Pipeline code constructs a `SandboxSpec`, calls
`validate_sandbox_spec` (no identity, no secrets, allowlisted env,
digest-pinned image, explicit command), and only then starts the
job. The task identity's sandbox-start role assignment makes this
code the enforcement point; there is no second checker.

## Credential brokering

Default: the builder needs **no credential at all**. Clone, push,
PR, comments, settlement, model calls, and spend accounting are
pipeline acts in the task job. If a future need appears (the
historical candidate is a private package index):

- The pipeline brokers it: mint/fetch a single-purpose, shortest-TTL,
  narrowest-scope credential, inject it into that one sandbox
  execution, revoke/expire it at execution end.
- Accept the honest limit: anything injected is builder-readable
  and exfiltratable by the shell. Brokering bounds scope and
  lifetime; it never provides confidentiality from the builder.
  A credential whose disclosure would matter must never be brokered
  — restructure so the pipeline performs that step instead.
- GitHub and Azure authority are never brokered, in any form, at
  any TTL. That is the whole point of the boundary.

## Residual risks (not closed by this spike)

- **Network egress from the sandbox.** Same Container Apps
  environment: the sandbox can presumably reach the internet and
  Azure endpoints; without credentials those calls 401, but repo
  contents can be exfiltrated and package installs are a supply-chain
  surface. Egress allowlisting is a separate control, unproven
  offline; Phase 2 should verify what the sandbox can reach live
  before the first real task.
- **Checkout-borne execution.** Anything the builder writes (hooks,
  Makefiles, test code) later runs in the pipeline's test gate and
  in CI. The gate runs the full suite by design (§2.3) — that is
  code execution of builder output inside the task job, with the
  task identity present. Mitigation is ordering and scope (gate
  proves the tree; it does not need the GitHub token in env while
  tests run), and it deserves its own design note in Phase 2. This
  spike does not close it.
- **Image trust.** Digest pinning proves *which* image runs, not
  that the image is clean. The sandbox image is built from this
  repo's CI; that pipeline is the trust root.

## What would change the verdict

A workspace backend that is a real boundary inside the credit
constraint: e.g. Harness shipping a VM/microVM backend runnable in
Container Apps, or bubblewrap gaining a supported security-boundary
mode with credential hiding *and* user namespaces verified live in
ACA. The pinned leak tests failing is the trigger to re-run this
spike; until then, in-process builder execution is disproven, not
merely unproven.
