"""Planner/builder/reviewer/auditor agents.

All roles share the spend gate capability and one admission identity.
Only the builder gets tools, and its Coder capability is only ever
run with a RemoteSandboxBackend workspace by the pipeline: spike #3
disproved in-process isolation, so there is deliberately no local
workspace option in this factory. Reviewer and auditor are tool-free;
the reviewer judges the diff and criteria in its prompt.
"""

from __future__ import annotations

import json
import logging
import math
import os
import hashlib
import secrets
from asyncio import CancelledError
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

from pydantic_ai import Agent, NativeOutput, RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    CompactionThreshold,
    RetryOnModelErrors,
    on_event,
)
from pydantic_ai.messages import TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import (
    OpenAIChatModel,
    OpenAIChatModelSettings,
    OpenAIResponsesModel,
    OpenAIResponsesModelSettings,
)
from pydantic_ai.providers.azure import AzureProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.exceptions import ModelConnectionError
from pydantic_ai.usage import RunUsage, UsageLimits
from pydantic_ai_harness.coder import Coder
from pydantic_ai_harness.compaction import (
    ContextUsageMeasuredEvent,
    DeduplicateFileReads,
    ReportContextUsage,
)
from pydantic_ai_harness.detect_loops import DetectLoops
from pydantic_ai_harness.repo_context import RepoContext
from pydantic_ai_harness.report_stale_files import ReportStaleFiles
from pydantic_ai_harness.require_verification import RequireVerification
from pydantic_ai_harness.trajectory_judge import AllGood, Steer, TrajectoryJudge
from pydantic_ai_harness.warn_on_cache_busts import WarnOnCacheBusts
from pydantic_ai_harness.wrap_up_at_limits import WrapUpAtLimits

from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.models import (
    AdmissionDeps,
    BuildReport,
    Plan,
    FaultRoute,
    Prescription,
    Role,
)
from varsity.prices import (
    NIM_DEFAULT_BASE_URL,
    PROVIDERS,
    REASONING_EFFORTS,
    PriceTable,
)


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_EFFORTS: frozenset[str] = frozenset(REASONING_EFFORTS)
# Model name defaults have one home (issue #241): these two
# constants. .env selection (VARSITY_ROLE_MODEL /
# VARSITY_JUDGE_MODEL) overrides them; deploy.sh derives its
# unset fallback from here instead of re-typing the names;
# bicepparam and .env.example carry no default copy (empty /
# unset falls through). The one structural copy left is the
# bicep var fallback in infra/main.bicep (a template applied
# without deploy.sh still needs a literal); a parity test pins
# it to these constants so drift fails the suite.
ROLE_DEFAULT_MODEL = "gpt-6-luna"
JUDGE_DEFAULT_DEPLOYMENT = "gpt-6.3-astra"
JUDGE_DEFAULT_EFFORT: ReasoningEffort = "medium"
# Judge trigger defaults only when deploy config is absent
# (issue #240): spend threshold owner Dec 24, 2026. Tuning is
# VARSITY_JUDGE_SPEND_THRESHOLD_USD / _WINDOW_TOKENS / _EVERY
# in .env, wired through deploy.sh/bicep like VARSITY_JUDGE.
JUDGE_DEFAULT_SPEND_THRESHOLD_USD = Decimal("0.20")
JUDGE_DEFAULT_WINDOW_TOKENS = 20_000
JUDGE_DEFAULT_EVERY = 1

PONYTAIL_PATH = Path(__file__).resolve().parents[1] / "ponytail.md"
PONYTAIL_REVIEW_PATH = (
    Path(__file__).resolve().parents[1] / "ponytail-review.md"
)
_LOG = logging.getLogger(__name__)

# Tooling never enforces spending; the dollar gate alone does.
# No token limits on any role. request_limit=None explicitly:
# omitting usage_limits would silently restore the core default
# request_limit=50.
NO_USAGE_LIMITS = UsageLimits(request_limit=None)


BuilderAutonomy = Literal["low", "medium", "high", "max"]
_AUTONOMIES: frozenset[str] = frozenset(("low", "medium", "high", "max"))


