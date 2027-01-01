# Sandbox remote workspace backend

Current transport (Dec 25, 2026): the scale-to-zero sandbox
Container App over HTTP, selected by `VARSITY_TRANSPORT=http`
(the `infra/main.bicepparam` / `infra/deploy.sh` default). The
blob-mailbox + Container Apps Job path remains in code and infra
as the rollback transport (`VARSITY_TRANSPORT=mailbox`); it is no
longer the default. See docs/scale-to-zero-apps-design.md for the
design history.

Multi-repo routing: the sandbox app is per-toolchain and selected by the admission's repo config (`VARSITY_REPO_CONFIGS`); `route_sandbox_app` swaps the first DNS label of `VARSITY_SANDBOX_APP_URL` to the configured app. Both onboarded repos use `ca-varsity-sandbox-app` (Python); a Rust repo gets its own sandbox app, not a fatter image.

## Transport: HTTP sandbox app (current)

The sandbox is an internal-ingress Container App
(`varsity/sandbox_http.py`, FastAPI; min 0 / max 1 replicas,
300s cooldown, HTTP scale rule `concurrentRequests 1`, 2 vCPU /
4 GiB in `infra/main.bicep`). It holds no managed identity and no
secrets; its env is mode/port/PATH/HOME plus the Ed25519 session
**public** key (`VARSITY_SESSION_PUBLIC_KEY`, not a secret). The
signing private key stays task-side in Key Vault.

Session lifecycle, numbers from `varsity/sandbox_http.py`:

