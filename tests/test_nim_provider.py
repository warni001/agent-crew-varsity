"""NVIDIA NIM provider support (issue #261), offline.

No live NIM call: client wiring is construction-only, request
shape runs through an httpx MockTransport, discovery IDs are
injected. The exact structured-output mode is pinned here:
tool-free roles use NativeOutput strict=True (response_format
json_schema, nested schema enforced by the provider; verified
live Dec 30, 2026 on qwen/qwen4-35b-a3b and
nvidia/nemotron-3-ultra-550b-a55b), no reasoning_effort, no
final_result tool, no schema in the prompt, reasoning_content
as a separate ThinkingPart, content as the payload. Builder
keeps plain BuildReport tool-output (Coder tools +
final_result, no response_format): live probes Dec 30, 2026
showed strict json_schema suppressing tool use on both models
(finish=stop, tool_calls=None, JSON claiming a.py was read),
while tools with no response_format made both call read_file.
"""

import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ThinkingPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RequestUsage
from pydantic_ai.workspaces.local import LocalWorkspaceBackend
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.agents import (
    AgentConfig,
    RoleModelConfig,
    _NIMChatModel,
    _role_models,
    build_role_agents,
    run_role,
)
from varsity import catalog
from varsity.catalog import (
    CatalogError,
    fetch_nim_model_ids,
    refresh_table,
    resolve_deployments,
)
from varsity.gate import SpendGate
from varsity.models import AdmissionDeps, Role
from varsity.prices import DeploymentPrices, PriceTable, PriceTier
from varsity.registry import InMemoryRegistryStore
from price_fixture import price_table

_ROOT = Path(__file__).resolve().parents[1]
_NIM_MODEL = "qwen/qwen4-35b-a3b"
_FOUNDRY_CHAT_MODEL = "deepseek-v4.1-flash-1017"
_FAKE_KEY = "fake-nim-key-for-tests"


def nim_entry() -> DeploymentPrices:
    return DeploymentPrices(
        format="NVIDIA NIM",
        model=_NIM_MODEL,
        provider="nvidia-nim",
        endpoint="chat",
        capacity_unit="rpm",
        sku="free-tier",
        supported_efforts=[],
        tiers=[
            PriceTier(
                min_input_tokens=0,
                input_per_million=Decimal(0),
                output_per_million=Decimal(0),
                cached_input_per_million=Decimal(0),
                cache_write_per_million=Decimal(0),
            )
        ],
    )


def nim_table() -> PriceTable:
    table = price_table()
    return PriceTable(
        deployments={**table.deployments, _NIM_MODEL: nim_entry()},
        catalog_names=dict(table.catalog_names),
        aliases=dict(table.aliases),
    )


def nim_config(**overrides: Any) -> AgentConfig:
    selection = RoleModelConfig(deployment=_NIM_MODEL, provider="nvidia-nim")
    values: dict[str, Any] = {
        "registry": nim_table(),
        "planner": selection,
        "builder": selection,
        "reviewer": selection,
        "auditor": selection,
        "nim_api_key": _FAKE_KEY,
    }
    values.update(overrides)
    return AgentConfig(**values)


# --- config ---------------------------------------------------------------


def test_config_default_preserves_foundry() -> None:
    config = AgentConfig.from_env(
        {"FOUNDRY_ENDPOINT": "https://example.openai.azure.com"}
    )
    assert config.planner.provider == "foundry"
    assert config.nim_base_url == "https://integrate.api.nvidia.com/v1"


