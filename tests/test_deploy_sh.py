"""deploy.sh PEM ensure: branching + PEM never in argv.

The function is extracted from infra/deploy.sh and run with a
stubbed `az` that records argv. That makes the security property
mechanical: the PEM sentinel must not appear in any recorded
argument, and the store must use --file with -o none.
"""

import os
import re
import subprocess
from pathlib import Path

_DEPLOY_SH = Path(__file__).parents[1] / "infra" / "deploy.sh"
_SENTINEL = "PEM-SENTINEL-DO-NOT-LOG"


def _extract_function(source: str, name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", source, re.MULTILINE | re.DOTALL)
    assert match is not None, f"{name} not found in deploy.sh"
    return match.group(0)


def test_ensure_github_app_pem_branches_and_never_puts_pem_in_argv(
    tmp_path: Path,
) -> None:
    source = _DEPLOY_SH.read_text()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    az = stub_bin / "az"
    az.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$AZ_LOG\"\n"
        'if [ "$1 $2 $3" = "keyvault secret show" ]; then\n'
        '  case "${AZ_SECRET_STATE:-missing}" in\n'
        "    exists) exit 0 ;;\n"
        "    error) echo OtherError >&2; exit 1 ;;\n"
        "    *) echo SecretNotFound >&2; exit 1 ;;\n"
        "  esac\n"
        "fi\n"
        "exit 0\n"
    )
    az.chmod(0o755)

    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -u\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "GITHUB_APP_PEM_SECRET_NAME=github-app-private-key\n"
        "ensure_deployer_vault_access() { :; }\n"
        + _extract_function(source, "vault_secret_exists")
        + _extract_function(source, "ensure_github_app_pem")
        + "ensure_github_app_pem test-vault\n"
        + "status=$?\n"
        + 'if [ -n "${VARSITY_GITHUB_APP_PEM_FILE:-}" ]; then\n'
        + "  echo PEM_FILE_STILL_SET\n"
        + "else\n"
        + "  echo PEM_FILE_UNSET\n"
        + "fi\n"
        + 'exit "$status"\n'
    )

    pem = tmp_path / "app.pem"
    pem.write_text(
        f"-----BEGIN RSA PRIVATE KEY-----\n{_SENTINEL}\n"
        "-----END RSA PRIVATE KEY-----\n"
    )
    malformed = tmp_path / "malformed.pem"
    malformed.write_text(_SENTINEL)

    def run_case(
        name: str, *, pem_file: Path | None, secret_state: str
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        log = tmp_path / f"{name}.az.log"
        env = dict(os.environ)
        env["STUB_BIN"] = str(stub_bin)
        env["AZ_LOG"] = str(log)
        env["AZ_SECRET_STATE"] = secret_state
        if pem_file is None:
            env.pop("VARSITY_GITHUB_APP_PEM_FILE", None)
        else:
            env["VARSITY_GITHUB_APP_PEM_FILE"] = str(pem_file)
        result = subprocess.run(
            ["bash", str(harness)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return result, log.read_text() if log.exists() else ""

    set_line = (
        "keyvault secret set --vault-name test-vault "
        "--name github-app-private-key "
        f"--file {pem} --encoding utf-8 -o none"
    )

    # Supplied file stores (also the rotation path over an existing
    # secret), is consumed, and the PEM value never enters argv.
    for name, state in (("supplied", "missing"), ("rotate", "exists")):
        result, log = run_case(name, pem_file=pem, secret_state=state)
        assert result.returncode == 0, result.stderr
        assert set_line in log.splitlines()
        assert "--value" not in log
        assert _SENTINEL not in log
        assert _SENTINEL not in result.stdout + result.stderr
        assert "PEM_FILE_UNSET" in result.stdout

    # No file: existing secret is reused, missing warns, a failed
    # read refuses to overwrite. None of them stores.
    result, log = run_case("existing", pem_file=None, secret_state="exists")
    assert result.returncode == 0, result.stderr
    assert "secret set" not in log

    result, log = run_case("missing", pem_file=None, secret_state="missing")
    assert result.returncode == 0, result.stderr
    assert "warning:" in result.stderr
    assert "secret set" not in log

    result, log = run_case("read-error", pem_file=None, secret_state="error")
    assert result.returncode == 1
    assert "refusing to overwrite" in result.stderr
    assert "secret set" not in log

    # Supplied but unusable file: fail before any store.
    for name, bad_file in (
        ("malformed", malformed),
        ("absent-file", tmp_path / "does-not-exist.pem"),
    ):
        result, log = run_case(name, pem_file=bad_file, secret_state="missing")
        assert result.returncode == 1
        assert "secret set" not in log
        assert _SENTINEL not in log


def test_validate_sandbox_image_digest_contract(tmp_path: Path) -> None:
    # Issue #5: deploy.sh must refuse the tag-form sandbox image
    # before any Azure side effect; unset (first bootstrap
    # placeholder) warns and passes.
    source = _DEPLOY_SH.read_text()
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -u\n"
        + _extract_function(source, "validate_sandbox_image")
        + "validate_sandbox_image\n"
    )

    def run_case(value: str | None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if value is None:
            env.pop("VARSITY_SANDBOX_IMAGE", None)
        else:
            env["VARSITY_SANDBOX_IMAGE"] = value
        return subprocess.run(
            ["bash", str(harness)], env=env, capture_output=True, text=True,
            check=False,
        )

    digest = "ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:" + "a" * 64
    assert run_case(digest).returncode == 0
    # Tag riding along with the digest is still a digest pin.
    assert run_case(digest.replace("@", ":abc123@")).returncode == 0
    unset = run_case(None)
    assert unset.returncode == 0
    assert "warning:" in unset.stderr
    for bad in (
        "ghcr.io/warni001/agent-crew-varsity-sandbox:" + "b" * 40,
        "ghcr.io/warni001/agent-crew-varsity-sandbox:latest",
        "ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:abc",
    ):
        result = run_case(bad)
        assert result.returncode == 1, bad
        assert "digest-pinned" in result.stderr


def test_sandbox_image_format_agrees_across_deploy_surfaces() -> None:
    # The workflow summary is the source of the deploy value; it
    # must emit the digest form deploy.sh and the validator accept,
    # and no surface may instruct the tag form again (issue #5).
    root = Path(__file__).parents[1]
    images = (root / ".github" / "workflows" / "images.yml").read_text()
    assert "steps.build.outputs.digest" in images
    assert '"$IMAGE@$DIGEST"' in images
    for rel in ("infra/deploy.sh", "docs/github-app-setup.md"):
        text = (root / rel).read_text()
        assert "agent-crew-varsity-sandbox@sha256:" in text, rel
        assert "agent-crew-varsity-sandbox:<" not in text, rel


def test_webhook_secret_never_in_argv_either_write(tmp_path: Path) -> None:
    # Issue #12: both webhook-secret writes (Key Vault store and
    # GitHub webhook registration) keep the value out of argv --
    # protected --file for az, JSON body on stdin for gh.
    source = _DEPLOY_SH.read_text()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    az = stub_bin / "az"
    az.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$AZ_LOG\"\n"
        'if [ "$1 $2 $3" = "keyvault secret show" ]; then\n'
        "  echo SecretNotFound >&2; exit 1\n"
        "fi\n"
        'if [ "$1 $2 $3" = "keyvault secret set" ]; then\n'
        '  while [ $# -gt 0 ]; do\n'
        '    if [ "$1" = "--file" ]; then cat "$2" >> "$AZ_FILE_LOG"; fi\n'
        "    shift\n"
        "  done\n"
        "fi\n"
        "exit 0\n"
    )
    az.chmod(0o755)
    openssl = stub_bin / "openssl"
    openssl.write_text(f"#!/usr/bin/env bash\nprintf '%s' '{_SENTINEL}'\n")
    openssl.chmod(0o755)
    gh = stub_bin / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$GH_LOG\"\n"
        'cat >> "$GH_STDIN_LOG"\n'
        "exit 0\n"
    )
    gh.chmod(0o755)

    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -eu\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "GITHUB_REPO=warni001/agent-crew-varsity\n"
        "WEBHOOK_SECRET_NAME=github-webhook-secret\n"
        "WEBHOOK_SECRET=\n"
        "ensure_deployer_vault_access() { :; }\n"
        + _extract_function(source, "vault_secret_exists")
        + _extract_function(source, "ensure_webhook_secret")
        + _extract_function(source, "upsert_webhook")
        + "ensure_webhook_secret test-vault\n"
        + "upsert_webhook '' https://receiver.example/\n"
        + "upsert_webhook 42 https://receiver.example/\n"
    )
    env = dict(os.environ)
    env.update(
        STUB_BIN=str(stub_bin),
        AZ_LOG=str(tmp_path / "az.log"),
        AZ_FILE_LOG=str(tmp_path / "az-file.log"),
        GH_LOG=str(tmp_path / "gh.log"),
        GH_STDIN_LOG=str(tmp_path / "gh-stdin.log"),
    )
    result = subprocess.run(
        ["bash", str(harness)], env=env, capture_output=True, text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    az_log = (tmp_path / "az.log").read_text()
    gh_log = (tmp_path / "gh.log").read_text()
    # Sentinel delivered via file/stdin, never argv or output.
    assert _SENTINEL not in az_log
    assert _SENTINEL not in gh_log
    assert _SENTINEL not in result.stdout + result.stderr
    assert "--value" not in az_log
    assert "--file" in az_log and "-o none" in az_log
    assert (tmp_path / "az-file.log").read_text() == _SENTINEL
    assert gh_log.count("--input -") == 2
    assert "repos/warni001/agent-crew-varsity/hooks --method POST" in gh_log
    assert "repos/warni001/agent-crew-varsity/hooks/42 --method PATCH" in gh_log
    stdin = (tmp_path / "gh-stdin.log").read_text()
    assert stdin.count(_SENTINEL) == 2
    assert '"events": ["issues"]' in stdin
