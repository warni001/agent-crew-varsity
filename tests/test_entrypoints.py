"""Entrypoints: fail loud unconfigured, never fake success."""

import io


import pytest

from varsity.entrypoints import (
    RECEIVER_REQUIRED_ENV,
    TASK_REQUIRED_ENV,
    _MAX_WEBHOOK_BYTES,
    _read_webhook_body,
    _Services,
    receiver_main,
    sandbox_main,
    task_main,
)

_PEM = "-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n-----END RSA PRIVATE KEY-----\n"


def _configured(names: tuple[str, ...]) -> dict[str, str]:
    env = {name: "x" for name in names}
    env["VARSITY_GITHUB_APP_ID"] = "12345"
    env["VARSITY_GITHUB_INSTALLATION_ID"] = "67890"
    env["VARSITY_GITHUB_APP_PRIVATE_KEY"] = _PEM
    env["VARSITY_ISSUE_NUMBER"] = "7"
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


def test_sandbox_refuses_secret_env_and_missing_mailbox(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert sandbox_main({"GITHUB_TOKEN": "x"}) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err
    assert sandbox_main({"PATH": "/usr/bin"}) == 2
    assert "VARSITY_MAILBOX_REQUEST_URL" in capsys.readouterr().err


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
        receiver=None,  # type: ignore[arg-type]
        reconciler=None,  # type: ignore[arg-type]
        table_client=FakeTable(),
    )
    await services.close()
    assert revoked == [True]
    assert closed == [True]