def test_config_nim_selection_per_role() -> None:
    config = AgentConfig.from_env(
        {
            # NIM-only: no FOUNDRY_ENDPOINT required.
            "VARSITY_ROLE_PROVIDER": "nvidia-nim",
            "VARSITY_PLANNER_MODEL": _NIM_MODEL,
            "VARSITY_BUILDER_MODEL": _NIM_MODEL,
            "VARSITY_REVIEWER_MODEL": _NIM_MODEL,
            "VARSITY_AUDITOR_MODEL": _NIM_MODEL,
            "VARSITY_AUDITOR_PROVIDER": "foundry",
            "FOUNDRY_ENDPOINT": "https://example.openai.azure.com",
            "VARSITY_NVIDIA_NIM_API_KEY": _FAKE_KEY,
            "VARSITY_NIM_BASE_URL": "https://nim.example.invalid/v1/",
        }
    )
    assert config.planner.provider == "nvidia-nim"
    assert config.auditor.provider == "foundry"
    assert config.nim_base_url == "https://nim.example.invalid/v1"
    assert _FAKE_KEY not in repr(config)


def test_config_nim_without_key_or_bad_provider_fails_loud() -> None:
    with pytest.raises(ValueError, match="VARSITY_NVIDIA_NIM_API_KEY"):
        AgentConfig.from_env(
            {
                "VARSITY_ROLE_PROVIDER": "nvidia-nim",
                "VARSITY_PLANNER_MODEL": _NIM_MODEL,
            }
        )
    with pytest.raises(ValueError, match="VARSITY_ROLE_PROVIDER"):
        AgentConfig.from_env(
            {
                "FOUNDRY_ENDPOINT": "https://example.openai.azure.com",
                "VARSITY_ROLE_PROVIDER": "openai",
            }
        )
    with pytest.raises(ValueError, match="FOUNDRY_ENDPOINT"):
        AgentConfig.from_env({})


# --- client wiring ----------------------------------------------------------


def test_nim_client_wiring() -> None:
    models = _role_models(nim_config())
    planner = cast(OpenAIChatModel, models[Role.PLANNER])
    assert planner.model_name == _NIM_MODEL  # slash included, as-is
    assert planner.provider is not None
    client = planner.provider.client
    assert str(client.base_url) == "https://integrate.api.nvidia.com/v1/"
    assert client.api_key == _FAKE_KEY
    assert client.max_retries == 0


def test_nim_client_configured_base_url_and_missing_key() -> None:
    config = nim_config(nim_base_url="https://nim.example.invalid/custom")
    planner = cast(OpenAIChatModel, _role_models(config)[Role.PLANNER])
    assert planner.provider is not None
    assert str(planner.provider.client.base_url) == (
        "https://nim.example.invalid/custom/"
    )
    with pytest.raises(ValueError, match="VARSITY_NVIDIA_NIM_API_KEY"):
        _role_models(nim_config(nim_api_key=""))


def test_provider_mismatch_registry_vs_config_fails_loud() -> None:
    # Registry says NIM, config says Foundry (and the reverse
    # shape is the same check): never run one, price another.
    selection = RoleModelConfig(deployment=_NIM_MODEL, provider="foundry")
    config = nim_config(
        foundry_endpoint="https://example.cognitiveservices.azure.com/",
        planner=selection, builder=selection,
        reviewer=selection, auditor=selection,
    )
    with pytest.raises(ValueError, match="registered to provider"):
        _role_models(config)


# --- registry entry shape / pricing ----------------------------------------


def test_zero_rates_only_for_nim() -> None:
    assert nim_entry().tiers[0].input_per_million == Decimal(0)
    with pytest.raises(ValidationError, match="foundry registry rates"):
        DeploymentPrices(
            endpoint="chat",
            supported_efforts=["low"],
            tiers=[PriceTier(min_input_tokens=0,
                             input_per_million=Decimal(0),
                             output_per_million=Decimal(1))],
        )
    with pytest.raises(ValidationError, match="must be \\$0"):
        DeploymentPrices(
            provider="nvidia-nim", endpoint="chat", supported_efforts=[],
            tiers=[PriceTier(min_input_tokens=0,
                             input_per_million=Decimal(1),
                             output_per_million=Decimal(1))],
        )
    with pytest.raises(ValidationError, match="no supported efforts"):
        DeploymentPrices(
            provider="nvidia-nim", endpoint="chat",
            supported_efforts=["low"],
            tiers=[PriceTier(min_input_tokens=0,
                             input_per_million=Decimal(0),
                             output_per_million=Decimal(0))],
        )


