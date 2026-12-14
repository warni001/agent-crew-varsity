"""agent-crew-varsity: cost gate first, pipeline later (FEATURE-MAP.md)."""

from varsity.catalog import CatalogError, refresh_file, refresh_table
from varsity.fence import (
    AdmissionRefusedError,
    AzureTableFenceStore,
    CancelOutcome,
    FenceRecord,
    FenceState,
    InMemoryFenceStore,
    KillFence,
)
from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.github import GitHubAppConfig, GitHubClient, GitHubError
from varsity.ledger import (
    AzureTableSpendLedger,
    CostReport,
    InMemorySpendLedger,
    SpendEvent,
    SpendLedger,
)
from varsity.models import AdmissionDeps, Role
from varsity.prices import PriceTable

__all__ = [
    "AdmissionDeps",
    "AdmissionRefusedError",
    "AzureTableFenceStore",
    "CancelOutcome",
    "FenceRecord",
    "FenceState",
    "InMemoryFenceStore",
    "KillFence",
    "AdmissionsBlockedError",
    "AzureTableSpendLedger",
    "CatalogError",
    "GitHubAppConfig",
    "GitHubClient",
    "GitHubError",
    "CostReport",
    "InMemorySpendLedger",
    "PriceTable",
    "Role",
    "SpendEvent",
    "SpendGate",
    "SpendLedger",
    "refresh_file",
    "refresh_table",
]
