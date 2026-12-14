"""Entrypoint shells: fail loud unconfigured, never fake success."""

from collections.abc import Mapping

import pytest

from varsity.entrypoints import (
    RECEIVER_REQUIRED_ENV,
    TASK_REQUIRED_ENV,
    receiver_main,
    sandbox_main,
    task_main,
)
from varsity.github import GitHubAppConfig, GitHubConfigError

_PEM = "-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n-----END RSA PRIVATE KEY-----\n"


def _configured(names: tuple[str, ...]) -> dict[str, str]:
    env = {name: "x" for name in names}
    env["VARSITY_GITHUB_APP_ID"] = "12345"
    env["VARSITY_GITHUB_INSTALLATION_ID"] = "67890"
    env["VARSITY_GITHUB_APP_PRIVATE_KEY"] = _PEM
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


def test_configured_stub_still_refuses(capsys: pytest.CaptureFixture[str]) -> None:
    # Configuration present is not implementation present: the
    # shell must not exit 0 or look alive before wave 2.
    assert receiver_main(_configured(RECEIVER_REQUIRED_ENV)) == 2
    assert task_main(_configured(TASK_REQUIRED_ENV)) == 2
    assert "not implemented" in capsys.readouterr().err


def test_github_identity_validation_delegates_without_echoing_pem(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # varsity.github owns identity validation (positive numeric IDs,
    # PEM shape); the entrypoint only turns its refusal into exit 2.
    def reject(values: Mapping[str, str]) -> None:
        raise GitHubConfigError(
            "VARSITY_GITHUB_APP_ID must be a positive numeric ID"
        )

    monkeypatch.setattr(GitHubAppConfig, "from_env", reject)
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


def test_sandbox_refuses_secret_env_and_stub(capsys: pytest.CaptureFixture[str]) -> None:
    assert sandbox_main({"GITHUB_TOKEN": "x"}) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err
    assert sandbox_main({"PATH": "/usr/bin"}) == 2
    assert "not implemented" in capsys.readouterr().err