@dataclass(frozen=True, kw_only=True)
class HarnessConfig:
    """Builder/role harness tuning: deploy config, not literals.

    Defaults are exactly the values live before issue #244;
    .env -> deploy.sh -> bicepparam -> bicep -> task env carries
    the same defaults, so unset config builds the identical
    agents. Structural choices stay in code: capability
    composition, dedupe instance sharing, no working_dir,
    sub_agents off, unrestricted_filesystem off, strict off,
    max_image_side None (no cap), loop action nudge, judge
    retries 0. None of these values is a spend limit: tooling
    never enforces spending, the dollar gate alone does.
    """

    compaction_tokens: int = 60_000
    loop_window: int = 25
    loop_repeated_call_threshold: int = 3
    loop_repeated_result_threshold: int = 2
    loop_alternating_calls_threshold: int = 2
    loop_repeated_text_threshold: int = 2
    loop_repeated_parallel_call_threshold: int = 3
    wrap_up_margin_seconds: float = 180.0
    builder_autonomy: BuilderAutonomy = "max"
    builder_caching: bool = True
    warn_on_cache_busts: bool = False
    role_tool_retries: int = 1
    role_output_retries: int = 1
    connection_retry_max_attempts: int = 3
    connection_retry_initial_delay_seconds: float = 0.1
    connection_retry_max_delay_seconds: float = 0.1

    def __post_init__(self) -> None:
        positive = {
            "VARSITY_BUILDER_COMPACTION_TOKENS": self.compaction_tokens,
            "VARSITY_BUILDER_LOOP_WINDOW": self.loop_window,
            "VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD": (
                self.loop_repeated_call_threshold
            ),
            "VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD": (
                self.loop_repeated_result_threshold
            ),
            "VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD": (
                self.loop_alternating_calls_threshold
            ),
            "VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD": (
                self.loop_repeated_text_threshold
            ),
            "VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD": (
                self.loop_repeated_parallel_call_threshold
            ),
            "VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS": (
                self.connection_retry_max_attempts
            ),
        }
        for name, value in positive.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        # DetectLoops itself requires window/thresholds >= 2;
        # reject here so the error names the config variable.
        for name in positive:
            if "_LOOP_" in name and positive[name] < 2:
                raise ValueError(f"{name} must be at least 2")
        for name, value in {
            "VARSITY_ROLE_TOOL_RETRIES": self.role_tool_retries,
            "VARSITY_ROLE_OUTPUT_RETRIES": self.role_output_retries,
        }.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name, seconds in {
            "VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS": (
                self.wrap_up_margin_seconds
            ),
            "VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS": (
                self.connection_retry_initial_delay_seconds
            ),
            "VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS": (
                self.connection_retry_max_delay_seconds
            ),
        }.items():
            if (
                isinstance(seconds, bool)
                or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds)
                or seconds < 0
            ):
                raise ValueError(f"{name} must be a finite non-negative number")
        if (
            self.connection_retry_max_delay_seconds
            < self.connection_retry_initial_delay_seconds
        ):
            raise ValueError(
                "VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS must be at "
                "least VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS"
            )
        if self.builder_autonomy not in _AUTONOMIES:
            raise ValueError(
                "VARSITY_BUILDER_AUTONOMY must be one of "
                f"{sorted(_AUTONOMIES)}"
            )
        for name, flag in {
            "VARSITY_BUILDER_CACHING": self.builder_caching,
            "VARSITY_BUILDER_WARN_ON_CACHE_BUSTS": self.warn_on_cache_busts,
        }.items():
            if not isinstance(flag, bool):
                raise ValueError(f"{name} must be on or off")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "HarnessConfig":
        defaults = cls()

        def integer(name: str, default: int) -> int:
            raw = env.get(name)
            if raw is None:
                return default
            try:
                return int(raw.strip(), 10)
            except ValueError:
                raise ValueError(f"{name} must be an integer") from None

        def number(name: str, default: float) -> float:
            raw = env.get(name)
            if raw is None:
                return default
            try:
                return float(raw.strip())
            except ValueError:
                raise ValueError(f"{name} must be a number") from None

        def switch(name: str, default: bool) -> bool:
            raw = env.get(name)
            if raw is None:
                return default
            value = raw.strip().lower()
            if value not in ("on", "off"):
                raise ValueError(f"{name} must be on or off")
            return value == "on"

        autonomy = env.get(
            "VARSITY_BUILDER_AUTONOMY", defaults.builder_autonomy
        ).strip().lower()
        if autonomy not in _AUTONOMIES:
            raise ValueError(
                "VARSITY_BUILDER_AUTONOMY must be one of "
                f"{sorted(_AUTONOMIES)}"
            )
        return cls(
            compaction_tokens=integer(
                "VARSITY_BUILDER_COMPACTION_TOKENS", defaults.compaction_tokens
            ),
            loop_window=integer(
                "VARSITY_BUILDER_LOOP_WINDOW", defaults.loop_window
            ),
            loop_repeated_call_threshold=integer(
                "VARSITY_BUILDER_LOOP_REPEATED_CALL_THRESHOLD",
                defaults.loop_repeated_call_threshold,
            ),
            loop_repeated_result_threshold=integer(
                "VARSITY_BUILDER_LOOP_REPEATED_RESULT_THRESHOLD",
                defaults.loop_repeated_result_threshold,
            ),
            loop_alternating_calls_threshold=integer(
                "VARSITY_BUILDER_LOOP_ALTERNATING_CALLS_THRESHOLD",
                defaults.loop_alternating_calls_threshold,
            ),
            loop_repeated_text_threshold=integer(
                "VARSITY_BUILDER_LOOP_REPEATED_TEXT_THRESHOLD",
                defaults.loop_repeated_text_threshold,
            ),
            loop_repeated_parallel_call_threshold=integer(
                "VARSITY_BUILDER_LOOP_REPEATED_PARALLEL_CALL_THRESHOLD",
                defaults.loop_repeated_parallel_call_threshold,
            ),
            wrap_up_margin_seconds=number(
                "VARSITY_BUILDER_WRAP_UP_MARGIN_SECONDS",
                defaults.wrap_up_margin_seconds,
            ),
            builder_autonomy=cast(BuilderAutonomy, autonomy),
            builder_caching=switch(
                "VARSITY_BUILDER_CACHING", defaults.builder_caching
            ),
            warn_on_cache_busts=switch(
                "VARSITY_BUILDER_WARN_ON_CACHE_BUSTS",
                defaults.warn_on_cache_busts,
            ),
            role_tool_retries=integer(
                "VARSITY_ROLE_TOOL_RETRIES", defaults.role_tool_retries
            ),
            role_output_retries=integer(
                "VARSITY_ROLE_OUTPUT_RETRIES", defaults.role_output_retries
            ),
            connection_retry_max_attempts=integer(
                "VARSITY_CONNECTION_RETRY_MAX_ATTEMPTS",
                defaults.connection_retry_max_attempts,
            ),
            connection_retry_initial_delay_seconds=number(
                "VARSITY_CONNECTION_RETRY_INITIAL_DELAY_SECONDS",
                defaults.connection_retry_initial_delay_seconds,
            ),
            connection_retry_max_delay_seconds=number(
                "VARSITY_CONNECTION_RETRY_MAX_DELAY_SECONDS",
                defaults.connection_retry_max_delay_seconds,
            ),
        )


def _connection_retry(
    harness: HarnessConfig | None = None,
) -> RetryOnModelErrors[Any]:
    config = harness if harness is not None else HarnessConfig()
    return RetryOnModelErrors(
        retry_on=(ModelConnectionError,),
        max_attempts=config.connection_retry_max_attempts,
        initial_delay=config.connection_retry_initial_delay_seconds,
        max_delay=config.connection_retry_max_delay_seconds,
    )


# Desired effort is deploy config, not code (owner, Dec 30,
# 2026): VARSITY_ROLE_REASONING_EFFORT for every pipeline role,
# VARSITY_<ROLE>_REASONING_EFFORT per role, wired .env ->
# deploy.sh -> bicep -> task env like the model selection.
# These defaults only apply when config is absent (bicep and
# .env.example carry the same max/medium). Desired effort is
# clamped at agent build to the deployment's discovered
# supported efforts (registry capability; issue #221), so max
# desired on a model whose ceiling is xhigh sends xhigh.
# Max desired every pipeline role: the dollar gate bounds the
# cost of thinking harder, and a weaker plan or prescription
# wastes builder spend downstream of it. The trajectory judge
# has its own effort.
ROLE_DEFAULT_EFFORT: dict[Role, ReasoningEffort] = {
    Role.BUILDER: "max",
    Role.PLANNER: "max",
    Role.REVIEWER: "max",
    Role.AUDITOR: "max",
}
# All pipeline roles default to ROLE_DEFAULT_MODEL; the
# trajectory judge has its own JUDGE_DEFAULT_DEPLOYMENT.
ROLE_DEFAULT_DEPLOYMENT: dict[Role, str] = {
    Role.BUILDER: ROLE_DEFAULT_MODEL,
    Role.PLANNER: ROLE_DEFAULT_MODEL,
    Role.REVIEWER: ROLE_DEFAULT_MODEL,
    Role.AUDITOR: ROLE_DEFAULT_MODEL,
}