def test_nim_usage_prices_zero_including_cache() -> None:
    usage = RequestUsage(
        input_tokens=32, cache_read_tokens=5, output_tokens=136,
        output_reasoning_tokens=125,
    )
    assert nim_table().price_usage(_NIM_MODEL, usage) == Decimal(0)
    assert nim_table().provider_for(_NIM_MODEL) == "nvidia-nim"
    assert nim_table().endpoint_for(_NIM_MODEL) == "chat"


async def test_gate_ledgers_nim_event_at_zero() -> None:
    gate = SpendGate(
        InMemorySpendStore(), nim_table(), task_cap_usd=Decimal("3")
    )

    async def fake(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(
                input_tokens=32, cache_read_tokens=5, output_tokens=136,
                output_reasoning_tokens=125,
            ),
            model_name=_NIM_MODEL,
        )

    agent = Agent(
        FunctionModel(fake, model_name=_NIM_MODEL),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )
    await agent.run(
        "plan", deps=AdmissionDeps(admission_id="issue-261", role=Role.PLANNER)
    )
    events = await gate.ledger.events()
    assert len(events) == 1
    event = events[0]
    assert event.provider == "nvidia-nim"
    assert event.model == _NIM_MODEL
    assert event.usd == Decimal(0)
    assert event.input_tokens == 32
    assert event.cache_read_tokens == 5
    # Reasoning is a subset of output, never double-counted.
    assert event.output_tokens == 136
    assert event.reasoning_tokens == 125
    report = await gate.cost_report()
    assert report.by_model[_NIM_MODEL].reasoning_tokens == 125
    assert report.total.usd == Decimal(0)


async def test_gate_missing_usage_nim_estimates_zero() -> None:
    gate = SpendGate(
        InMemorySpendStore(), nim_table(), task_cap_usd=Decimal("3")
    )

    async def fake(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(unmeasured_requests=1),
            model_name=_NIM_MODEL,
        )

    agent = Agent(
        FunctionModel(fake, model_name=_NIM_MODEL),
        deps_type=AdmissionDeps,
        capabilities=[gate.capability()],
    )
    await agent.run(
        "plan", deps=AdmissionDeps(admission_id="issue-261", role=Role.PLANNER)
    )
    events = await gate.ledger.events()
    assert events[0].usd == Decimal(0)
    assert events[0].estimated is True
    assert events[0].provider == "nvidia-nim"


# --- discovery / resolve ----------------------------------------------------


def _nim_env() -> dict[str, str]:
    # No capacity vars at all: NIM selections claim none.
    return {
        "VARSITY_ROLE_MODEL": _NIM_MODEL,
        "VARSITY_ROLE_PROVIDER": "nvidia-nim",
    }


def test_resolve_nim_discovers_zero_entry_no_deployment() -> None:
    store = InMemoryRegistryStore()
    resolved, table = resolve_deployments(
        store, _nim_env(), location="testloc",
        nim_model_ids={_NIM_MODEL, "other/model"},
    )
    assert resolved == []  # no Foundry deployment for NIM
    entry = table.deployments[_NIM_MODEL]
    assert entry.provider == "nvidia-nim"
    assert entry.endpoint == "chat"
    assert entry.supported_efforts == []
    assert entry.tiers[0].input_per_million == Decimal(0)
    assert entry.tiers[0].cached_input_per_million == Decimal(0)
    snapshot = store.read()
    assert snapshot is not None
    assert snapshot.table.deployments[_NIM_MODEL] == entry


