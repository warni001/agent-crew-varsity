"""Deployment names derive from BASE_NAME / RESOURCE_GROUP (issue #247).

Unset config preserves the live deployment's names exactly; a
non-default base points every script/workflow/default at that
deployment with no code edit.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from varsity.deployment import (
    base_name,
    deployment_name,
    resource_group,
    sandbox_app_name,
)
from varsity.entrypoints import _repo_configs
from varsity.pipeline import PipelineConfig

ROOT = Path(__file__).parents[1]


def test_defaults_preserve_live_names() -> None:
    assert base_name({}) == "varsity"
    assert resource_group({}) == "rg-agent-crew-varsity"
    assert sandbox_app_name({}) == "ca-varsity-sandbox-app"
    assert deployment_name("receiver", {}) == "ca-varsity-receiver"
    assert PipelineConfig.from_env({}).sandbox_app == "ca-varsity-sandbox-app"
    configs = _repo_configs({})
    assert (
        configs["warni001/agent-crew-varsity"].sandbox_app
        == "ca-varsity-sandbox-app"
    )


def test_non_default_base_derives_everywhere() -> None:
    env = {"BASE_NAME": "other", "RESOURCE_GROUP": "other-rg"}
    assert base_name(env) == "other"
    assert resource_group(env) == "other-rg"
    assert sandbox_app_name(env) == "ca-other-sandbox-app"
    assert PipelineConfig.from_env(env).sandbox_app == "ca-other-sandbox-app"
    configs = _repo_configs(env)
    assert configs["warni001/agent-crew-varsity"].sandbox_app == (
        "ca-other-sandbox-app"
    )


def test_sandbox_url_wins_over_base_name() -> None:
    env = {
        "BASE_NAME": "other",
        "VARSITY_SANDBOX_APP_URL": (
            "https://ca-live-sandbox-app.internal.example.test"
        ),
    }
    assert PipelineConfig.from_env(env).sandbox_app == "ca-live-sandbox-app"
    configs = _repo_configs(env)
    assert configs["warni001/agent-crew-varsity"].sandbox_app == (
        "ca-live-sandbox-app"
    )


def test_pipeline_config_default_reads_base_name_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BASE_NAME", raising=False)
    assert PipelineConfig().sandbox_app == "ca-varsity-sandbox-app"
    monkeypatch.setenv("BASE_NAME", "other")
    assert PipelineConfig().sandbox_app == "ca-other-sandbox-app"


def _script_names(script: str, env: dict[str, str]) -> dict[str, object]:
    code = (
        "import importlib.util, json, sys;"
        "spec = importlib.util.spec_from_file_location('m', sys.argv[1]);"
        "m = importlib.util.module_from_spec(spec);"
        "spec.loader.exec_module(m);"
        "print(json.dumps({k: getattr(m, k) for k in sys.argv[2:]}))"
    )
    keys = {
        "reconcile_apps.py": [
            "BASE_NAME", "DEFAULT_RESOURCE_GROUP", "TASK_JOB",
            "RECONCILE_JOB", "SANDBOX_JOB", "SMOKE_JOB", "RECEIVER",
        ],
        "rollback_watch.py": [
            "BASE_NAME", "DEFAULT_RESOURCE_GROUP", "DEFAULT_APP",
            "DEFAULT_JOB",
        ],
    }[script]
    clean = {
        k: v
        for k, v in os.environ.items()
        if k not in {"BASE_NAME", "RESOURCE_GROUP", "RG"}
    }
    result = subprocess.run(
        [sys.executable, "-c", code, str(ROOT / "scripts" / script), *keys],
        env={**clean, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, object] = json.loads(result.stdout)
    return parsed


@pytest.mark.parametrize(
    "script", ["reconcile_apps.py", "rollback_watch.py"]
)
def test_scripts_derive_names_from_env(script: str) -> None:
    defaults = _script_names(script, {})
    assert defaults["BASE_NAME"] == "varsity"
    assert defaults["DEFAULT_RESOURCE_GROUP"] == "rg-agent-crew-varsity"
    other = _script_names(
        script, {"BASE_NAME": "other", "RESOURCE_GROUP": "other-rg"}
    )
    assert other["BASE_NAME"] == "other"
    assert other["DEFAULT_RESOURCE_GROUP"] == "other-rg"
    for key, value in other.items():
        if key not in {"BASE_NAME", "DEFAULT_RESOURCE_GROUP"}:
            assert isinstance(value, str) and value.startswith("ca-other-"), (
                key,
                value,
            )
    # RG alone still works: workflows have always passed it.
    rg_only = _script_names(script, {"RG": "rg-only"})
    assert rg_only["DEFAULT_RESOURCE_GROUP"] == "rg-only"


def test_shell_and_workflows_derive_names() -> None:
    for rel in (
        "scripts/canary.sh",
        "scripts/queue-canary.sh",
        ".github/workflows/images.yml",
        ".github/workflows/reconcile-apps.yml",
    ):
        text = (ROOT / rel).read_text()
        assert "BASE_NAME" in text, rel
        # No executable literal app/job name (historical comments
        # stay as records); the resource-group literal survives
        # only as the designated default.
        executable = "\n".join(
            line
            for line in text.splitlines()
            if not line.lstrip().startswith("#")
        )
        assert "ca-varsity-" not in executable, rel
    images = (ROOT / ".github/workflows/images.yml").read_text()
    assert "vars.BASE_NAME || 'varsity'" in images
    assert "vars.RESOURCE_GROUP || 'rg-agent-crew-varsity'" in images
    assert '"ca-$BASE_NAME-receiver--$SUFFIX"' in images


def test_bicep_repo_configs_derive_from_base_name() -> None:
    bicep = (ROOT / "infra/main.bicep").read_text()
    assert "ca-varsity-" not in bicep
    # Derived default is a bicep object stringified (issue #242);
    # sandbox apps come from baseName vars, never literals.
    assert "sandbox_app: sandboxAppName" in bicep
    assert "sandbox_app: rustSandboxAppName" in bicep
    assert "value: effectiveRepoConfigs" in bicep
    assert "name: 'BASE_NAME'" in bicep