HEADLESS_TEXT = (
    "Headless run: nobody can answer questions. Read what the task needs; "
    "prefer grep and range reads on large files; never re-read a file that "
    "has not changed. If blocked, stop and report the blocker; do not "
    "retry variations hoping."
)
WRAP_UP_TEXT = (
    "Limit reached. Stop tool work. Report: files changed, what each change "
    "does, exact verification commands you ran with observed results, and what is "
    "unfinished or blocked. Do not claim the task is done."
)


def load_ponytail_text(path: Path = PONYTAIL_PATH) -> str:
    """The vendored ponytail.md, read verbatim at runtime.

    Single source of truth: every role's instructions embed exactly
    these words, loaded from the file -- no embedded copy, no
    paraphrase, identity by construction. Missing file fails loud
    at agent construction, never silently without the rules.
    The vendored file is byte-identical to agent-crew's ponytail.md;
    a test pins its sha256 so drift fails the suite.
    """
    return path.read_text(encoding="utf-8")


def load_ponytail_review_text(path: Path = PONYTAIL_REVIEW_PATH) -> str:
    """Upstream ponytail-review SKILL.md body, verbatim at runtime.

    Frontmatter stripped at vendoring; the body is byte-identical to
    DietrichGebert/ponytail skills/ponytail-review. A test pins its
    sha256. Missing file fails loud at agent construction.
    """
    return path.read_text(encoding="utf-8")

_PLANNER = """You are the planner. Turn the issue into a typed Plan.
files_touched is a scope prediction, not a lock: name every path you
expect the builder to create, modify, or delete, including tests and
lockfiles. The builder may expand beyond it with justification.
acceptance_criteria are observable outcomes the reviewer will judge.
Scenarios are structured text, not a gate. Approach is prose.
Do not plan protected paths (.git, .env, secrets, workflow files).
{ponytail}"""

_BUILDER = """You are the builder. Implement the plan in the sandbox workspace.
files_touched is the planner's prediction, not a lock. Stay inside it
where you can; when implementation proves another file necessary, touch
it and justify that file in scope_expansions -- one entry per added
file, concrete reason. Unjustified files outside the plan stall the
run; protected paths always stall. Run relevant checks, but the
pipeline reruns the suite itself: your claims are not evidence.
Never seek credentials or authority; none are available by design.
Enumerate tools before assuming one is absent: curl -s localhost:8080/tools lists RPC ops and shell binaries present (fallback: command -v <name>).
Batch independent tool calls in one response: several file reads, searches, or checks together, not one per response. One needed call goes alone. Never skip a needed call.
""" + HEADLESS_TEXT + """
{ponytail}"""

_REVIEWER = """You are the reviewer. Judge the diff against the issue,
acceptance criteria, and scenarios. You have no tools and cannot edit;
the diff and plan in your prompt are the whole record -- where the
instructions below say to read connected code, judge from what the
prompt carries and name what you could not check. Approve only if the
diff satisfies the criteria at the stated head. Files changed outside
the plan's files_touched are scope expansions: judge each justification
in the builder summary record -- warranted expansion ships, unwarranted
expansion is a must-fix finding faulting the build.

{ponytail_review}
Output contract: return the prose review exactly in the format above.
Always end with the Verdict line -- `Verdict: Ship.` when nothing must
be fixed (including the nothing-found case), otherwise
`Verdict: fix <numbers> first.` -- even when the format above would
omit it. The pipeline parses that line deterministically; no other
structure is wanted."""

_FAULT_ROUTER = """You transcribe one routing judgment from a prose
code review. Do not rewrite, soften, or re-judge the review. Answer
only whether its must-fix findings are defects in scope/approach/files
(fault_target=plan) or defects in implementation/tests
(fault_target=build), and quote the finding text that justifies the
route, word for word."""

_AUDITOR = """You are the auditor. Given deterministic evidence about a stall,
decide whether the test, the plan, or the implementation should change.
Return null unless the evidence supports a concrete prescription.
Do not invent facts not in the evidence.
{ponytail}"""


@dataclass(frozen=True, kw_only=True)
class RoleModelConfig:
    deployment: str
    # Provider selection is config (issue #261): foundry is the
    # default every existing selection reads as; nvidia-nim runs
    # the model ID as-is over chat completions, no Foundry
    # deployment. The registry entry must agree (checked at
    # model build) so pricing attribution names the real provider.
    provider: str = "foundry"
    reasoning_effort: ReasoningEffort = "max"

    def __post_init__(self) -> None:
        if self.provider not in PROVIDERS:
            raise ValueError(
                f"provider must be one of {list(PROVIDERS)}, "
                f"got {self.provider!r}"
            )


