# Azure shape audit (Dec 15, 2026, redo)

John's directive, twice: check everything involving the shape of
Azure calls/responses that was mocked or not live-tested in varsity
against what actually worked in agent-crew
(`~/workspace/bot-development/agent-crew`). Where they disagree,
agent-crew's shape wins — it is known-working, varsity's is not.

The first version of this audit (PR #39) graded 13 surfaces and
still missed the bug that killed issue #33 attempts 3, 4, and 5:
`download_blob(length=MAX_MESSAGE_BYTES + 1)` without `offset`.
The installed SDK raises `ValueError: Offset value must not be
None if length is set` on every call; agent-crew has always called
`download_blob(offset=0, length=MAX_MESSAGE + 1)`
(`crew/sandbox.py:100`). Varsity's protocol dropped `offset` and
its fake matched the protocol instead of the SDK, so CI stayed
green while every sandbox ping failed ($0.082494 on attempt 5,
builder never ran). This redo is line-by-line: every Azure
SDK/REST call and response parse in `varsity/`, diffed against the
agent-crew call site or, where none exists, the installed SDK
source. Fakes now enforce the real validation/semantics.

## Discrepancies fixed in this pass

| # | Surface | Varsity was | Agent-crew / SDK proven | Fix |
|---|---|---|---|---|
| 1 | Blob mailbox download | `download_blob(length=…)` no offset; protocol + fake omitted offset | `crew/sandbox.py:100` `download_blob(offset=0, length=MAX_MESSAGE+1)`; SDK raises ValueError without offset | Protocol + call pass `offset=0`; `FakeBlob` raises the SDK ValueError and slices from offset |
| 2 | BlobServiceClient construction | SDK defaults (minutes of hidden retry per call) | `crew/sandbox.py:187` `retry_total=0, connection_timeout=5, read_timeout=5` (transport owns retry) | `entrypoints._blob_service_client` with the proven kwargs |
| 3 | Worker mailbox HTTP | urllib, no `x-ms-version`, proxy env honored | `crew/sandbox_worker.py:223` httpx `x-ms-version: 2023-11-03`, `trust_env=False`, timeout 10 | Header on GET+PUT; opener with empty `ProxyHandler({})` |
| 4 | Fence `update_entity` | No `mode` → SDK default MERGE; cleared `repo`/`pr_number`/`head_sha` would survive | `crew/dispatch.py:44` transaction update `mode=UpdateMode.REPLACE` | Pass REPLACE; fake honors MERGE-vs-REPLACE so dropping it fails tests |
| 5 | Sandbox readiness | Ping only, full 5-min deadline on a dead execution (attempts 4/5) | `crew/sandbox.py:112` `receive` checks `jobs.execution_status` every 10s, terminal {Failed,Succeeded,Stopped,Degraded} fails fast; `crew/jobs.py:76` GET executions/{id}, `properties.status` | `ArmJobClient.execution_status` (same shape, raises on missing status); `wait_ready(status_checker=…)` wired through pipeline/entrypoints |
| 6 | TableClient construction (×5 sites) | SDK defaults, five copies | `crew/ledger.py:208,227` `_IO = timeout/connection/read=4, retry_total=0` on client + credential (SDK retry inside `submit_transaction` could re-apply a landed EGT) | One `store.table_client_from_url` with `_TABLE_IO`; all five sites use it |
| 7 | Spend sweep query | Hand-built `expires_at lt datetime'<isoformat +00:00>'` | SDK `_serialize._parameter_filter_substitution` serializes datetime parameters as `datetime'…Z'` | Parameterized `expires_at lt @now`; protocol + fake take `parameters` |
| 8 | Journal payload property | Single `payload` string (Azure caps string properties at 64 KiB UTF-16) | `crew/ledger.py` `_serialize` 30k-char `PayloadNN` chunks | Chunked write, joined read, legacy single-`payload` rows still read; control fake enforces the cap |
| 9 | Transaction fakes | Stored update wholesale regardless of `mode` | SDK MERGE default vs REPLACE | Control + spend fakes honor mode semantics |

## Surfaces verified, no change (documented reason)

| Surface | Verdict |
|---|---|
| Foundry endpoint/base_url/api_version/scope/max_retries | Already mirrors `crew/clients.py` `build_smoke_client` + `crew/config.py` `derive_classic_endpoint`; planner/auditor live-proven Dec 15. Deployment name `gpt-6-2-sol` hyphenated is correct; do not "fix" to dotted model name. **Corrected Dec 20, 2026: that claim was wrong.** Dotted deployment names are allowed, and the hyphenated name broke Pydantic AI Azure profile detection (`cache=True` sent nothing for Sol/Astra). Deployments renamed to match model names (`gpt-6.2-sol`, `gpt-6.3-astra`); hyphenated names remain only as price-table aliases for old ledger rows. |
| Usage pricing fields | pydantic-ai `map_usage` (installed `_response_fields.py`) extracts `input_tokens_details.cached_tokens` → `cache_read_tokens` via genai-prices and lifts `cache_write_tokens` manually for Azure; verified locally with synthetic Responses usage (800 cache-read / 100 cache-write mapped). `prices.price_usage` subtracts cache from input, fails closed on missing rates. Builder/reviewer at scale still unexercised live. |
| Smoke 429 handling | Same shape as old crew `_smoke`: `status_code == 429` or `RateLimit` in type name is healthy. |
| Blob mailbox SAS | User-delegation key in **both** repos (`crew/sandbox.py:186` `get_user_delegation_key` + `generate_blob_sas(user_delegation_key=…)`). The PR #39 audit wrongly said old crew used account-key SAS; corrected. Delegation mint + checkout upload live-proven Dec 15 attempts 3–5; request `sp=r`, response `sp=cw` match old crew; varsity adds checkout `sp=r`. |
| Blob upload/delete | `upload_blob(overwrite=…)` request/checkout semantics and `delete_blob` match `crew/sandbox.py` bootstrap/call paths. Transient classification (408/429/5xx + ServiceRequest/ResponseError) is varsity's transport retry, documented. |
| ARM start/stop | api-version 2024-03-01, ARM scope, urllib timeout 30, `name` parse, stop POST — mirror `crew/jobs.py`. Varsity GETs the live job template and merges env (preserves secretRef, live-proven) where old crew built the template; documented reason, keep. Sandbox container cpu 0.5 / memory 1Gi matches old. ARM stop still never called live in varsity (attempt 4 cleanup stop 400'd — execution already terminal). |
| Table credential type | Varsity `DefaultAzureCredential` + bicep `AZURE_CLIENT_ID` (user-assigned identities, live-proven Dec 15) vs old `ManagedIdentityCredential` for system-assigned (`crew/ledger.py:234`). Documented reason, keep; IO bounds now match (fix 6). |
| Table EGT error shapes | Varsity catches `TableTransactionError` + `error_code` enum sets; SDK `_error.py _decode_error` sets exactly that. Old crew's status-code 409/412 catch (`crew/dispatch.py:53`) is coarser. Keep varsity; fakes construct errors as the SDK does. Live conflict codes still unobserved. |
| Table entity types | INT64 counters + `entity_int` unwrap (PR #39), Int32 version/pr_number, datetime properties — live-proven Dec 15. Ledger payload is a single small string (bounded fields); journal chunking is fix 8. |
| Ledger append/query | Append live-proven; `events()` query parameterized like `crew/ledger.py:267`; read-back not yet exercised live. |
| Retail Prices catalog | Documented port of `crew/prices.py`: same URL/filter/paging/aliases/deadlines; fail-loud hardenings documented in module docstring. |
| Key Vault | No SDK client in code; bicep secretRef only, live-proven Dec 15 (App PEM, webhook HMAC). |
| App Insights / OTel | `APPLICATIONINSIGHTS_CONNECTION_STRING` env is set in bicep but nothing consumes it (no SDK in code/pyproject). Dead env, not a shape risk; removal is a bicep change for the owner, not done here. |
| Identity/token scopes | ARM `management.azure.com/.default`, Foundry `cognitiveservices.azure.com/.default`, Table/Blob via DefaultAzureCredential — same as old crew, live-proven Dec 15. |

## Mocked-only, watch list (after this pass)

1. Builder/reviewer usage at scale (cache fields mapped, above;
   first full builder run is the live proof).
2. EGT conflict error codes under real contention.
3. Ledger `events()` query read-back.
4. ARM stop against a running execution.
5. Sandbox worker serving end-to-end (checkout fetch + ping reply):
   worker started live attempt 5 but ping never reached it.

Skipped: live Azure calls, deploy, model calls, crew resume — by
directive. Not checked: bicep identity/secretRef shapes beyond
live proof; GitHub API shapes (not Azure). Risk: first sandbox
run after merge is still the first end-to-end mailbox proof; the
offset fix removes the known blocker, and terminal-status
fail-fast bounds the cost of the next surprise to ~10s of pinging
instead of 5 minutes.
