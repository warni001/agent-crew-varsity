"""deploy.sh PEM ensure: branching + PEM never in argv.

The function is extracted from infra/deploy.sh and run with a
stubbed `az` that records argv. That makes the security property
mechanical: the PEM sentinel must not appear in any recorded
argument, and the store must use --file with -o none.
"""

import os
import re
import subprocess
import time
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


def test_ensure_image_digests_auto_populates_and_respects_pins(
    tmp_path: Path,
) -> None:
    # Owner: deploy.sh auto-populates image digests. Unset or
    # tag-form values fill from the latest successful main
    # images.yml run (stubbed gh) -- a failed run's images are
    # never auto-populated, even when publish succeeded and
    # only the deploy job failed (Dec 29, 2026, run
    # 52657237710); explicit digest pins are respected
    # untouched; absence fails loud.
    source = _DEPLOY_SH.read_text()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    runtime = (
        "ghcr.io/warni001/agent-crew-varsity:abc123@sha256:" + "a" * 64
    )
    sandbox = (
        "ghcr.io/warni001/agent-crew-varsity-sandbox:abc123@sha256:"
        + "b" * 64
    )
    gh = stub_bin / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$GH_LOG\"\n"
        'case "${GH_STATE:-ok}" in\n'
        "  no-run) [ \"$1 $2\" = \"run list\" ] && exit 0; exit 1 ;;\n"
        "  publish-failed-first)\n"
        '    if [ "$1 $2" = "run list" ]; then printf "1111\\n4242\\n"; exit 0; fi\n'
        '    case "$*" in *headSha*) echo abc123;; *--json*) [ "$3" = 1111 ] && echo "failure,success,success" || echo "success,success,success";;\n'
        f"      *) echo 'built {runtime} and {sandbox} done';; esac; exit 0 ;;\n"
        "  no-digests)\n"
        '    if [ "$1 $2" = "run list" ]; then echo 4242;'
        '    elif [ "$5" = "headSha" ]; then echo abc123;'
        '    elif [ "$4" = "--json" ]; then echo "success,success,success";'
        " else echo 'no images here'; fi; exit 0 ;;\n"
        "esac\n"
        'if [ "$1 $2" = "run list" ]; then echo 4242; exit 0; fi\n'
        'case "$*" in *headSha*) echo abc123;; *--json*) echo "success,success,success";;\n'
        f"  *) echo 'built {runtime} and {sandbox} done';; esac\n"
    )
    gh.chmod(0o755)
    # Registry resolver stub: python3 - <repo> <tag> prints the
    # digest-pinned ref; no-digests state fails resolution.
    py = stub_bin / "python3"
    py.write_text(
        "#!/usr/bin/env bash\n"
        'cat >/dev/null\n'
        '[ "${GH_STATE:-ok}" = "no-digests" ] && exit 1\n'
        'case "$2" in *sandbox*) echo "ghcr.io/$2:$3@sha256:' + "b"*64 + '";;'
        ' *) echo "ghcr.io/$2:$3@sha256:' + "a"*64 + '";; esac\n'
    )
    py.chmod(0o755)

    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -u\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "GITHUB_REPO=warni001/agent-crew-varsity\n"
        + _extract_function(source, "_resolve_ghcr_digest")
        + _extract_function(source, "ensure_image_digests")
        + "ensure_image_digests; status=$?\n"
        + 'echo "RUNTIME=${VARSITY_IMAGE:-}"\n'
        + 'echo "SANDBOX=${VARSITY_SANDBOX_IMAGE:-}"\n'
        + 'echo "RUST=${RUST_SANDBOX_IMAGE:-}"\n'
        + 'exit "$status"\n'
    )

    def run_case(
        name: str,
        *,
        runtime_value: str | None,
        sandbox_value: str | None,
        gh_state: str = "ok",
        with_gh: bool = True,
        rust_deploy: bool = False,
        rust_value: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        log = tmp_path / f"{name}.gh.log"
        env = dict(os.environ)
        env["STUB_BIN"] = str(stub_bin) if with_gh else str(tmp_path)
        env["GH_LOG"] = str(log)
        env["GH_STATE"] = gh_state
        env["DEPLOY_RUST_SANDBOX"] = "true" if rust_deploy else "false"
        for key, value in (
            ("VARSITY_IMAGE", runtime_value),
            ("VARSITY_SANDBOX_IMAGE", sandbox_value),
            ("RUST_SANDBOX_IMAGE", rust_value),
        ):
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        if not with_gh:
            # PATH with coreutils but no gh (real gh may live in
            # /usr/bin on the test machine).
            bare = tmp_path / "bare-bin"
            bare.mkdir(exist_ok=True)
            for tool in ("grep", "sort"):
                link = bare / tool
                if not link.exists():
                    link.symlink_to(f"/usr/bin/{tool}")
            env["PATH"] = str(bare)
            env["STUB_BIN"] = str(bare)
        result = subprocess.run(
            ["/bin/bash", str(harness)], env=env, capture_output=True,
            text=True, check=False,
        )
        return result, log.read_text() if log.exists() else ""

    # Both unset: both auto-populated from the registry.
    result, log = run_case("unset", runtime_value=None, sandbox_value=None)
    assert result.returncode == 0, result.stderr
    assert f"RUNTIME={runtime}" in result.stdout
    assert f"SANDBOX={sandbox}" in result.stdout
    assert "run list" in log and "--workflow images.yml" in log
    assert "--branch main" in log and "--status success" in log
    assert "run view 4242" in log

    # Newest run published but a publish job failed: skipped for
    # the next run whose publish jobs both succeeded.
    result, log = run_case(
        "publish-failed-first", runtime_value=None, sandbox_value=None,
        gh_state="publish-failed-first",
    )
    assert result.returncode == 0, result.stderr
    assert f"RUNTIME={runtime}" in result.stdout
    assert "run view 4242" in log and "run view 1111 --repo" in log

    # Tag-form (the old hand-copied values) replaced, not refused.
    result, _ = run_case(
        "tag-form",
        runtime_value="ghcr.io/warni001/agent-crew-varsity:" + "c" * 40,
        sandbox_value=(
            "ghcr.io/warni001/agent-crew-varsity-sandbox:" + "c" * 40
        ),
    )
    assert result.returncode == 0, result.stderr
    assert f"RUNTIME={runtime}" in result.stdout
    assert f"SANDBOX={sandbox}" in result.stdout

    # Explicit digest pins respected; gh never called.
    pinned_runtime = "ghcr.io/warni001/agent-crew-varsity@sha256:" + "d" * 64
    pinned_sandbox = (
        "ghcr.io/warni001/agent-crew-varsity-sandbox@sha256:" + "e" * 64
    )
    result, log = run_case(
        "pinned", runtime_value=pinned_runtime,
        sandbox_value=pinned_sandbox,
    )
    assert result.returncode == 0, result.stderr
    assert f"RUNTIME={pinned_runtime}" in result.stdout
    assert f"SANDBOX={pinned_sandbox}" in result.stdout
    assert log == ""

    # One pinned, one unset: only the unset one fills.
    result, _ = run_case(
        "mixed", runtime_value=pinned_runtime, sandbox_value=None
    )
    assert result.returncode == 0, result.stderr
    assert f"RUNTIME={pinned_runtime}" in result.stdout
    assert f"SANDBOX={sandbox}" in result.stdout

    # Rust on, image unset: sandbox-rust digest auto-fetched
    # same mechanism, even with the other two pinned.
    rust = (
        "ghcr.io/warni001/agent-crew-varsity-sandbox-rust:abc123"
        "@sha256:" + "b" * 64
    )
    result, _ = run_case(
        "rust-auto", runtime_value=pinned_runtime,
        sandbox_value=pinned_sandbox, rust_deploy=True,
    )
    assert result.returncode == 0, result.stderr
    assert f"RUST={rust}" in result.stdout

    # Rust on, digest-pinned override: respected, gh never called.
    pinned_rust = (
        "ghcr.io/warni001/agent-crew-varsity-sandbox-rust@sha256:"
        + "f" * 64
    )
    result, log = run_case(
        "rust-pinned", runtime_value=pinned_runtime,
        sandbox_value=pinned_sandbox, rust_deploy=True,
        rust_value=pinned_rust,
    )
    assert result.returncode == 0, result.stderr
    assert f"RUST={pinned_rust}" in result.stdout
    assert log == ""

    # Rust on, fetch fails: fail loud naming the override.
    result, _ = run_case(
        "rust-no-digests", runtime_value=pinned_runtime,
        sandbox_value=pinned_sandbox, rust_deploy=True,
        gh_state="no-digests",
    )
    assert result.returncode == 1
    assert "RUST_SANDBOX_IMAGE" in result.stderr

    # Fail loud: no run, registry unresolvable, no gh at all.
    for name, kwargs in (
        ("no-run", {"gh_state": "no-run"}),
        ("no-digests", {"gh_state": "no-digests"}),
        ("no-gh", {"with_gh": False}),
    ):
        result, _ = run_case(
            name, runtime_value=None, sandbox_value=None,**kwargs
        )
        assert result.returncode == 1, name
        assert "error:" in result.stderr, name


def test_sandbox_image_format_agrees_across_deploy_surfaces() -> None:
    # deploy.sh auto-populates digest pins from images.yml; no
    # surface may instruct hand-copying or the tag form (issue #5).
    root = Path(__file__).parents[1]
    images = (root / ".github" / "workflows" / "images.yml").read_text()
    assert "steps.build.outputs.digest" in images
    assert '"$IMAGE@$DIGEST"' in images
    deploy = (root / "infra/deploy.sh").read_text()
    assert "ensure_image_digests" in deploy
    assert "agent-crew-varsity-sandbox:<" not in deploy
    docs = (root / "docs/github-app-setup.md").read_text()
    assert "auto-populates" in docs
    assert "agent-crew-varsity-sandbox:<" not in docs
    assert "ready to copy" not in docs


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


def test_pull_checkout_reexecs_once_when_head_moves(tmp_path: Path) -> None:
    # Dec 15 bootstrap: deploy.sh pulled itself mid-run and bash
    # skipped the SP/secret block. HEAD moving across the pull
    # must re-exec the pulled script exactly once (guard env).
    source = _DEPLOY_SH.read_text()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    git = stub_bin / "git"
    git.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in *rev-parse*)\n'
        '  n=$(cat "$COUNT" 2>/dev/null || echo 0); n=$((n+1));'
        ' echo "$n" > "$COUNT"\n'
        '  [ "$n" -eq 1 ] && echo aaaa || echo bbbb ;;\n'
        "esac\n"
    )
    git.chmod(0o755)
    repo = tmp_path / "repo"
    (repo / "infra").mkdir(parents=True)
    marker = tmp_path / "marker"
    script = repo / "infra" / "deploy.sh"
    script.write_text(
        "set -u\n"
        f'echo run >> "{marker}"\n'
        f'REPO_ROOT="{repo}"\n'
        + _extract_function(source, "pull_checkout")
        + 'pull_checkout "$@"\n'
        + 'echo "done guard=${VARSITY_DEPLOY_REEXEC:-}"\n'
    )
    env = dict(os.environ)
    env["PATH"] = f"{stub_bin}:{env['PATH']}"
    env["COUNT"] = str(tmp_path / "count")
    env.pop("VARSITY_DEPLOY_REEXEC", None)
    result = subprocess.run(
        ["/bin/bash", str(script)], env=env, capture_output=True,
        text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert marker.read_text().splitlines() == ["run", "run"]
    assert "re-execing pulled deploy.sh" in result.stderr
    assert "done guard=1" in result.stdout

def test_image_digests_resolve_from_registry_not_run_log(
    tmp_path: Path,
) -> None:
    # Dec 15 run 49714526517: publish jobs done, deploy job still
    # running, gh run view --log refused until run completion --
    # log scraping failed the deploy. Digests resolve from GHCR
    # by tag=head SHA; the run log is never read.
    source = _DEPLOY_SH.read_text()
    assert not re.search(r"run view[^\n]*--log", _extract_function(source, "ensure_image_digests"))
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    head = "b" * 40
    digest = "c" * 64
    gh = stub_bin / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$GH_LOG"\n'
        'case "$*" in\n'
        '  *"run list"*) echo 123 ;;\n'
        '  *"--json jobs"*) echo "success,success" ;;\n'
        f'  *"--json headSha"*) echo {head} ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    py = stub_bin / "python3"
    py.write_text(
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        f'echo "ghcr.io/$2:$3@sha256:{digest}"\n'
    )
    py.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -eu\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "GITHUB_REPO=warni001/agent-crew-varsity\n"
        + _extract_function(source, "_resolve_ghcr_digest")
        + _extract_function(source, "ensure_image_digests")
        + "ensure_image_digests\n"
        + 'echo "RUNTIME=$VARSITY_IMAGE"\n'
        + 'echo "SANDBOX=$VARSITY_SANDBOX_IMAGE"\n'
    )
    env = dict(os.environ)
    log = tmp_path / "gh.log"
    env.update(STUB_BIN=str(stub_bin), GH_LOG=str(log))
    env.pop("VARSITY_IMAGE", None)
    env.pop("VARSITY_SANDBOX_IMAGE", None)
    env.pop("DEPLOY_RUST_SANDBOX", None)
    env.pop("RUST_SANDBOX_IMAGE", None)
    result = subprocess.run(
        ["bash", str(harness)], env=env, capture_output=True, text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"agent-crew-varsity:{head}@sha256:{digest}" in result.stdout
    assert f"agent-crew-varsity-sandbox:{head}@sha256:{digest}" in result.stdout
    assert "--log" not in log.read_text()


def test_ensure_session_signing_generates_and_never_prints_private(
    tmp_path: Path,
) -> None:
    # Dec 15: openssl genpkey ED25519 died silently pre-bicep.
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
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -eu\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "SESSION_SIGNING_SECRET_NAME=session-signing-key\n"
        "ensure_deployer_vault_access() { :; }\n"
        + _extract_function(source, "vault_secret_exists")
        + _extract_function(source, "ensure_session_signing")
        + "ensure_session_signing test-vault\n"
        + 'printf "PUBLIC=%s\\n" "$VARSITY_SESSION_PUBLIC_KEY"\n'
    )
    env = dict(os.environ)
    env.update(
        STUB_BIN=str(stub_bin),
        AZ_LOG=str(tmp_path / "az.log"),
        AZ_FILE_LOG=str(tmp_path / "az-file.log"),
    )
    result = subprocess.run(
        ["bash", str(harness)], env=env, capture_output=True, text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "BEGIN PUBLIC KEY" in result.stdout
    assert "PRIVATE KEY" not in result.stdout + result.stderr
    assert "PRIVATE KEY" in (tmp_path / "az-file.log").read_text()
    assert "--file" in (tmp_path / "az.log").read_text()


def test_queue_reader_role_guid_and_deploy_verification() -> None:
    # Dec 29 2026 trim: task identity keeps only Queue Data
    # Contributor, which covers read/process/send; the narrower
    # Sender/Processor/Reader grants were redundant overlap.
    bicep = (_DEPLOY_SH.parent / "main.bicep").read_text()
    assert "974c5e8b-45b9-4653-ba55-5f855dd0fb88" in bicep
    assert "19e7f393-937e-4f77-808e-94535e297925" not in bicep
    assert "8a0f0c08-91a1-4084-bc3d-661d67233fed" not in bicep
    deploy = (_DEPLOY_SH.parent / "deploy.sh").read_text()
    assert "deploy verification failed" in deploy
    assert "Deploy verified" in deploy
    assert "Cutover verified" not in deploy
    # Dec 29, 2026 cheap wins: bicep grants the deploy SP
    # Storage Table Data Contributor on the spend table, so
    # deploy.sh must not also grant the redundant Reader role.
    assert "Storage Table Data Reader" not in deploy
    assert "tableContributorRoleId" in bicep


def test_github_app_id_defaults_not_wiped_by_unexported_env() -> None:
    # Dec 15 2026 cutover: deploy without the env exported wiped
    # both IDs to empty; canary refused. Defaults are this repo's
    # App/installation (not secrets), copied from record.
    param = (_DEPLOY_SH.parent / "main.bicepparam").read_text()
    assert "readEnvironmentVariable('VARSITY_GITHUB_APP_ID', '6222842')" in param
    assert (
        "readEnvironmentVariable('VARSITY_GITHUB_INSTALLATION_ID', '193013079')"
        in param
    )
    deploy = (_DEPLOY_SH.parent / "deploy.sh").read_text()
    assert "GitHub App IDs not both positive" in deploy


def test_dotenv_example_and_loader_audit() -> None:
    root = _DEPLOY_SH.parent.parent
    example = (root / ".env.example").read_text()
    for key in ("VARSITY_TASK_TRANSPORT=queue",
                "VARSITY_GITHUB_APP_ID=6222842", "VARSITY_BUDGET_USD=190",
                # Model default lives in varsity/agents.py (#241);
                # the example shows the override, unset = default.
                "# VARSITY_ROLE_MODEL=",
                "VARSITY_ROLE_CAPACITY=2000"):
        assert key in example.splitlines()
    assert "SECRET=" not in example and "PRIVATE" not in example.split("NEVER")[0]
    assert ".env\n" in (root / ".gitignore").read_text()
    deploy = _DEPLOY_SH.read_text()
    assert "load_dotenv" in deploy and "not allowlisted" in deploy
    param = (_DEPLOY_SH.parent / "main.bicepparam").read_text()
    assert "'VARSITY_TASK_TRANSPORT', 'queue'" in param


def test_deploy_resolves_registry_identity() -> None:
    deploy = _DEPLOY_SH.read_text()
    # Registry lives in storage (#236): no repo registry file,
    # discovery writes storage, bootstrap defers the write.
    assert "model_prices.json" not in deploy
    assert "--table-url" in deploy
    assert "write-registry" in deploy
    assert "Storage Table Data Contributor" in deploy
    # Selection resolution (with registry discovery for unknown
    # models, #232) runs before any Azure write.
    assert "resolve-deployments" in deploy
    assert deploy.index("resolve-deployments") < deploy.index(
        "az group create"
    )
    assert "VARSITY_ROLE_MODEL" in deploy
    assert "VARSITY_ROLE_CAPACITY" in deploy


def test_role_deploy_values_from_dotenv(tmp_path: Path) -> None:
    param = (_DEPLOY_SH.parent / "main.bicepparam").read_text()
    # Empty falls through to the bicep var fallback, pinned to
    # ROLE_DEFAULT_MODEL in varsity/agents.py (issue #241).
    assert "param roleModel = readEnvironmentVariable('VARSITY_ROLE_MODEL', '')" in param
    assert "param plannerModel = readEnvironmentVariable('VARSITY_PLANNER_MODEL', '')" in param
    (tmp_path / ".env").write_text("VARSITY_ROLE_MODEL=deepseek-v4.1-flash-1017\nVARSITY_ROLE_CAPACITY=20\n")
    env = dict(os.environ)
    env.pop("VARSITY_ROLE_MODEL", None)
    env.pop("VARSITY_ROLE_CAPACITY", None)
    result = subprocess.run(
        [
            "bash", "-c",
            'set -euo pipefail\nREPO_ROOT="$1"\n'
            + _extract_function(_DEPLOY_SH.read_text(), "load_dotenv")
            + "load_dotenv\nprintenv VARSITY_ROLE_MODEL VARSITY_ROLE_CAPACITY\n",
            "test", str(tmp_path),
        ],
        env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-2:] == ["deepseek-v4.1-flash-1017", "20"]


def test_operator_foundry_review_grant() -> None:
    # John Dec 16 2026: assistant SP gets Cognitive Services User
    # scoped to the Foundry account only, for operator reviews.
    # Principal ID script-copied live from az ad sp show.
    bicep = (_DEPLOY_SH.parent / "main.bicep").read_text()
    assert "resource operatorFoundryAccess" in bicep
    assert "scope: foundry" in bicep
    assert "principalId: operatorPrincipalId" in bicep
    param = (_DEPLOY_SH.parent / "main.bicepparam").read_text()
    assert "VARSITY_OPERATOR_PRINCIPAL_ID', ''" in param  # no config in code (Dec 29)
    root = _DEPLOY_SH.parent.parent
    assert "VARSITY_OPERATOR_PRINCIPAL_ID=\n" in (root / ".env.example").read_text()
    assert "VARSITY_OPERATOR_PRINCIPAL_ID" in _DEPLOY_SH.read_text()


def test_drone_swarm_repo_config_and_webhook() -> None:
    # Issue #242: allowlist is deploy config; the bicep default
    # derives sandbox apps from baseName, and deploy.sh derives
    # its webhook repo list from VARSITY_REPO_CONFIGS.
    bicep = (_DEPLOY_SH.parent / "main.bicep").read_text()
    assert "'warni001/drone-swarm'" in bicep
    assert "sandbox_app: rustSandboxAppName" in bicep
    assert '"sandbox_app":"ca-varsity-sandbox-rust-app"' not in bicep
    assert "var rustSandboxAppName = 'ca-${baseName}-sandbox-rust-app'" in bicep
    assert "cargo clippy --all-targets" in bicep
    deploy = _DEPLOY_SH.read_text()
    assert "for GITHUB_REPO in $WEBHOOK_REPOS; do" in deploy
    assert "warni001/drone-swarm; do" not in deploy


def test_sandbox_language_selection() -> None:
    deploy = _DEPLOY_SH.read_text()
    assert "VARSITY_SANDBOXES|RUST_SANDBOX_IMAGE|" in deploy
    assert '"deployPythonSandbox=$DEPLOY_PYTHON_SANDBOX"' in deploy
    assert '"deployRustSandbox=$DEPLOY_RUST_SANDBOX"' in deploy
    # Unset image auto-fetches; no hand-copied digest required.
    assert "warni001/agent-crew-varsity-sandbox-rust" in deploy
    assert "DEPLOY_RUST_SANDBOX=true needs" not in deploy


def test_log_level_and_reconcile_cron_wiring(tmp_path: Path) -> None:
    # Issue #248: log level + reconcile cron are reachable deploy
    # config; defaults preserve current live values exactly and
    # the cron interval (owner spend number) is wiring only.
    root = _DEPLOY_SH.parent.parent
    deploy = _DEPLOY_SH.read_text()
    for key in ("VARSITY_LOG_LEVEL", "VARSITY_LOG_LEVEL_SDK",
                "VARSITY_RECONCILE_CRON"):
        # .env allowlist and the unset-empty list both carry it,
        # so a blank export cannot override the bicepparam default.
        assert deploy.count(key) >= 2, key
    param = (_DEPLOY_SH.parent / "main.bicepparam").read_text()
    assert "param logLevel = readEnvironmentVariable('VARSITY_LOG_LEVEL', 'INFO')" in param
    assert "param logLevelSdk = readEnvironmentVariable('VARSITY_LOG_LEVEL_SDK', 'WARNING')" in param
    assert "param reconcileCron = readEnvironmentVariable('VARSITY_RECONCILE_CRON', '*/30 * * * *')" in param
    bicep = (_DEPLOY_SH.parent / "main.bicep").read_text()
    assert "param logLevel string = 'INFO'" in bicep
    assert "param logLevelSdk string = 'WARNING'" in bicep
    assert "param reconcileCron string = '*/30 * * * *'" in bicep
    # Every workload env: sharedEnv (receiver/task/reconcile/
    # smoke/queue app) plus both sandbox apps.
    assert bicep.count("name: 'VARSITY_LOG_LEVEL', value: logLevel") == 3
    assert bicep.count("name: 'VARSITY_LOG_LEVEL_SDK', value: logLevelSdk") == 3
    example = (root / ".env.example").read_text().splitlines()
    for line in ("VARSITY_LOG_LEVEL=INFO", "VARSITY_LOG_LEVEL_SDK=WARNING",
                 "VARSITY_RECONCILE_CRON=*/30 * * * *"):
        assert line in example
    # The cron value carries spaces and stars: prove the .env
    # parser round-trips it (and the levels) into the environment
    # bicepparam reads.
    (tmp_path / ".env").write_text(
        "VARSITY_LOG_LEVEL=DEBUG\n"
        "VARSITY_LOG_LEVEL_SDK=ERROR\n"
        "VARSITY_RECONCILE_CRON=*/30 * * * *\n"
    )
    env = dict(os.environ)
    for key in ("VARSITY_LOG_LEVEL", "VARSITY_LOG_LEVEL_SDK",
                "VARSITY_RECONCILE_CRON"):
        env.pop(key, None)
    result = subprocess.run(
        [
            "bash", "-c",
            'set -euo pipefail\nREPO_ROOT="$1"\n'
            + _extract_function(deploy, "load_dotenv")
            + "load_dotenv\n"
            + "printenv VARSITY_LOG_LEVEL VARSITY_LOG_LEVEL_SDK "
            + "VARSITY_RECONCILE_CRON\n",
            "test", str(tmp_path),
        ],
        env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-3:] == [
        "DEBUG", "ERROR", "*/30 * * * *",
    ]


def _lease_stub(tmp_path: Path, stub_bin: Path) -> Path:
    # LEASE_BIN stub: records acquire/release calls and answers
    # from LEASE_STATE -- live-foreign defers (names the owner and
    # expiry, nonzero), expired takes over (notes the previous
    # owner), free proceeds.
    stub = stub_bin / "lease-stub.sh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$1" >> "$LEASE_LOG"\n'
        'if [ "$1" = renew ] && [ "${LEASE_RENEW_STATE:-ok}" = fail ]; then\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$1" = acquire ]; then\n'
        '  case "${LEASE_STATE:-free}" in\n'
        "    live-foreign)\n"
        "      echo 'DEFERRED: deployment lease held by ci-deploy-roll "
        "until 2027-01-02T00:00:00+00:00.' >&2\n"
        "      exit 1\n"
        "      ;;\n"
        "    expired)\n"
        "      echo 'note: taking over the expired lease from "
        "ci-deploy-roll (expired 2027-01-01T00:00:00+00:00).' >&2\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    return stub


def _lease_harness(source: str, tmp_path: Path, *, fail_az: bool) -> Path:
    harness = tmp_path / "lease-harness.sh"
    harness.write_text(
        "set -eu\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "RESOURCE_GROUP=rg-test\n"
        "LEASE_BIN=\"$LEASE_STUB\"\n"
        "LEASE_OWNER=deploy-test-1\n"
        "LEASE_ACQUIRED=false\n"
        "LEASE_RENEWER_PID=\n"
        + _extract_function(source, "stop_lease_renewer")
        + _extract_function(source, "release_deployment_lease")
        + _extract_function(source, "acquire_deployment_lease")
        + "trap release_deployment_lease EXIT\n"
        + "acquire_deployment_lease || exit 1\n"
        + ('if [ "$FAIL_AZ" = true ]; then az group create --name rg-test'
           " --location westus3 -o none --fail; fi\n"
           if fail_az else
           'az group create --name rg-test --location westus3 -o none\n')
    )
    return harness


def _run_lease_case(
    tmp_path: Path, *, lease_state: str, fail_az: bool,
) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
    source = _DEPLOY_SH.read_text()
    stub_bin = tmp_path / f"bin-{lease_state}-{fail_az}"
    stub_bin.mkdir()
    az = stub_bin / "az"
    az.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$AZ_LOG"\n'
        '[ "${FAIL_AZ:-false}" = true ] && exit 7\n'
        "exit 0\n"
    )
    az.chmod(0o755)
    _lease_stub(tmp_path, stub_bin)
    harness = _lease_harness(source, tmp_path, fail_az=fail_az)
    az_log = tmp_path / f"az-{lease_state}-{fail_az}.log"
    lease_log = tmp_path / f"lease-{lease_state}-{fail_az}.log"
    env = dict(os.environ)
    env.update(
        STUB_BIN=str(stub_bin),
        AZ_LOG=str(az_log),
        LEASE_LOG=str(lease_log),
        LEASE_STATE=lease_state,
        LEASE_STUB=str(stub_bin / "lease-stub.sh"),
        FAIL_AZ="true" if fail_az else "false",
    )
    result = subprocess.run(
        ["bash", str(harness)], env=env, capture_output=True,
        text=True, check=False,
    )
    calls = lease_log.read_text().split() if lease_log.exists() else []
    az_calls = az_log.read_text() if az_log.exists() else ""
    return result, calls, az_calls


