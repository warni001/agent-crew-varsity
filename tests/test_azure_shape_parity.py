"""Azure shape parity regressions (Dec 15, 2026).

Each test pins a shape agent-crew proved live (or the installed SDK
enforces) that varsity had diverged from while its fakes stayed
green. See docs/azure-shape-audit.md for the per-surface table.
"""

from decimal import Decimal
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest

from varsity.admission import ArmError, ArmJobClient
from varsity.agents import (
    JUDGE_DEFAULT_DEPLOYMENT,
    ROLE_DEFAULT_MODEL,
    AgentConfig,
)
from varsity.control import AzureTableControlStore, RowOperation
from varsity.fence import AzureTableFenceStore, FenceRecord, FenceState
from varsity.models import Role
from varsity.sandbox import RemoteSandboxBackend
from pydantic_ai.workspaces import WorkspaceUnavailableError

from test_control_store import FakeControlTable
from test_kill_fence import FakeFenceTable

_BICEP = Path(__file__).parents[1] / "infra" / "main.bicep"


async def test_fence_update_replaces_cleared_fields() -> None:
    # SDK update_entity defaults to MERGE; without REPLACE a cleared
    # pr_number/head_sha would survive in the stored entity.
    table = FakeFenceTable()
    store = AzureTableFenceStore(table)
    created = await store.create(
        FenceRecord(
            admission_id="adm-1",
            state=FenceState.ARMING,
            repo="warni001/agent-crew-varsity",
            pr_number=33,
            head_sha="abc123",
        )
    )
    await store.put(
        FenceRecord(
            admission_id="adm-1",
            state=FenceState.ACTIVE,
        ),
        expected_version=created.version,
    )
    stored = next(iter(table.entities.values()))[0]
    assert "pr_number" not in stored
    assert "head_sha" not in stored
    assert "repo" not in stored


async def test_journal_payload_chunks_past_string_cap() -> None:
    # Azure caps a string property at 64 KiB UTF-16; the fake now
    # enforces it, so an unchunked payload fails here, not live.
    table = FakeControlTable()
    store = AzureTableControlStore(table)
    payload = {"findings": ["x" * 1000] * 100}
    await store.transact([RowOperation(key="settlement:a1", payload=payload)])
    row = await store.get_row("settlement:a1")
    assert row is not None
    assert row.payload == payload
    stored = next(iter(table.entities.values()))[0]
    assert all(
        len(v) <= 30000 for v in stored.values() if isinstance(v, str)
    )
    assert "payload" not in stored


async def test_journal_reads_legacy_single_payload_row() -> None:
    table = FakeControlTable()
    store = AzureTableControlStore(table)
    await store.transact([RowOperation(key="admission:a1", payload={"n": 1})])
    # Rewrite as a pre-chunking row.
    key = next(iter(table.entities))
    props, etag = table.entities[key]
    legacy = {
        k: v for k, v in props.items() if not k.startswith("Payload")
    }
    legacy["payload"] = json.dumps({"n": 2})
    table.entities[key] = (legacy, etag)
    row = await store.get_row("admission:a1")
    assert row is not None
    assert row.payload == {"n": 2}


async def test_arm_execution_status_parses_properties_status() -> None:
    seen: list[tuple[str, str]] = []

    def transport(method: str, url: str, body: Any, headers: Any) -> dict[str, Any]:
        seen.append((method, url))
        return {"properties": {"status": "Failed"}}

    client = ArmJobClient(
        subscription_id="sub",
        resource_group="rg",
        task_job_name="task",
        token_provider=lambda: "token",
        transport=transport,
    )
    assert await client.execution_status("job", "exec-1") == "Failed"
    assert seen[0][0] == "GET"
    assert "/executions/exec-1?api-version=2024-03-01" in seen[0][1]


async def test_arm_execution_status_missing_status_raises() -> None:
    client = ArmJobClient(
        subscription_id="sub",
        resource_group="rg",
        task_job_name="task",
        token_provider=lambda: "token",
        transport=lambda method, url, body, headers: {"properties": {}},
    )
    with pytest.raises(ArmError, match="no status"):
        await client.execution_status("job", "exec-1")


class _NeverReadyTransport:
    async def call(self, request: Any, *, timeout: float) -> Any:
        raise WorkspaceUnavailableError("no response")


async def test_wait_ready_fails_fast_on_terminal_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Attempts 4/5 burned the full 5-minute ready deadline on a dead
    # sandbox; agent-crew checked execution status every 10s.
    import asyncio
    import time

    clock = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])

    async def no_sleep(delay: float) -> None:
        clock["now"] += delay + 10

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    backend = RemoteSandboxBackend(
        _NeverReadyTransport(), execution_id="exec-1"
    )

    async def status() -> str:
        return "Failed"

    with pytest.raises(WorkspaceUnavailableError, match="status Failed"):
        await backend.wait_ready(timeout=300.0, status_checker=status)


