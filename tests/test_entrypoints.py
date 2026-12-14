"""Entrypoints: fail loud unconfigured, never fake success."""

import pytest

from varsity.entrypoints import (
    RECEIVER_REQUIRED_ENV,
    TASK_REQUIRED_ENV,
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


def test_non_numeric_app_id_rejected_without_echoing_pem(
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _configured(RECEIVER_REQUIRED_ENV)
    env["VARSITY_GITHUB_APP_ID"] = "not-a-number"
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