@dataclass(frozen=True, kw_only=True)
class AgentConfig:
    # Empty only when no selected role/judge runs on Foundry
    # (issue #261 NIM-only selection); from_env enforces that.
    foundry_endpoint: str = ""
    nim_base_url: str = NIM_DEFAULT_BASE_URL
    # Key Vault secret nvidia-nim-api-key, wired to task env by
    # bicep secretRef; never logged (repr off), never in .env.
    nim_api_key: str = field(default="", repr=False)
    # Storage registry (#236): endpoint lookup reads it; empty
    # default only for fake-model wiring, real Azure model
    # construction fails loud on an empty registry.
    registry: PriceTable = field(
        default_factory=lambda: PriceTable(deployments={})
    )
    planner: RoleModelConfig = RoleModelConfig(deployment=ROLE_DEFAULT_MODEL)
    builder: RoleModelConfig = RoleModelConfig(deployment=ROLE_DEFAULT_MODEL)
    reviewer: RoleModelConfig = RoleModelConfig(deployment=ROLE_DEFAULT_MODEL)
    auditor: RoleModelConfig = RoleModelConfig(deployment=ROLE_DEFAULT_MODEL)
    judge: RoleModelConfig = RoleModelConfig(
        deployment=JUDGE_DEFAULT_DEPLOYMENT,
        reasoning_effort=JUDGE_DEFAULT_EFFORT,
    )
    # Owner decision D3 (Dec 27, 2026): trajectory judge off by
    # default; it re-earns its place via A/B (VARSITY_JUDGE=on).
    judge_enabled: bool = False
    harness: HarnessConfig = field(default_factory=HarnessConfig)
    judge_spend_threshold_usd: Decimal = JUDGE_DEFAULT_SPEND_THRESHOLD_USD
    judge_window_tokens: int = JUDGE_DEFAULT_WINDOW_TOKENS
    judge_every: int = JUDGE_DEFAULT_EVERY

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        registry: PriceTable | None = None,
    ) -> "AgentConfig":
        values = os.environ if env is None else env
        endpoint = values.get("FOUNDRY_ENDPOINT", "").strip()

        def provider(var: str, fallback_var: str | None = None) -> str:
            source = var
            raw = values.get(var)
            if raw is None and fallback_var is not None:
                source = fallback_var
                raw = values.get(fallback_var)
            selected = (raw or "foundry").strip().lower()
            if selected not in PROVIDERS:
                raise ValueError(
                    f"{source} must be one of {list(PROVIDERS)}, "
                    f"got {selected!r}"
                )
            return selected

        def role_config(role: Role) -> RoleModelConfig:
            prefix = f"VARSITY_{role.value.upper()}"
            deployment = values.get(
                f"{prefix}_MODEL", ROLE_DEFAULT_DEPLOYMENT[role]
            ).strip()
            # Desired effort: per-role override, else the role
            # setting, else the code default -- mirroring model
            # selection (VARSITY_<ROLE>_MODEL / VARSITY_ROLE_MODEL).
            effort_var = f"{prefix}_REASONING_EFFORT"
            if effort_var not in values:
                effort_var = "VARSITY_ROLE_REASONING_EFFORT"
            effort = values.get(
                effort_var, ROLE_DEFAULT_EFFORT[role]
            ).strip().lower()
            if not deployment:
                raise ValueError(f"{prefix}_MODEL must not be blank")
            if effort not in _EFFORTS:
                raise ValueError(
                    f"{effort_var} must be one of {sorted(_EFFORTS)}"
                )
            return RoleModelConfig(
                deployment=deployment,
                provider=provider(
                    f"{prefix}_PROVIDER", "VARSITY_ROLE_PROVIDER"
                ),
                reasoning_effort=cast(ReasoningEffort, effort),
            )

        judge_deployment = values.get(
            "VARSITY_JUDGE_MODEL", JUDGE_DEFAULT_DEPLOYMENT
        ).strip()
        if not judge_deployment:
            raise ValueError("VARSITY_JUDGE_MODEL must not be blank")
        judge_effort = values.get(
            "VARSITY_JUDGE_REASONING_EFFORT", JUDGE_DEFAULT_EFFORT
        ).strip().lower()
        if judge_effort not in _EFFORTS:
            raise ValueError(
                "VARSITY_JUDGE_REASONING_EFFORT must be one of "
                f"{sorted(_EFFORTS)}"
            )
        judge_switch = values.get("VARSITY_JUDGE", "off").strip().lower()
        if judge_switch not in ("on", "off"):
            raise ValueError("VARSITY_JUDGE must be on or off")
        judge_provider = provider("VARSITY_JUDGE_PROVIDER")
        nim_base_url = values.get(
            "VARSITY_NIM_BASE_URL", NIM_DEFAULT_BASE_URL
        ).strip().rstrip("/")
        parsed_nim_url = urlparse(nim_base_url)
        if parsed_nim_url.scheme not in ("http", "https") or not (
            parsed_nim_url.hostname
        ):
            raise ValueError(
                "VARSITY_NIM_BASE_URL must be an http(s) URL, "
                f"got {nim_base_url!r}"
            )
        nim_api_key = values.get("VARSITY_NVIDIA_NIM_API_KEY", "").strip()

        def judge_decimal(var: str, default: Decimal) -> Decimal:
            raw = values.get(var)
            if raw is None:
                return default
            try:
                amount = Decimal(raw.strip())
            except InvalidOperation:
                raise ValueError(
                    f"{var} must be a positive dollar amount, got {raw!r}"
                ) from None
            # Decimal() accepts NaN/Infinity; neither is a threshold.
            if not amount.is_finite() or amount <= 0:
                raise ValueError(
                    f"{var} must be a positive dollar amount, got {raw!r}"
                )
            return amount

        def judge_positive_int(var: str, default: int) -> int:
            raw = values.get(var)
            if raw is None:
                return default
            try:
                amount = int(raw.strip())
            except ValueError:
                raise ValueError(
                    f"{var} must be a positive integer, got {raw!r}"
                ) from None
            if amount <= 0:
                raise ValueError(
                    f"{var} must be a positive integer, got {raw!r}"
                )
            return amount

        roles = {
            role: role_config(role)
            for role in (
                Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR
            )
        }
        judge_enabled = judge_switch == "on"
        selected_providers = [c.provider for c in roles.values()]
        if judge_enabled:
            selected_providers.append(judge_provider)
        if "foundry" in selected_providers and not endpoint:
            raise ValueError("FOUNDRY_ENDPOINT is required for role agents")
        if "nvidia-nim" in selected_providers and not nim_api_key:
            raise ValueError(
                "VARSITY_NVIDIA_NIM_API_KEY is required when a role "
                "or the judge selects provider nvidia-nim (Key Vault "
                "secret nvidia-nim-api-key, wired by bicep secretRef)"
            )
        return cls(
            foundry_endpoint=endpoint,
            nim_base_url=nim_base_url,
            nim_api_key=nim_api_key,
            registry=registry
            if registry is not None
            else PriceTable(deployments={}),
            planner=roles[Role.PLANNER],
            builder=roles[Role.BUILDER],
            reviewer=roles[Role.REVIEWER],
            auditor=roles[Role.AUDITOR],
            judge=RoleModelConfig(
                deployment=judge_deployment,
                provider=judge_provider,
                reasoning_effort=cast(ReasoningEffort, judge_effort),
            ),
            judge_enabled=judge_enabled,
            harness=HarnessConfig.from_env(values),
            judge_spend_threshold_usd=judge_decimal(
                "VARSITY_JUDGE_SPEND_THRESHOLD_USD",
                JUDGE_DEFAULT_SPEND_THRESHOLD_USD,
            ),
            judge_window_tokens=judge_positive_int(
                "VARSITY_JUDGE_WINDOW_TOKENS", JUDGE_DEFAULT_WINDOW_TOKENS
            ),
            judge_every=judge_positive_int(
                "VARSITY_JUDGE_EVERY", JUDGE_DEFAULT_EVERY
            ),
        )

    def for_role(self, role: Role) -> RoleModelConfig:
        return {
            Role.PLANNER: self.planner,
            Role.BUILDER: self.builder,
            Role.REVIEWER: self.reviewer,
            Role.AUDITOR: self.auditor,
            Role.JUDGE: self.judge,
        }[role]


@dataclass(frozen=True, kw_only=True)
class RoleAgents:
    planner: Agent[AdmissionDeps, Plan]
    builder: Agent[AdmissionDeps, BuildReport]
    reviewer: Agent[AdmissionDeps, str]
    fault_router: Agent[AdmissionDeps, FaultRoute]
    auditor: Agent[AdmissionDeps, Prescription | None]