def test_resolve_nim_capacity_vars_are_inert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #263: the owner's .env keeps VARSITY_ROLE_CAPACITY
    # set so switching back to Foundry
    # needs no config change (capacity is an owner number, no
    # default on Foundry). The Dec 30, 2026 NIM deploy relied on
    # those values being inert for NIM selections. The values here
    # are deliberately unparseable: any path that tried to
    # validate or claim capacity for a NIM selection would raise
    # CatalogError and fail this test, never quietly succeed.
    env = _nim_env()
    env["VARSITY_ROLE_CAPACITY"] = "inert-owner-number"
    store = InMemoryRegistryStore()
    # Capacity-claim seam: discover_entry is the only
    # capacity-dependent call in resolve_deployments and is
    # reached only for claimed names. Spy on it with empty
    # Foundry sources so a reorder that puts a NIM skip after
    # the capacity claim fires this call count, never a live
    # az call.
    claims: list[str] = []

    def spy(name: str, capacity: int, **kwargs: Any) -> Any:
        claims.append(name)
        raise AssertionError(
            f"capacity claim reached Foundry discovery for {name!r} "
            f"({capacity}); NIM selections must be skipped first"
        )

    monkeypatch.setattr(catalog, "discover_entry", spy)
    resolved, table = resolve_deployments(
        store, env, location="testloc",
        foundry=[], usage_limits={}, items=[],
        nim_model_ids={_NIM_MODEL, "other/model"},
    )
    # No capacity claim for any NIM selection: the spy never
    # fired, and the resolved deployments list (claim records,
    # one entry per claimed model, NIM never included) is empty.
    assert claims == []
    assert resolved == []
    # The NIM selection resolved through the NIM path: $0 chat
    # entry, no Foundry deployment, no capacity in the table entry.
    entry = table.deployments[_NIM_MODEL]
    assert entry.provider == "nvidia-nim"
    assert entry.endpoint == "chat"
    assert entry.supported_efforts == []
    snapshot = store.read()
    assert snapshot is not None
    assert snapshot.table.deployments[_NIM_MODEL] == entry


def test_resolve_nim_absent_model_fails_loud_writes_nothing() -> None:
    store = InMemoryRegistryStore()
    with pytest.raises(CatalogError, match="not in the NIM /models list"):
        resolve_deployments(
            store, _nim_env(), location="testloc",
            nim_model_ids={"other/model"},
        )
    snapshot = store.read()
    assert snapshot is None or _NIM_MODEL not in snapshot.table.deployments


def test_resolve_nim_known_entry_still_presence_checked() -> None:
    store = InMemoryRegistryStore()
    store.create(nim_table())
    # Catalog rotated the model away: known entry or not, fail.
    with pytest.raises(CatalogError, match="not in the NIM /models list"):
        resolve_deployments(
            store, _nim_env(), location="testloc", nim_model_ids=set()
        )
    resolved, _table = resolve_deployments(
        store, _nim_env(), location="testloc", nim_model_ids={_NIM_MODEL}
    )
    assert resolved == []


def test_resolve_provider_mismatch_and_dual_selection_fail() -> None:
    store = InMemoryRegistryStore()
    store.create(nim_table())
    env = _nim_env()
    env["VARSITY_ROLE_PROVIDER"] = "foundry"
    env["VARSITY_AUDITOR_PROVIDER"] = "foundry"
    env["VARSITY_ROLE_CAPACITY"] = "20"
    with pytest.raises(CatalogError, match="silent provider switch"):
        resolve_deployments(
            store, env, location="testloc", nim_model_ids={_NIM_MODEL}
        )
    dual = _nim_env()
    dual["VARSITY_AUDITOR_PROVIDER"] = "foundry"
    with pytest.raises(CatalogError, match="selected under both"):
        resolve_deployments(
            InMemoryRegistryStore(), dual, location="testloc",
            nim_model_ids={_NIM_MODEL},
        )


