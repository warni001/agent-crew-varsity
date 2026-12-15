"""scripts/canary.sh transform: containers section only, mode flipped.

Fixture shape copied from live `az containerapp job show -o yaml`
(Dec 15, 2026): properties.template.containers, then
initContainers/volumes siblings, then workloadProfileName outside
the template. The extracted override is what `job start --yaml`
accepts; full-job YAML is silently ignored and --env-vars replaces
the whole template env.
"""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "canary.sh"

JOB_YAML = """\
name: ca-varsity-smoke
properties:
  configuration:
    triggerType: Manual
  template:
    containers:
    - command:
      - python
      - -m
      - varsity.task
      env:
      - name: VARSITY_TASK_MODE
        value: smoke
      - name: VARSITY_SANDBOX_IMAGE
        value: ghcr.io/example/sandbox@sha256:abc
      image: ghcr.io/example/runtime:sha@sha256:def
      name: task
      resources:
        cpu: 0.5
        memory: 1Gi
    initContainers: null
    volumes: null
  workloadProfileName: Consumption
resourceGroup: rg-agent-crew-varsity
"""


def test_transform_extracts_containers_and_flips_mode(tmp_path: Path) -> None:
    src = tmp_path / "job.yaml"
    dst = tmp_path / "containers.yaml"
    src.write_text(JOB_YAML)
    subprocess.run(
        ["bash", str(SCRIPT), "--transform", str(src), str(dst)],
        check=True, capture_output=True, text=True,
    )
    out = dst.read_text()
    assert out.startswith("containers:\n")
    assert "value: canary" in out
    assert "value: smoke" not in out
    assert "VARSITY_SANDBOX_IMAGE" in out
    assert "initContainers: null" in out
    assert "volumes" not in out
    assert "workloadProfileName" not in out
    assert "triggerType" not in out
