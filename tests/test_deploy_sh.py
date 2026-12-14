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
