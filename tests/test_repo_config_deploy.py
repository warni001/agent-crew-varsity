"""Repo allowlist is deploy config end to end (issue #242).

.env -> deploy.sh allowlist/export -> main.bicepparam ->
main.bicep repoConfigs param -> VARSITY_REPO_CONFIGS env.
Defaults preserve the three onboarded repos exactly; unset
keeps today's Varsity-only code fallback with the sandbox app
derived from the configured URL / BASE_NAME shape.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

from varsity.deployment import sandbox_app_name
from varsity.entrypoints import ConfigurationError, _repo_configs
from varsity.models import RepoConfig
from varsity.pipeline import PipelineConfig

_ROOT = Path(__file__).parents[1]

_EXPECTED = {
    "warni001/agent-crew-varsity": RepoConfig(
        sandbox_app="ca-varsity-sandbox-app"
    ),
    "warni001/crowsglass": RepoConfig(
        test_command=("uv", "run", "--with", "pytest", "pytest", "-q"),
        sandbox_app="ca-varsity-sandbox-app",
    ),
    "warni001/drone-swarm": RepoConfig(
        test_command=(
            "sh",
            "-c",
            "cargo check --message-format=short && "
            "cargo clippy --all-targets -- -D warnings && cargo test",
        ),
        sandbox_app="ca-varsity-sandbox-rust-app",
    ),
}


def _env_example_repo_configs() -> str:
    for line in (_ROOT / ".env.example").read_text().splitlines():
        if line.startswith("VARSITY_REPO_CONFIGS="):
            return line.split("=", 1)[1]
    raise AssertionError("VARSITY_REPO_CONFIGS missing from .env.example")


def test_env_example_documents_current_three_repos() -> None:
    raw = _env_example_repo_configs()
    assert _repo_configs({"VARSITY_REPO_CONFIGS": raw}) == _EXPECTED


def test_dotenv_shaped_config_reaches_bicep_param(tmp_path: Path) -> None:
    deploy = (_ROOT / "infra" / "deploy.sh").read_text()
    # Allowlisted for .env parsing and blank-unset before the
    # bicepparam default applies.
    assert "|VARSITY_REPO_CONFIGS)" in deploy
    assert " VARSITY_REPO_CONFIGS " in deploy
    param = (_ROOT / "infra" / "main.bicepparam").read_text()
    assert (
        "param repoConfigs = "
        "readEnvironmentVariable('VARSITY_REPO_CONFIGS', '')" in param
    )
    bicep = (_ROOT / "infra" / "main.bicep").read_text()
    assert "param repoConfigs string = ''" in bicep
    assert "value: effectiveRepoConfigs" in bicep
    # No allowlist JSON baked as the bicep default; the fallback
    # derives sandbox apps from baseName.
    assert '"sandbox_app":"ca-varsity' not in bicep
    assert "sandbox_app: sandboxAppName" in bicep
    assert "sandbox_app: rustSandboxAppName" in bicep

    # The .env loader exports the JSON untouched for bicepparam.
    raw = _env_example_repo_configs()
    (tmp_path / ".env").write_text(f"VARSITY_REPO_CONFIGS={raw}\n")
    match = re.search(
        r"^load_dotenv\(\) \{\n.*?^\}\n", deploy, re.MULTILINE | re.DOTALL
    )
    assert match is not None
    env = dict(os.environ)
    env.pop("VARSITY_REPO_CONFIGS", None)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail\nREPO_ROOT="$1"\n'
            + match.group(0)
            + "load_dotenv\nprintenv VARSITY_REPO_CONFIGS\n",
            "test",
            str(tmp_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == raw


def test_unset_or_blank_keeps_varsity_only_default() -> None:
    for env in ({}, {"VARSITY_REPO_CONFIGS": ""}, {"VARSITY_REPO_CONFIGS": "  "}):
        configs = _repo_configs(env)
        assert configs == {
            "warni001/agent-crew-varsity": _EXPECTED[
                "warni001/agent-crew-varsity"
            ]
        }


def test_default_sandbox_derives_from_url_or_base_name() -> None:
    from_url = _repo_configs(
        {"VARSITY_SANDBOX_APP_URL": "https://ca-other-sandbox-app.internal.example"}
    )
    assert (
        from_url["warni001/agent-crew-varsity"].sandbox_app
        == "ca-other-sandbox-app"
    )
    from_base = _repo_configs({"BASE_NAME": "other"})
    assert (
        from_base["warni001/agent-crew-varsity"].sandbox_app
        == "ca-other-sandbox-app"
    )
    assert sandbox_app_name({}) == "ca-varsity-sandbox-app"


def test_malformed_config_still_fails_loud() -> None:
    with pytest.raises(ConfigurationError, match="VARSITY_REPO_CONFIGS"):
        _repo_configs({"VARSITY_REPO_CONFIGS": "{not json"})


def test_pipeline_defaults_derive_from_repo_config() -> None:
    config = PipelineConfig()
    assert config.test_command == _EXPECTED[
        "warni001/agent-crew-varsity"
    ].test_command
    assert config.sandbox_app == "ca-varsity-sandbox-app"
    assert PipelineConfig.from_env({}).test_command == config.test_command
    assert PipelineConfig.from_env(
        {"VARSITY_TEST_COMMAND": "pytest -q tests/custom"}
    ).test_command == ("pytest", "-q", "tests/custom")