async def test_table_client_disables_sdk_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Agent-crew _IO construction: retry_total=0, bounded
    # timeouts; SDK defaults retry for minutes inside one call.
    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://localhost:42/msi/token")
    monkeypatch.setenv("IDENTITY_HEADER", "dummy")
    from varsity.entrypoints import _table_client

    table_client = _table_client("https://dummy.table.core.windows.net/T")
    try:
        assert table_client._client._config.retry_policy.total_retries == 0
    finally:
        await table_client.close()


def test_model_deployments_are_registry_driven() -> None:
    bicep = _BICEP.read_text()
    assert "param modelDeployments array" in bicep
    assert "param modelDeployments array = []" in bicep  # no capacity defaults in code
    block = bicep.split("resource modelDeployment ", 1)[1].split("\n}", 1)[0]
    assert "@batchSize(1)" in bicep
    assert "for d in modelDeployments" in block
    assert "capacity: d.capacity" in block
    assert "format: d.format" in block


@pytest.mark.parametrize("task", ["taskApp", "taskJob"])
def test_deployed_task_wires_role_model_param_to_all_roles(
    task: str,
) -> None:
    bicep = _BICEP.read_text()
    block = bicep.split(f"resource {task} ", 1)[1].split("\n}", 1)[0]
    depends_on = re.search(r"^  dependsOn: \[([^\]]+)\]", block, re.MULTILINE)
    assert depends_on is not None
    assert "modelDeployment" in depends_on[1].split()
    task_env = block.split("env: concat(sharedEnv, [", 1)[1].split("])", 1)[0]
    shared_env = bicep.split("var sharedEnvBase = [", 1)[1].split("\n]", 1)[0]
    declared_env = shared_env + task_env
    # All four pipeline roles wire to roleDeployment (roleModel
    # param, empty = default Luna; VARSITY_ROLE_MODEL in .env
    # selects another deployment)
    # and to roleReasoningEffort (default max desired effort;
    # VARSITY_ROLE_REASONING_EFFORT in .env, clamped at runtime
    # to each deployment's discovered supported efforts).
    assert re.findall(
        r"name: '(VARSITY_(?:PLANNER|BUILDER|REVIEWER|AUDITOR)_(?:MODEL|REASONING_EFFORT)|VARSITY_JUDGE|VARSITY_JUDGE_MODEL|VARSITY_JUDGE_REASONING_EFFORT|VARSITY_JUDGE_SPEND_THRESHOLD_USD|VARSITY_JUDGE_WINDOW_TOKENS|VARSITY_JUDGE_EVERY)'",
        declared_env,
    ) == [
        "VARSITY_PLANNER_MODEL",
        "VARSITY_BUILDER_MODEL",
        "VARSITY_REVIEWER_MODEL",
        "VARSITY_AUDITOR_MODEL",
        "VARSITY_PLANNER_REASONING_EFFORT",
        "VARSITY_BUILDER_REASONING_EFFORT",
        "VARSITY_REVIEWER_REASONING_EFFORT",
        "VARSITY_AUDITOR_REASONING_EFFORT",
        "VARSITY_JUDGE",
        "VARSITY_JUDGE_MODEL",
        "VARSITY_JUDGE_REASONING_EFFORT",
        "VARSITY_JUDGE_SPEND_THRESHOLD_USD",
        "VARSITY_JUDGE_WINDOW_TOKENS",
        "VARSITY_JUDGE_EVERY",
    ]
    assert re.search(
        r"name: 'VARSITY_JUDGE_MODEL',?\s+value: judgeDeployment", declared_env
    ) is not None
    assert re.search(
        r"name: 'VARSITY_JUDGE_REASONING_EFFORT',?\s+value: judgeReasoningEffort",
        declared_env,
    ) is not None
    for env_name, param_name in (
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "judgeSpendThresholdUsd"),
        ("VARSITY_JUDGE_WINDOW_TOKENS", "judgeWindowTokens"),
        ("VARSITY_JUDGE_EVERY", "judgeEvery"),
    ):
        assert re.search(
            rf"name: '{env_name}',?\s+value: {param_name}", declared_env
        ) is not None
    judge_setting = re.search(
        r"^var judgeDeployment = judgeModel != '' \? judgeModel : '([^']+)'$",
        bicep,
        re.MULTILINE,
    )
    assert judge_setting is not None
    judge_effort_setting = re.search(
        r"^param judgeReasoningEffort string = '([^']+)'$", bicep, re.MULTILINE
    )
    assert judge_effort_setting is not None
    literals = dict(re.findall(r"name: '([^']+)',?\s+value: '([^']*)'", declared_env))
    judge_switch = re.search(r"^param judge string = '([^']+)'$", bicep, re.MULTILINE)
    assert judge_switch is not None
    role_setting = re.search(
        r"^var roleDeployment = roleModel != '' \? roleModel : '([^']+)'$",
        bicep,
        re.MULTILINE,
    )
    assert role_setting is not None
    for name in ("VARSITY_PLANNER_MODEL", "VARSITY_BUILDER_MODEL",
                 "VARSITY_REVIEWER_MODEL", "VARSITY_AUDITOR_MODEL"):
        literals[name] = role_setting[1]
    role_effort_setting = re.search(
        r"^param roleReasoningEffort string = '([^']+)'$", bicep, re.MULTILINE
    )
    assert role_effort_setting is not None
    for name in ("VARSITY_PLANNER_REASONING_EFFORT",
                 "VARSITY_BUILDER_REASONING_EFFORT",
                 "VARSITY_REVIEWER_REASONING_EFFORT",
                 "VARSITY_AUDITOR_REASONING_EFFORT"):
        literals[name] = role_effort_setting[1]
    literals["VARSITY_JUDGE"] = judge_switch[1]
    literals["VARSITY_JUDGE_MODEL"] = judge_setting[1]
    literals["VARSITY_JUDGE_REASONING_EFFORT"] = judge_effort_setting[1]
    for env_name, param_name in (
        ("VARSITY_JUDGE_SPEND_THRESHOLD_USD", "judgeSpendThresholdUsd"),
        ("VARSITY_JUDGE_WINDOW_TOKENS", "judgeWindowTokens"),
        ("VARSITY_JUDGE_EVERY", "judgeEvery"),
    ):
        setting = re.search(
            rf"^param {param_name} string = '([^']+)'$", bicep, re.MULTILINE
        )
        assert setting is not None
        literals[env_name] = setting[1]
    config = AgentConfig.from_env({"FOUNDRY_ENDPOINT": "https://example.invalid", **literals})
    expected = {
        Role.PLANNER: "gpt-6-luna",
        Role.BUILDER: "gpt-6-luna",
        Role.REVIEWER: "gpt-6-luna",
        Role.AUDITOR: "gpt-6-luna",
    }
    # Effort defaults: max pipeline roles, medium trajectory judge.
    assert config.judge_enabled is False
    assert config.judge.deployment == "gpt-6.3-astra"
    assert config.judge.reasoning_effort == "medium"
    assert config.judge_spend_threshold_usd == Decimal("0.20")
    assert config.judge_window_tokens == 20_000
    assert config.judge_every == 1
    expected_effort = {
        Role.PLANNER: "max",
        Role.BUILDER: "max",
        Role.REVIEWER: "max",
        Role.AUDITOR: "max",
    }
    for role, deployment in expected.items():
        role_config = config.for_role(role)
        assert role_config.deployment == deployment
        assert role_config.reasoning_effort == expected_effort[role]