def test_deploy_sh_defers_on_live_lease_without_mutation(
    tmp_path: Path,
) -> None:
    # Issue #234: a live foreign lease (CI deploy roll in flight)
    # defers deploy.sh -- nonzero, message names owner and expiry,
    # no Azure mutation, and no release (acquisition was refused).
    result, calls, az_calls = _run_lease_case(
        tmp_path, lease_state="live-foreign", fail_az=False,
    )
    assert result.returncode == 1
    assert "ci-deploy-roll" in result.stderr
    assert "2027-01-02T00:00:00+00:00" in result.stderr
    assert az_calls == ""
    assert calls == ["acquire"]


def test_deploy_sh_proceeds_on_free_lease_and_releases(
    tmp_path: Path,
) -> None:
    result, calls, az_calls = _run_lease_case(
        tmp_path, lease_state="free", fail_az=False,
    )
    assert result.returncode == 0, result.stderr
    assert "group create" in az_calls
    assert calls == ["acquire", "release"]


def test_deploy_sh_failure_mid_deploy_still_releases_lease(
    tmp_path: Path,
) -> None:
    # The exit trap releases the lease and the original failure
    # status survives.
    result, calls, az_calls = _run_lease_case(
        tmp_path, lease_state="free", fail_az=True,
    )
    assert result.returncode == 7
    assert "group create" in az_calls
    assert calls == ["acquire", "release"]


