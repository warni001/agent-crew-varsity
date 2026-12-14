"""agent-crew-varsity: cost gate first, pipeline later (FEATURE-MAP.md)."""

from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.models import AdmissionDeps, Role
from varsity.prices import PriceTable

__all__ = ["AdmissionDeps", "AdmissionsBlockedError", "PriceTable", "Role", "SpendGate"]
