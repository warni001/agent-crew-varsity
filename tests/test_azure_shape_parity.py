"""Azure shape parity regressions (Dec 15, 2026).

Each test pins a shape agent-crew proved live (or the installed SDK
enforces) that varsity had diverged from while its fakes stayed
green. See docs/azure-shape-audit.md for the per-surface table.
"""

import io
import json
import re
from pathlib import Path
from typing import Any

import pytest

from varsity.admission import ArmError, ArmJobClient
from varsity.agents import AgentConfig
from varsity.control import AzureTableControlStore, RowOperation
from varsity.fence import AzureTableFenceStore, FenceRecord, FenceState
from varsity.models import Role
from varsity.sandbox import RemoteSandboxBackend
from pydantic_ai.workspaces import WorkspaceUnavailableError
from varsity.sandbox_worker import UrllibMailboxHttp

from test_control_store import FakeControlTable
from test_kill_fence import FakeFenceTable
from test_sandbox_backend import FakeBlob

_BICEP = Path(__file__).parents[1] / "infra" / "main.bicep"


def test_fake_blob_enforces_sdk_offset_validation() -> None:
    # Attempt 3/4/5: download_blob(length=...) without offset raised
    # ValueError on every ping; the fake accepted it.
    blob = FakeBlob()
    blob.data = b"hello"
    with pytest.raises(ValueError, match="Offset value must not be None"):
        blob.download_blob(length=3)
    assert blob.download_blob(offset=0, length=3).readall() == b"hel"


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


class _FakeOpener:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float = 0) -> Any:
        self.requests.append(request)
        return io.BytesIO(b"data")


def test_worker_http_pins_x_ms_version() -> None:
    opener = _FakeOpener()
    http = UrllibMailboxHttp(opener=opener)
    assert http.get("https://acct.blob.core.windows.net/c/b?sig=x") == b"data"
    http.put("https://acct.blob.core.windows.net/c/b?sig=x", b"data")
    for request in opener.requests:
        assert request.get_header("X-ms-version") == "2023-11-03"
    assert opener.requests[1].get_header("X-ms-blob-type") == "BlockBlob"


