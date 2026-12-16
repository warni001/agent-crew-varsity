"""Planner/builder/reviewer/auditor agents.

All roles share the spend gate capability and one admission identity.
Only the builder gets tools, and its Coder capability is only ever
run with a RemoteSandboxBackend workspace by the pipeline: spike #3
disproved in-process isolation, so there is deliberately no local
workspace option in this factory. Reviewer and auditor are tool-free;
the reviewer judges the diff and criteria in its prompt.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIResponsesModel, OpenAIResponsesModelSettings
from pydantic_ai.providers.azure import AzureProvider
from pydantic_ai_harness.coder import Coder

from varsity.gate import SpendGate
from varsity.models import AdmissionDeps, BuildReport, Plan, Prescription, Role, Verdict

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_EFFORTS: frozenset[str] = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)

PONYTAIL_PATH = Path(__file__).resolve().parents[1] / "ponytail.md"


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

_PLANNER = """You are the planner. Turn the issue into a typed Plan.
files_touched is a staging/scope boundary: name every path the builder
may create, modify, or delete, including tests and lockfiles.
acceptance_criteria are observable outcomes the reviewer will judge.
Scenarios are structured text, not a gate. Approach is prose.
Do not plan protected paths (.git, .env, secrets, workflow files).
{ponytail}"""

_BUILDER = """You are the builder. Implement the plan in the sandbox workspace.
Stay inside files_touched; if the plan is wrong, say so in the summary
instead of silently expanding scope. Run relevant checks, but the
pipeline reruns the suite itself: your claims are not evidence.
Never seek credentials or authority; none are available by design.
Enumerate tools before assuming one is absent: curl -s localhost:8080/tools lists RPC ops and shell binaries present (fallback: command -v <name>).
{ponytail}"""

_REVIEWER = """You are the reviewer. Judge the diff against the issue,
acceptance criteria, and scenarios. You have no tools and cannot edit.
Approve only if the diff satisfies the criteria at the stated head.
Route defects in scope/approach/files to fault_target=plan and defects
in implementation/tests to fault_target=build. Findings must be
specific enough to repair without guessing.
Check the diff against ponytail.md explicitly, exactly as written
below. A ponytail violation is a finding: route scope/approach
violations to plan, implementation violations to build.
{ponytail}"""

_AUDITOR = """You are the auditor. Given deterministic evidence about a stall,
decide whether the test, the plan, or the implementation should change.
Return null unless the evidence supports a concrete prescription.
Do not invent facts not in the evidence.
{ponytail}"""


@dataclass(frozen=True, kw_only=True)
class RoleModelConfig:
    deployment: str
    reasoning_effort: ReasoningEffort = "max"


@dataclass(frozen=True, kw_only=True)
class AgentConfig:
    foundry_endpoint: str
    planner: RoleModelConfig = RoleModelConfig(deployment="gpt-6-2-sol")
    builder: RoleModelConfig = RoleModelConfig(deployment="gpt-6-2-sol")
    reviewer: RoleModelConfig = RoleModelConfig(deployment="gpt-6-2-sol")
    auditor: RoleModelConfig = RoleModelConfig(deployment="gpt-6-2-sol")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AgentConfig":
        values = os.environ if env is None else env
        endpoint = values.get("FOUNDRY_ENDPOINT", "").strip()
        if not endpoint:
            raise ValueError("FOUNDRY_ENDPOINT is required for role agents")

        def role_config(role: Role) -> RoleModelConfig:
            prefix = f"VARSITY_{role.value.upper()}"
            deployment = values.get(f"{prefix}_MODEL", "gpt-6-2-sol").strip()
            effort = values.get(f"{prefix}_REASONING_EFFORT", "max").strip().lower()
            if not deployment:
                raise ValueError(f"{prefix}_MODEL must not be blank")
            if effort not in _EFFORTS:
                raise ValueError(
                    f"{prefix}_REASONING_EFFORT must be one of {sorted(_EFFORTS)}"
                )
            return RoleModelConfig(
                deployment=deployment,
                reasoning_effort=cast(ReasoningEffort, effort),
            )

        return cls(
            foundry_endpoint=endpoint,
            planner=role_config(Role.PLANNER),
            builder=role_config(Role.BUILDER),
            reviewer=role_config(Role.REVIEWER),
            auditor=role_config(Role.AUDITOR),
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


def _azure_models(config: AgentConfig) -> dict[Role, Model]:
    """Deployment-name models on the classic endpoint, Entra auth.

    Wiring copied from agent-crew's working examples, not reinvented:
    derive the classic endpoint, then base_url=<classic>/openai/v1/
    with api_version="preview" (crew/clients.py build_smoke_client,
    Dec 2, 2026). Passing azure_endpoint instead sends Responses to
    <endpoint>/openai/responses, which 404s for these deployments --
    that was spike #2, answered by issue #33's stall on the first
    organic job. SDK/provider retries are disabled so a retry cannot
    spend outside the gate's accounting.
    """
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider
    from openai import AsyncAzureOpenAI

    sync_token = get_bearer_token_provider(
        DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
    )

    async def token_provider() -> str:
        return sync_token()

    client = AsyncAzureOpenAI(
        base_url=f"{_classic_endpoint(config.foundry_endpoint)}/openai/v1/",
        api_version="preview",
        azure_ad_token_provider=token_provider,
        max_retries=0,
    )
    provider = AzureProvider(openai_client=client)
    return {
        role: OpenAIResponsesModel(
            config.for_role(role).deployment,
            provider=provider,
        )
        for role in (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    }


def build_builder_agent(
    model: Model,
    *,
    gate: SpendGate | None = None,
    settings: OpenAIResponsesModelSettings | None = None,
) -> Agent[AdmissionDeps, BuildReport]:
    """The builder exactly as the pipeline runs it; canary swaps only the model."""
    capabilities: list[Any] = []
    if gate is not None:
        capabilities.append(gate.capability())
    # No working_dir: Coder requires the run workspace, which the
    # pipeline always sets to the remote sandbox.
    capabilities.append(Coder(sub_agents=False, max_image_side=None))
    return Agent(
        model,
        deps_type=AdmissionDeps,
        output_type=BuildReport,
        instructions=_BUILDER.format(ponytail=load_ponytail_text()),
        model_settings=settings,
        capabilities=capabilities,
    )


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
    if gate is None and models is None:
        raise ValueError(
            "gate=None requires explicit FunctionModels for every role"
        )
    resolved = dict(models) if models is not None else _azure_models(config)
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

    def settings(role: Role) -> OpenAIResponsesModelSettings | None:
        if gate is None:
            return None
        return OpenAIResponsesModelSettings(
            openai_reasoning_effort=config.for_role(role).reasoning_effort,
            max_retries=0,
        )

    capabilities: list[Any] = [gate.capability()] if gate is not None else []
    return RoleAgents(
        planner=Agent(
            resolved[Role.PLANNER],
            deps_type=AdmissionDeps,
            output_type=Plan,
            instructions=_PLANNER.format(ponytail=ponytail),
            model_settings=settings(Role.PLANNER),
            capabilities=list(capabilities),
        ),
        builder=build_builder_agent(
            resolved[Role.BUILDER], gate=gate, settings=settings(Role.BUILDER)
        ),
        reviewer=Agent(
            resolved[Role.REVIEWER],
            deps_type=AdmissionDeps,
            output_type=Verdict,
            instructions=_REVIEWER.format(ponytail=ponytail),
            model_settings=settings(Role.REVIEWER),
            capabilities=list(capabilities),
        ),
        auditor=Agent(
            resolved[Role.AUDITOR],
            deps_type=AdmissionDeps,
            output_type=[Prescription, type(None)],
            instructions=_AUDITOR.format(ponytail=ponytail),
            model_settings=settings(Role.AUDITOR),
            capabilities=list(capabilities),
        ),
    )
