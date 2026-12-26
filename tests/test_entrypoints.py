"""Entrypoints: fail loud unconfigured, never fake success."""

import io
import json
from pathlib import Path

import pytest

from varsity.entrypoints import (
    ConfigurationError,
    RECEIVER_REQUIRED_ENV,
    TASK_REQUIRED_ENV,
    _MAX_WEBHOOK_BYTES,
    _pipeline_config_for_repo,
    _read_webhook_body,
    _repo_configs,
    _sandbox_env_source,
    _Services,
    receiver_main,
    sandbox_main,
    task_main,
)
from varsity.models import RepoConfig
from varsity.pipeline import PipelineConfig
from varsity.sandbox import MailboxUrls, build_sandbox_spec

# Exact deployment output format for the sandbox (images workflow
# summary / deploy.sh): digest-pinned, never a commit-SHA tag.
_SANDBOX_IMAGE = "ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:" + "a" * 64

_PEM = "-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n-----END RSA PRIVATE KEY-----\n"


def _configured(names: tuple[str, ...]) -> dict[str, str]:
    env = {name: "x" for name in names}
    env["VARSITY_GITHUB_APP_ID"] = "12345"
    env["VARSITY_GITHUB_INSTALLATION_ID"] = "67890"
    env["VARSITY_GITHUB_APP_PRIVATE_KEY"] = _PEM
    env["VARSITY_ISSUE_NUMBER"] = "7"
    env["VARSITY_SANDBOX_IMAGE"] = _SANDBOX_IMAGE
    return env


def test_receiver_unconfigured_fails_loud(capsys: pytest.CaptureFixture[str]) -> None:
    assert receiver_main({}) == 2
    err = capsys.readouterr().err
    assert "VARSITY_GITHUB_APP_ID" in err
    assert "VARSITY_WEBHOOK_SECRET" in err


def test_task_unconfigured_fails_loud(capsys: pytest.CaptureFixture[str]) -> None:
    assert task_main({}) == 2
    err = capsys.readouterr().err
    assert "FOUNDRY_ENDPOINT" in err
    assert "VARSITY_MAILBOX_BLOB_URL" in err
    assert "VARSITY_MAILBOX_CONTAINER" in err
    assert "VARSITY_TASK_JOB_NAME" in err
    assert "VARSITY_ADMISSION_ID" in err


def test_default_repo_config_allowlists_varsity_only() -> None:
    configs = _repo_configs({})
    assert set(configs) == {"warni001/agent-crew-varsity"}
    assert configs["warni001/agent-crew-varsity"].test_command == (
        "uv", "run", "pytest", "-q"
    )


def test_repo_configs_load_json_entries_and_preserve_selection() -> None:
    from varsity import entrypoints

    other = RepoConfig(test_command=("pytest", "-m", "other"), sandbox_app="ca-other")
    raw_configs = json.dumps(
        {
            entrypoints._DEFAULT_REPO: {
                "sandbox_app": entrypoints._DEFAULT_SANDBOX_APP,
            },
            "other/project": {
                "test_command": ["pytest", "-m", "other"],
                "sandbox_app": "ca-other",
            },
        }
    )

    configs = _repo_configs(
        {
            "VARSITY_REPO_CONFIGS": raw_configs,
            "VARSITY_GITHUB_REPO": entrypoints._DEFAULT_REPO,
        }
    )
    assert set(configs) == {entrypoints._DEFAULT_REPO, "other/project"}
    assert configs[entrypoints._DEFAULT_REPO] == RepoConfig(
        sandbox_app=entrypoints._DEFAULT_SANDBOX_APP
    )
    assert configs["other/project"] == other

    selected = _repo_configs(
        {
            "VARSITY_REPO_CONFIGS": raw_configs,
            "VARSITY_GITHUB_REPO": "other/project",
        }
    )
    assert selected == {"other/project": other}


@pytest.mark.parametrize(
    "raw_configs",
    [
        "{",
        "[]",
        "{}",
        '{"other/project": {"sandbox_app": "ca-first"}, '
        '"other/project": {"sandbox_app": "ca-second"}}',
        '{"other/project": []}',
        '{"other/project": {"sandbox_app": "ca-other", "extra": true}}',
    ],
)
def test_repo_configs_reject_malformed_or_invalid_json(raw_configs: str) -> None:
    with pytest.raises(ConfigurationError, match="VARSITY_REPO_CONFIGS"):
        _repo_configs({"VARSITY_REPO_CONFIGS": raw_configs})