def test_deploy_sh_takes_over_expired_lease(tmp_path: Path) -> None:
    # Expired lease taken over (reconciler's rule); the previous
    # owner is named, the deploy proceeds and releases on exit.
    result, calls, az_calls = _run_lease_case(
        tmp_path, lease_state="expired", fail_az=False,
    )
    assert result.returncode == 0, result.stderr
    assert "ci-deploy-roll" in result.stderr
    assert "group create" in az_calls
    assert calls == ["acquire", "release"]


def _run_renewer_case(
    tmp_path: Path, *, renew_state: str,
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    # Renewer harness: real lease functions extracted from
    # deploy.sh, LEASE_BIN stubbed, and `sleep` stubbed to a
    # fraction of a second so the renewer fires inside the test
    # (the interval value itself is irrelevant to the loop).
    source = _DEPLOY_SH.read_text()
    stub_bin = tmp_path / f"renewer-bin-{renew_state}"
    stub_bin.mkdir()
    az = stub_bin / "az"
    az.write_text("#!/usr/bin/env bash\nexit 0\n")
    az.chmod(0o755)
    _lease_stub(tmp_path, stub_bin)
    harness = tmp_path / f"renewer-harness-{renew_state}.sh"
    harness.write_text(
        "set -eu\n"
        'export PATH="$STUB_BIN:$PATH"\n'
        "RESOURCE_GROUP=rg-test\n"
        "LEASE_BIN=\"$LEASE_STUB\"\n"
        "LEASE_OWNER=deploy-test-1\n"
        "LEASE_ACQUIRED=false\n"
        "LEASE_RENEWER_PID=\n"
        "LEASE_RENEW_INTERVAL_SECS=300\n"
        "LEASE_RELEASE_GRACE_SECS=5\n"
        "sleep() { command sleep 0.05; }\n"
        + _extract_function(source, "stop_lease_renewer")
        + _extract_function(source, "release_deployment_lease")
        + _extract_function(source, "acquire_deployment_lease")
        + _extract_function(source, "renew_deployment_lease_loop")
        + _extract_function(source, "start_lease_renewer")
        + "trap release_deployment_lease EXIT\n"
        + "acquire_deployment_lease || exit 1\n"
        + "start_lease_renewer\n"
        + "command sleep 0.3\n"
        + "az group create --name rg-test --location westus3 -o none\n"
    )
    lease_log = tmp_path / f"renewer-lease-{renew_state}.log"
    env = dict(os.environ)
    env.update(
        STUB_BIN=str(stub_bin),
        LEASE_LOG=str(lease_log),
        LEASE_STATE="free",
        LEASE_RENEW_STATE=renew_state,
        LEASE_STUB=str(stub_bin / "lease-stub.sh"),
    )
    result = subprocess.run(
        ["bash", str(harness)], env=env, capture_output=True,
        text=True, check=False,
    )
    calls = lease_log.read_text().split() if lease_log.exists() else []
    return result, calls, lease_log


def test_deploy_sh_renewer_starts_after_acquire_stops_before_release(
    tmp_path: Path,
) -> None:
    # Issue #234 renewal: after acquire the renewer renews while
    # the deploy runs; the EXIT trap kills it before release, so
    # no renew lands after release (the log stays stable once
    # the harness has exited -- an orphaned renewer would keep
    # appending).
    result, calls, lease_log = _run_renewer_case(
        tmp_path, renew_state="ok",
    )
    assert result.returncode == 0, result.stderr
    assert calls[0] == "acquire"
    assert "renew" in calls
    assert calls[-1] == "release"
    last_renew = max(i for i, call in enumerate(calls) if call == "renew")
    assert last_renew < len(calls) - 1
    settled = lease_log.read_text()
    time.sleep(0.3)
    assert lease_log.read_text() == settled


def test_deploy_sh_renew_failure_warns_without_failing_deploy(
    tmp_path: Path,
) -> None:
    result, calls, _ = _run_renewer_case(tmp_path, renew_state="fail")
    assert result.returncode == 0, result.stderr
    assert "renew" in calls
    assert "warning: deployment lease renew failed" in result.stderr
    assert calls[-1] == "release"


def test_deploy_sh_renewer_wiring_static() -> None:
    source = _DEPLOY_SH.read_text()
    release = _extract_function(source, "release_deployment_lease")
    # The trap stops the renewer before it releases, with the
    # in-flight grace between stop and release.
    assert release.index("stop_lease_renewer") < release.index(
        "release --resource-group"
    )
    assert release.index("stop_lease_renewer") < release.index(
        'sleep "$LEASE_RELEASE_GRACE_SECS"'
    ) < release.index("release --resource-group")
    # The renewer starts only after a successful acquire, and the
    # interval derives from the reconciler's LEASE_DURATION.
    assert source.index("acquire_deployment_lease || exit 1") < source.index(
        "\n  start_lease_renewer\n"
    )
    assert "LEASE_DURATION" in source
    assert "total_seconds() // 3" in source
    loop = _extract_function(source, "renew_deployment_lease_loop")
    assert "renew --resource-group" in loop
    assert "warning: deployment lease renew failed" in loop


def test_deploy_sh_lease_wiring_static() -> None:
    # One lease check, one immediate exit path: no sleep, poll or
    # retry on a live lease; acquire before the first Azure
    # mutation; the EXIT trap releases.
    source = _DEPLOY_SH.read_text()
    acquire = _extract_function(source, "acquire_deployment_lease")
    release = _extract_function(source, "release_deployment_lease")
    # Acquire never waits; release's only sleep is the in-flight
    # renew grace, not a defer/retry wait.
    for body in (acquire,):
        assert "sleep" not in body and "while" not in body \
            and "until" not in body and "for " not in body
    assert release.count("sleep") == 1
    assert acquire.count("acquire --resource-group") == 1
    assert "trap release_deployment_lease EXIT" in source
    assert source.index("acquire_deployment_lease || exit 1") < source.index(
        "az group create"
    )
