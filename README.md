# agent-crew-varsity

Restart of [agent-crew](https://github.com/warni001/agent-crew) on Pydantic AI + Pydantic AI Harness, porting the cost features and rebuilding the rest as deterministic pipeline + typed agents.

Design: [FEATURE-MAP.md](FEATURE-MAP.md) — feature map (port / map / rebuild / drop), costing design, topology, spike list, and phasing. Amended through two third-party review rounds.

Status: Phase 0/1 cost gate and Phase 2 deterministic pipeline built and merged; infra deployed Dec 14, 2026 (receiver live, repo webhook active, schedule-triggered reconcile job wired). Admission-scoped $3 cap, $190 stop line, fail-closed pricing with cached rates, per-role/per-model/per-admission spend ledger. First organic crew task is the provider-fidelity proof and is owner-gated; no live model spend yet. See FEATURE-MAP.md §7 for phasing.

Constraints: $200 Azure trial credit total, $190 stop line, $3.00 per-task cap, credits expire Dec 26, 2026. No real-money components.

## Operator kill path (issue #7)

The receiver exposes HMAC-signed operator routes (same signing as the GitHub webhook: `X-Hub-Signature-256` is `sha256=` + HMAC-SHA256 of the exact body, keyed with the webhook secret from Key Vault). Disarm is driven synchronously and verified by reading the PR back; the task execution is then stopped.

- `POST /cancel` with `{"admission_id": "..."}` — cancel one admission: disarm its PR, refuse it if not started, stop its task execution if running.
- `POST /global-stop` with `{}` — write the global stop (no new admissions or arms), disarm every ARMING/ARMED PR, refuse pending admissions, stop running task executions. There is no un-stop route; clearing a global stop is a deliberate manual table edit.

Response `200` means terminal (`disarmed_verified`, `already_merged`, or `closed_unmerged` per admission). `202` means kill intent is durable but not yet terminal — the PR may still be armed and reconcile (receiver timer plus the schedule-triggered reconcile job) is still driving it; do not report it as cancelled. `already_merged` is reported as itself, never folded into "cancelled".

```bash
BODY='{"admission_id":"<admission-id>"}'   # or '{}' for /global-stop
SIG="sha256=$(printf %s "$BODY" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $2}')"
curl -sS -X POST "$RECEIVER_URL/cancel" \
  -H 'Content-Type: application/json' \
  -H "X-Hub-Signature-256: $SIG" \
  --data-binary "$BODY"
```

Unattended auto-merge arming stays off unless `VARSITY_AUTO_MERGE_ARMING=on` is set at deploy time.