def test_model_defaults_have_one_home() -> None:
    # Issue #241: ROLE_DEFAULT_MODEL / JUDGE_DEFAULT_DEPLOYMENT
    # in varsity/agents.py are the one home. Every other layer
    # derives, falls through empty, or -- bicep's structural
    # var fallback, the one copy a template applied without
    # deploy.sh still needs -- is pinned here so drift fails.
    root = _BICEP.parents[1]
    bicep = _BICEP.read_text()
    role_fallback = re.search(
        r"^var roleDeployment = roleModel != '' \? roleModel : '([^']+)'$",
        bicep,
        re.MULTILINE,
    )
    judge_fallback = re.search(
        r"^var judgeDeployment = judgeModel != '' \? judgeModel : '([^']+)'$",
        bicep,
        re.MULTILINE,
    )
    assert role_fallback is not None and judge_fallback is not None
    assert role_fallback[1] == ROLE_DEFAULT_MODEL
    assert judge_fallback[1] == JUDGE_DEFAULT_DEPLOYMENT
    # Params carry no default of their own: empty falls through.
    assert "param roleModel string = ''" in bicep
    assert "param judgeModel string = ''" in bicep
    param = (root / "infra" / "main.bicepparam").read_text()
    assert "readEnvironmentVariable('VARSITY_ROLE_MODEL', '')" in param
    assert "readEnvironmentVariable('VARSITY_JUDGE_MODEL', '')" in param
    # deploy.sh derives unset selections from agents.py and its
    # quota check uses the resolved selection; no re-typed name.
    deploy = (root / "infra" / "deploy.sh").read_text()
    assert "from varsity.agents import" in deploy
    assert "ROLE_DEFAULT_MODEL" in deploy
    assert "JUDGE_DEFAULT_DEPLOYMENT" in deploy
    # .env.example shows the override, unset = the default.
    example = (root / ".env.example").read_text()
    assert "# VARSITY_ROLE_MODEL=" in example.splitlines()
    assert "# VARSITY_JUDGE_MODEL=" in example.splitlines()
    # No layer outside the home and the pinned bicep fallback
    # re-types either default name.
    for text in (deploy, param, example):
        assert ROLE_DEFAULT_MODEL not in text
        assert JUDGE_DEFAULT_DEPLOYMENT not in text
    assert bicep.count(ROLE_DEFAULT_MODEL) == 1
    assert bicep.count(JUDGE_DEFAULT_DEPLOYMENT) == 1


