"""Planner/builder/reviewer/auditor agents.

All roles share the spend gate capability and one admission identity.
Only the builder gets tools, and its Coder capability is only ever
run with a RemoteSandboxBackend workspace by the pipeline: spike #3
disproved in-process isolation, so there is deliberately no local
workspace option in this factory. Reviewer and auditor are tool-free;
the reviewer judges the diff and criteria in its prompt.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, cast, runtime_checkable
from urllib.parse import urlparse

from pydantic_ai import (
    Agent,
    AgentRunResult,
    AgentRunResultEvent,
    NativeOutput,
    RunContext,
)
from pydantic_ai.capabilities import (
    AbstractCapability,
    CompactionThreshold,
    RetryOnModelErrors,
    on_event,
)
from pydantic_ai.messages import ModelMessage, TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai._model_response_streaming import (
    ModelResponseStreamedResponse,
)
from pydantic_ai.models.openai import (
    OpenAIChatModel,
    OpenAIChatModelSettings,
    OpenAIResponsesModel,
    OpenAIResponsesModelSettings,
)
from pydantic_ai.providers.azure import AzureProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelRateLimitError,
    ModelRetry,
)
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.workspaces import (
    CommandResult,
    FileEntry,
    WorkspaceOutputLimitError,
    WorkspaceTimeoutError,
)
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness.coder import Coder
from pydantic_ai_harness.shell import Shell
from pydantic_ai_harness.compaction import (
    ContextUsageMeasuredEvent,
    DeduplicateFileReads,
    ReportContextUsage,
)
from pydantic_ai_harness.detect_loops import DetectLoops
from pydantic_ai_harness.repo_context import RepoContext
from pydantic_ai_harness.report_stale_files import ReportStaleFiles
from pydantic_ai_harness.require_verification import RequireVerification
from pydantic_ai_harness.warn_on_cache_busts import WarnOnCacheBusts
from pydantic_ai_harness.wrap_up_at_limits import WrapUpAtLimits

from varsity.gate import SpendGate
from varsity.models import (
    AdmissionDeps,
    BuildReport,
    Plan,
    Prescription,
    Role,
    Verdict,
)
from varsity.prices import (
    NIM_DEFAULT_BASE_URL,
    PROVIDERS,
    REASONING_EFFORTS,
    PriceTable,
)
from varsity.sandbox import DEADLINE_EXCEEDED_MESSAGE, ReadFileResult


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_EFFORTS: frozenset[str] = frozenset(REASONING_EFFORTS)
# Model name default has one home (issue #241): this constant.
# .env selection (VARSITY_ROLE_MODEL) overrides it; deploy.sh
# derives its unset fallback from here instead of re-typing the
# name; bicepparam and .env.example carry no default copy (empty /
# unset falls through). The one structural copy left is the
# bicep var fallback in infra/main.bicep (a template applied
# without deploy.sh still needs a literal); a parity test pins
# it to this constant so drift fails the suite.
ROLE_DEFAULT_MODEL = "gpt-6-luna"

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
    max_image_side None (no cap), loop action nudge. None of these values is a spend limit: tooling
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
    connection_retry_rate_limit_delay_seconds: float = 65.0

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
            "VARSITY_CONNECTION_RETRY_RATE_LIMIT_DELAY_SECONDS": (
                self.connection_retry_rate_limit_delay_seconds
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
            connection_retry_rate_limit_delay_seconds=number(
                "VARSITY_CONNECTION_RETRY_RATE_LIMIT_DELAY_SECONDS",
                defaults.connection_retry_rate_limit_delay_seconds,
            ),
        )


class _LoggingConnectionRetry(RetryOnModelErrors[Any]):
    """RetryOnModelErrors + one log record per attempt (issue #283).

    Behaviour is the base class's exactly; the overrides only
    observe. Before this, a run that retried and recovered was
    indistinguishable in the logs from one that never retried,
    and an exhausted retry looked like a first-attempt failure:
    attempt-level records at the retry boundary (role=, attempt
    n/max, outcome=) make both visible to CrowsGlass/log review.

    Rate limits (issue #304): the base already waits out the
    provider's retry-after when the predicate admits the error;
    Varsity's predicate did not, so a 429 failed the stage on the
    spot. The one deliberate addition here is a floor for the
    no-retry-after case: the wait is at least the configured
    rate-limit delay, and the wait is logged with its delay.
    """

    def __init__(
        self,
        *,
        retry_on: tuple[type[Exception], ...],
        max_attempts: int,
        initial_delay: float,
        max_delay: float,
        connection_max_delay_seconds: float,
        rate_limit_delay_seconds: float,
    ) -> None:
        super().__init__(
            retry_on=retry_on,
            max_attempts=max_attempts,
            initial_delay=initial_delay,
            max_delay=max_delay,
        )
        self._connection_max_delay_seconds = connection_max_delay_seconds
        self._rate_limit_delay_seconds = rate_limit_delay_seconds
        self._pending_rate_limit = False

    def _log_attempt(
        self, ctx: RunContext[Any], outcome: str, error: str = ""
    ) -> None:
        role = getattr(ctx.deps, "role", None)
        admission_id = getattr(ctx.deps, "admission_id", "")
        _LOG.info(
            "model request attempt role=%s admission=%s attempt=%d/%d "
            "outcome=%s%s",
            role.value if role is not None else "unknown",
            admission_id,
            self._attempt,
            self.max_attempts,
            outcome,
            f" error={error}" if error else "",
        )

    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: Any,
        response: Any,
    ) -> Any:
        self._pending_rate_limit = False
        result = await super().after_model_request(
            ctx, request_context=request_context, response=response
        )
        # The base returns the response only when it is accepted
        # (exception-only predicates: always, unless a retry is
        # raised from _retry_later, which never reaches here).
        self._log_attempt(ctx, "success")
        return result

    async def on_model_request_error(
        self,
        ctx: RunContext[Any],
        *,
        request_context: Any,
        error: Exception,
    ) -> Any:
        self._pending_rate_limit = isinstance(error, ModelRateLimitError)
        # Log before super(): it raises (RetryModelRequest for a
        # retry, the error itself when attempts are exhausted).
        final = self._attempt >= self.max_attempts
        self._log_attempt(
            ctx,
            "error-final" if final else "error",
            type(error).__name__,
        )
        return await super().on_model_request_error(
            ctx, request_context=request_context, error=error
        )

    def _delay(
        self, ctx: RunContext[Any], retry_after: float | None
    ) -> float | None:
        delay = super()._delay(ctx, retry_after)
        if delay is None:
            return delay
        if not self._pending_rate_limit:
            # Connection errors keep their pre-#304 envelope: the
            # raised ceiling exists only to admit window-scale
            # rate-limit waits, not to grow connection backoff.
            return min(delay, self._connection_max_delay_seconds)
        if retry_after is None:
            # The provider named no wait; the configured floor
            # stands in for the rate-limit window (issue #304).
            delay = max(delay, self._rate_limit_delay_seconds)
        role = getattr(ctx.deps, "role", None)
        admission_id = getattr(ctx.deps, "admission_id", "")
        _LOG.info(
            "model request rate-limit wait role=%s admission=%s "
            "delay=%.1fs",
            role.value if role is not None else "unknown",
            admission_id,
            delay,
        )
        return delay


def _connection_retry(
    harness: HarnessConfig | None = None,
) -> RetryOnModelErrors[Any]:
    config = harness if harness is not None else HarnessConfig()
    return _LoggingConnectionRetry(
        retry_on=(ModelConnectionError, ModelRateLimitError),
        max_attempts=config.connection_retry_max_attempts,
        initial_delay=config.connection_retry_initial_delay_seconds,
        # The base refuses a retry-after longer than max_delay, so
        # the ceiling must reach the rate-limit floor or window
        # waits are refused (issue #304); the subclass clamps
        # connection-error waits back to the connection ceiling.
        max_delay=max(
            config.connection_retry_max_delay_seconds,
            config.connection_retry_rate_limit_delay_seconds,
        ),
        connection_max_delay_seconds=(
            config.connection_retry_max_delay_seconds
        ),
        rate_limit_delay_seconds=(
            config.connection_retry_rate_limit_delay_seconds
        ),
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
# wastes builder spend downstream of it.
ROLE_DEFAULT_EFFORT: dict[Role, ReasoningEffort] = {
    Role.BUILDER: "max",
    Role.PLANNER: "max",
    Role.REVIEWER: "max",
    Role.AUDITOR: "max",
}
# All pipeline roles default to ROLE_DEFAULT_MODEL.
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
run; protected paths always stall. Before you finish, run the full
suite once -- `uv run pytest -q -n auto` -- and fix what it breaks;
targeted runs are for iteration while you work. The pipeline reruns
the suite itself afterward: your claims are not evidence.
Never seek credentials or authority; none are available by design.
Enumerate tools before assuming one is absent: curl -s localhost:8080/tools lists RPC ops and shell binaries present (fallback: command -v <name>).
Batch independent tool calls in one response: several file reads, searches, or checks together, not one per response. One needed call goes alone. Never skip a needed call.
Discover with tree, read with read_files: one tree call replaces recursive list_directory walks, and one read_files call replaces several read_file calls. read_file and edit_file stay for single files, ranges, and edits.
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
Output contract: return the typed verdict. Put the prose review,
written exactly in the format above, in the `review` field; the
pipeline posts that prose to the PR verbatim and never parses it.
Express the verdict ONLY in the fields: `approved`, `findings`
(the must-fix items, empty when approved), and `fault_target`
(`none` when approved; when rejected, `plan` if the plan is at
fault or `build` if the implementation is at fault)."""


_AUDITOR = """You are the auditor. Given deterministic evidence about a stall,
decide whether the test, the plan, or the implementation should change.
Return null unless the evidence supports a concrete prescription.
Do not invent facts not in the evidence.
{ponytail}"""


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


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
    # Empty only when no selected role runs on Foundry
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
    harness: HarnessConfig = field(default_factory=HarnessConfig)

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

        nim_base_url = values.get(
            "VARSITY_NIM_BASE_URL", NIM_DEFAULT_BASE_URL
        ).strip().rstrip("/")
        parsed_nim_url = urlparse(nim_base_url)
        nim_host = parsed_nim_url.hostname
        if parsed_nim_url.scheme not in ("http", "https") or not nim_host:
            raise ValueError(
                "VARSITY_NIM_BASE_URL must be an http(s) URL, "
                f"got {nim_base_url!r}"
            )
        if parsed_nim_url.scheme == "http" and not _is_loopback_host(
            nim_host
        ):
            raise ValueError(
                "VARSITY_NIM_BASE_URL must use https for non-loopback "
                "hosts (http is allowed only for loopback)"
            )
        nim_api_key = values.get("VARSITY_NVIDIA_NIM_API_KEY", "").strip()

        roles = {
            role: role_config(role)
            for role in (
                Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR
            )
        }
        selected_providers = [c.provider for c in roles.values()]
        if "foundry" in selected_providers and not endpoint:
            raise ValueError("FOUNDRY_ENDPOINT is required for role agents")
        if "nvidia-nim" in selected_providers and not nim_api_key:
            raise ValueError(
                "VARSITY_NVIDIA_NIM_API_KEY is required when a role "
                "selects provider nvidia-nim (Key Vault "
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
            harness=HarnessConfig.from_env(values),
        )

    def for_role(self, role: Role) -> RoleModelConfig:
        return {
            Role.PLANNER: self.planner,
            Role.BUILDER: self.builder,
            Role.REVIEWER: self.reviewer,
            Role.AUDITOR: self.auditor,
        }[role]


@dataclass(frozen=True, kw_only=True)
class RoleAgents:
    planner: Agent[AdmissionDeps, Plan]
    builder: Agent[AdmissionDeps, BuildReport]
    reviewer: Agent[AdmissionDeps, Verdict]
    auditor: Agent[AdmissionDeps, Prescription | None]
    # Pydantic AI chooses streaming at the run call, not in ModelSettings.
    # This provider-derived set keeps the choice beside the role wiring.
    streamed_roles: frozenset[Role] = frozenset()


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
    return _NIMChatModel(deployment, provider=provider)


class _NIMChatModel(OpenAIChatModel):
    """Keep NIM transport requests non-streamed, including Coder runs.

    Coder's event capabilities make pydantic-ai use ``request_stream``
    even when the caller uses ``Agent.run``. NIM gets the ordinary request
    over the wire; the completed response is wrapped so those event hooks
    still receive the assembled parts.
    """

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse, None]:
        del run_context
        response = await super().request(
            messages, model_settings, model_request_parameters
        )
        yield ModelResponseStreamedResponse(
            model_request_parameters=model_request_parameters,
            _model_response=response,
        )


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


@runtime_checkable
class _BulkReadBackend(Protocol):
    """The sandbox backend's bulk-read surface (issue #311).

    Provider-specific methods on the concrete backend, reached
    through ``ctx.workspace.backend``; a workspace whose backend
    lacks them gets a retry pointing at the single-path tools.
    """

    async def tree(self, path: str = "/workspace") -> Sequence[FileEntry]: ...

    async def read_files(
        self, paths: Sequence[str]
    ) -> list[ReadFileResult]: ...


@runtime_checkable
class _RunBackend(Protocol):
    """The sandbox backend's command surface (issue #324).

    Same reach-through as ``_BulkReadBackend``: the concrete
    backend's streamed ``run``, exposed to the model as the
    builder's only command tool.
    """

    async def run(
        self,
        command: str,
        *,
        shell: bool = ...,
        env: Mapping[str, str] | None = ...,
        timeout: float | None = ...,
    ) -> CommandResult: ...


def _bulk_read_toolset() -> FunctionToolset[AdmissionDeps]:
    """Model-facing tree + read_files, alongside Coder's file tools.

    Coder's bundled tool set is a fixed list; these two run against
    the run's sandbox backend so discovery and bulk reading stop
    paying one model turn per path (issue #311).
    """
    toolset = FunctionToolset[AdmissionDeps]()

    @toolset.tool
    async def tree(
        ctx: RunContext[AdmissionDeps], path: str = "/workspace"
    ) -> str:
        """List the workspace file tree in one call: every path with
        its size, directories marked, noise directories pruned.
        Prefer this over repeated list_directory calls to discover
        what exists."""
        backend = ctx.workspace.backend
        if not isinstance(backend, _BulkReadBackend):
            raise ModelRetry(
                "this workspace has no tree tool; use list_directory instead"
            )
        entries = await backend.tree(path)
        return "\n".join(
            f"{entry.path}\t{'dir' if entry.is_dir else entry.size}"
            for entry in entries
        )

    @toolset.tool
    async def read_files(
        ctx: RunContext[AdmissionDeps], paths: list[str]
    ) -> str:
        """Read several files in one call; every file's contents
        come back under its own path header. A file that cannot be
        read reports its error inline instead of failing the call.
        Prefer this over several read_file calls when reading two
        or more files; read_file stays for single files and ranges."""
        backend = ctx.workspace.backend
        if not isinstance(backend, _BulkReadBackend):
            raise ModelRetry(
                "this workspace has no read_files tool; use read_file instead"
            )
        chunks: list[str] = []
        for result in await backend.read_files(paths):
            if result.error is not None or result.data is None:
                chunks.append(
                    f"===== {result.path} =====\n[error: {result.error}]"
                )
            else:
                chunks.append(
                    f"===== {result.path} =====\n"
                    f"{result.data.decode(errors='replace')}"
                )
        return "\n\n".join(chunks)

    return toolset


def _run_toolset() -> FunctionToolset[AdmissionDeps]:
    """Model-facing run: the builder's only command tool (#324).

    Coder's bundled Shell tool runs long commands through a
    file-poll wrapper inside the sandbox (the #321 trace: ~1s
    probes of an output log for a 3-minute test). This tool calls
    the backend's streamed run directly, so every command takes
    the WebSocket path. The tool metadata declares its command
    argument as a shell command, so RequireVerification keeps
    recognizing verification runs in the history exactly as it
    did for the Shell tool's calls.

    Two result contracts carry over from the Shell tools, both
    found by review of this change: RequireVerification reads a
    check's failure from the result's last line (the
    ``[exit code: N]`` trailer), and the canary's step check
    scans the text for ``exit code: N`` markers — so the first
    line states the exit code and a nonzero exit also appends
    the trailer. A command that times out or overflows the
    output cap returns its partial output as a failed result
    (124 / 1) instead of killing the build; the backend's
    admission-deadline raise — the same exception type, told
    apart by its message constant — stays fatal.
    """
    toolset = FunctionToolset[AdmissionDeps]()

    @toolset.tool(
        metadata={"code_arg_language": "shell", "code_arg_name": "command"}
    )
    async def run(
        ctx: RunContext[AdmissionDeps],
        command: str,
        timeout: float | None = None,
    ) -> str:
        """Run a shell command in the workspace and return its
        output. Output streams live; there is no background mode —
        for a long command, pass a generous timeout (the admission
        deadline bounds it regardless). Use this for tests, builds,
        searches, and every other command."""
        backend = ctx.workspace.backend
        if not isinstance(backend, _RunBackend):
            raise ModelRetry("this workspace cannot run commands")
        try:
            result = await backend.run(command, shell=True, timeout=timeout)
        except (WorkspaceTimeoutError, WorkspaceOutputLimitError) as exc:
            # Both exception types default stdout/stderr to '', so
            # the deadline raise is told apart by its message: it
            # is the backend's own constant, not a worker report.
            if (
                isinstance(exc, WorkspaceTimeoutError)
                and str(exc) == DEADLINE_EXCEEDED_MESSAGE
            ):
                raise
            code = 124 if isinstance(exc, WorkspaceTimeoutError) else 1
            return _run_result_text(code, exc.stdout, exc.stderr)
        return _run_result_text(result.exit_code, result.stdout, result.stderr)

    return toolset


def _run_result_text(
    exit_code: int, stdout: str | None, stderr: str | None
) -> str:
    parts = [f"exit code: {exit_code}"]
    if stdout:
        parts.append(stdout)
    if stderr:
        parts.append(f"stderr:\n{stderr}")
    if exit_code != 0:
        parts.append(f"[exit code: {exit_code}]")
    return "\n".join(parts)


def _coder_without_shell(coder: Coder) -> Coder:
    """The Coder bundle minus its Shell capability (issue #324).

    One command path: the bundle's Shell tool is the file-poll
    transport; the builder's commands go through the ``run``
    toolset instead. Coder offers no opt-out for its Shell, so
    the child is swapped out through ``CombinedCapability._rebound``
    — the container's supported way to replace its children. If a
    harness upgrade renames or drops the Shell, this filter
    silently matches nothing; the tool-inventory test pins a
    stock Coder carrying exactly one Shell so that day fails loud
    here instead of quietly restoring the second shell.

    The replacements mapping is explicit, one decision per child
    occurrence: ``_rebound``'s positional default only holds for
    one-for-one swaps, and a removal misaligns it.
    """
    replacements: dict[int, list[Any]] = {}
    kept: list[Any] = []
    for child in coder.capabilities:
        if isinstance(child, Shell):
            replacements[id(child)] = [None]
        else:
            replacements[id(child)] = [child]
            kept.append(child)
    return coder._rebound(kept, replacements)


def build_builder_agent(
    model: Model,
    *,
    gate: SpendGate | None = None,
    settings: OpenAIResponsesModelSettings | OpenAIChatModelSettings | None = None,
    output_type: Any = BuildReport,
    harness: HarnessConfig | None = None,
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
        _coder_without_shell(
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
            )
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
        toolsets=[_bulk_read_toolset(), _run_toolset()],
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


_OutputT = TypeVar("_OutputT")


async def run_role_streamed(
    agent: Agent[Any, _OutputT],
    prompt: str,
    *,
    role: Role,
    **kwargs: Any,
) -> AgentRunResult[_OutputT]:
    """Run a role on pydantic-ai's complete streaming path (issue #281).

    ``run_stream_events`` assembles full tool calls before executing them and
    returns the same result as ``run``. Attempt-level logging and the spend
    gate remain capabilities on the agent. Only Foundry roles use this path.

    shortcut: pydantic-ai cannot recover a Foundry stream error after deltas
    arrive; that model call fails unrecoverably. Revisit if this occurs in a
    live run.
    """
    result: AgentRunResult[_OutputT] | None = None
    async with agent.run_stream_events(prompt, **kwargs) as events:
        async for event in events:
            if isinstance(event, AgentRunResultEvent):
                result = event.result
    if result is None:
        raise RuntimeError(
            f"streamed {role.value} run ended without a result event"
        )
    return result


async def run_role(
    agent: Agent[Any, _OutputT],
    prompt: str,
    *,
    role: Role,
    streamed: bool,
    **kwargs: Any,
) -> AgentRunResult[_OutputT]:
    """Use the provider-selected run path without changing retry policy."""
    if streamed:
        return await run_role_streamed(
            agent, prompt, role=role, **kwargs
        )
    return await agent.run(prompt, **kwargs)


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

    def stream_for(role: Role, model: Model) -> bool:
        # Fake/canary models never issue provider requests. Real Foundry models
        # stream; NIM keeps its ordinary request path.
        return (
            gate is not None
            and config.for_role(role).provider == "foundry"
            and isinstance(model, (OpenAIResponsesModel, OpenAIChatModel))
        )

    streamed_roles = frozenset(
        role
        for role in (
            Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR
        )
        if stream_for(role, resolved[role])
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
        reviewer, auditor) use NativeOutput strict=True:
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

    capabilities: list[Any] = [gate.capability()] if gate is not None else []
    return RoleAgents(
        streamed_roles=streamed_roles,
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
            output_type=output_for(Role.BUILDER, BuildReport),
            harness=config.harness,
        ),
        reviewer=Agent(
            resolved[Role.REVIEWER],
            deps_type=AdmissionDeps,
            output_type=output_for(Role.REVIEWER, Verdict),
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