def test_fetch_nim_model_ids_presence_only_and_no_key_leak() -> None:
    seen: dict[str, Any] = {}

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {"data": [{"id": _NIM_MODEL, "supports_tools": True},
                          {"id": "bare/model"}, {"nope": 1}]}
            ).encode()

    def opener(request: Any, timeout: int = 0) -> Response:
        seen["url"] = request.full_url
        seen["auth"] = request.headers.get("Authorization")
        return Response()

    ids = fetch_nim_model_ids(
        "https://integrate.api.nvidia.com/v1", _FAKE_KEY, opener=opener
    )
    assert ids == {_NIM_MODEL, "bare/model"}
    assert seen["url"] == "https://integrate.api.nvidia.com/v1/models"
    assert seen["auth"] == f"Bearer {_FAKE_KEY}"

    def boom(request: Any, timeout: int = 0) -> Response:
        raise OSError("connection reset")

    with pytest.raises(CatalogError) as excinfo:
        fetch_nim_model_ids(
            "https://integrate.api.nvidia.com/v1", _FAKE_KEY, opener=boom
        )
    assert _FAKE_KEY not in str(excinfo.value)


def test_refresh_skips_nim_and_explicit_nim_refresh_fails() -> None:
    from test_discovery import item

    table = nim_table()
    items = []
    for name in ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6-luna",
                 "deepseek-v4.1-flash-1017"):
        display = table.catalog_names.get(name, name)
        items.append(item(f"{display} Inp Gl 1M Tokens", "1"))
        items.append(item(f"{display} Outp Gl 1M Tokens", "2"))
        items.append(item(f"{display} cd Inp Gl 1M Tokens", "0.1"))
        items.append(item(f"{display} Cd Wr Gl 1M Tokens", "1.25"))
        if table.deployments[name].tiered:
            items.append(item(f"{display} LongCo Inp Gl 1M Tokens", "2"))
            items.append(item(f"{display} LongCo Outp Gl 1M Tokens", "3"))
            items.append(item(f"{display} LongCo cd Inp Gl 1M Tokens", "0.2"))
            items.append(item(f"{display} LongCo Cd Wr Gl 1M Tokens", "2.5"))
    refreshed = refresh_table(table, items)
    assert refreshed.deployments[_NIM_MODEL] == nim_entry()
    with pytest.raises(CatalogError, match="do not refresh"):
        refresh_table(table, items, {_NIM_MODEL: _NIM_MODEL})


# --- request shape: effort omit, NativeOutput, reasoning_content -----------


