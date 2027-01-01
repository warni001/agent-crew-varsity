"""Live canary: sandbox edit + credentialed ship, no model spend.

Proves the two paths a crew run exercises that container probes and
CI cannot: (1) an edit round-trip through the DEPLOYED sandbox app
(signed session-create, HTTP RPC, export), and (2) the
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
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Protocol

from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.usage import RequestUsage

from varsity.agents import build_builder_agent
from varsity.canary_issue import QUEUE_CANARY_CONTENT, QUEUE_CANARY_PATH
from varsity.durations import CANARY_TIMEOUT_SECONDS, TASK_LIMIT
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
        session = await sandbox_factory(
            workspace.root,
            admission,
            time.monotonic() + TASK_LIMIT.total_seconds(),
            "builder",
        )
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


def _scripted_model(
    respond: Any, *, model_name: str
) -> FunctionModel:
    """FunctionModel with the streaming shape the Coder builder uses."""

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall] | str]:
        response = await respond(messages, info)
        part = response.parts[0]
        if isinstance(part, TextPart):
            # Plain-text output: stream the text itself
            # (issue #281 -- role runs are streamed).
            yield part.content
            return
        assert isinstance(part, ToolCallPart)
        yield {
            0: DeltaToolCall(
                name=part.tool_name,
                json_args=json.dumps(part.args),
            )
        }

    return FunctionModel(respond, stream_function=stream, model_name=model_name)


def _output_model(
    args: dict[str, Any] | str | None, *, model_name: str
) -> FunctionModel:
    """One fixed output; ``None`` selects the None output tool, a
    string is plain-text output."""

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        if isinstance(args, str):
            return ModelResponse(
                parts=[TextPart(args)],
                usage=RequestUsage(input_tokens=0, output_tokens=0),
                model_name=model_name,
            )
        tool = info.output_tools[-1] if args is None else info.output_tools[0]
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool.name, {"response": None} if args is None else args
                )
            ],
            usage=RequestUsage(input_tokens=0, output_tokens=0),
            model_name=model_name,
        )

    return _scripted_model(respond, model_name=model_name)


def _expect_met(content: str, expect: str) -> bool:
    """True only when ``expect`` is present and no shell exit failed.

    Tool returns carry the shell exit as text (``Exit code: N``);
    output alone is not proof -- a failing pytest run still prints
    "passed" for the tests that passed (issue #272). A return with
    no exit-code marker (the file tools) is judged on ``expect``
    alone.
    """
    if expect not in content:
        return False
    return all(
        int(code) == 0
        for code in re.findall(r"exit code: (-?\d+)", content, flags=re.IGNORECASE)
    )


def _builder_model(
    cid: str,
    filename: str,
    *,
    full: bool,
    discovery: bool = False,
) -> tuple[FunctionModel, list[int]]:
    """Scripted builder: full tool workflow, or the queue-canary minimum.

    ``full=True`` is the live canary's every-tool proof (orient,
    grep, write/edit/read, shell rg/git/pytest/mypy). ``full=False``
    is the queue canary's builder: write the canonical file and
    read it back through the sandbox -- the pipeline's own test
    gate then runs the suite in a second sandbox session, so
    nesting pytest/mypy inside the builder would only double it.
    Each tool return is checked before the next step is issued; a
    failure raises with the step named. No model spend either way.
    """
    if full:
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
            (
                "shell",
                {
                    "command": ".venv/bin/mypy --strict --cache-dir=/app/.mypy_cache varsity",
                    "timeout": 270,
                },
                "Success",
            ),
        ]
        summary = (
            f"Canary builder workflow {cid}: orient, grep, "
            "write/edit/read, shell rg/git/pytest/mypy all "
            "through deployed sandbox tools.\n\n"
            "Not checked: live model judgement. "
            "Risk: scripted steps only."
        )
    else:
        steps = [
            (
                "write_file",
                {"path": filename, "content": QUEUE_CANARY_CONTENT},
                filename,
            ),
            ("read_file", {"path": filename}, QUEUE_CANARY_CONTENT.strip()),
        ]
        summary = (
            f"Queue canary builder: wrote {filename} through the "
            "sandbox and read it back.\n\n"
            "Skipped: live model judgement (scripted by design). "
            "Risk: proves wiring, not judgement."
        )
    state = [0, len(steps)]  # steps issued/total; caller verifies
    model_name = "canary-scripted" if full else "queue-canary-scripted"

    summary_issued = [False]

    async def scripted(
        messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        # RequireVerification redirect after the summary: the
        # scripted builder cannot run verification on demand, so
        # answer with the summary again (the capability exhausts
        # its attempts and lets the run end).
        if summary_issued[0]:
            tool = info.output_tools[0]
            return ModelResponse(
                parts=[ToolCallPart(tool.name, {"summary": summary})],
                usage=RequestUsage(input_tokens=0, output_tokens=0),
                model_name=model_name,
            )
        index = state[0]
        if index > 0:
            name, _args, expect = steps[index - 1]
            returns = [
                str(part.content)
                for message in messages
                for part in getattr(message, "parts", [])
                if isinstance(part, ToolReturnPart)
            ]
            last = returns[-1] if returns else ""
            if not _expect_met(last, expect):
                raise RuntimeError(
                    f"builder tool {name} failed: expected {expect!r} in "
                    f"{redact(last[-2000:])}"
                )
            _stage(f"builder_tool_ok:{name}")
        if index >= len(steps):
            summary_issued[0] = True
            tool = info.output_tools[0]
            return ModelResponse(
                parts=[ToolCallPart(tool.name, {"summary": summary})],
                usage=RequestUsage(input_tokens=0, output_tokens=0),
                model_name=model_name,
            )
        name, args, _expect = steps[index]
        state[0] = index + 1
        available = {tool.name for tool in info.function_tools}
        if name not in available:
            raise RuntimeError(f"builder tool {name} not registered: {sorted(available)}")
        return ModelResponse(
            parts=[ToolCallPart(name, args)],
            usage=RequestUsage(input_tokens=0, output_tokens=0),
            model_name=model_name,
        )

    return _scripted_model(scripted, model_name=model_name), state


def scripted_role_models(*, full: bool = False) -> dict[Role, Model]:
    """Every role scripted for the canonical queue-canary issue.

    Planner plans exactly the canonical file, builder writes it
    (``full=False`` minimum; ``full=True`` is the live canary's
    every-tool workflow), reviewer approves, auditor prescribes
    nothing. All FunctionModels: ``build_role_agents(gate=None)``
    accepts these and only these, so the canary cannot spend.
    """
    builder, _state = _builder_model("queue", QUEUE_CANARY_PATH, full=full)
    return {
        Role.PLANNER: _output_model(
            {
                "files_touched": [
                    {"path": QUEUE_CANARY_PATH, "change_kind": "create"}
                ],
                "acceptance_criteria": [
                    f"{QUEUE_CANARY_PATH} exists with the canonical content",
                    "PR is left draft; arming never happens",
                ],
                "scenarios": [
                    {
                        "given": "the canonical queue-canary issue",
                        "when": "the crew-task label admits it",
                        "then": "a draft PR carries only the canary file",
                    }
                ],
                "approach": "Scripted queue canary: write the canonical file only.",
            },
            model_name="queue-canary-scripted",
        ),
        Role.BUILDER: builder,
        Role.REVIEWER: _output_model(
            {
                "review": (
                    "What this change does: canary file.\n"
                    "Looks good. Ship."
                ),
                "approved": True,
                "findings": [],
                "fault_target": "none",
            },
            model_name="queue-canary-scripted",
        ),
        Role.AUDITOR: _output_model(None, model_name="queue-canary-scripted"),
    }


async def _builder_workflow(backend: Any, cid: str, filename: str, *, discovery: bool = False) -> str:
    """Drive the real builder agent (Coder tools) with the full script."""
    model, state = _builder_model(cid, filename, full=True, discovery=discovery)
    agent = build_builder_agent(model)
    result = await agent.run(
        f"Canary builder workflow {cid}: implement only {filename}.",
        deps=AdmissionDeps(admission_id=f"canary-{cid}", role=Role.BUILDER),
        workspace=backend,
        timeout=CANARY_TIMEOUT_SECONDS,
    )
    if state[0] != state[1]:
        raise RuntimeError(
            f"builder workflow stopped at step {state[0]}/{state[1]}"
        )
    return result.output.summary