async def test_arm_execution_status_parses_properties_status() -> None:
    seen: list[tuple[str, str]] = []

    def transport(method: str, url: str, body: Any, headers: Any) -> dict[str, Any]:
        seen.append((method, url))
        return {"properties": {"status": "Failed"}}

    client = ArmJobClient(
        subscription_id="sub",
        resource_group="rg",
        task_job_name="task",
        sandbox_job_name="sandbox",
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
        sandbox_job_name="sandbox",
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


async def test_table_and_blob_clients_disable_sdk_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Agent-crew _IO / blob construction: retry_total=0, bounded
    # timeouts; SDK defaults retry for minutes inside one call.
    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://localhost:42/msi/token")
    monkeypatch.setenv("IDENTITY_HEADER", "dummy")
    from varsity.entrypoints import _blob_service_client, _table_client

    table_client = _table_client("https://dummy.table.core.windows.net/T")
    try:
        assert table_client._client._config.retry_policy.total_retries == 0
    finally:
        await table_client.close()
    blob_client = _blob_service_client("https://dummy.blob.core.windows.net/")
    assert blob_client._config.retry_policy.total_retries == 0


@pytest.mark.parametrize(
    ("resource", "capacity_param", "capacity"),
    [
        ("solDeployment", "solCapacity", 500),
        ("astraDeployment", "astraCapacity", 500),
        ("lunaDeployment", "lunaCapacity", 2000),
    ],
)
def test_model_deployment_capacities_are_explicit(
    resource: str, capacity_param: str, capacity: int
) -> None:
    bicep = _BICEP.read_text()
    assert re.search(
        rf"^param {capacity_param} int = {capacity}$", bicep, re.MULTILINE
    )
    block = bicep.split(f"resource {resource} ", 1)[1].split("\n}", 1)[0]
    assert re.search(
        rf"sku: \{{\s+name: 'GlobalStandard'\s+capacity: {capacity_param}\s+\}}",
        block,
    )


def test_luna_deployment_is_serialized_after_astra() -> None:
    bicep = _BICEP.read_text()
    assert "param deployLuna bool = true" in bicep
    block = bicep.split("resource lunaDeployment ", 1)[1].split("\n}", 1)[0]
    assert "'Microsoft.CognitiveServices/accounts/deployments@" in block
    assert "if (deployModels && deployLuna)" in block
    assert "\n  parent: foundry\n  name: 'gpt-6-luna'\n" in block
    assert re.search(r"sku: \{\s+name: 'GlobalStandard'\s+capacity: lunaCapacity\s+\}", block)
    assert re.search(
        r"model: \{\s+format: 'OpenAI'\s+name: 'gpt-6-luna'\s+version: '2026-09-22'\s+\}",
        block,
    )
    depends_on = re.search(r"dependsOn: \[([^\]]+)\]", block)
    assert depends_on is not None
    assert set(depends_on[1].split()) >= {"astraDeployment", "solDeployment", "foundryProject"}


@pytest.mark.parametrize("task", ["taskApp", "taskJob"])
def test_deployed_task_wires_role_model_param_to_all_roles(
    task: str,
) -> None:
    bicep = _BICEP.read_text()
    block = bicep.split(f"resource {task} ", 1)[1].split("\n}", 1)[0]
    depends_on = re.search(r"^  dependsOn: \[([^\]]+)\]", block, re.MULTILINE)
    assert depends_on is not None
    assert "lunaDeployment" in depends_on[1].split()
    task_env = block.split("env: concat(sharedEnv, [", 1)[1].split("])", 1)[0]
    shared_env = bicep.split("var sharedEnvBase = [", 1)[1].split("\n]", 1)[0]
    declared_env = shared_env + task_env
    # All four pipeline roles wire to the roleModel param (default
    # Luna; VARSITY_ROLE_MODEL in .env selects another deployment).
    assert re.findall(
        r"name: '(VARSITY_(?:PLANNER|BUILDER|REVIEWER|AUDITOR)_(?:MODEL|REASONING_EFFORT)|VARSITY_JUDGE|VARSITY_JUDGE_MODEL|VARSITY_JUDGE_REASONING_EFFORT)'",
        declared_env,
    ) == [
        "VARSITY_PLANNER_MODEL",
        "VARSITY_BUILDER_MODEL",
        "VARSITY_REVIEWER_MODEL",
        "VARSITY_AUDITOR_MODEL",
        "VARSITY_JUDGE",
        "VARSITY_JUDGE_MODEL",
        "VARSITY_JUDGE_REASONING_EFFORT",
    ]
    assert re.search(
        r"name: 'VARSITY_JUDGE_MODEL',?\s+value: judgeModel", task_env
    ) is not None
    assert re.search(
        r"name: 'VARSITY_JUDGE_REASONING_EFFORT',?\s+value: judgeReasoningEffort",
        task_env,
    ) is not None
    judge_setting = re.search(
        r"^param judgeModel string = '([^']+)'$", bicep, re.MULTILINE
    )
    assert judge_setting is not None
    judge_effort_setting = re.search(
        r"^param judgeReasoningEffort string = '([^']+)'$", bicep, re.MULTILINE
    )
    assert judge_effort_setting is not None
    literals = dict(re.findall(r"name: '([^']+)',?\s+value: '([^']*)'", declared_env))
    judge_switch = re.search(r"^param judge string = '([^']+)'$", bicep, re.MULTILINE)
    assert judge_switch is not None
    role_setting = re.search(r"^param roleModel string = '([^']+)'$", bicep, re.MULTILINE)
    assert role_setting is not None
    for name in ("VARSITY_PLANNER_MODEL", "VARSITY_BUILDER_MODEL",
                 "VARSITY_REVIEWER_MODEL", "VARSITY_AUDITOR_MODEL"):
        literals[name] = role_setting[1]
    literals["VARSITY_JUDGE"] = judge_switch[1]
    literals["VARSITY_JUDGE_MODEL"] = judge_setting[1]
    literals["VARSITY_JUDGE_REASONING_EFFORT"] = judge_effort_setting[1]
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