def _mock_nim_model(
    handler: Any,
) -> OpenAIChatModel:
    client = AsyncOpenAI(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key=_FAKE_KEY,
        max_retries=0,
        # openai stubs name httpx2; runtime accepts httpx.
        http_client=cast(
            Any,
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    )
    return _NIMChatModel(
        _NIM_MODEL, provider=OpenAIProvider(openai_client=client)
    )


def _mock_foundry_model(handler: Any) -> OpenAIChatModel:
    client = AsyncOpenAI(
        base_url="https://foundry.example.invalid/openai/v1/",
        api_key="fake-foundry-key-for-tests",
        max_retries=0,
        http_client=cast(
            Any,
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    )
    return OpenAIChatModel(
        _FOUNDRY_CHAT_MODEL, provider=OpenAIProvider(openai_client=client)
    )


def _nim_agents(
    handler: Any, *, builder_nim: bool = False
) -> tuple[Any, SpendGate]:
    config = nim_config()
    gate = SpendGate(
        InMemorySpendStore(), config.registry, task_cap_usd=Decimal("3")
    )
    mock = _mock_nim_model(handler)
    models: dict[Role, Model] = {
        Role.PLANNER: mock,
        Role.BUILDER: mock if builder_nim else TestModel(),
        Role.REVIEWER: mock,
        Role.AUDITOR: mock,
    }
    return build_role_agents(gate, config, models=models), gate


@pytest.mark.parametrize(
    ("provider", "expected_stream"),
    [("foundry", True), ("nvidia-nim", False)],
)
async def test_provider_stream_request_mode_for_every_role(
    provider: str, expected_stream: bool
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if body["stream"]:
            def chunk(delta: dict[str, Any], finish: Any = None) -> str:
                return "data: " + json.dumps({
                    "id": "x", "object": "chat.completion.chunk",
                    "created": 0, "model": body["model"],
                    "choices": [{
                        "index": 0, "delta": delta, "finish_reason": finish,
                    }],
                }) + "\n\n"

            payload = (
                chunk({"role": "assistant", "content": "o"})
                + chunk({"content": "k"}, finish="stop")
                + "data: " + json.dumps({
                    "id": "x", "object": "chat.completion.chunk",
                    "created": 0, "model": body["model"], "choices": [],
                    "usage": {
                        "prompt_tokens": 10, "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                }) + "\n\n"
                + "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, content=payload,
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0,
            "model": body["model"],
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 10, "completion_tokens": 2,
                "total_tokens": 12,
            },
        })

    roles = (Role.PLANNER, Role.BUILDER, Role.REVIEWER, Role.AUDITOR)
    if provider == "foundry":
        selection = RoleModelConfig(deployment=_FOUNDRY_CHAT_MODEL)
        config = AgentConfig(
            foundry_endpoint="https://example.openai.azure.com",
            registry=price_table(),
            planner=selection,
            builder=selection,
            reviewer=selection,
            auditor=selection,
        )
        model = _mock_foundry_model(handler)
    else:
        config = nim_config()
        model = _mock_nim_model(handler)
    gate = SpendGate(
        InMemorySpendStore(), config.registry, task_cap_usd=Decimal("3")
    )
    models: dict[Role, Model] = {role: model for role in roles}
    agents = build_role_agents(gate, config, models=models)
    assert agents.streamed_roles == (
        frozenset(roles) if expected_stream else frozenset()
    )

    with override_allow_model_requests(True):
        for role in roles:
            agent = Agent(
                model,
                deps_type=AdmissionDeps,
                output_type=str,
                capabilities=[gate.capability()],
            )
            result = await run_role(
                agent,
                "respond with ok",
                role=role,
                streamed=role in agents.streamed_roles,
                deps=AdmissionDeps(
                    admission_id=f"stream-{provider}", role=role
                ),
            )
            assert result.output == "ok"
    assert len(seen) == len(roles)
    assert [body["stream"] for body in seen] == [expected_stream] * len(roles)


async def test_nim_planner_request_shape_and_reasoning_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0,
            "model": _NIM_MODEL,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "files_touched": [],
                        "acceptance_criteria": ["works"],
                        "scenarios": [],
                        "approach": "direct",
                    }),
                    "reasoning_content": "private thinking",
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 32, "completion_tokens": 136,
                "total_tokens": 168,
                "prompt_tokens_details": {"cached_tokens": 5},
                "completion_tokens_details": {"reasoning_tokens": 125},
            },
        })

    with caplog.at_level(logging.INFO, logger="varsity.agents"):
        agents, gate = _nim_agents(handler)
    settings: Any = agents.planner.model_settings
    assert "openai_reasoning_effort" not in settings
    assert "reasoning effort omitted provider=nvidia-nim" in caplog.text

    with override_allow_model_requests(True):
        result = await agents.planner.run(
            "plan it",
            deps=AdmissionDeps(admission_id="issue-261", role=Role.PLANNER),
        )
    assert result.output.acceptance_criteria == ["works"]
    assert len(seen) == 1
    body = seen[0]
    assert body["model"] == _NIM_MODEL
    assert body["stream"] is False
    # Exact mode: NativeOutput strict json_schema carrying the
    # nested Plan schema, no final_result tool, no
    # reasoning_effort enum, no schema pasted into the prompt.
    response_format = body["response_format"]
    assert response_format["type"] == "json_schema"
    json_schema = response_format["json_schema"]
    assert json_schema["name"] == "Plan"
    assert json_schema["strict"] is True
    schema = json_schema["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "files_touched", "acceptance_criteria", "scenarios", "approach",
    }
    assert {"FileChange", "Scenario"} <= set(schema["$defs"])
    assert "$defs" not in json.dumps(body["messages"])
    assert "reasoning_effort" not in body
    tool_names = [
        t.get("function", {}).get("name") for t in body.get("tools", [])
    ]
    assert "final_result" not in tool_names
    # reasoning_content is a ThinkingPart, never in the payload.
    responses = [
        m for m in result.all_messages() if isinstance(m, ModelResponse)
    ]
    thinking = [
        part for m in responses for part in m.parts
        if isinstance(part, ThinkingPart)
    ]
    assert [p.content for p in thinking] == ["private thinking"]
    events = await gate.ledger.events()
    assert events[0].provider == "nvidia-nim"
    assert events[0].usd == Decimal(0)
    assert events[0].reasoning_tokens == 125
    assert events[0].cache_read_tokens == 5


