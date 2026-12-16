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

import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any, Protocol

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from varsity.agents import build_builder_agent

from varsity.failures import redact
from varsity.github import PullRequest
from varsity.models import Admission, AdmissionDeps, Role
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

    async def list_pull_requests_by_head(self, repo: str, head_branch: str) -> list[PullRequest]: ...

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
    discovery: bool = False,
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
            _stage("builder_workflow", f"file={filename}")
            summary = await _builder_workflow(backend, cid, filename, discovery=discovery)
            _stage("builder_summary", redact(summary[:500]))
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
        _LOG.error("canary FAILED: %s", redact(repr(exc)))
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
    if pr_number is None and pushed:
        # Create may have landed with response lost: reconcile by head.
        try:
            found = await github.list_pull_requests_by_head(repo, branch)
            if found:
                pr_number = found[0].number
        except Exception as exc:
            ok = False
            print(f"varsity canary: PR reconcile FAILED: {redact(repr(exc))}")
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

async def _builder_workflow(backend: Any, cid: str, filename: str, *, discovery: bool = False) -> str:
    """Drive the real builder agent (Coder tools) with a scripted model.

    Every builder tool through the deployed sandbox, in builder order:
    orient (list/read AGENTS+ponytail), grep, write, edit, read back,
    shell rg/git/pytest/mypy. Each tool return is checked before the
    next step is issued; a failure raises with the step named. No
    model spend: FunctionModel is local and deterministic.
    """
    steps: list[tuple[str, dict[str, Any], str]] = [
        *(
            [("shell", {"command": "curl -sf localhost:8080/tools"}, "rpc_ops")]
            if discovery
            else []
        ),
        ("list_files", {"path": "."}, "AGENTS.md"),
        ("read_file", {"path": "AGENTS.md"}, "ponytail"),
        ("read_file", {"path": "ponytail.md"}, "Ponytail"),
        ("grep", {"pattern": "Ponytail", "path": "ponytail.md"}, "ponytail.md"),
        (
            "write_file",
            {"path": filename, "content": f"varsity canary {cid} v1\n"},
            filename,
        ),
        (
            "edit_file",
            {"path": filename, "old_text": "v1", "new_text": "v2"},
            filename,
        ),
        ("read_file", {"path": filename}, f"varsity canary {cid} v2"),
        ("shell", {"command": f"rg -n 'canary {cid} v2' {filename}"}, "v2"),
        ("shell", {"command": "git status --short"}, filename),
        (
            "shell",
            {"command": f"git diff --no-index /dev/null {filename} || true"},
            "v2",
        ),
        (
            "shell",
            {"command": "uv sync --frozen && .venv/bin/pytest -q", "timeout": 270},
            "passed",
        ),
        ("shell", {"command": ".venv/bin/mypy --strict --cache-dir=/app/.mypy_cache varsity", "timeout": 270}, "Success"),
    ]
    index = 0

    async def scripted(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        nonlocal index
        if index > 0:
            name, _args, expect = steps[index - 1]
            returns = [
                str(part.content)
                for message in messages
                for part in getattr(message, "parts", [])
                if isinstance(part, ToolReturnPart)
            ]
            last = returns[-1] if returns else ""
            if expect not in last or "exit code: 2" in last or "Exit code: 2" in last:
                raise RuntimeError(
                    f"builder tool {name} failed: expected {expect!r} in "
                    f"{redact(last[-2000:])}"
                )
            _stage(f"builder_tool_ok:{name}")
        if index >= len(steps):
            tool = info.output_tools[0]
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool.name,
                        {
                            "summary": (
                                f"Canary builder workflow {cid}: orient, grep, "
                                "write/edit/read, shell rg/git/pytest/mypy all "
                                "through deployed sandbox tools.\n\n"
                                "Not checked: live model judgement. "
                                "Risk: scripted steps only."
                            )
                        },
                    )
                ],
                model_name="canary-scripted",
            )
        name, args, _expect = steps[index]
        index += 1
        available = {tool.name for tool in info.function_tools}
        if name not in available:
            raise RuntimeError(f"builder tool {name} not registered: {sorted(available)}")
        return ModelResponse(
            parts=[ToolCallPart(name, args)], model_name="canary-scripted"
        )

    async def scripted_stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        response = await scripted(messages, info)
        part = response.parts[0]
        assert isinstance(part, ToolCallPart)
        yield {
            0: DeltaToolCall(
                name=part.tool_name,
                json_args=json.dumps(part.args),
            )
        }

    agent = build_builder_agent(
        FunctionModel(
            scripted, stream_function=scripted_stream, model_name="canary-scripted"
        )
    )
    result = await agent.run(
        f"Canary builder workflow {cid}: implement only {filename}.",
        deps=AdmissionDeps(admission_id=f"canary-{cid}", role=Role.BUILDER),
        workspace=backend,
        timeout=900,
    )
    if index != len(steps):
        raise RuntimeError(f"builder workflow stopped at step {index}/{len(steps)}")
    return result.output.summary