def test_repo_configs_reject_unconfigured_selected_repo() -> None:
    with pytest.raises(
        ConfigurationError,
        match="VARSITY_GITHUB_REPO.*not a configured repository",
    ):
        _repo_configs({"VARSITY_GITHUB_REPO": "other/project"})


def test_pipeline_config_uses_attached_repo_settings() -> None:
    base = PipelineConfig.from_env({"VARSITY_TEST_COMMAND": "pytest global"})
    repo = RepoConfig(test_command=("cargo", "test"), sandbox_app="ca-rust")
    selected = _pipeline_config_for_repo(base, repo)
    assert selected.test_command == ("cargo", "test")
    assert selected.sandbox_app == "ca-rust"


async def test_runner_uses_admitted_repo_config_for_test_and_http_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from varsity import agents, entrypoints, pipeline as pipeline_module
    from varsity import sandbox_http
    from varsity.control import AdmissionRecord
    from varsity.models import Admission
    from varsity.sandbox import MailboxUrls

    repo_config = RepoConfig(
        test_command=("uv", "run", "pytest", "-q", "tests/other"),
        sandbox_app="ca-other-sandbox",
    )
    base_url = "https://ca-varsity-sandbox-app.internal.example.test"
    sandbox_urls: list[str] = []
    commands: list[tuple[str, ...]] = []

    class FakeGitHub:
        async def installation_token(self) -> str:
            return "test-token"

    class FakeArm:
        async def start_sandbox(self, _spec: object) -> str:
            return "sandbox-execution"

        async def stop_execution(
            self, _job_name: str, _execution_id: str
        ) -> None:
            return None

        async def execution_status(
            self, _job_name: str, _execution_id: str
        ) -> str:
            return "Succeeded"

    class FakeMailbox:
        urls = MailboxUrls(request="request", response="response", checkout="checkout")

        @classmethod
        async def create(
            cls, _service: object, _container: str, _archive: bytes
        ) -> "FakeMailbox":
            return cls()

        async def delete(self) -> None:
            return None

    class FakeTransport:
        async def close(self) -> None:
            return None

    async def create_http_session(
        *, base_url: str, admission_id: str, checkout_url: str, private_key_pem: str
    ) -> FakeTransport:
        sandbox_urls.append(base_url)
        return FakeTransport()

    async def capture_run_task(admission: Admission, pipeline: Any) -> None:
        assert admission.repo_config == repo_config
        commands.append(pipeline.config.test_command)
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        session = await pipeline.sandbox_factory(checkout, admission)
        await session.close()

    monkeypatch.setattr(agents, "build_role_agents", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(entrypoints, "_blob_service_client", lambda _url: object())
    monkeypatch.setattr(pipeline_module, "BlobMailbox", FakeMailbox)
    monkeypatch.setattr(
        pipeline_module, "make_checkout_archive", lambda _checkout: b"archive"
    )
    monkeypatch.setattr(sandbox_http, "create_http_session", create_http_session)
    monkeypatch.setattr(pipeline_module, "run_task", capture_run_task)

    env = {
        "FOUNDRY_ENDPOINT": "https://example.openai.azure.com",
        "VARSITY_TEST_COMMAND": "uv run pytest -q tests/default",
        "VARSITY_MAILBOX_BLOB_URL": "https://storage.example.test",
        "VARSITY_MAILBOX_CONTAINER": "mailbox",
        "VARSITY_SANDBOX_IMAGE": _SANDBOX_IMAGE,
        "VARSITY_SANDBOX_APP_URL": base_url,
        "VARSITY_TRANSPORT": "http",
        "VARSITY_SESSION_SIGNING_KEY": "test-key",
        "VARSITY_WORKSPACE_PARENT": str(tmp_path),
    }
    services = cast(
        Any,
        SimpleNamespace(
            gate=object(),
            fence=object(),
            github=FakeGitHub(),
            arm=FakeArm(),
        ),
    )
    runner = entrypoints._build_pipeline_runner(env, services, [])
    record = AdmissionRecord(
        admission_id="adm-other",
        repo="other/project",
        issue_number=7,
        delivery_id="delivery-other",
        generation="not-the-canary-generation",
        repo_config=repo_config,
    )

    await runner(record)

    assert commands == [repo_config.test_command]
    assert sandbox_urls == ["https://ca-other-sandbox.internal.example.test"]


def test_configured_receiver_serves_and_task_runs() -> None:
    seen: list[str] = []

    def serve(env: object) -> int:
        seen.append("receiver")
        return 0

    def run(env: object) -> int:
        seen.append("task")
        return 0

    assert receiver_main(_configured(RECEIVER_REQUIRED_ENV), _serve=serve) == 0
    assert task_main(_configured(TASK_REQUIRED_ENV), _run=run) == 0
    assert seen == ["receiver", "task"]


def test_github_identity_validation_delegates_without_echoing_pem(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # varsity.github owns identity validation (positive numeric IDs,
    # PEM shape); the entrypoint only turns its refusal into exit 2.
    # Real validator, no monkeypatch: bad IDs must actually refuse.
    for bad in ("not-a-number", "0"):
        env = _configured(RECEIVER_REQUIRED_ENV)
        env["VARSITY_GITHUB_APP_ID"] = bad
        assert receiver_main(env) == 2
        err = capsys.readouterr().err
        assert "VARSITY_GITHUB_APP_ID" in err
        assert "not-a-real-key" not in err


def test_malformed_pem_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    env = _configured(TASK_REQUIRED_ENV)
    env["VARSITY_GITHUB_APP_PRIVATE_KEY"] = "hunter2"
    assert task_main(env) == 2
    assert "PEM" in capsys.readouterr().err


def test_invalid_gate_knobs_refuse_startup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Issue #13: invalid VARSITY_BUDGET_USD / VARSITY_CUTOFF_AT
    # refuses startup on receiver and task alike, before serving
    # or running -- never silently disables a configured stop.
    for name, bad in (
        ("VARSITY_BUDGET_USD", "eighty"),
        ("VARSITY_BUDGET_USD", "-80"),
        ("VARSITY_CUTOFF_AT", "next friday"),
        ("VARSITY_CUTOFF_AT", "2026-12-26T20:08:36"),  # naive
    ):
        ran: list[str] = []

        def serve(env: object) -> int:
            ran.append("receiver")
            return 0

        def run(env: object) -> int:
            ran.append("task")
            return 0

        receiver_env = _configured(RECEIVER_REQUIRED_ENV)
        receiver_env[name] = bad
        assert receiver_main(receiver_env, _serve=serve) == 2
        assert name in capsys.readouterr().err

        task_env = _configured(TASK_REQUIRED_ENV)
        task_env[name] = bad
        assert task_main(task_env, _run=run) == 2
        assert name in capsys.readouterr().err
        assert ran == []


def test_valid_gate_knobs_start(
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _configured(TASK_REQUIRED_ENV)
    env["VARSITY_BUDGET_USD"] = "190"
    env["VARSITY_CUTOFF_AT"] = "2026-12-26T20:08:36Z"
    assert task_main(env, _run=lambda _env: 0) == 0
    # Unset is also legal startup: that knob is not enforced.
    assert task_main(_configured(TASK_REQUIRED_ENV), _run=lambda _env: 0) == 0


def test_sandbox_refuses_secret_env_and_missing_mailbox(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert sandbox_main({"GITHUB_TOKEN": "x"}) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err
    # Base-image env (python:3.12-slim) is not a leak: GPG_KEY must
    # not refuse startup; the missing-mailbox check fires instead.
    assert sandbox_main({"PATH": "/usr/bin", "GPG_KEY": "x", "PYTHON_VERSION": "3.12"}) == 2
    assert "GPG_KEY" not in capsys.readouterr().err
    assert sandbox_main({"PATH": "/usr/bin"}) == 2
    assert "VARSITY_MAILBOX_REQUEST_URL" in capsys.readouterr().err
    # Session public key is server-only public material, not a leak:
    # missing-mailbox fires, not the secret-env refusal (Dec 16, 2026).
    assert sandbox_main({"PATH": "/usr/bin", "VARSITY_SESSION_PUBLIC_KEY": "x"}) == 2
    err = capsys.readouterr().err
    assert "VARSITY_SESSION_PUBLIC_KEY" not in err
    assert "VARSITY_MAILBOX_REQUEST_URL" in err


def test_webhook_body_bounded_before_hmac() -> None:
    assert _read_webhook_body({"Content-Length": "3"}, io.BytesIO(b"abc")) == b"abc"
    assert _read_webhook_body({}, io.BytesIO(b"")) is None
    assert _read_webhook_body({"Content-Length": "nope"}, io.BytesIO(b"")) is None
    assert _read_webhook_body({"Content-Length": "-1"}, io.BytesIO(b"")) is None
    oversized = str(_MAX_WEBHOOK_BYTES + 1)
    assert _read_webhook_body({"Content-Length": oversized}, io.BytesIO(b"x")) is None
    # Short read (client vanished) is refused, not parsed.
    assert _read_webhook_body({"Content-Length": "5"}, io.BytesIO(b"ab")) is None


async def test_services_close_revokes_token() -> None:
    revoked: list[bool] = []
    closed: list[bool] = []

    class FakeGitHub:
        async def revoke_token(self) -> None:
            revoked.append(True)

    class FakeTable:
        async def close(self) -> None:
            closed.append(True)

    services = _Services(
        journal=None,  # type: ignore[arg-type]
        fence=None,  # type: ignore[arg-type]
        github=FakeGitHub(),  # type: ignore[arg-type]
        arm=None,  # type: ignore[arg-type]
        settlement=None,  # type: ignore[arg-type]
        gate=None,  # type: ignore[arg-type]
        receiver=None,  # type: ignore[arg-type]
        reconciler=None,  # type: ignore[arg-type]
        table_client=FakeTable(),
    )
    await services.close()
    assert revoked == [True]
    assert closed == [True]


async def test_services_close_finishes_after_scale_in_cancellation() -> None:
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()
    closed: list[str] = []

    class FakeGitHub:
        async def revoke_token(self) -> None:
            return None

    class FakeTable:
        async def close(self) -> None:
            started.set()
            await release.wait()
            closed.append("table")

    class FakeCredential:
        async def close(self) -> None:
            closed.append("credential")

    class FakeQueue:
        async def close(self) -> None:
            closed.append("queue")

    services = _Services(
        journal=None,  # type: ignore[arg-type]
        fence=None,  # type: ignore[arg-type]
        github=FakeGitHub(),  # type: ignore[arg-type]
        arm=None,  # type: ignore[arg-type]
        settlement=None,  # type: ignore[arg-type]
        gate=None,  # type: ignore[arg-type]
        receiver=None,  # type: ignore[arg-type]
        reconciler=None,  # type: ignore[arg-type]
        table_client=FakeTable(),
        table_credential=FakeCredential(),
        queue=FakeQueue(),  # type: ignore[arg-type]
    )
    close_task = asyncio.create_task(services.close())
    await started.wait()
    close_task.cancel()
    await asyncio.sleep(0)
    assert not close_task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert closed == ["table", "credential", "queue"]


async def test_services_close_attempts_all_resources_after_close_errors() -> None:
    closed: list[str] = []

    class FakeGitHub:
        async def revoke_token(self) -> None:
            return None

    class FakeTable:
        async def close(self) -> None:
            closed.append("table")
            raise ValueError("table close failed")

    class FakeCredential:
        async def close(self) -> None:
            closed.append("credential")
            raise RuntimeError("credential close failed")

    class FakeQueue:
        async def close(self) -> None:
            closed.append("queue")

    services = _Services(
        journal=None,  # type: ignore[arg-type]
        fence=None,  # type: ignore[arg-type]
        github=FakeGitHub(),  # type: ignore[arg-type]
        arm=None,  # type: ignore[arg-type]
        settlement=None,  # type: ignore[arg-type]
        gate=None,  # type: ignore[arg-type]
        receiver=None,  # type: ignore[arg-type]
        reconciler=None,  # type: ignore[arg-type]
        table_client=FakeTable(),
        table_credential=FakeCredential(),
        queue=FakeQueue(),  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="table close failed"):
        await services.close()
    assert closed == ["table", "credential", "queue"]


async def test_task_app_sigterm_uses_infrastructure_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from varsity import entrypoints
    from varsity.control import AdmissionRecord, AdmissionStatus
    from varsity.failures import ROLLOVER_SIGTERM_REASON

    record = AdmissionRecord(
        admission_id="adm-1",
        repo="warni001/agent-crew-varsity",
        issue_number=7,
        delivery_id="delivery-1",
        generation="generation-1",
        status=AdmissionStatus.RUNNING,
        claim_id="claim-1",
    )
    reasons: list[tuple[str, str]] = []

    class FakeJournal:
        async def get_admission(self, _admission_id: str) -> AdmissionRecord:
            return record

    class FakeServices:
        journal = FakeJournal()
        github = object()
        settlement = object()
        gate = SimpleNamespace(cost_report=None)

        async def close(self) -> None:
            return None

    async def capture_reason(
        _context: object, reason: str, *, claim_id: str
    ) -> bool:
        reasons.append((reason, claim_id))
        return False

    services = FakeServices()
    monkeypatch.setattr(entrypoints, "_build_services", lambda _env: services)
    monkeypatch.setattr(entrypoints, "journal_stall", capture_reason)

    await entrypoints._journal_stall_from_env({}, "adm-1", "claim-1")

    assert reasons == [(ROLLOVER_SIGTERM_REASON, "claim-1")]


async def test_entrypoint_services_close_azure_clients_without_session_warnings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio
    import gc
    import logging
    from typing import Any

    from azure.data.tables.aio import TableClient
    from azure.identity.aio import DefaultAzureCredential
    from azure.storage.queue.aio import QueueClient

    import varsity.entrypoints as entrypoints

    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://localhost:42/msi/token")
    monkeypatch.setenv("IDENTITY_HEADER", "dummy")
    env = _configured(RECEIVER_REQUIRED_ENV)
    env.update(
        {
            "VARSITY_SPEND_TABLE_URL": "https://dummy.table.core.windows.net/spend",
            "VARSITY_TASK_TRANSPORT": "queue",
            "VARSITY_ADMISSION_QUEUE_URL": (
                "https://dummy.queue.core.windows.net/varsity-admissions"
            ),
        }
    )

    closed: list[str] = []
    original_table_close = TableClient.close
    original_queue_close = QueueClient.close
    original_credential_close = DefaultAzureCredential.close

    async def close_table(client: Any) -> None:
        closed.append("table")
        await original_table_close(client)

    async def close_queue(client: Any) -> None:
        closed.append("queue")
        await original_queue_close(client)

    async def close_credential(credential: Any) -> None:
        closed.append("credential")
        await original_credential_close(credential)

    monkeypatch.setattr(TableClient, "close", close_table)
    monkeypatch.setattr(QueueClient, "close", close_queue)
    monkeypatch.setattr(DefaultAzureCredential, "close", close_credential)

    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()

    def capture_loop_error(
        event_loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        loop_errors.append(context)
        event_loop.default_exception_handler(context)

    loop.set_exception_handler(capture_loop_error)
    try:
        with caplog.at_level(logging.ERROR, logger="asyncio"):
            services = entrypoints._build_services(env)
            assert services.table_credential is services.table_client.credential
            assert services.queue is not None
            # Azure clients create their aiohttp session lazily. Opening
            # each SDK transport directly initializes it without a request.
            await services.table_client._client._client._pipeline._transport.open()
            await services.queue._client._client._client._pipeline._transport.open()
            await services.close()
            del services
            gc.collect()
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert closed.count("table") == 1
    assert closed.count("queue") == 1
    # The TableClient and QueueClient each leave their async
    # DefaultAzureCredential under caller ownership.
    assert closed.count("credential") == 2
    logs = caplog.text + "\n" + "\n".join(
        str(context.get("message", "")) for context in loop_errors
    )
    assert "Unclosed client session" not in logs
    assert "Unclosed connector" not in logs


async def test_smoke_cleanup_finishes_after_scale_in_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    import varsity.entrypoints as entrypoints
    import varsity.smoke as smoke

    started = asyncio.Event()
    release = asyncio.Event()
    closed: list[str] = []

    class FakeCredential:
        async def close(self) -> None:
            closed.append("credential")

    class FakeTable:
        def __init__(self) -> None:
            self.credential = FakeCredential()

        async def close(self) -> None:
            started.set()
            await release.wait()
            closed.append("table")

    table = FakeTable()

    async def fake_run_smoke(_env: object, *, table_client: object) -> int:
        assert table_client is table
        return 0

    monkeypatch.setattr(entrypoints, "_table_client", lambda _url: table)
    monkeypatch.setattr(smoke, "run_smoke", fake_run_smoke)

    task = asyncio.create_task(
        entrypoints._task_from_env(
            {
                "VARSITY_TASK_MODE": "smoke",
                "VARSITY_SPEND_TABLE_URL": "https://dummy.table.core.windows.net/spend",
            }
        )
    )
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == ["table", "credential"]


def test_task_refuses_tag_form_sandbox_image_before_running(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Issue #5: the old deploy output was image:<commit-sha>; the
    # launch validator requires a digest. Refuse at startup, before
    # the runner (and any planner spend), not at sandbox launch.
    env = _configured(TASK_REQUIRED_ENV)
    env["VARSITY_SANDBOX_IMAGE"] = (
        "ghcr.io/warni001/agent-crew-varsity-sandbox:" + "b" * 40
    )
    ran: list[str] = []

    def run(_env: object) -> int:
        ran.append("ran")
        return 0

    assert task_main(env, _run=run) == 2
    assert ran == []
    assert "VARSITY_SANDBOX_IMAGE" in capsys.readouterr().err


def test_sandbox_spec_factory_from_task_env_with_secrets() -> None:
    # Issue #5: the whole task env (GitHub App private key included)
    # used to reach builder_env, which refuses KEY names -- every
    # sandbox launch died. The entrypoint now constructs the env
    # source from the allowlist; run the actual spec factory with
    # synthetic task secret names and the deployment image format.
    env = _configured(TASK_REQUIRED_ENV)
    env.update(
        {
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/task",
            "LANG": "C.UTF-8",
            "AZURE_CLIENT_SECRET": "synthetic",
            "GITHUB_TOKEN": "synthetic",
            "APPLICATIONINSIGHTS_CONNECTION_STRING": "synthetic",
        }
    )
    spec = build_sandbox_spec(
        image=env["VARSITY_SANDBOX_IMAGE"],
        admission_id=env["VARSITY_ADMISSION_ID"],
        env_source=_sandbox_env_source(env),
        urls=MailboxUrls(request="req", response="resp", checkout="co"),
    )
    assert spec.image == _SANDBOX_IMAGE
    assert spec.env["PATH"] == "/usr/bin:/bin"
    assert spec.env["VARSITY_MAILBOX_REQUEST_URL"] == "req"
    for leaked in (
        "VARSITY_GITHUB_APP_PRIVATE_KEY",
        "AZURE_CLIENT_SECRET",
        "GITHUB_TOKEN",
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "FOUNDRY_ENDPOINT",
    ):
        assert leaked not in spec.env


def test_operator_dispatch_auth_and_validation() -> None:
    """Issue #7 routes: bad HMAC 403, malformed cancel 400, no calls made."""
    import hashlib
    import hmac
    import json
    from http import HTTPStatus

    from varsity.admission import OperatorCancelResult, OperatorGlobalStopResult
    from varsity.entrypoints import _operator_dispatch

    calls: list[str] = []

    async def cancel(admission_id: str) -> OperatorCancelResult:
        calls.append(admission_id)
        raise AssertionError("must not be called")

    async def global_stop() -> OperatorGlobalStopResult:
        raise AssertionError("must not be called")

    body = json.dumps({"admission_id": "adm-1"}).encode()
    status, _payload = _operator_dispatch(
        "/cancel",
        body,
        secret="s3cret",
        signature="sha256=deadbeef",
        cancel=cancel,
        global_stop=global_stop,
    )
    assert status is HTTPStatus.FORBIDDEN

    def sign(raw: bytes) -> str:
        return "sha256=" + hmac.digest(b"s3cret", raw, hashlib.sha256).hex()

    for bad in (b"not json", b"{}", b'{"admission_id": ""}', b'{"admission_id": 7}'):
        status, _payload = _operator_dispatch(
            "/cancel",
            bad,
            secret="s3cret",
            signature=sign(bad),
            cancel=cancel,
            global_stop=global_stop,
        )
        assert status is HTTPStatus.BAD_REQUEST
    assert calls == []


def test_operator_dispatch_cancel_and_global_stop_status() -> None:
    """200 terminal, 202 kill intent durable but not yet terminal."""
    import hashlib
    import hmac
    import json
    from http import HTTPStatus

    from varsity.admission import OperatorCancelResult, OperatorGlobalStopResult
    from varsity.entrypoints import _operator_dispatch
    from varsity.fence import CancelOutcome, FenceState

    def sign(raw: bytes) -> str:
        return "sha256=" + hmac.digest(b"s3cret", raw, hashlib.sha256).hex()

    async def cancel(admission_id: str) -> OperatorCancelResult:
        return OperatorCancelResult(
            admission_id=admission_id,
            fence_state="cancel_requested",
            terminal=False,
            execution_stopped=True,
            termination_verified=False,
        )

    async def global_stop() -> OperatorGlobalStopResult:
        return OperatorGlobalStopResult(
            outcomes=(
                CancelOutcome(
                    admission_id="adm-1", state=FenceState.DISARMED_VERIFIED
                ),
            ),
            executions_stopped=1,
        )

    body = json.dumps({"admission_id": "adm-1"}).encode()
    status, payload = _operator_dispatch(
        "/cancel",
        body,
        secret="s3cret",
        signature=sign(body),
        cancel=cancel,
        global_stop=global_stop,
    )
    assert status is HTTPStatus.ACCEPTED
    assert payload["fence_state"] == "cancel_requested"
    assert payload["terminal"] is False
    assert payload["execution_stopped"] is True
    assert payload["termination_verified"] is False

    body = b"{}"
    status, payload = _operator_dispatch(
        "/global-stop",
        body,
        secret="s3cret",
        signature=sign(body),
        cancel=cancel,
        global_stop=global_stop,
    )
    assert status is HTTPStatus.OK
    assert payload["terminal"] is True
    assert payload["outcomes"] == [
        {
            "admission_id": "adm-1",
            "fence_state": "disarmed_verified",
            "terminal": True,
        }
    ]
    assert payload["executions_stopped"] == 1


def test_bicep_scheduled_reconcile_job_shape() -> None:
    """Issue #7: reconcile must not depend on the scale-to-zero receiver.

    Shape check only -- no bicep compiler on this machine; the owner
    deploy is the live validation.
    """
    from pathlib import Path

    bicep = (
        Path(__file__).resolve().parent.parent / "infra" / "main.bicep"
    ).read_text()
    assert "param reconcileCron string = '*/30 * * * *'" in bicep
    block = bicep.split("resource reconcileJob", 1)[1].split(
        "// Builder sandbox job", 1
    )[0]
    assert "triggerType: 'Schedule'" in block
    assert "cronExpression: reconcileCron" in block
    assert "value: 'reconcile'" in block
    assert "VARSITY_GITHUB_APP_PRIVATE_KEY" in block
    # Task identity, no webhook secret: reconcile never authenticates
    # deliveries, so it must not gain that credential.
    assert "taskIdentity.id" in block
    assert "webhook" not in block.lower()


def test_receiver_gate_wires_durable_flag_and_configured_knobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Merge of issues #4/#8/#13: the receiver gate must consult
    # the durable unresolved-request flag and the configured
    # stop/cutoff -- not an in-memory flag or the $190/deadline
    # defaults -- or it admits work the task gate would refuse
    # (and refuses work an operator deliberately un-capped).
    from datetime import UTC, datetime
    from decimal import Decimal

    import varsity.entrypoints as entrypoints
    from varsity.github import GitHubClient
    from varsity.store import AzureTableUnresolvedRequestStore

    monkeypatch.setattr(entrypoints, "_table_client", lambda _url: object())
    monkeypatch.setattr(
        GitHubClient, "from_env", classmethod(lambda cls, env: object())
    )
    env = _configured(RECEIVER_REQUIRED_ENV)
    env["VARSITY_BUDGET_USD"] = "80"
    env["VARSITY_CUTOFF_AT"] = "2027-01-01T00:00:00Z"
    services = entrypoints._build_services(env)
    gate = services.receiver._gate
    assert isinstance(gate._unresolved, AzureTableUnresolvedRequestStore)
    assert gate._total_stop == Decimal("80")
    assert gate._deadline == datetime(2027, 1, 1, tzinfo=UTC)


def test_repo_configs_rejects_key_without_owner() -> None:
    with pytest.raises(Exception, match="VARSITY_REPO_CONFIGS"):
        _repo_configs(
            {"VARSITY_REPO_CONFIGS": '{"other": {"sandbox_app": "ca-other"}}'}
        )


def test_repo_configs_rejects_trailing_hyphen_sandbox_app() -> None:
    with pytest.raises(Exception, match="VARSITY_REPO_CONFIGS"):
        _repo_configs(
            {
                "VARSITY_REPO_CONFIGS": (
                    '{"org/other": {"sandbox_app": "ca-rust-"}}'
                )
            }
        )
