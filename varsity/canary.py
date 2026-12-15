"""Live canary: sandbox edit + credentialed ship, no model spend.

Proves the two paths a crew run exercises that container probes and
CI cannot: (1) an edit round-trip through the DEPLOYED sandbox job
(ARM start override, mailbox SAS, worker RPC, export), and (2) the
pipeline ship path with real GitHub App credentials (clone, commit,
push, draft PR). Cleanup always: PR closed, branch deleted, sandbox
stopped, workspace removed -- a canary that leaves litter trains
everyone to ignore it.

Run via the smoke job with VARSITY_TASK_MODE=canary (same image,
identity, env as task). Not part of deploy smoke: the rollback watch
must stay a clean, fast signal with no GitHub writes.
"""

from __future__ import annotations

import logging
import uuid
from typing import Protocol

from varsity.failures import redact
from varsity.github import PullRequest
from varsity.models import Admission
from varsity.pipeline import GitWorkspace, SandboxFactory, WorkspaceFactory

_LOG = logging.getLogger("varsity.canary")


class CanaryGitHub(Protocol):
    async def create_pull_request(
        self,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool = True,
    ) -> PullRequest: ...

    async def read_pull_request(self, repo: str, number: int) -> PullRequest: ...

    async def close_pull_request(self, repo: str, number: int) -> PullRequest: ...

    async def delete_branch(self, repo: str, branch: str) -> None: ...


def _stage(name: str, detail: str = "") -> None:
    _LOG.info("canary stage=%s %s", name, detail)
    print(f"varsity canary: stage={name} {detail}", flush=True)


async def run_canary(
    *,
    repo: str,
    github: CanaryGitHub,
    workspace_factory: WorkspaceFactory,
    sandbox_factory: SandboxFactory,
    canary_id: str | None = None,
) -> int:
    """Canary verdict as exit code: 0 proven+cleaned, 1 loud failure."""
    cid = canary_id or uuid.uuid4().hex[:12]
    branch = f"canary/{cid}"
    filename = f".varsity-canary-{cid}.txt"
    admission = Admission(
        admission_id=f"canary-{cid}",
        repo=repo,
        issue_number=1,
        task_branch=branch,
    )
    workspace: GitWorkspace | None = None
    pr_number: int | None = None
    pushed = False
    try:
        _stage("clone", f"repo={repo} branch={branch}")
        workspace = await workspace_factory(admission)
        await workspace.prepare(admission)

        _stage("sandbox_launch")
        session = await sandbox_factory(workspace.root, admission)
        try:
            backend = session.backend
            _stage("sandbox_edit", f"file={filename}")
            await backend.write_bytes(
                f"/workspace/{filename}",
                f"varsity canary {cid}\n".encode(),
            )
            check = await backend.run(
                [
                    "sh",
                    "-c",
                    "command -v git rg gh node python3 && "
                    f"cat {filename}",
                ],
                shell=False,
                timeout=120.0,
            )
            if check.exit_code != 0 or cid not in check.stdout:
                raise RuntimeError(
                    f"sandbox shell check exit={check.exit_code} "
                    f"out={redact(check.stdout + check.stderr)}"
                )
            _stage("sandbox_export")
            archive = await session.export_tree()
        finally:
            await session.close()

        changed = await workspace.apply_export(archive)
        if changed != [filename]:
            raise RuntimeError(f"export changed {changed}, expected [{filename}]")
        _stage("commit")
        head = await workspace.commit(
            [filename], f"Varsity canary {cid} (probe, will be deleted)"
        )
        if head is None:
            raise RuntimeError("canary commit produced no head")
        _stage("push", f"head={head[:12]}")
        await workspace.push(branch)
        pushed = True

        _stage("pr_create")
        pr = await github.create_pull_request(
            repo,
            title=f"Varsity canary {cid} (probe, auto-closed)",
            head=branch,
            base=admission.base_branch,
            body="Live canary probe: sandbox edit + ship path. Auto-closed.",
            draft=True,
        )
        pr_number = pr.number
        read = await github.read_pull_request(repo, pr_number)
        if not read.draft or read.head_sha != head:
            raise RuntimeError(
                f"PR read-back mismatch draft={read.draft} "
                f"head={read.head_sha[:12]} expected {head[:12]}"
            )
        _stage("verified", f"pr=#{pr_number} head={head[:12]}")
    except Exception as exc:
        _LOG.error("canary FAILED: %r", exc)
        print(f"varsity canary: FAILED: {redact(repr(exc))}", flush=True)
        return await _cleanup(
            github, repo, branch, pr_number, pushed, workspace, verdict=1
        )
    return await _cleanup(
        github, repo, branch, pr_number, pushed, workspace, verdict=0
    )


async def _cleanup(
    github: CanaryGitHub,
    repo: str,
    branch: str,
    pr_number: int | None,
    pushed: bool,
    workspace: GitWorkspace | None,
    *,
    verdict: int,
) -> int:
    """Close PR, delete branch, remove workspace; failure flips verdict."""
    ok = verdict == 0
    if pr_number is not None:
        try:
            _stage("cleanup_pr_close", f"pr=#{pr_number}")
            await github.close_pull_request(repo, pr_number)
        except Exception as exc:
            ok = False
            print(f"varsity canary: PR close FAILED: {redact(repr(exc))}")
    if pushed:
        try:
            _stage("cleanup_branch_delete", f"branch={branch}")
            await github.delete_branch(repo, branch)
        except Exception as exc:
            ok = False
            print(f"varsity canary: branch delete FAILED: {redact(repr(exc))}")
    if workspace is not None:
        try:
            await workspace.close()
        except Exception as exc:
            ok = False
            print(f"varsity canary: workspace close FAILED: {redact(repr(exc))}")
    print(f"varsity canary: {'healthy (ok)' if ok else 'FAILED'}", flush=True)
    return 0 if ok else 1