def test_container_sizing_and_scale_are_params() -> None:
    # Issue #246: sizing/scale are named params per workload
    # class, defaults exactly the live values; no repeated
    # literals left at the use sites.
    bicep = _BICEP.read_text()
    defaults = dict(
        re.findall(r"^param (\w+) (?:string|int) = ('[^']*'|\d+)$", bicep, re.MULTILINE)
    )
    assert {name: defaults[name] for name in (
        "runtimeCpu", "runtimeMemory", "sandboxCpu", "sandboxMemory",
        "rustSandboxCpu", "rustSandboxMemory", "scaleMinReplicas",
        "scaleMaxReplicas", "scaleCooldownPeriod", "scalePollingInterval",
        "receiverConcurrentRequests", "sandboxConcurrentRequests",
    )} == {
        "runtimeCpu": "'0.5'", "runtimeMemory": "'1Gi'",
        "sandboxCpu": "'2'", "sandboxMemory": "'4Gi'",
        "rustSandboxCpu": "'2'", "rustSandboxMemory": "'4Gi'",
        "scaleMinReplicas": "0", "scaleMaxReplicas": "1",
        "scaleCooldownPeriod": "300", "scalePollingInterval": "30",
        "receiverConcurrentRequests": "'100'",
        "sandboxConcurrentRequests": "'1'",
    }
    # Use-site counts: runtime x5 (receiver/task job/reconcile/
    # smoke/task app), sandbox x2 (job/app), rust x1; scale
    # bounds x4 apps, cooldown/polling x3 (receiver sets neither).
    for needle, count in (
        ("cpu: json(runtimeCpu)", 5), ("memory: runtimeMemory", 5),
        ("cpu: json(sandboxCpu)", 2), ("memory: sandboxMemory", 2),
        ("cpu: json(rustSandboxCpu)", 1), ("memory: rustSandboxMemory", 1),
        ("minReplicas: scaleMinReplicas", 4),
        ("maxReplicas: scaleMaxReplicas", 4),
        ("cooldownPeriod: scaleCooldownPeriod", 3),
        ("pollingInterval: scalePollingInterval", 3),
        ("concurrentRequests: receiverConcurrentRequests", 1),
        ("concurrentRequests: sandboxConcurrentRequests", 2),
    ):
        assert bicep.count(needle) == count, needle
    for literal in ("json('0.5')", "json('2')", "memory: '1Gi'",
                    "memory: '4Gi'", "minReplicas: 0", "maxReplicas: 1",
                    "cooldownPeriod: 300", "pollingInterval: 30",
                    "concurrentRequests: '100'", "concurrentRequests: '1'"):
        assert literal not in bicep, literal
    # Deploy surfaces: bicepparam env wiring with the same
    # defaults, deploy.sh allowlist + blank-unset, .env.example.
    root = _BICEP.parents[1]
    param = (root / "infra" / "main.bicepparam").read_text()
    deploy = (root / "infra" / "deploy.sh").read_text()
    example = (root / ".env.example").read_text()
    for var, default in (
        ("VARSITY_RUNTIME_CPU", "0.5"), ("VARSITY_RUNTIME_MEMORY", "1Gi"),
        ("VARSITY_SANDBOX_CPU", "2"), ("VARSITY_SANDBOX_MEMORY", "4Gi"),
        ("VARSITY_RUST_SANDBOX_CPU", "2"),
        ("VARSITY_RUST_SANDBOX_MEMORY", "4Gi"),
        ("VARSITY_SCALE_MIN_REPLICAS", "0"),
        ("VARSITY_SCALE_MAX_REPLICAS", "1"),
        ("VARSITY_SCALE_COOLDOWN_PERIOD", "300"),
        ("VARSITY_SCALE_POLLING_INTERVAL", "30"),
        ("VARSITY_RECEIVER_CONCURRENT_REQUESTS", "100"),
        ("VARSITY_SANDBOX_CONCURRENT_REQUESTS", "1"),
    ):
        assert f"readEnvironmentVariable('{var}', '{default}')" in param, var
        assert f"|{var}|" in deploy or f"|{var})" in deploy, var
        assert f" {var} " in deploy or f" {var};" in deploy, var
        assert f"# {var}=" in example, var