async def test_nim_reviewer_strict_json_schema_is_non_streamed() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0,
            "model": _NIM_MODEL,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "review": "looks good",
                        "approved": True,
                        "findings": [],
                        "fault_target": "none",
                    }),
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 10, "completion_tokens": 5,
                "total_tokens": 15,
            },
        })

    agents, _gate = _nim_agents(handler)
    with override_allow_model_requests(True):
        result = await agents.reviewer.run(
            "review it",
            deps=AdmissionDeps(admission_id="issue-261", role=Role.REVIEWER),
        )
    assert result.output.approved is True
    assert len(seen) == 1
    body = seen[0]
    assert body["stream"] is False
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "reasoning_effort" not in body


async def test_nim_auditor_strict_json_schema() -> None:
    # The tool-free structured shape through the output_for
    # path: auditor union (wrapped in the generated result
    # envelope). Builder is the exception, pinned separately
    # below. (Issue #282 deleted the fault router, the other
    # single-type structured agent.)
    seen: list[dict[str, Any]] = []
    payloads = {
        "final_result": {
            "result": {"kind": "None", "data": {"response": None}}
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        name = body["response_format"]["json_schema"]["name"]
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0,
            "model": _NIM_MODEL,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps(payloads[name]),
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 10, "completion_tokens": 5,
                "total_tokens": 15,
            },
        })

    agents, _gate = _nim_agents(handler)
    with override_allow_model_requests(True):
        prescription = await agents.auditor.run(
            "audit it",
            deps=AdmissionDeps(admission_id="issue-261", role=Role.AUDITOR),
        )
    assert prescription.output is None
    assert [
        body["response_format"]["json_schema"]["name"] for body in seen
    ] == ["final_result"]
    for body in seen:
        assert body["stream"] is False
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True
        assert "reasoning_effort" not in body
        tool_names = [
            t.get("function", {}).get("name")
            for t in body.get("tools", [])
        ]
        assert "final_result" not in tool_names


async def test_nim_builder_tool_output_no_response_format(
    tmp_path: Path,
) -> None:
    # Builder exception (live probes Dec 30, 2026, both
    # qwen/qwen4-35b-a3b and nvidia/nemotron-3-ultra-550b-a55b):
    # strict json_schema suppresses tool use (silent
    # false-done); tools with no response_format call read_file.
    # So builder on NIM keeps the Foundry contract: Coder tools
    # plus final_result, no response_format. Coder's event hooks
    # still receive the completed response through the NIM adapter,
    # while the provider request stays non-streamed.
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        arguments = json.dumps({"summary": "done", "scope_expansions": []})
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0,
            "model": _NIM_MODEL,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "tool_calls": [{
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "final_result",
                            "arguments": arguments,
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {
                "prompt_tokens": 10, "completion_tokens": 5,
                "total_tokens": 15,
            },
        })

    agents, _gate = _nim_agents(handler, builder_nim=True)
    with override_allow_model_requests(True):
        result = await agents.builder.run(
            "build it",
            deps=AdmissionDeps(admission_id="issue-261", role=Role.BUILDER),
            workspace=LocalWorkspaceBackend(tmp_path),
        )
    assert result.output.summary == "done"
    assert len(seen) == 1
    body = seen[0]
    assert body["model"] == _NIM_MODEL
    assert body["stream"] is False
    assert "response_format" not in body
    assert "reasoning_effort" not in body
    tool_names = [
        t.get("function", {}).get("name") for t in body.get("tools", [])
    ]
    assert "final_result" in tool_names
    assert "read_file" in tool_names