def _classic_endpoint(value: str) -> str:
    """Classic Azure OpenAI endpoint for a Foundry account value.

    Mirrors agent-crew's derive_classic_endpoint (crew/config.py),
    proven live there Nov 19, 2026: the project endpoint returns
    hollow 200s and the cognitiveservices host is not the surface
    that serves Responses; https://<account>.openai.azure.com is.
    A classic endpoint passes through unchanged. Anything else
    fails loud instead of silently routing to a wrong surface.
    """
    host = urlparse(value).hostname or ""
    for suffix in (".services.ai.azure.com", ".cognitiveservices.azure.com"):
        if host.endswith(suffix):
            return f"https://{host[: -len(suffix)]}.openai.azure.com"
    if host.endswith(".openai.azure.com"):
        return f"https://{host}"
    raise ValueError(f"cannot derive classic Azure OpenAI endpoint from {value!r}")


def _role_models(config: AgentConfig) -> dict[Role, Model]:
    return {
        role: _provider_model(config, config.for_role(role))
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    }


def _provider_model(config: AgentConfig, selection: RoleModelConfig) -> Model:
    """One selected model; config provider must match the registry.

    The registry is the pricing/attribution record, so a config
    selection naming a different provider than the stored entry
    fails loud at build instead of running one provider and
    pricing/ledgering another (issue #261, no silent failover).
    """
    registered = config.registry.provider_for(selection.deployment)
    if registered != selection.provider:
        raise ValueError(
            f"model {selection.deployment!r} is registered to "
            f"provider {registered!r} but config selects "
            f"{selection.provider!r}; re-run deploy.sh so discovery "
            "records the selected provider, or fix the selection"
        )
    if selection.provider == "nvidia-nim":
        return _nim_model(config, selection.deployment)
    return _azure_model(config, selection.deployment)


def _nim_model(config: AgentConfig, deployment: str) -> Model:
    """NVIDIA NIM hosted model over OpenAI-compatible chat.

    Model ID as-is, slash included; API-key auth from the Key
    Vault secret wired to task env; retries disabled like every
    model client here. reasoning_content maps to ThinkingPart
    in the chat model (content stays the payload), and usage
    maps prompt/completion/cached/reasoning tokens with
    reasoning a subset of completion -- both verified against
    the installed pydantic-ai in tests, no live call.
    """
    from openai import AsyncOpenAI

    if config.registry.endpoint_for(deployment) != "chat":
        raise ValueError(
            f"nvidia-nim model {deployment!r} must be registered "
            "with the chat endpoint"
        )
    if not config.nim_api_key:
        raise ValueError(
            "VARSITY_NVIDIA_NIM_API_KEY is required for provider "
            "nvidia-nim (Key Vault secret nvidia-nim-api-key)"
        )
    provider = OpenAIProvider(
        openai_client=AsyncOpenAI(
            base_url=config.nim_base_url.rstrip("/") + "/",
            api_key=config.nim_api_key,
            max_retries=0,
        )
    )
    return OpenAIChatModel(deployment, provider=provider)


def _azure_model(config: AgentConfig, deployment: str) -> Model:
    """One deployment model; registry endpoint decides host + class.

    Responses models live on the classic .openai.azure.com host;
    chat models (e.g. DeepSeek) only resolve on the Foundry
    .cognitiveservices.azure.com host. Both use /openai/v1/ with
    api_version="preview", Entra auth, retries disabled so a retry
    cannot spend outside the gate's accounting.
    """
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider
    from openai import AsyncAzureOpenAI, AsyncOpenAI

    sync_token = get_bearer_token_provider(
        DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
    )

    async def token_provider() -> str:
        return sync_token()

    host = (
        config.foundry_endpoint.rstrip("/")
        if config.registry.endpoint_for(deployment) == "chat"
        else _classic_endpoint(config.foundry_endpoint)
    )
    if config.registry.endpoint_for(deployment) == "chat":
        # Plain OpenAI client: AsyncAzureOpenAI rewrites the path to
        # /deployments/{model}/chat/completions, which Foundry chat
        # deployments 404. Working shape: POST /openai/v1/chat/completions
        # with the deployment name in the body, Entra bearer token.
        provider: OpenAIProvider | AzureProvider = OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url=f"{host}/openai/v1/",
                api_key=token_provider,
                max_retries=0,
            )
        )
    else:
        provider = AzureProvider(
            openai_client=AsyncAzureOpenAI(
                base_url=f"{host}/openai/v1/",
                api_version="preview",
                azure_ad_token_provider=token_provider,
                max_retries=0,
            )
        )
    return _deployment_model(deployment, provider, config.registry)


def _deployment_model(
    deployment: str, provider: Any, registry: PriceTable
) -> Model:
    if registry.endpoint_for(deployment) == "chat":
        return OpenAIChatModel(deployment, provider=provider)
    return OpenAIResponsesModel(deployment, provider=provider)


# No output cap (owner, Dec 21): reasoning tokens count against
# max_tokens; a 1,024 cap killed a builder run. The judge defaults to
# Astra at medium effort; actual usage is charged at its deployment's
# rates. Trigger numbers are deploy config (issue #240); the
# JUDGE_DEFAULT_* values above apply only when config is absent.
JUDGE_INSTRUCTIONS = """You are a trajectory judge reviewing a coding agent's run in progress.
You are shown the most recent slice of its trajectory as JSON entries.
Deliver exactly one verdict: all-good when the run is on track, or
steer with a short, specific, actionable correction. Steering
interrupts the running agent, so steer only when worth it.
Review focus: rereading files that have not changed; context
ballooning through large-file reads instead of grep or range reads;
work drifting off the plan; claiming verification without running it."""


# Harness shell housekeeping while a background command runs:
# status/output/log_clears polling is not builder trajectory and
# must not advance spend or trigger an evaluation (owner, Dec 23, 2026:
# judge is useful, AllGood on polling is waste).
_POLLING_MARKERS = (
    ".pydantic-ai-harness/shell/",
    "status.json",
    "output.log",
    "log_clears",
)


def _is_polling(text: str) -> bool:
    return any(marker in text for marker in _POLLING_MARKERS)


def _judge_worthy_digest(prompt: str) -> str:
    """Digest of the trajectory with polling lines removed.

    Equal digests across spend triggers mean nothing judge-worthy
    happened since the last evaluation; skip the billed call.
    """
    kept = [line for line in prompt.splitlines() if not _is_polling(line)]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()


