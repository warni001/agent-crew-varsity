"""Typed identities and pipeline contracts.

Only data later code acts on is typed. Judgement stays prose: a
plan's approach, a builder's
summary, and review findings are read by humans/models, not parsed
for control flow.  The exceptions are deliberate and narrow:
planned paths (staging/protected-path boundary), acceptance
criteria (reviewer input), verdict approval/fault target (routing),
and the task outcome settlement consumes.
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Role(StrEnum):
    PLANNER = "planner"
    BUILDER = "builder"
    REVIEWER = "reviewer"
    AUDITOR = "auditor"
    JUDGE = "judge"
    DIAGNOSIS = "diagnosis"


# Missing-usage estimate sizing only -- NOT a cap, never sent as
# max_tokens (owner removed all role output caps Dec 21, 2026:
# reasoning tokens count against max_tokens, so a cap can burn the
# whole input spend and generate nothing; the dollar gate governs).
# Values unchanged from the former caps so estimate conservatism is
# unchanged. Lives here: the gate must not import agents.
MISSING_USAGE_OUTPUT_BOUND: dict[Role, int] = {
    Role.BUILDER: 32_768,
    Role.PLANNER: 16_384,
    Role.REVIEWER: 16_384,
    Role.AUDITOR: 24_576,
}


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


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def default_sandbox_app(base_name: str = "varsity") -> str:
    """Sandbox Container App name derived from the deploy base name.

    Mirrors infra/main.bicep ``sandboxAppName``
    (``ca-${baseName}-sandbox-app``); the one place code fallbacks
    derive the name instead of re-typing the live app name.
    """
    return f"ca-{base_name}-sandbox-app"


class RepoConfig(_Contract):
    """Execution settings snapshotted when a repository is admitted."""

    # Sole home of the default test command; other defaults derive
    # from this field rather than re-typing the tuple.
    test_command: tuple[str, ...] = Field(
        default=("uv", "run", "pytest", "-q"), min_length=1
    )
    sandbox_app: str = Field(min_length=1, pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


class Admission(_Contract):
    """One admitted unit of work. Slice C mints this; pipeline consumes it."""

    admission_id: str = Field(min_length=1)
    repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")
    issue_number: int = Field(gt=0)
    repo_config: RepoConfig | None = None
    base_branch: str = Field(default="main", min_length=1)
    task_branch: str | None = Field(default=None, min_length=1)

    @property
    def branch(self) -> str:
        return self.task_branch or f"crew/task-{self.issue_number}"

    @model_validator(mode="after")
    def _task_branch_never_base_or_protected(self) -> "Admission":
        branch = self.branch
        if (
            branch.startswith(("-", ".", "/"))
            or branch.endswith(("/", ".", ".lock"))
            or ".." in branch
            or "@{" in branch
            or any(c in branch for c in " ~^:?*[\\")
            or any(ord(c) < 32 for c in branch)
        ):
            raise ValueError(f"task branch {branch!r} is not a valid git ref")
        # The pipeline pushes HEAD:refs/heads/{branch}; an admission
        # naming the base branch would bypass PR, review, and fence.
        if self.branch == self.base_branch or self.branch in {
            "main",
            "master",
            "HEAD",
        }:
            raise ValueError(
                f"task branch {self.branch!r} must not be the base "
                "branch or a protected ref"
            )
        return self


class ChangeKind(StrEnum):
    CREATE = "create"
    MODIFY = "modify"
    DELETE = "delete"


class FileChange(_Contract):
    """A predicted path. Scope prediction, not a lock (Dec 21, 2026)."""

    path: str
    change_kind: ChangeKind

    @field_validator("path")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (
            not value
            or path.is_absolute()
            or ".." in path.parts
            or value != path.as_posix()
        ):
            raise ValueError("path must be a normalized relative POSIX path")
        return value


class Scenario(_Contract):
    """Structured text for the reviewer; no gate predicates."""

    given: str
    when: str
    then: str


class Plan(_Contract):
    files_touched: list[FileChange] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(min_length=1)
    scenarios: list[Scenario] = Field(default_factory=list)
    approach: str = ""

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria_non_blank(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("acceptance criteria must not be blank")
        return value

    @model_validator(mode="after")
    def _unique_paths(self) -> "Plan":
        paths = [change.path for change in self.files_touched]
        if len(paths) != len(set(paths)):
            raise ValueError("files_touched paths must be unique")
        return self


class ScopeExpansion(_Contract):
    """One file outside the plan, with why implementation needed it."""

    path: str
    justification: str

    @field_validator("path")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        return FileChange._relative_path(value)

    @field_validator("justification")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("scope expansion justification must not be blank")
        return value


class BuildReport(_Contract):
    """Builder prose. Actual changed paths come from git, never this.

    scope_expansions justifies each changed path outside the plan's
    files_touched prediction; the pipeline stalls on unjustified
    paths and the reviewer judges whether expansion was warranted.
    """

    summary: str = ""
    scope_expansions: list[ScopeExpansion] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_expansions(self) -> "BuildReport":
        paths = [e.path for e in self.scope_expansions]
        if len(paths) != len(set(paths)):
            raise ValueError("scope_expansions paths must be unique")
        return self


class FaultTarget(StrEnum):
    NONE = "none"
    PLAN = "plan"
    BUILD = "build"


class Verdict(_Contract):
    approved: bool
    findings: list[str] = Field(default_factory=list)
    fault_target: FaultTarget = FaultTarget.NONE

    @model_validator(mode="after")
    def _consistent_route(self) -> "Verdict":
        if self.approved and self.fault_target is not FaultTarget.NONE:
            raise ValueError("an approved verdict must have fault_target=none")
        if not self.approved and self.fault_target is FaultTarget.NONE:
            raise ValueError("a rejected verdict must route to plan or build")
        return self


class FaultRoute(_Contract):
    """Transcription of a rejected prose review's route.

    The verdict itself is parsed deterministically from the prose;
    this only carries the plan-vs-build judgment his format lacks,
    with the quoted finding text that justifies it.
    """

    fault_target: FaultTarget
    quote: str = ""

    @model_validator(mode="after")
    def _routed(self) -> "FaultRoute":
        if self.fault_target is FaultTarget.NONE:
            raise ValueError("a rejected review routes to plan or build")
        return self


class PrescriptionTarget(StrEnum):
    TEST = "test"
    PLAN = "plan"
    IMPLEMENTATION = "implementation"


class Prescription(_Contract):
    """Auditor prescription; the agent output itself may be None."""

    target: PrescriptionTarget
    rationale: str
    prescribed_change: str


# Evidence size bounds (issue #229): the caps settlement's comment
# render already applied, now also the journal bound, so an outcome
# row cannot grow unbounded evidence. Not owner numbers: they bound
# text size, never spend/delete/kill. Truncation is always marked.
EVIDENCE_ERROR_MAX_CHARS = 4000
EVIDENCE_REPORT_MAX_CHARS = 12000
EVIDENCE_TEST_OUTPUT_MAX_CHARS = 4000


def bound_evidence(text: str, cap: int, *, tail: bool = False) -> str:
    """``text`` capped at ``cap`` chars, truncation marked in-band."""
    if len(text) <= cap:
        return text
    marker = f"[truncated: evidence exceeded {cap} chars]"
    if tail:
        return marker + "\n" + text[-(cap - len(marker) - 1) :]
    return text[: cap - len(marker) - 1] + "\n" + marker


class TaskStatus(StrEnum):
    READY = "ready"
    ARMED = "armed"
    MERGED = "merged"
    ALREADY_MERGED = "already_merged"
    CLOSED_UNMERGED = "closed_unmerged"
    STALLED = "stalled"
    REFUSED = "refused"


class TaskOutcome(_Contract):
    """Settlement input. Armed and merged are never conflated.

    ``cost_by_role`` values are exact, unrounded Decimal USD from
    the spend ledger. ``stall_reason`` is set for stalled/refused
    outcomes and for already-merged, where settlement must surface
    the irreversible race loudly rather than treating it as a win.
    """

    status: TaskStatus
    admission_id: str
    repo: str
    issue_number: int
    task_branch: str
    pr_number: int | None = None
    pr_url: str | None = None
    head_sha: str | None = None
    tree_sha: str | None = None
    tested_tree_sha: str | None = None
    # Fingerprint measured in the test sandbox (issue #9); set
    # only when it matched the candidate tree fingerprint.
    tested_fingerprint: str | None = None
    cost_by_role: dict[str, Decimal] = Field(default_factory=dict)
    # Per-role: True when that role's charge includes estimated
    # spend (issue #126). Absent in old journaled outcomes, which
    # render unmarked -- no compatibility machinery.
    estimated_by_role: dict[str, bool] = Field(default_factory=dict)
    # Malformed spend-ledger rows skipped building the cost
    # report: totals are floors when nonzero. Absent in old
    # journaled outcomes, which render unmarked.
    malformed_events: int = 0
    cost_unknown: bool = False
    total_cost_usd: Decimal = Decimal(0)
    findings: list[str] = Field(default_factory=list)
    stall_reason: str | None = None
    prescription: Prescription | None = None
    # Stall evidence (any stall with a workspace): WIP branch
    # pushed for inspection, never merged; builder report,
    # test-gate tail, and the failing exception (stage + type +
    # message) as bounded/redacted at capture time.
    evidence_branch: str | None = None
    evidence_report: str | None = None
    evidence_test_output: str | None = None
    evidence_error: str | None = None
    fence_state: str | None = None
