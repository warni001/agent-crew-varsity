# agent-crew-varsity

Restart of [agent-crew](https://github.com/warni001/agent-crew) on Pydantic AI + Pydantic AI Harness, porting the cost features and rebuilding the rest as deterministic pipeline + typed agents.

Design: [FEATURE-MAP.md](FEATURE-MAP.md) — feature map (port / map / rebuild / drop), costing design, topology, spike list, and phasing. Amended through two third-party review rounds.

Status: Phase 0 contract tests + Phase 1 cost gate built offline (varsity/): admission-scoped $3 cap, $190 stop line, fail-closed pricing with cached rates, price refresh from the Azure Retail Prices catalog (`varsity-refresh-prices`, fail-loud), per-role/per-model/per-admission spend ledger with rollups. Infra/ authored, owner-run deploy.sh not yet run. No live model calls yet.

Constraints: $200 Azure trial credit total, $190 stop line, $3.00 per-task cap, credits expire Dec 26, 2026. No real-money components.
