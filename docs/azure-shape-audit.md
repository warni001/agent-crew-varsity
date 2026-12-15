# Azure shape audit (Dec 15, 2026)

John's directive after the first live crew run: check every Azure
surface varsity calls against what agent-crew proved live, flag
anything mocked but never tested against live Azure. Trigger: build
stage died `TypeError: int() ... not 'EntityProperty'` reading the
spend counter back after a successful planner call ($0.050744).

Root cause class: test fakes that model the SDK as the author
imagined it, not as it behaves. The spend fake unwrapped
`EntityProperty` on write (`tests/test_table_store.py`, pre-fix), so
reads saw plain ints; live `azure.data.tables` deserializes
Edm.Int64 as `EntityProperty(value, EdmType.INT64)` and Edm.Int32
as plain int (`_deserialize.py _from_entity_int64`). Agent-crew
never hit this: `TableLedger` stores JSON payload strings only, no
typed numeric properties (`crew/ledger.py _serialize/_decode`).

## Surfaces

| Surface | Varsity | Agent-crew proven | Status |
|---|---|---|---|
| Table journal (payload JSON + version int, etag CAS) | `varsity/control.py` `_entity/_from_entity` | `crew/ledger.py` TableLedger payload chunks, etag CAS | Live-proven in varsity Dec 15 (admissions, settlement effects, version to 13). `version` read now unwraps EntityProperty defensively. |
| Table fence (state/version/pr_number) | `varsity/fence.py` `_from_entity` | kill fence in old crew (Table CAS) | Admit path live-proven Dec 15; `pr_number` write/read not yet live (no PR yet). Reads now unwrap. Plain-int write is Int32; pr numbers cannot reach 2^31. |
| Table unresolved flag (str/datetime, etag delete) | `varsity/store.py` AzureTableUnresolvedRequestStore | no equivalent (old crew: blob ledger) | Live-proven Dec 15 both ways: flag blocked admissions after 404, cleared after accrual on the $0.050744 run. |
| Table spend counters (INT64 billionths) | `varsity/store.py` AzureTableSpendStore | old crew priced from ledger events, no counter entity | Write live-proven; read-back BROKE live Dec 15 (EntityProperty). Fixed: `entity_int` unwrap on all counter reads; tokens/requests/unpriced now written INT64 too (cumulative tokens pass Int32 in normal life). Fake now keeps EntityProperty on read-back; regression test pins write→fresh-read. |
| Table spend ledger append/query | `varsity/ledger.py` AzureTableSpendLedger | `crew/ledger.py` TableLedger | Append live-proven Dec 15 (planner event). `events()` query read: payload string only, shape matches old crew; not yet exercised live. |
| Table EGT transaction + error codes | `varsity/store.py` submit_transaction | old crew single-entity CAS writes | Create path live-proven Dec 15. Conflict/replay error-code mapping mocked-only; no live 409/412 observed yet. |
| ARM job start (GET template, POST /start, name) | `varsity/admission.py` ArmJobClient, api 2024-03-01 | `crew/jobs.py:26-76`, same api-version | Live-proven Dec 15 (task executions started, env override preserved secretRef). Sandbox job start not yet live. |
| ARM job stop (POST executions/{id}/stop) | `varsity/admission.py` stop_execution | `crew/jobs.py:71` stop_execution | Proven in agent-crew only; varsity stop never called live. Same URL shape. |
| Foundry Responses endpoint + usage | `varsity/agents.py` classic host + `/openai/v1/`, `varsity/gate.py` RequestUsage fields | `crew/clients.py` build_smoke_client, record_usage | Planner role live-proven Dec 15 ($0.050744, cost known). Builder/reviewer roles, cache token fields at scale: mocked-only. |
| Blob mailbox + user-delegation SAS | `varsity/sandbox.py` BlobMailbox, generate_blob_sas | `crew/sandbox.py:196` generate_blob_sas (account-key SAS) | Mocked-only in varsity; build died before sandbox start. Note shape difference: varsity uses user-delegation key, old crew account key — delegation path has no live proof anywhere. |
| Key Vault secretRef (App PEM, webhook secret) | `infra/main.bicep` vault + secretRef env | old crew deploy.sh vault wiring | Live-proven Dec 15 (GitHub App comments/labels, webhook HMAC accepted). |
| Managed identity token scopes | ARM `management.azure.com/.default`, Foundry `cognitiveservices.azure.com/.default`, Table via DefaultAzureCredential | same scopes in old crew | Live-proven Dec 15 for all three. |
| Container Apps ingress/scale-to-zero | receiver app, jobs | old crew receiver + jobs | Live-proven, with one observed wart: cold-start webhook delivery got 502 (unlabeled, ignored action; the edited delivery landed). Lost-delivery risk is covered by reconcile pull, per design. |

## Mocked-only, watch list

1. Blob mailbox SAS (user-delegation) — first sandbox start is the
   live test; smoke job should exercise it before a real task does.
2. ARM stop + sandbox start.
3. EGT conflict error codes under real contention.
4. Ledger `events()` query read-back.
5. Builder/reviewer usage shapes (cache read/write tokens).

Skipped: live Azure calls from this worktree (no deploy, no spend).
Not checked: EGT conflict codes, SAS delegation, ARM stop live.
Risk: first sandbox start may surface the next shape mismatch;
smoke coverage is the mitigation, in the deploy-machine build.