@dataclass(kw_only=True)
class _ChargedTrajectoryJudge(TrajectoryJudge[AdmissionDeps]):
    """TrajectoryJudge charged to the gate at actual usage.

    Judge runs concurrently with builder; unresolved-flag request
    path would collide, so: preflight cutoff/stop before, charge
    actual provider usage after via SpendGate.charge_actual.
    Failures log and skip, never kill the builder run.
    """

    gate: SpendGate
    deployment: str
    spend_threshold_usd: Decimal = JUDGE_DEFAULT_SPEND_THRESHOLD_USD
    # The Harness hook is invoked only on threshold-qualified responses.
    every: int = JUDGE_DEFAULT_EVERY
    _last_evaluated: str | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _builder_spend_since_verdict: Decimal = field(
        default=Decimal("0"), init=False, repr=False, compare=False
    )
    _pending_builder_spend: Decimal | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _queued_response: tuple[Any, Any, Any] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    async def after_model_request(
        self, ctx: Any, *, request_context: Any, response: Any
    ) -> Any:
        # Polling-only responses are not builder work and do not advance
        # spend, even if their reported usage is large.
        calls = [
            part for part in response.parts if isinstance(part, ToolCallPart)
        ]
        if calls and all(_is_polling(str(part.args)) for part in calls):
            return response

        # Reuse the gate's request-pricing callback without charging twice.
        price = self.gate.capability().price
        if price is None:
            raise RuntimeError("spend gate has no request price function")
        request_spend = price(response)
        if request_spend is None:
            raise RuntimeError("spend gate did not price builder response")
        self._builder_spend_since_verdict += request_spend
        if self._builder_spend_since_verdict < self.spend_threshold_usd:
            return response
        if self._work is not None and self._work.state == "running":
            # Preserve the latest trigger while an evaluation is in
            # flight; a final builder response may be the last chance to
            # judge the additional builder spend.
            self._queued_response = (ctx, request_context, response)
            return response

        # Delegate only threshold-qualified responses to Harness. Its
        # one-request cadence then supplies the existing window,
        # digest, and in-flight evaluation behavior without adding a
        # second trigger.
        builder_spend = self._builder_spend_since_verdict
        self._pending_builder_spend = builder_spend
        try:
            return await super().after_model_request(
                ctx, request_context=request_context, response=response
            )
        finally:
            if self._pending_builder_spend == builder_spend:
                self._pending_builder_spend = None

    async def _evaluate(
        self,
        ctx: RunContext[AdmissionDeps],
        prompt: str,
        usage_limits: UsageLimits | None,
    ) -> None:
        builder_spend = self._pending_builder_spend
        self._pending_builder_spend = None
        process_queued = True
        try:
            digest = _judge_worthy_digest(prompt)
            if digest == self._last_evaluated:
                _LOG.info(
                    "trajectory judge evaluation skipped: "
                    "nothing judge-worthy since last verdict"
                )
                if builder_spend is not None:
                    ctx.usage.requests -= 1
                return
            self._last_evaluated = digest
            try:
                await self.gate.preflight_charge()
            except AdmissionsBlockedError as exc:
                _LOG.info("trajectory judge evaluation refused: %s", exc)
                if builder_spend is not None:
                    ctx.usage.requests -= 1
                return
            try:
                await TrajectoryJudge._evaluate(self, ctx, prompt, usage_limits)
            except Exception as exc:
                _LOG.warning("trajectory judge evaluation failed: %s", exc)
                return
            if builder_spend is not None:
                # Retain spend billed while this verdict ran for the next one.
                self._builder_spend_since_verdict -= builder_spend
        except CancelledError:
            process_queued = False
            raise
        finally:
            if process_queued:
                await self._process_queued_response()

    async def _process_queued_response(self) -> None:
        queued = self._queued_response
        self._queued_response = None
        if queued is None:
            return
        if self._builder_spend_since_verdict < self.spend_threshold_usd:
            return
        ctx, request_context, response = queued

        # The current evaluation is done, so let Harness schedule the saved
        # response as the next evaluation instead of discarding it as busy.
        self._work = None
        builder_spend = self._builder_spend_since_verdict
        self._pending_builder_spend = builder_spend
        try:
            await super().after_model_request(
                ctx, request_context=request_context, response=response
            )
        except Exception as exc:
            _LOG.warning("queued trajectory judge evaluation could not start: %s", exc)
        finally:
            if self._pending_builder_spend == builder_spend:
                self._pending_builder_spend = None

    async def _judge_verdict(
        self,
        ctx: RunContext[AdmissionDeps],
        prompt: str,
        usage_limits: UsageLimits | None,
    ) -> tuple[Any, str]:
        # Fresh usage so judge tokens are exact, uncontaminated by
        # concurrent builder requests on ctx.usage.
        usage = RunUsage()
        try:
            result: Any = await self._judge.run(
                prompt,
                output_type=[AllGood, Steer],
                conversation_id=ctx.conversation_id,
                usage=usage,
                usage_limits=None,
            )
        finally:
            if usage.input_tokens or usage.output_tokens:
                await self.gate.charge_actual(
                    ctx.deps, self.deployment, usage, role=Role.JUDGE
                )
        return result.output, secrets.token_hex(8)


def _log_judge_verdict(verdict: Any) -> None:
    _LOG.info("trajectory judge verdict %s", verdict)


