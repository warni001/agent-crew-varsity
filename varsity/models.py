"""Typed identities carried through every role run of one admission."""

from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    PLANNER = "planner"
    BUILDER = "builder"
    REVIEWER = "reviewer"
    AUDITOR = "auditor"
    DIAGNOSIS = "diagnosis"


@dataclass(frozen=True, kw_only=True)
class AdmissionDeps:
    """Run dependencies: one admission identity across all roles.

    The $3 task cap is scoped to ``admission_id`` so planner, builder,
    reviewer, repair, audit, and diagnosis runs share it. Minted once
    when the issue is admitted; never re-minted per role (the old
    crew's diagnosis leak).
    """

    admission_id: str
    role: Role