async def test_nim_429_clears_unresolved_503_leaves_it() -> None:
    for status, cleared in ((429, True), (503, False)):
        def handler(
            request: httpx.Request, status: int = status
        ) -> httpx.Response:
            return httpx.Response(
                status, json={"error": {"message": "nope"}}
            )

        agents, gate = _nim_agents(handler)
        with pytest.raises(Exception), override_allow_model_requests(True):
            await agents.planner.run(
                "plan it",
                deps=AdmissionDeps(
                    admission_id="issue-261", role=Role.PLANNER
                ),
            )
        current = await gate._unresolved.current()
        assert (current is None) is cleared, status


# --- deploy wiring ----------------------------------------------------------


def test_deploy_wiring_nim_secret_task_workloads_only() -> None:
    bicep = (_ROOT / "infra" / "main.bicep").read_text()
    # Provider + base URL env in sharedEnv; secret env only on
    # task job, smoke job, task app (3), never receiver/reconcile.
    for name in (
        "VARSITY_PLANNER_PROVIDER", "VARSITY_BUILDER_PROVIDER",
        "VARSITY_REVIEWER_PROVIDER", "VARSITY_AUDITOR_PROVIDER",
        "VARSITY_NIM_BASE_URL",
    ):
        assert f"name: '{name}'" in bicep, name
    assert bicep.count("VARSITY_NVIDIA_NIM_API_KEY") == 3
    assert bicep.count("name: 'nvidiaapikey'") == 3
    assert "nimApiKeySecretName = 'nvidia-nim-api-key'" in bicep
    assert "resource taskNimApiKeyAccess" in bicep
    assert "scope: nimApiKeySecret" in bicep
    receiver = bicep.split("resource receiverApp ", 1)[1].split(
        "\nresource taskJob ", 1
    )[0]
    assert "nvidiaapikey" not in receiver
    reconcile = bicep.split("resource reconcileJob ", 1)[1].split(
        "\nresource smokeJob ", 1
    )[0]
    assert "nvidiaapikey" not in reconcile
    sandbox = bicep.split("resource sandboxApp ", 1)[1]
    assert "nvidiaapikey" not in sandbox

    param = (_ROOT / "infra" / "main.bicepparam").read_text()
    for var in (
        "VARSITY_ROLE_PROVIDER", "VARSITY_PLANNER_PROVIDER",
        "VARSITY_NIM_BASE_URL",
    ):
        assert f"readEnvironmentVariable('{var}'" in param, var
    assert "VARSITY_NVIDIA_NIM_API_KEY" not in param

    deploy = (_ROOT / "infra" / "deploy.sh").read_text()
    for var in (
        "VARSITY_ROLE_PROVIDER", "VARSITY_PLANNER_PROVIDER",
        "VARSITY_NIM_BASE_URL",
    ):
        assert deploy.count(var) >= 2, var  # allowlist + unset-empty
    # The key is read from Key Vault for discovery and unset
    # after; it is never an .env key.
    assert 'NIM_API_KEY_SECRET_NAME="nvidia-nim-api-key"' in deploy
    assert "unset VARSITY_NVIDIA_NIM_API_KEY" in deploy
    allowlist = deploy.split("case \"$_key\" in", 1)[1].split(";;", 1)[0]
    assert "VARSITY_NVIDIA_NIM_API_KEY" not in allowlist

    example = (_ROOT / ".env.example").read_text()
    assert "# VARSITY_ROLE_PROVIDER=foundry" in example
    assert "nvidia-nim-api-key" in example
    assert "VARSITY_NVIDIA_NIM_API_KEY=" not in example