def build_builder_agent(
    model: Model,
    *,
    gate: SpendGate | None = None,
    settings: OpenAIResponsesModelSettings | OpenAIChatModelSettings | None = None,
    judge_model: Model | None = None,
    judge_deployment: str = JUDGE_DEFAULT_DEPLOYMENT,
    judge_reasoning_effort: ReasoningEffort = JUDGE_DEFAULT_EFFORT,
    judge_settings: (
        OpenAIResponsesModelSettings | OpenAIChatModelSettings | None
    ) = None,
    output_type: Any = BuildReport,
    harness: HarnessConfig | None = None,
    judge_spend_threshold_usd: Decimal = JUDGE_DEFAULT_SPEND_THRESHOLD_USD,
    judge_window_tokens: int = JUDGE_DEFAULT_WINDOW_TOKENS,
    judge_every: int = JUDGE_DEFAULT_EVERY,
) -> Agent[AdmissionDeps, BuildReport]:
    """The builder exactly as the pipeline runs it; canary swaps only the model.

    The dollar gate is the sole cost authority. Tooling here only
    prevents overflow and demonstrably useless repetition: exact-repeat
    read dedupe, loop nudges, and Coder's bundled spill/compaction as
    the overflow backstop. No tool budgets, output bands, or
    cost-sized compaction that could strand a legitimate run.
    """
    tuning = harness if harness is not None else HarnessConfig()
    capabilities: list[Any] = [
        _connection_retry(tuning),
        _LogNarration(Role.BUILDER),
    ]
    if gate is not None:
        gate_capability = gate.capability()
        capabilities.append(gate_capability)
        # No budget reporting: gate enforces silently, no role
        # thinks about money (owner, Dec 25, 2026).
        if judge_model is not None:
            # Judge only with a gate: a billable judge must never
            # pair with the gate=None scripted canary.
            capabilities.append(
                _ChargedTrajectoryJudge(
                    gate=gate,
                    deployment=judge_deployment,
                    spend_threshold_usd=judge_spend_threshold_usd,
                    every=judge_every,
                    agent=Agent(
                        judge_model,
                        instructions=JUDGE_INSTRUCTIONS,
                        model_settings=judge_settings
                        if judge_settings is not None
                        else OpenAIResponsesModelSettings(
                            openai_reasoning_effort=judge_reasoning_effort,
                            thinking_summary=True,
                        ),
                        retries=0,
                        capabilities=[
                            _connection_retry(tuning),
                            _LogNarration(Role.JUDGE),
                        ],
                    ),
                    window=judge_window_tokens,
                    on_verdict=_log_judge_verdict,
                )
            )
    # Same instance in both places: CompactionThreshold asks that
    # exact capability object to compact, and the run only honors
    # requests for capabilities it actually holds. A dedupe instance
    # nested only inside the threshold gets its requests dropped
    # (observed live Dec 21-22, 2026: history unchanged at 167k).
    dedupe_reads = DeduplicateFileReads(file_key=_read_file_key)
    capabilities += [
        dedupe_reads,
        CompactionThreshold(
            tokens=tuning.compaction_tokens, capability=dedupe_reads
        ),
        ReportContextUsage(),
        _LogContextUsage(),
        WarnOnCacheBusts(warn=tuning.warn_on_cache_busts),
        # No working_dir: Coder requires the run workspace, which the
        # pipeline always sets to the remote sandbox.
        Coder(
            sub_agents=False,
            autonomy=tuning.builder_autonomy,
            instructions=HEADLESS_TEXT,
            repo_context=RepoContext(
                walk_up="repo_root",
                nested_inject="pointer",
                filenames=("AGENTS.md",),
            ),
            detect_loops=DetectLoops(
                window=tuning.loop_window,
                repeated_call_threshold=tuning.loop_repeated_call_threshold,
                repeated_result_threshold=(
                    tuning.loop_repeated_result_threshold
                ),
                alternating_calls_threshold=(
                    tuning.loop_alternating_calls_threshold
                ),
                repeated_text_threshold=tuning.loop_repeated_text_threshold,
                repeated_parallel_call_threshold=(
                    tuning.loop_repeated_parallel_call_threshold
                ),
                action="nudge",
            ),
            wrap_up_at_limits=WrapUpAtLimits(
                prompt=WRAP_UP_TEXT,
                timeout_margin=tuning.wrap_up_margin_seconds,
            ),
            caching=tuning.builder_caching,
            strict=False,
            unrestricted_filesystem=False,
            max_image_side=None,
        ),
        # Deterministic, no model cost. RepairToolArguments is
        # already composed by Coder (pinned by test), so it is not
        # added twice. RequireVerification defaults match how the
        # builder runs checks in the sandbox (uv run pytest/mypy
        # from the workspace root) and exempt *.md edits.
        RequireVerification(),
        ReportStaleFiles(),
    ]
    return Agent(
        model,
        deps_type=AdmissionDeps,
        output_type=output_type,
        instructions=_BUILDER.format(ponytail=load_ponytail_text()),
        model_settings=settings,
        retries={
            "tools": tuning.role_tool_retries,
            "output": tuning.role_output_retries,
        },
        end_strategy="graceful",
        capabilities=capabilities,
    )


def _read_file_key(call: ToolCallPart) -> str | None:
    """Dedupe key path+offset+limit; shell cat bypasses (named gap,
    bounded by the dollar gate and instructions)."""
    if call.tool_name != "read_file":
        return None
    args: Any = call.args
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if not isinstance(args, dict) or not args.get("path"):
        return None
    return f"{args['path']}:{args.get('offset')}:{args.get('limit')}"


class _LogContextUsage(AbstractCapability[AdmissionDeps]):
    """Log each context-usage reading; the on_usage callback is deprecated."""

    @on_event(ContextUsageMeasuredEvent)
    async def _measured(
        self, ctx: RunContext[AdmissionDeps], event: ContextUsageMeasuredEvent
    ) -> None:
        _LOG.info(
            "builder context estimate used_tokens=%s window_tokens=%s "
            "resolved=%s fraction=%s",
            event.used_tokens,
            event.window_tokens,
            event.resolved,
            event.fraction,
        )


@dataclass
class _LogNarration(AbstractCapability[Any]):
    """Log model-authored text parts with their agent role."""

    role: Role

    async def after_model_request(
        self, ctx: Any, *, request_context: Any, response: Any
    ) -> Any:
        for part in response.parts:
            if isinstance(part, TextPart):
                kind = "narration"
            elif isinstance(part, ThinkingPart):
                kind = "thinking"
            else:
                continue
            for line in part.content.splitlines():
                if line:
                    _LOG.info("%s role=%s %s", kind, self.role.value, line)
        return response