- Create: task POSTs `/sessions` with an Ed25519-signed
  `SessionCreate` (admission id, session id, the checkout archive
  inline as base64 with its sha256 covered by the signature —
  issue #206 — bearer-token hash, expiry). Signature expiry is
  300s (`SIGNATURE_EXPIRY_SECONDS`); the client allows 180s for
  the create call (cold start + checkout extract). One live
  session at a time: a second create gets 409 busy, and a
  consumed session id cannot be replayed. In HTTP mode the blob
  mailbox carries nothing; it survives only in the rollback
  transport below.
- RPC: bearer-authenticated `POST /sessions/{id}/rpc` for file
  ops (including the `tree`/`read_many` bulk reads); shell is
  start + WebSocket stream (`POST .../shell`, then the
  `/shell/{shell_id}/stream` socket carries output and controls,
  result frame completes) so commands outlive the ingress
  request cap and output is never polled; a one-shot status GET
  exists only to recover if the stream breaks (issue #311).
  Per-request HTTP timeout is 120s (`RPC_TIMEOUT_SECONDS`);
  concurrent shell jobs are bounded at 64 for resource safety,
  with no ceiling on caller shell timeouts.
- Keepalive/TTL: the task POSTs `.../keepalive` every 60s
  (`KEEPALIVE_INTERVAL_SECONDS`), which holds the replica
  against the 300s scale-in cooldown; 3 consecutive keepalive
  failures latch the transport unavailable so the pipeline
  stops paying for model work against a dead sandbox. Session
  TTL is an absolute 3600s from creation
  (`SESSION_TTL_SECONDS`; keepalive does not extend it) — past
  it RPC gets 410, and the next create terminates, joins, and
  wipes the expired session instead of 409ing forever.
- Close: `DELETE /sessions/{id}` (accepted even when expired)
  terminates active shells, joins them within a 10s bound
  (`CLOSE_TIMEOUT_SECONDS`), and wipes the workspace; a close
  that cannot prove the shell stopped returns 503 and the
  workspace is not released or reused. A failed DELETE raises
  pipeline-side rather than reading as a clean close.

No GitHub/Azure authority is brokered into the sandbox, ever:
the only credentials it sees are the checkout SAS URL (single
blob, read-only, short TTL) and the per-session bearer token
hash. Scope and TTL are the protection.

## Transport: blob mailbox + job (rollback)

With `VARSITY_TRANSPORT=mailbox` the sandbox is a Container Apps
Job (no ingress, 2 vCPU / 4 GiB, template command the `false`
placeholder; the start override supplies
`python -m varsity.sandbox_worker` after
`isolation.validate_sandbox_spec`/`builder_env` validation, so
an invalid spec cannot start). Pipeline overwrites a request
blob, worker overwrites a response blob, request ids correlate,
~1s polling. The worker's only credentials are single-blob,
direction-scoped user-delegation SAS URLs (request read-only,
response create/write, checkout read-only; default TTL
`READY_LIMIT + TASK_LIMIT + MAILBOX_MARGIN` = 5 + 59 + 11 =
75 minutes, not renewed). They are builder-readable by
construction (exact-name env allowlist in
`varsity/isolation.py`); the worker strips them from shell env.
Session close stops the job execution, then deletes the
mailbox; task-end cleanup is the backstop.

## Pieces

- `varsity/sandbox_rpc.py` -- typed request/response models,
  discriminated by `op`; virtual paths under `/workspace`; 16 MiB
  message cap, 1 MiB per-stream shell output cap. Shared by
  both transports.
- `varsity/sandbox_http.py` -- FastAPI sandbox app +
  `HttpSandboxTransport` / `create_http_session` (above).
  Entrypoint: `python -m varsity.sandbox_http`.
- `varsity/sandbox_worker.py` -- the `SandboxWorker` both
  transports serve: workspace-scoped file ops (escape via `..`,
  absolute path, or symlink refused), protected paths
  (`is_protected_path`: `.git`, `.env*`, `.envrc`,
  `secrets`/`.secrets`, `.github/workflows/*`, `*.pem`/`*.key`)
  read-only — with one exception: a basename of exactly
  `.env.example` is **not** protected and not archive-excluded;
  it is tracked non-secret config that travels and may be
  planned, changed, and staged like any config file (an
  `.env.example` under a protected directory stays protected).
  Unrestricted shell inside the container with allowlisted env,
  checkout archive extraction with credential verification,
  tree export excluding archive-excluded paths
  (`is_archive_excluded_path`); other protected paths travel
  back so import can accept them unchanged and reject changes.
  Mailbox entrypoint: `python -m varsity.sandbox_worker`
  (`varsity-sandbox-worker` script).
- `varsity/sandbox.py` -- pipeline side:
  `RemoteSandboxBackend` (WorkspaceBackend + commands, filesystem,
  realpath, move, copy, run-in-directory; shell audit callback,
  default structured log) over either transport,
  `BlobMailbox.create` (SAS minting + checkout upload),
  `build_sandbox_spec` / `launch_sandbox` (rollback job path).

## Pipeline consumes

1. `make_checkout_archive(pipeline_checkout)` -> bytes
   (credential-free: `.git/config` sanitized, `.env*`/`secrets`
   never ship -- except the tracked non-secret `.env.example`,
   which travels as ordinary config, issue #75).
2. `BlobMailbox.create(blob_service_client, container, archive)`
   as the task identity.
3. HTTP (default): `create_http_session(base_url=
   VARSITY_SANDBOX_APP_URL, admission_id, checkout_url=
   mailbox.urls.checkout, private_key_pem=<Key Vault signing
   key>)` -> `HttpSandboxTransport`; attach
   `RemoteSandboxBackend(transport)` as the builder run's
   workspace (`Coder` never gets `LocalWorkspace` in
   production). Rollback: `launch_sandbox(image=
   <digest-pinned>, admission_id, env_source, mailbox,
   starter=<ARM start call>)` -> `SandboxLaunch(backend, spec,
   execution_id)`; stopping the execution stays pipeline-owned.
4. `await backend.export_tree()` -> tar.gz of the worked tree;
   `extract_tree_archive(data, pipeline_checkout)`; pipeline
   commits/pushes. Session close (DELETE, or job stop on
   rollback), then `mailbox.delete()` (SAS expiry is the
   backstop).
5. The test gate runs in a **separate, fresh sandbox session**:
   the builder session is closed after export, and
   `Pipeline._test_gate` calls the sandbox factory again on the
   committed candidate tree, measures the materialized tree
   fingerprint inside that session before running the suite,
   and refuses proof if it differs from the candidate
   fingerprint. Builder-written code therefore executes in the
   sandbox, not in the task process.

## Infra (landed)

- Sandbox app + rollback sandbox job in `infra/main.bicep`
  (westus3), both 2 vCPU / 4 GiB, no identity, no secrets;
  sandbox image published by the images workflow (head-SHA
  tag) and deployed digest-pinned — merging to `main` rolls
  images via that workflow's smoke-gated deploy, while bicep
  or env changes require owner-run `infra/deploy.sh`.
- Blob mailbox container in the varsity storage account; task
  identity holds blob data contributor on that account
  (user-delegation SAS minting for the checkout, and for the
  rollback mailbox).
- Session signing keypair: private key in Key Vault
  (`session-signing-key`, task identity only), public key as
  plain sandbox-app env; `deploy.sh` derives/stores the pair.
