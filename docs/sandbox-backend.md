# Sandbox remote workspace backend

Built and deployed with Phase 2; fake-tested offline. Issue #33's
Dec 15 attempts died before sandbox start (endpoint, then Table
shape), so egress, live ACA behavior, and the user-delegation SAS
mailbox remain unproven live — first sandbox start is the test
(docs/azure-shape-audit.md watch list).

## Transport: blob mailbox

The sandbox is a Container Apps Job; jobs have no ingress, so
direct HTTP would mean converting it to a Container App plus an
auth secret the builder could read and reuse. The old crew's blob
mailbox ports cleanly: pipeline overwrites a request blob, worker
overwrites a response blob, request ids correlate, ~1s polling.

The worker's only credentials are single-blob, direction-scoped,
short-TTL (1h default) user-delegation SAS URLs: request
read-only, response create/write, checkout read-only. They are
builder-readable by construction (exact-name env allowlist in
`varsity/isolation.py`); scope is the protection. They grant
nothing beyond this execution's own mailbox -- no GitHub/Azure
authority is brokered, ever. The worker strips them from shell env.

## Pieces

- `varsity/sandbox_rpc.py` -- typed request/response models,
  discriminated by `op`; virtual paths under `/workspace`; 16 MiB
  message cap, 1 MiB per-stream shell output cap.
- `varsity/sandbox_worker.py` -- serves RPC in the sandbox job:
  workspace-scoped file ops (escape via `..`, absolute path, or
  symlink refused), protected paths (`is_protected_path`: `.git`,
  `.env*`, `.envrc`, `secrets`/`.secrets`, `.github/workflows/*`,
  `*.pem`/`*.key`) read-only, unrestricted shell inside the
  container with allowlisted env, checkout archive extraction
  with credential verification, tree export excluding
  archive-excluded paths (`is_archive_excluded_path`); other
  protected paths travel back so import can accept them unchanged
  and reject changes.
  Entrypoint: `python -m varsity.sandbox_worker`
  (`varsity-sandbox-worker` script).
- `varsity/sandbox.py` -- pipeline side:
  `RemoteSandboxBackend` (WorkspaceBackend + commands, filesystem,
  realpath, move, copy, run-in-directory; shell audit callback,
  default structured log), `BlobMailbox.create` (SAS minting +
  checkout upload), `build_sandbox_spec` / `launch_sandbox`
  (validate via `isolation.validate_sandbox_spec`/`builder_env`
  before the starter is ever called; invalid spec cannot start).

## Pipeline consumes

1. `make_checkout_archive(pipeline_checkout)` -> bytes
   (credential-free: `.git/config` sanitized, `.env*`/`secrets`
   never ship -- except the tracked non-secret `.env.example`,
   which travels protected so import rejects changes, issue #75).
2. `BlobMailbox.create(blob_service_client, container, archive)`
   as the task identity.
3. `launch_sandbox(image=<digest-pinned>, admission_id,
   env_source, mailbox, starter=<ARM start call>)` ->
   `SandboxLaunch(backend, spec, execution_id)`. The starter
   receives only a validated `SandboxSpec` and returns the
   execution id; stopping the execution stays pipeline-owned.
4. Attach `launch.backend` as the builder run's workspace
   (`Coder` never gets `LocalWorkspace` in production).
5. `await backend.export_tree()` -> tar.gz of the worked tree;
   `extract_tree_archive(data, pipeline_checkout)`; pipeline
   commits/pushes. `mailbox.delete()` for cleanup (SAS expiry is
   the backstop).

## Infra (landed)

- Blob mailbox container in the varsity storage account; task
  identity holds blob data contributor on that account
  (user-delegation SAS minting).
- Sandbox image published by the images workflow, digest-pinned
  at deploy; the sandbox job template command is the `false`
  placeholder and the start override supplies
  `python -m varsity.sandbox_worker`.
- Session close stops the sandbox execution, then deletes the
  mailbox (issue #12); task-end cleanup is the backstop.
- Live verification still owed by the first organic task:
  sandbox egress reachability, mailbox round-trip in ACA, SAS
  minting against the real storage account.