def build_role_agents(
    gate: SpendGate | None,
    config: AgentConfig,
    *,
    models: Mapping[Role, Model] | None = None,
) -> RoleAgents:
    """Build all role agents; ``models`` is the fake-model test seam.

    ``gate=None`` is the scripted queue-canary wiring and nothing
    else: it requires an explicit FunctionModel for every role --
    local, deterministic, no provider call exists to spend on --
    and refuses anything else, so dropping the spend gate can
    never silently pair with a billable model. Scripted agents get
    no spend capability and no provider model settings.
    """
    ponytail = load_ponytail_text()
    ponytail_review = load_ponytail_review_text()
    if gate is None and models is None:
        raise ValueError(
            "gate=None requires explicit FunctionModels for every role"
        )
    resolved = dict(models) if models is not None else _role_models(config)
    missing = [
        role.value
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
        if role not in resolved
    ]
    if missing:
        raise ValueError(f"missing model for role(s): {', '.join(missing)}")
    if gate is None:
        billable = [
            role.value
            for role, model in resolved.items()
            if not isinstance(model, FunctionModel)
        ]
        if billable:
            raise ValueError(
                "gate=None requires FunctionModels only; "
                f"non-function model for role(s): {', '.join(sorted(billable))}"
            )

    def effort_for(role: Role, model: Model) -> ReasoningEffort:
        """Desired effort clamped to the deployment's capability.

        Only a real OpenAI chat/responses model sends effort to
        a deployment; explicit fake models (the test/canary
        seam) carry the desired value unclamped, since no
        request exists to reject. A real model whose registry
        entry lacks a recorded capability, or whose supported
        efforts are all above desired, fails loud here -- at
        agent build, before any spend (issue #221).
        """
        desired = config.for_role(role).reasoning_effort
        if not isinstance(model, (OpenAIResponsesModel, OpenAIChatModel)):
            return desired
        return cast(
            ReasoningEffort,
            config.registry.clamp_effort(
                config.for_role(role).deployment, desired
            ),
        )

    def is_nim(role: Role, model: Model) -> bool:
        # Only a real NIM chat model gets NIM request shaping;
        # explicit fake models (test/canary seam) keep the
        # existing settings/output contract untouched.
        return (
            config.for_role(role).provider == "nvidia-nim"
            and isinstance(model, OpenAIChatModel)
        )

    def settings_for(
        role: Role, model: Model
    ) -> OpenAIResponsesModelSettings | OpenAIChatModelSettings | None:
        if gate is None:
            return None
        if is_nim(role, model):
            # NIM does not take OpenAI reasoning-effort values:
            # omit uniformly, logged, never send the enum and
            # never guess a per-model substitute (issue #261).
            _LOG.info(
                "reasoning effort omitted provider=nvidia-nim "
                "role=%s model=%s desired=%s",
                role.value,
                config.for_role(role).deployment,
                config.for_role(role).reasoning_effort,
            )
            return OpenAIChatModelSettings(max_retries=0)
        if isinstance(model, OpenAIChatModel):
            return OpenAIChatModelSettings(
                openai_reasoning_effort=effort_for(role, model),
                max_retries=0,
            )
        return OpenAIResponsesModelSettings(
            openai_reasoning_effort=effort_for(role, model),
            thinking_summary=True,
            max_retries=0,
            cache=True,
            openai_prompt_cache_key=f"varsity:{role.value}:v1",
            openai_truncation="disabled",
        )

    def settings(
        role: Role,
    ) -> OpenAIResponsesModelSettings | OpenAIChatModelSettings | None:
        return settings_for(role, resolved[role])

    def output_for(role: Role, default: Any) -> Any:
        """Structured output mode per provider and role.

        Foundry keeps the existing tool-output contract for
        every role. NIM tool-free roles (planner,
        fault-router, auditor) use NativeOutput strict=True:
        response_format json_schema with the nested schema
        enforced by the provider, no schema in the prompt and
        no final_result tool. Strict nested schema verified
        live Dec 30, 2026 on qwen/qwen4-35b-a3b and
        nvidia/nemotron-3-ultra-550b-a55b (issue #261). The
        installed pydantic-ai OpenAI profile already reports
        supports_json_schema_output for these model IDs, so no
        profile override is needed. Content is the payload;
        reasoning_content rides as a separate ThinkingPart and
        cannot corrupt the JSON.

        Builder on NIM is the exception: plain BuildReport
        tool-output (final_result alongside the Coder tools,
        no response_format), the Foundry contract. Live
        probes Dec 30, 2026: with tools plus response_format
        json_schema strict=True, both qwen/qwen4-35b-a3b and
        nvidia/nemotron-3-ultra-550b-a55b returned
        finish=stop, tool_calls=None, and JSON claiming a.py
        was read successfully (never read) -- strict
        NativeOutput suppresses builder tool use on NIM, a
        silent false-done. With tools (read_file +
        final_result) and no response_format, both models
        emitted the read_file tool call for a.py
        (finish_reason=tool_calls, content None on Qwen).
        """
        if role is not Role.BUILDER and is_nim(role, resolved[role]):
            return NativeOutput(default, strict=True)
        return default

    judge_model: Model | None = None
    judge_settings: (
        OpenAIResponsesModelSettings | OpenAIChatModelSettings | None
    ) = None
    if gate is not None and config.judge_enabled:
        reviewer_model = resolved[Role.REVIEWER]
        if isinstance(reviewer_model, (OpenAIResponsesModel, OpenAIChatModel)):
            # Judge provider by its own selection; reviewer host
            # may differ (chat vs responses, Foundry vs NIM).
            judge_model = _provider_model(config, config.judge)
            judge_settings = settings_for(Role.JUDGE, judge_model)
        else:
            # Explicit test models have no provider routing.
            judge_model = reviewer_model

    capabilities: list[Any] = [gate.capability()] if gate is not None else []
    return RoleAgents(
        planner=Agent(
            resolved[Role.PLANNER],
            deps_type=AdmissionDeps,
            output_type=output_for(Role.PLANNER, Plan),
            instructions=_PLANNER.format(ponytail=ponytail),
            model_settings=settings(Role.PLANNER),
            retries={
                'tools': config.harness.role_tool_retries,
                'output': config.harness.role_output_retries,
            },
            end_strategy='early',
            capabilities=[
                *capabilities,
                _connection_retry(config.harness),
                _LogNarration(Role.PLANNER),
            ],
        ),
        builder=build_builder_agent(
            resolved[Role.BUILDER],
            gate=gate,
            settings=settings(Role.BUILDER),
            judge_model=judge_model,
            judge_deployment=config.judge.deployment,
            judge_reasoning_effort=config.judge.reasoning_effort,
            judge_settings=judge_settings,
            output_type=output_for(Role.BUILDER, BuildReport),
            harness=config.harness,
            judge_spend_threshold_usd=config.judge_spend_threshold_usd,
            judge_window_tokens=config.judge_window_tokens,
            judge_every=config.judge_every,
        ),
        reviewer=Agent(
            resolved[Role.REVIEWER],
            deps_type=AdmissionDeps,
            output_type=str,
            instructions=_REVIEWER.format(ponytail_review=ponytail_review),
            model_settings=settings(Role.REVIEWER),
            retries={
                'tools': config.harness.role_tool_retries,
                'output': config.harness.role_output_retries,
            },
            end_strategy='early',
            capabilities=[
                *capabilities,
                _connection_retry(config.harness),
                _LogNarration(Role.REVIEWER),
            ],
        ),
        fault_router=Agent(
            resolved[Role.REVIEWER],
            deps_type=AdmissionDeps,
            output_type=output_for(Role.REVIEWER, FaultRoute),
            instructions=_FAULT_ROUTER,
            model_settings=settings(Role.REVIEWER),
            retries={
                'tools': config.harness.role_tool_retries,
                'output': config.harness.role_output_retries,
            },
            end_strategy='early',
            capabilities=[
                *capabilities,
                _connection_retry(config.harness),
                _LogNarration(Role.REVIEWER),
            ],
        ),
        auditor=Agent(
            resolved[Role.AUDITOR],
            deps_type=AdmissionDeps,
            output_type=output_for(
                Role.AUDITOR, [Prescription, type(None)]
            ),
            instructions=_AUDITOR.format(ponytail=ponytail),
            model_settings=settings(Role.AUDITOR),
            retries={
                'tools': config.harness.role_tool_retries,
                'output': config.harness.role_output_retries,
            },
            end_strategy='early',
            capabilities=[
                *capabilities,
                _connection_retry(config.harness),
                _LogNarration(Role.AUDITOR),
            ],
        ),
    )
