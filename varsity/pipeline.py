"""Deterministic Phase 2 pipeline.

Fixed order, no router: budget/fence admission -> plan -> sync
base -> sandbox build -> explicit-stage commit -> independent
test gate in a fresh sandbox -> push + draft PR -> review pinned to
head -> bounded fault routing -> ship. Ship marks the PR ready,
then either hands off for collaborator approval/manual merge
(arming off, the deliberate default) or, with arming on, verifies
a write collaborator's approval at the exact head, watches CI to
green, arms through the kill fence, and watches to a
verified merged/closed/armed-pending outcome (issue #10). The
reviewer LLM's verdict is never the collaborator approval.
Builder claims are never evidence: git decides changed paths, the
pipeline reruns the suite, and ship requires the tested tree to
be the reviewed tree.

shortcut: production sandbox/workspace factories are injected
(ARM starter + blob service belong to entrypoint wiring), upgrade
when slice C lands the task entrypoint.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Protocol

from pydantic_ai_harness.spend_limits import SpendLimitExceeded

from varsity.agents import NO_USAGE_LIMITS, RoleAgents, run_role
from varsity.canary_issue import format_marker, is_canonical_issue
from varsity.control import generation_digest
from varsity.durations import TASK_LIMIT, TEST_TIMEOUT_SECONDS
from varsity.deployment import sandbox_app_name
from varsity.failures import log_failure, redact
from varsity.fence import AdmissionRefusedError, FenceState, KillFence, PullRequestState
from varsity.gate import AdmissionsBlockedError, SpendGate
from varsity.github import CheckRun, Comment, Issue, MergeResult, PullRequest, Review
from varsity.models import (
    Admission,
    AdmissionDeps,
    FaultTarget,
    Plan,
    Prescription,
    RepoConfig,
    Role,
    ScopeExpansion,
    TaskOutcome,
    TaskStatus,
    Verdict,
)
from varsity.sandbox import RemoteSandboxBackend
from varsity.sandbox_worker import (
    FINGERPRINT_SCRIPT,
    extract_tree_archive,
    is_archive_excluded_path,
    is_protected_path as is_protected_path,  # explicit re-export
    is_safe_archive_symlink,
    make_checkout_archive,
    tree_fingerprint,
)


_LOG = logging.getLogger(__name__)


class PipelineStall(RuntimeError):
    """Deterministic stall; settlement receives it as an outcome."""


class SyncConflict(PipelineStall):
    def __init__(self, paths: Sequence[str]) -> None:
        super().__init__(f"sync conflict in: {', '.join(paths) or 'unknown paths'}")
        self.paths = list(paths)


# Owner bound, not config: initial attempt + one repair, no round 3.
# The one cap kept (owner, Dec 21, 2026).
MAX_CYCLES = 2


def _redacted(text: str) -> str:
    # Redact secrets; never truncate. Truncation destroys evidence
    # and strands runs; tooling does not enforce spending.
    return redact(text, max_message=None)


def stall_branch_name(issue_number: int, admission_id: str) -> str:
    """Evidence branch for a builder/test-gate stall. Never merged."""
    short = re.sub(r"[^a-z0-9]", "", admission_id.lower())[:8] or "unknown"
    return f"stall/{issue_number}-{short}"


def _plan_text(plan: Plan) -> str:
    files = "\n".join(
        f"- {change.change_kind}: {change.path}"
        for change in plan.files_touched
    ) or "- none"
    criteria = "\n".join(f"- {item}" for item in plan.acceptance_criteria)
    scenarios = "\n".join(
        f"- Given {s.given}\n  When {s.when}\n  Then {s.then}"
        for s in plan.scenarios
    ) or "- none"
    return (
        f"Approach: {plan.approach}\n\n"
        f"Files:\n{files}\n\n"
        f"Acceptance criteria:\n{criteria}\n\n"
        f"Scenarios:\n{scenarios}"
    )
_AUTHOR_NAME = "agent-crew-varsity[bot]"
_AUTHOR_EMAIL = "agent-crew-varsity[bot]@users.noreply.github.com"


# Hang/liveness safety only, not spend enforcement: a wedged suite
# or task must not hold the sandbox/queue forever. The dollar gate
# alone enforces spending. Both bounds live in varsity/durations.py
# (issue #243): the task limit is the one configured number, the
# test cap an explicitly separate setting.
_TEST_TIMEOUT_SECONDS = TEST_TIMEOUT_SECONDS
_TASK_TIMEOUT_SECONDS = TASK_LIMIT.total_seconds()


@dataclass(frozen=True, kw_only=True)
class PipelineConfig:
    # Defaults derive from RepoConfig / BASE_NAME config; the
    # admitted repo's RepoConfig overrides both per admission.
    test_command: tuple[str, ...] = RepoConfig.model_fields["test_command"].default
    sandbox_app: str = field(default_factory=sandbox_app_name)
    # Operator switch, default OFF (issue #7): unattended arming
    # stays off until the owner can actually kill it. Only the
    # exact env value "on" enables; anything else ships to a
    # ready PR awaiting manual merge.
    auto_merge_arming: bool = False
    # Scripted queue canary (canonical issue only, entrypoints
    # select it): roles are FunctionModels, cost is $0 known, and
    # ship stops at a verified draft PR -- never ready, never armed,
    # whatever auto_merge_arming says.
    queue_canary: bool = False
    # CI/armed watch poll. The old crew polled checks every 30s
    # (orchestration._wait_for_checks); the watch itself is bounded
    # by the remaining task time, not by a second owner number.
    ship_poll_seconds: float = 30.0

    def __post_init__(self) -> None:
        if self.ship_poll_seconds < 0:
            raise ValueError("ship_poll_seconds must not be negative")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "PipelineConfig":
        import shlex

        values = os.environ if env is None else env
        command = values.get("VARSITY_TEST_COMMAND", "").strip()
        # Sandbox app derives from the configured sandbox URL when
        # present, else from BASE_NAME (issue #247).
        from varsity.sandbox_http import sandbox_app_name_from_url

        sandbox_url = values.get("VARSITY_SANDBOX_APP_URL", "").strip()
        return cls(
            test_command=tuple(shlex.split(command)) if command else cls.test_command,
            sandbox_app=(
                sandbox_app_name_from_url(sandbox_url)
                if sandbox_url
                else sandbox_app_name(values)
            ),
            auto_merge_arming=values.get("VARSITY_AUTO_MERGE_ARMING") == "on",
        )


class GitHubPipelineClient(Protocol):
    async def get_issue(self, repo: str, number: int) -> Issue: ...

    async def list_issue_comments(
        self, repo: str, number: int
    ) -> list[Comment]: ...

    async def create_issue_comment(
        self, repo: str, number: int, body: str
    ) -> Comment: ...

    async def list_pull_requests_by_head(
        self, repo: str, head_branch: str
    ) -> list[PullRequest]: ...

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

    async def mark_pull_request_ready(
        self, repo: str, number: int
    ) -> PullRequest: ...

    async def convert_pull_request_to_draft(
        self, repo: str, number: int
    ) -> PullRequest: ...

    async def list_reviews(self, repo: str, number: int) -> list[Review]: ...

    async def collaborator_permission(self, repo: str, login: str) -> str: ...

    async def list_check_runs(self, repo: str, sha: str) -> list[CheckRun]: ...

    async def merge_pull_request(
        self, repo: str, number: int, *, head_sha: str
    ) -> MergeResult: ...

    async def get_pull_request(self, repo: str, pr_number: int) -> PullRequestState: ...

    async def installation_token(self) -> str: ...


class GitWorkspace(Protocol):
    @property
    def root(self) -> Path: ...

    async def prepare(self, admission: Admission) -> None: ...

    async def list_files(self) -> list[str]: ...

    async def apply_export(self, archive: bytes) -> list[str]: ...

    async def commit(self, paths: Sequence[str], message: str) -> str | None: ...

    async def sync_base(self, base_branch: str) -> str: ...

    async def branch_changed_paths(self, base_branch: str) -> list[str]: ...

    async def push(self, branch: str) -> None: ...

    async def push_stall_evidence(self, branch: str, message: str) -> None: ...

    async def diff(self, base_branch: str) -> str: ...

    async def head_sha(self) -> str: ...

    async def tree_sha(self) -> str: ...

    async def materialize_candidate(self, dest: Path) -> None: ...

    async def close(self) -> None: ...


def _nul_paths(stdout: str) -> list[str]:
    """Paths from ``git ... -z`` output (issue #225).

    Line-based parsing corrupts filenames with spaces, quotes, or
    newlines (git C-quotes them); -z output is raw and NUL-split.
    Every git invocation whose output paths are parsed uses this.
    """
    return [path for path in stdout.split("\0") if path]


def parse_branch_lookup(stdout: str, branch: str) -> bool:
    """Existence from ``git ls-remote origin refs/heads/<branch>``.

    Cardinality is exact (issue #225): 0 tokens means absent, 2
    tokens is the one ``<sha> <ref>`` pair and the ref must be
    exactly the branch asked for. ls-remote pattern matching is
    tail-based, so a decoy branch like ``x/refs/heads/<branch>``
    also matches the pattern; 1 token, 3+ tokens (multiple
    matches), or a 2-token answer naming another ref is an error,
    never a guess.
    """
    tokens = stdout.split()
    if not tokens:
        return False
    if len(tokens) == 2 and tokens[1] == f"refs/heads/{branch}":
        return True
    raise PipelineStall(
        f"branch lookup for {branch!r} returned {len(tokens)} tokens "
        f"({stdout.strip()!r}); refusing to guess existence"
    )


def _files_identical(src: Path, dst: Path) -> bool:
    """Same kind, symlink target / bytes, and executable bit."""
    if src.is_symlink() or dst.is_symlink():
        return (
            src.is_symlink()
            and dst.is_symlink()
            and os.readlink(src) == os.readlink(dst)
        )
    if not dst.is_file():
        return False
    src_stat, dst_stat = src.stat(), dst.stat()
    if src_stat.st_size != dst_stat.st_size or bool(
        src_stat.st_mode & 0o111
    ) != bool(dst_stat.st_mode & 0o111):
        return False
    with src.open("rb") as a, dst.open("rb") as b:
        while True:
            chunk_a, chunk_b = a.read(64 * 1024), b.read(64 * 1024)
            if chunk_a != chunk_b:
                return False
            if not chunk_a:
                return True


class LocalGitWorkspace:
    """Pipeline-owned checkout. Git credentials never enter config/argv.

    The installation token travels only in the child process env as
    an http.extraHeader config value for network operations.
    """

    def __init__(
        self,
        root: Path,
        *,
        token_provider: Callable[[], Awaitable[str]],
        config: PipelineConfig | None = None,
        owned: bool = False,
    ) -> None:
        self._root = root
        self._token_provider = token_provider
        self._config = config or PipelineConfig()
        self._owned = owned

    @property
    def root(self) -> Path:
        return self._root

    async def _git(
        self,
        *args: str,
        network: bool = False,
        check: bool = True,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        # Exact-name discipline, same convention as the sandbox
        # allowlist (varsity/isolation.py): every inherited
        # GIT_CONFIG_* is dropped -- a surviving COUNT/VALUE pair
        # whose KEY was stripped is malformed config that breaks
        # git outright (issue #20) -- and only the auth triple
        # below is added back, for network operations only.
        env = {
            k: v
            for k, v in os.environ.items()
            if not any(m in k for m in ("TOKEN", "SECRET", "KEY", "PASSWORD"))
            and k != "GIT_CONFIG"
            and not k.startswith("GIT_CONFIG_")
        }
        env.update(
            {
                "GIT_AUTHOR_NAME": _AUTHOR_NAME,
                "GIT_AUTHOR_EMAIL": _AUTHOR_EMAIL,
                "GIT_COMMITTER_NAME": _AUTHOR_NAME,
                "GIT_COMMITTER_EMAIL": _AUTHOR_EMAIL,
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        if extra_env:
            env.update(extra_env)
        if network:
            token = await self._token_provider()
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env.update(
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
                }
            )

        def run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", *args],
                cwd=self._root if self._root.exists() else None,
                env=env,
                text=True,
                capture_output=True,
                timeout=600,
                check=False,
            )

        result = await asyncio.to_thread(run)
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise PipelineStall(f"git {' '.join(args[:2])} failed: {detail}")
        return result

    async def prepare(self, admission: Admission) -> None:
        if self._root.exists() and any(self._root.iterdir()):
            raise PipelineStall(f"workspace root is not empty: {self._root}")
        self._root.parent.mkdir(parents=True, exist_ok=True)
        await self._git(
            "clone",
            "--no-tags",
            f"https://github.com/{admission.repo}.git",
            str(self._root),
            network=True,
        )
        await self._git("fetch", "origin", admission.base_branch, network=True)
        remote_branch = await self._git(
            "ls-remote", "--exit-code", "origin", f"refs/heads/{admission.branch}",
            network=True,
            check=False,
        )
        # --exit-code: 0 = matched, 2 = no match. Anything else is
        # a failed lookup (network, auth), not absence (issue #225).
        if remote_branch.returncode not in (0, 2):
            detail = (remote_branch.stderr or remote_branch.stdout).strip()[-2000:]
            raise PipelineStall(f"branch lookup failed: {detail}")
        existed = parse_branch_lookup(remote_branch.stdout, admission.branch)
        if existed:
            await self._git("fetch", "origin", admission.branch, network=True)
            await self._git(
                "checkout", "-B", admission.branch, f"origin/{admission.branch}"
            )
        else:
            await self._git(
                "checkout", "-B", admission.branch, f"origin/{admission.base_branch}"
            )

    async def list_files(self) -> list[str]:
        # shortcut: planner sees first 500 tracked files; upgrade to a
        # tree summary when a repo outgrows it.
        result = await self._git("ls-files", "-z")
        return _nul_paths(result.stdout)[:500]

    async def apply_export(self, archive: bytes) -> list[str]:
        def apply() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                extracted = Path(tmp) / "tree"
                extract_tree_archive(archive, extracted)
                exported = {
                    p.relative_to(extracted).as_posix()
                    for p in extracted.rglob("*")
                    if p.is_file() or p.is_symlink()
                }
                tracked = set(
                    _nul_paths(
                        subprocess.run(
                            ["git", "ls-files", "-z"],
                            cwd=self._root,
                            capture_output=True,
                            text=True,
                            check=True,
                        ).stdout
                    )
                )

                # Validate everything before mutating the privileged
                # checkout. Protected/archive-excluded paths may be
                # present only unchanged (issue #6: unchanged
                # .github/workflows/* travel back in every export);
                # creating, changing, or deleting one is refused.
                # Archive-excluded paths never travel, so their
                # absence is not a deletion; a protected path that
                # does travel and is absent was deleted.
                refused = [
                    rel
                    for rel in sorted(exported)
                    if (is_protected_path(rel) or is_archive_excluded_path(rel))
                    and not _files_identical(extracted / rel, self._root / rel)
                ] + [
                    rel
                    for rel in sorted(tracked - exported)
                    if is_protected_path(rel)
                    and not is_archive_excluded_path(rel)
                ]
                if refused:
                    raise PipelineStall(
                        "sandbox export changes protected or "
                        f"archive-excluded paths: {sorted(set(refused))}"
                    )
                # Destination ancestry: never copy through a checkout
                # symlink/file, and never replace a directory with a
                # file (or vice versa) mid-mutation.
                # shortcut: file<->directory transitions are refused,
                # upgrade to staged delete-then-create when a task
                # legitimately needs one.
                conflicts = set()
                for rel in sorted(exported):
                    parts = PurePosixPath(rel).parts
                    dst = self._root / rel
                    if dst.is_dir() and not dst.is_symlink():
                        conflicts.add(rel)
                    for i in range(1, len(parts)):
                        ancestor = "/".join(parts[:i])
                        dst_ancestor = self._root / ancestor
                        if ancestor in exported or dst_ancestor.is_symlink() or (
                            dst_ancestor.exists() and not dst_ancestor.is_dir()
                        ):
                            conflicts.add(rel)
                            break
                for rel in sorted(tracked - exported):
                    if is_archive_excluded_path(rel):
                        continue
                    dst = self._root / rel
                    if dst.is_dir() and not dst.is_symlink():
                        conflicts.add(rel)
                    parts = PurePosixPath(rel).parts
                    for i in range(1, len(parts)):
                        if (self._root / "/".join(parts[:i])).is_symlink():
                            conflicts.add(rel)
                            break
                if conflicts:
                    raise PipelineStall(
                        "sandbox export has conflicting paths: "
                        f"{sorted(conflicts)}"
                    )

                for rel in sorted(exported):
                    if is_protected_path(rel) or is_archive_excluded_path(rel):
                        continue  # unchanged, validated above; leave as is
                    src, dst = extracted / rel, self._root / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.is_symlink() or dst.exists():
                        dst.unlink()
                    shutil.copy2(src, dst, follow_symlinks=False)
                for rel in sorted(tracked - exported):
                    if is_archive_excluded_path(rel):
                        continue  # never travels; absence is not a deletion
                    dst = self._root / rel
                    if dst.is_symlink() and not is_safe_archive_symlink(
                        self._root, dst
                    ):
                        continue  # dropped from archives; not a deletion
                    dst.unlink(missing_ok=True)

        await asyncio.to_thread(apply)
        return await self._changed_paths()

    async def _changed_paths(self) -> list[str]:
        result = await self._git("status", "--porcelain=v1", "-z", "--untracked-files=all")
        entries = [e for e in result.stdout.split("\0") if e]
        paths: list[str] = []
        i = 0
        while i < len(entries):
            entry = entries[i]
            path = entry[3:]
            if entry[:2] in {"R ", "RM", "C ", "CM"} and i + 1 < len(entries):
                paths.append(entries[i + 1])  # original path of rename/copy
                i += 1
            paths.append(path)
            i += 1
        return sorted(set(paths))

    async def commit(self, paths: Sequence[str], message: str) -> str | None:
        protected = [p for p in paths if is_protected_path(p)]
        if protected:
            raise PipelineStall(f"refusing to stage protected paths: {protected}")
        if paths:
            await self._git("add", "--", *paths)
        staged = await self._git("diff", "--cached", "--name-only", "-z")
        staged_paths = _nul_paths(staged.stdout)
        if not staged_paths:
            return None
        extra = sorted(set(staged_paths) - set(paths))
        if extra:
            raise PipelineStall(f"staged paths outside explicit list: {extra}")
        await self._git("commit", "-m", message)
        dirty = await self._changed_paths()
        if dirty:
            raise PipelineStall(f"tree not clean after commit: {dirty}")
        return await self.head_sha()

    async def sync_base(self, base_branch: str) -> str:
        await self._git("fetch", "origin", base_branch, network=True)
        result = await self._git(
            "merge", "--no-edit", f"origin/{base_branch}", check=False
        )
        if result.returncode != 0:
            unmerged = await self._git(
                "diff", "--name-only", "-z", "--diff-filter=U"
            )
            await self._git("merge", "--abort", check=False)
            raise SyncConflict(_nul_paths(unmerged.stdout))
        return await self.head_sha()

    async def branch_changed_paths(self, base_branch: str) -> list[str]:
        # Cumulative branch diff against the merge-base with the
        # base branch (three-dot, as in diff()); the caller has
        # already synced, so origin/<base> is current.
        result = await self._git(
            "diff", "--name-only", "-z", f"origin/{base_branch}...HEAD"
        )
        return sorted(_nul_paths(result.stdout))

    async def push(self, branch: str) -> None:
        await self._git(
            "push", "origin", f"HEAD:refs/heads/{branch}", network=True
        )

    async def push_stall_evidence(self, branch: str, message: str) -> None:
        """WIP-commit the whole tree (empty allowed) and push it.

        Evidence only, never merged. --allow-empty so a builder
        that changed nothing still leaves a branch whose empty
        diff against base is itself the record.
        """
        await self._git("add", "-A")
        await self._git("commit", "--allow-empty", "-m", message)
        await self.push(branch)

    async def diff(self, base_branch: str) -> str:
        # Full diff, never truncated: reviewer judges the whole
        # change or the provider refuses it; no tooling cap.
        result = await self._git(
            "diff", "--find-renames", f"origin/{base_branch}...HEAD"
        )
        return result.stdout

    async def head_sha(self) -> str:
        return (await self._git("rev-parse", "HEAD")).stdout.strip()

    async def tree_sha(self) -> str:
        return (await self._git("rev-parse", "HEAD^{tree}")).stdout.strip()

    async def materialize_candidate(self, dest: Path) -> None:
        """Write the committed HEAD tree to ``dest`` (issue #225).

        Read-tree into a throwaway index, then checkout-index:
        exactly the candidate commit's files, symlinks, and exec
        bits. Uncommitted edits, staged-but-uncommitted files, and
        untracked workspace files cannot enter, and the workspace
        index/worktree are untouched. No .git: the test tree is
        the shipped tree, not the checkout that produced it.
        shortcut: gitlink (submodule) entries materialize as
        nothing, upgrade to submodule init in the materialized
        tree when a crew repo's suite needs submodule contents.
        """
        dest.mkdir(parents=True, exist_ok=True)
        index = dest.parent / f"{dest.name}.index"
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            await self._git("read-tree", "HEAD", extra_env=env)
            await self._git(
                "checkout-index", "-a", "-f", f"--prefix={dest}/", extra_env=env
            )
        finally:
            index.unlink(missing_ok=True)

    async def close(self) -> None:
        if self._owned:
            await asyncio.to_thread(shutil.rmtree, self._root, True)


@dataclass(frozen=True)
class SuiteResult:
    exit_code: int
    output: str
    # Fingerprint of the tree materialized in the test sandbox,
    # measured there before the suite ran (issue #9). None means
    # unmeasured; the test gate refuses unmeasured proof.
    tested_fingerprint: str | None = None


class SandboxSession(Protocol):
    @property
    def backend(self) -> RemoteSandboxBackend: ...

    async def export_tree(self) -> bytes: ...

    async def run_tests(
        self, command: Sequence[str], *, timeout: float
    ) -> SuiteResult: ...

    async def close(self) -> None: ...


class RemoteSandboxSession:
    """One HTTP sandbox session; cleanup is explicit.

    close() deletes the session via the transport; a failed DELETE
    is logged redacted and never masks the caller's outcome -- the
    unreleased sandbox session expires and is cleaned up on next
    create (issue #79). Idempotent.
    """

    def __init__(
        self,
        backend: RemoteSandboxBackend,
        transport_close: Callable[[], Awaitable[None]] | None = None,
        admission_id: str = "",
    ) -> None:
        self._backend = backend
        self._transport_close = transport_close
        self._admission_id = admission_id
        self._closed = False

    @property
    def backend(self) -> RemoteSandboxBackend:
        return self._backend

    async def export_tree(self) -> bytes:
        return await self.backend.export_tree()

    async def run_tests(
        self, command: Sequence[str], *, timeout: float
    ) -> SuiteResult:
        # Measure the materialized tree first, with pipeline-supplied
        # code, before the suite can mutate it. A failed measurement
        # is unmeasured proof, not a suite result.
        measured = await self.backend.run(
            ["python3", "-c", FINGERPRINT_SCRIPT], shell=False, timeout=timeout
        )
        fingerprint = measured.stdout.strip()
        if measured.exit_code != 0 or len(fingerprint) != 64:
            return SuiteResult(
                exit_code=1,
                output=(
                    "tested-tree fingerprint measurement failed: "
                    + (measured.stdout + measured.stderr)[-2000:]
                ),
            )
        result = await self.backend.run(list(command), shell=False, timeout=timeout)
        return SuiteResult(
            exit_code=result.exit_code,
            output=(result.stdout + result.stderr)[-20_000:],
            tested_fingerprint=fingerprint,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        closed_clean = True
        if self._transport_close is not None:
            try:
                await self._transport_close()
            except Exception as exc:
                closed_clean = False
                # Transport close raises on a failed session DELETE
                # (issue #85); log it loud, never mask the caller's
                # outcome.
                log_failure("sandbox_transport_close", exc)
        if closed_clean:
            # Queue-canary proof marker (also useful on real runs):
            # emitted only when transport close actually succeeded
            # -- a failed session DELETE must not read as a closed
            # sandbox.
            _LOG.info(
                "%s",
                format_marker(
                    "sandbox_session_closed",
                    admission=self._admission_id,
                    execution=self._admission_id,
                    # Builder + test-gate sessions share the
                    # admission/execution ids over http; the
                    # session token keeps their marker lines
                    # distinct for the operator script's count.
                    session=uuid.uuid4().hex[:12],
                ),
            )


WorkspaceFactory = Callable[[Admission], Awaitable[GitWorkspace]]
# (checkout, admission, monotonic admission deadline): session
# creation and every sandbox call derive timeouts from the one
# deadline (issue #220), never a fresh per-stage clock.
SandboxFactory = Callable[[Path, Admission, float], Awaitable[SandboxSession]]


def make_local_workspace_factory(
    parent: Path,
    *,
    token_provider: Callable[[], Awaitable[str]],
    config: PipelineConfig | None = None,
) -> WorkspaceFactory:
    async def factory(admission: Admission) -> GitWorkspace:
        root = Path(
            tempfile.mkdtemp(prefix=f"varsity-{admission.admission_id}-", dir=parent)
        )
        # LocalGitWorkspace clones into root; mkdtemp made it, empty is fine.
        return LocalGitWorkspace(
            root, token_provider=token_provider, config=config, owned=True
        )

    return factory


def make_remote_sandbox_factory(
    *,
    sandbox_app_url: str = "",
    sandbox_app: str = "",
    session_signing_key: str = "",
) -> SandboxFactory:
    """Production sandbox sessions over HTTP, the only transport.

    Signed session-create carries the checkout archive inline
    (issue #206); no blob storage is involved. An empty
    ``sandbox_app`` derives from ``sandbox_app_url``'s host;
    PipelineConfig.from_env derives it from BASE_NAME (#247).
    """
    async def factory(
        checkout: Path, admission: Admission, deadline: float
    ) -> SandboxSession:
        from varsity.sandbox_http import (
            create_http_session,
            route_sandbox_app,
            sandbox_app_name_from_url,
        )

        archive = await asyncio.to_thread(make_checkout_archive, checkout)
        http_transport = await create_http_session(
            base_url=route_sandbox_app(
                sandbox_app_url,
                sandbox_app or sandbox_app_name_from_url(sandbox_app_url),
            ),
            admission_id=admission.admission_id,
            checkout_archive=archive,
            private_key_pem=session_signing_key,
            deadline=deadline,
        )
        backend = RemoteSandboxBackend(
            http_transport,
            execution_id=admission.admission_id,
            deadline=deadline,
        )
        return RemoteSandboxSession(
            backend, http_transport.close, admission_id=admission.admission_id
        )

    return factory


def _format_issue_comments(comments: list[Comment]) -> str:
    """All issue comments for the planner prompt, untruncated.

    Resume notes and auditor prescriptions live there across runs;
    dropping older ones destroys context the planner needs.
    """
    if not comments:
        return ""
    lines = [
        f"Issue comments ({len(comments)}; "
        "context and prescriptions here shape the plan):"
    ]
    for comment in comments:
        author = comment.user.login if comment.user else "unknown"
        when = comment.created_at.isoformat() if comment.created_at else "unknown date"
        lines.append(f"--- {author} @ {when}\n{comment.body}")
    return "\n".join(lines)


@dataclass
class _State:
    admission: Admission
    issue: Issue | None = None
    plan: Plan | None = None
    pr: PullRequest | None = None
    # True only for a PR that already existed at admission
    # (issue #274 part 2): pushes to its branch are gated. A PR
    # this run creates is not adopted and needs no gate.
    pr_adopted: bool = False
    # Issue #284: the adopted PR's stored plan was made against a
    # different issue body than the current one; resume must
    # discard the stale plan and re-plan instead of verifying
    # against the old scope.
    plan_stale: bool = False
    head_sha: str | None = None
    tree_sha: str | None = None
    tested_tree_sha: str | None = None
    tested_fingerprint: str | None = None
    findings: list[str] = field(default_factory=list)
    stage: str = "admission"
    build_summary: str = ""
    scope_expansions: list[ScopeExpansion] = field(default_factory=list)
    test_output: str = ""
    evidence_branch: str | None = None
    evidence_error: str | None = None
    evidence: bool = False
    fence_state: str | None = None
    # One admission deadline (issue #220), computed once when the
    # claimed admission starts running, from the existing task
    # timeout budget. Every stage timeout derives from the time
    # remaining to this instant; no stage resets it.
    deadline: float = field(
        default_factory=lambda: time.monotonic() + _TASK_TIMEOUT_SECONDS
    )


@dataclass(frozen=True, kw_only=True)
class Pipeline:
    github: GitHubPipelineClient
    gate: SpendGate
    fence: KillFence
    agents: RoleAgents
    workspace_factory: WorkspaceFactory
    sandbox_factory: SandboxFactory
    config: PipelineConfig = PipelineConfig()

    # Stage -> role is declared here, at the producer, so log
    # consumers parse fields instead of inferring role from prose.
    _STAGE_ROLES = {
        "plan": "planner",
        "build": "builder",
        "review": "reviewer",
        "audit": "auditor",
    }

    @staticmethod
    def _stage(state: _State, name: str, detail: str = "") -> None:
        state.stage = name
        _LOG.info(
            "stage=%s role=%s admission=%s issue=%s#%d %s",
            name,
            Pipeline._STAGE_ROLES.get(name, "none"),
            state.admission.admission_id,
            state.admission.repo,
            state.admission.issue_number,
            detail,
        )

    async def _check_not_cancelled(self, state: _State) -> None:
        """Fence check before a billable or publishing stage (#77).

        Admission/arm checks alone let a cancelled queue admission
        keep spending and publishing until ship. Every role run,
        sandbox launch, push, PR/comment publication, and manual
        ship re-reads durable cancellation first; the queue
        runner's monitor is the backstop for a stage already in
        flight. Raises AdmissionRefusedError, which run_task
        journals as a REFUSED outcome.
        """
        await self.fence.check_not_cancelled(state.admission.admission_id)

    async def run_task(self, admission: Admission) -> TaskOutcome:
        state = _State(admission=admission)
        self._stage(state, "admission", "start")
        workspace: GitWorkspace | None = None
        try:
            await self.gate.check_admission()
            await self.fence.admit(admission.admission_id)
            state.issue = await self.github.get_issue(
                admission.repo, admission.issue_number
            )
            canonical = is_canonical_issue(state.issue.title, state.issue.body)
            if canonical != self.config.queue_canary:
                # Trust boundary, both directions: the exact
                # canonical text never runs on billable wiring, and
                # scripted wiring never runs a real issue. Either
                # mismatch is a wiring bug; stall, spend nothing.
                raise PipelineStall(
                    "queue canary selection mismatch: "
                    f"canonical_issue={canonical} "
                    f"queue_canary={self.config.queue_canary}; refusing to run"
                )
            open_prs = await self.github.list_pull_requests_by_head(
                admission.repo, admission.branch
            )
            state.pr = open_prs[0] if open_prs else None
            state.pr_adopted = state.pr is not None
            if state.pr is not None:
                state.plan_stale = await self._plan_is_stale(state)
            self._stage(state, "admission", "checks passed")
            self._stage(state, "workspace", "start")
            workspace = await self.workspace_factory(admission)
            await workspace.prepare(admission)
            self._stage(state, "workspace", "ready")
            return await self._run_cycles(state, workspace)
        except (AdmissionsBlockedError, AdmissionRefusedError) as exc:
            log_failure(state.stage, exc, admission_id=admission.admission_id)
            return await self._outcome(
                state, TaskStatus.REFUSED, stall_reason=str(exc)
            )
        except SpendLimitExceeded as exc:
            log_failure(state.stage, exc, admission_id=admission.admission_id)
            return await self._stall(
                state,
                f"budget cap refused: {exc}",
                workspace=workspace,
                error=exc,
            )
        except PipelineStall as exc:
            log_failure(state.stage, exc, admission_id=admission.admission_id)
            return await self._stall(state, str(exc), workspace=workspace)
        except Exception as exc:  # settlement needs an outcome, not a crash
            log_failure(state.stage, exc, admission_id=admission.admission_id)
            return await self._stall(
                state,
                f"{type(exc).__name__}: {exc}",
                workspace=workspace,
                error=exc,
            )
        finally:
            if workspace is not None:
                await workspace.close()

    async def _plan_is_stale(self, state: _State) -> bool:
        """Issue #284: True when the adopted PR's plan was posted
        against a different issue body than the current one.

        The plan comment carries the digest of the issue title +
        body it was planned from (see _post_plan). No stored hash
        (plans posted before this feature) resumes exactly as
        before: there is nothing to compare, so nothing is
        discarded on suspicion.
        """
        assert state.issue is not None
        comments = await self.github.list_issue_comments(
            state.admission.repo, state.issue.number
        )
        stored: str | None = None
        for comment in comments:
            # Only the crew's own plan comments count (issue #289):
            # anyone else quoting a hash line can neither suppress
            # a needed replan nor trigger an unnecessary one.
            if comment.user is None or comment.user.login != _AUTHOR_NAME:
                continue
            if not comment.body.startswith("## Crew plan"):
                continue
            for match in re.finditer(
                r"Plan body hash: ([0-9a-f]{64})", comment.body
            ):
                stored = match.group(1)
        if stored is None:
            return False
        current = generation_digest(state.issue.title, state.issue.body)
        if stored != current:
            _LOG.info(
                "plan stale admission=%s stored_hash=%s current_hash=%s; "
                "discarding adopted plan and re-planning",
                state.admission.admission_id,
                stored,
                current,
            )
            return True
        return False

    async def _run_cycles(
        self, state: _State, workspace: GitWorkspace
    ) -> TaskOutcome:
        admission = state.admission
        # A stale plan (issue body changed since it was posted)
        # is discarded: the run plans and builds from the current
        # body instead of verify-only against the old scope.
        verify_only = state.pr is not None and not state.plan_stale
        build_needed = not verify_only
        plan_needed = not verify_only
        findings: list[str] = []

        for cycle in range(1, MAX_CYCLES + 1):
            self._check_deadline(state)
            if plan_needed:
                self._stage(state, "plan", f"start cycle={cycle}")
                state.plan = await self._plan(state, workspace, findings)
                self._validate_plan(state.plan)
                plan_text = _redacted(_plan_text(state.plan))
                self._stage(
                    state,
                    "plan",
                    f"finish cycle={cycle} "
                    f"files={len(state.plan.files_touched)}\n{plan_text}",
                )
                await self._post_plan(state, cycle, plan_text)
                plan_needed = False
                build_needed = True
            # Issue #297: sync the task branch with the base
            # branch here, deterministically, before the builder
            # session is seeded -- never in the session, where a
            # builder-side merge of origin/main made the export
            # delta read main's own changed files as builder
            # changes and tripped the scope gate (#293 resume).
            # A fresh branch is a no-op; a resumed branch behind
            # main gets a real merge commit (crew identity, via
            # _git env) in the branch history; a conflict stalls
            # via SyncConflict naming the conflicted paths.
            await workspace.sync_base(admission.base_branch)
            if build_needed:
                assert state.plan is not None
                self._stage(state, "build", f"start cycle={cycle}")
                try:
                    await self._build(state, workspace, findings)
                except AdmissionRefusedError:
                    raise  # cancelled: fence owns it, no evidence push
                except SpendLimitExceeded as exc:
                    return await self._stall(
                        state,
                        f"budget cap refused: {exc}",
                        workspace=workspace,
                        error=exc,
                    )
                except PipelineStall as exc:
                    return await self._stall(
                        state, str(exc), workspace=workspace
                    )
                except Exception as exc:
                    # Builder-stage exception (e.g. output cap):
                    # _build already exported the sandbox tree
                    # into the workspace; preserve it as evidence
                    # instead of letting the wipe destroy it.
                    log_failure(
                        state.stage,
                        exc,
                        admission_id=admission.admission_id,
                    )
                    return await self._stall(
                        state,
                        f"{type(exc).__name__}: {exc}",
                        workspace=workspace,
                        error=exc,
                    )
                self._stage(
                    state,
                    "build",
                    f"finish cycle={cycle} "
                    f"summary={_redacted(state.build_summary)}",
                )
                build_needed = False

            state.head_sha = await workspace.head_sha()
            state.tree_sha = await workspace.tree_sha()
            state.tested_tree_sha = None
            state.tested_fingerprint = None

            # Issue #10 ordering: the test gate runs before any
            # push or PR exists for this head. A ready (or draft)
            # PR must never precede the suite it claims to pass,
            # and a repair head must not land on an existing PR
            # until it has passed either.
            self._stage(state, "test_gate", f"start cycle={cycle}")
            test = await self._test_gate(state, workspace)
            self._stage(
                state,
                "test_gate",
                f"finish cycle={cycle} exit={test.exit_code} "
                f"output=\n"
                f"{_redacted(test.output)}",
            )
            if test.exit_code != 0:
                state.test_output = test.output
                findings = [f"test gate failed (exit {test.exit_code}):\n{test.output}"]
                state.findings = findings
                await self._ensure_draft(state)
                if cycle == MAX_CYCLES:
                    return await self._stall(
                        state,
                        "second stall: test gate failed after repair",
                        workspace=workspace,
                    )
                if state.plan is None:
                    plan_needed = True
                build_needed = True
                continue
            state.tested_tree_sha = state.tree_sha
            state.tested_fingerprint = test.tested_fingerprint

            await self._check_not_cancelled(state)
            await self._gate_adopted_pr_push(state)
            await workspace.push(admission.branch)
            await self._ensure_pr(state)

            self._stage(state, "review", f"start cycle={cycle} head={state.head_sha}")
            verdict = await self._review(state, workspace)
            findings_text = _redacted(
                "\n".join(verdict.findings)
            )
            self._stage(
                state,
                "review",
                f"finish cycle={cycle} approved={verdict.approved} "
                f"findings={len(verdict.findings)} "
                f"fault_target={verdict.fault_target} "
                f"head={state.head_sha}\n{findings_text}",
            )
            await self._post_verdict(state, cycle, verdict)
            state.findings = list(verdict.findings)
            if verdict.approved:
                pr_url = state.pr.html_url if state.pr else "none"
                self._stage(
                    state, "ship", f"start cycle={cycle} pr={pr_url}"
                )
                shipped = await self._ship(state, workspace)
                self._stage(
                    state,
                    "ship",
                    f"finish cycle={cycle} pr={pr_url} "
                    + (
                        f"blockers={len(shipped)}\n"
                        f"{_redacted(chr(10).join(shipped))}"
                        if isinstance(shipped, list)
                        else f"status={shipped.status}"
                    ),
                )
                if not isinstance(shipped, list):
                    return shipped
                # Ship blockers the builder can repair (CI red,
                # merge conflict): same bounded repair loop as a
                # reviewer rejection, fresh approval required at
                # the new head before any later ship.
                findings = shipped
                state.findings = findings
                await self._ensure_draft(state)
                if cycle == MAX_CYCLES:
                    return await self._stall(
                        state,
                        "second stall: ship blockers after repair",
                        workspace=workspace,
                    )
                if state.plan is None:
                    plan_needed = True
                build_needed = True
                continue
            findings = list(verdict.findings) or ["reviewer rejected without findings"]
            state.findings = findings
            await self._ensure_draft(state)
            if cycle == MAX_CYCLES:
                return await self._stall(
                    state,
                    "second stall: reviewer rejected after repair",
                    workspace=workspace,
                )
            if verdict.fault_target is FaultTarget.PLAN or state.plan is None:
                plan_needed = True
            build_needed = True

        return await self._stall(
            state, "repair bound exhausted", workspace=workspace
        )

    async def _plan(
        self, state: _State, workspace: GitWorkspace, findings: list[str]
    ) -> Plan:
        await self._check_not_cancelled(state)
        await self.gate.check_admission()
        assert state.issue is not None
        files = await workspace.list_files()
        # Fail loud on fetch error: planning blind to comments is
        # the resume-after-stall hole this feed closes.
        comments = await self.github.list_issue_comments(
            state.admission.repo, state.issue.number
        )
        prompt = (
            f"Issue {state.admission.repo}#{state.issue.number}: {state.issue.title}\n\n"
            f"{state.issue.body}\n\nRepository files (first {len(files)}):\n"
            + "\n".join(files)
        )
        formatted = _format_issue_comments(comments)
        if formatted:
            prompt += "\n\n" + formatted
        if findings:
            prompt += "\n\nRepair findings to address:\n" + "\n".join(findings)
        result = await run_role(
            self.agents.planner,
            prompt,
            role=Role.PLANNER,
            streamed=Role.PLANNER in self.agents.streamed_roles,
            deps=AdmissionDeps(
                admission_id=state.admission.admission_id, role=Role.PLANNER
            ),
            timeout=self._remaining(state),
            usage_limits=NO_USAGE_LIMITS,
        )
        return result.output

    @staticmethod
    def _validate_plan(plan: Plan) -> None:
        protected = [c.path for c in plan.files_touched if is_protected_path(c.path)]
        if protected:
            raise PipelineStall(f"plan touches protected paths: {protected}")

    async def _build(
        self, state: _State, workspace: GitWorkspace, findings: list[str]
    ) -> None:
        await self._check_not_cancelled(state)
        await self.gate.check_admission()
        assert state.issue is not None and state.plan is not None
        session = await self.sandbox_factory(
            workspace.root, state.admission, state.deadline
        )
        try:
            prompt = (
                f"Issue #{state.issue.number}: {state.issue.title}\n\n{state.issue.body}\n\n"
                f"Plan:\n{state.plan.model_dump_json(indent=2)}\n\n"
                "Implement the plan. files_touched is a prediction: "
                "expand beyond it only when necessary and justify each "
                "added file in scope_expansions. Follow ponytail.md "
                "exactly as included in your instructions."
            )
            if findings:
                prompt += "\n\nRepair findings:\n" + "\n".join(findings)
            try:
                result = await run_role(
                    self.agents.builder,
                    prompt,
                    role=Role.BUILDER,
                    streamed=Role.BUILDER in self.agents.streamed_roles,
                    deps=AdmissionDeps(
                        admission_id=state.admission.admission_id,
                        role=Role.BUILDER,
                    ),
                    workspace=session.backend,
                    timeout=self._remaining(state),
                    usage_limits=NO_USAGE_LIMITS,
                )
                state.build_summary = result.output.summary
                state.scope_expansions = result.output.scope_expansions
                archive = await session.export_tree()
            except Exception as exc:
                # Evidence before session close wipes the sandbox:
                # export whatever tree the builder left into the
                # workspace so the stall push can preserve it. A
                # capture failure (dead sandbox, protected-path
                # refusal) is a finding naming what was lost; the
                # original exception always re-raises unmasked.
                state.evidence_error = (
                    f"build: {type(exc).__name__}: {exc}"
                )
                try:
                    await workspace.apply_export(
                        await session.export_tree()
                    )
                except Exception as capture_exc:
                    state.findings = [
                        *state.findings,
                        "stall evidence capture failed: "
                        f"{type(capture_exc).__name__}: {capture_exc}",
                    ]
                raise
        finally:
            await session.close()

        changed = await workspace.apply_export(archive)
        planned = {c.path for c in state.plan.files_touched}
        protected = [p for p in changed if is_protected_path(p)]
        if protected:
            raise PipelineStall(f"builder changed protected paths: {protected}")
        outside = sorted(set(changed) - planned)
        justified = {e.path for e in state.scope_expansions}
        unjustified = [p for p in outside if p not in justified]
        if unjustified:
            raise PipelineStall(
                f"builder changed paths outside plan without "
                f"justification: {unjustified}"
            )
        if not changed:
            # Issue #297: an empty session delta is not by itself
            # a stall. On a resume the branch may already carry
            # the planned diff (committed by the earlier run the
            # stall interrupted); the build stage's contract is
            # that the branch carries the planned change, not
            # that this session typed something. The cumulative
            # branch diff against the merge-base with the base
            # branch decides, under the same scope rule as the
            # session delta; anything else keeps the stall.
            cumulative = await workspace.branch_changed_paths(
                state.admission.base_branch
            )
            cumulative_unjustified = [
                p for p in sorted(set(cumulative) - planned) if p not in justified
            ]
            if not cumulative or cumulative_unjustified:
                raise PipelineStall("builder made no changes")
            return
        await workspace.commit(
            changed,
            f"Crew task #{state.admission.issue_number}: {state.issue.title}"[:120],
        )

    def _verify_pr_shape(self, state: _State, pr: PullRequest) -> None:
        """PR is the admission's branch into the admission's base.

        Re-read before every ship decision (issue #10): a PR
        retargeted to another base, or whose head ref is not the
        task branch, is not the PR the reviewer approved.
        """
        if pr.head_ref != state.admission.branch:
            raise PipelineStall(
                f"PR #{pr.number} head ref {pr.head_ref!r} is not the "
                f"task branch {state.admission.branch!r}"
            )
        if pr.base_ref != state.admission.base_branch:
            raise PipelineStall(
                f"PR #{pr.number} base {pr.base_ref!r} is not "
                f"{state.admission.base_branch!r}; refusing to ship"
            )

    async def _post_plan(
        self, state: _State, cycle: int, plan_text: str
    ) -> None:
        """Plan on the issue: PR does not exist yet on cycle 1.

        Fail loud, same as verdict: invisible plan, no build.
        """
        assert state.issue is not None
        await self._check_not_cancelled(state)
        await self.github.create_issue_comment(
            state.admission.repo,
            state.issue.number,
            f"## Crew plan — cycle {cycle}\n\n{plan_text}\n\n"
            f"Plan body hash: "
            f"{generation_digest(state.issue.title, state.issue.body)}\n",
        )

    async def _post_verdict(
        self, state: _State, cycle: int, verdict: Verdict
    ) -> None:
        """Verdict on the PR: the review record humans read.

        Fail loud: a verdict that never lands on the PR is the
        invisibility this closes. Findings redacted, not truncated.
        """
        assert state.pr is not None
        await self._check_not_cancelled(state)
        findings = _redacted(
            "\n".join(f"- {finding}" for finding in verdict.findings)
            or "- none"
        )
        body = (
            f"## Crew reviewer verdict — cycle {cycle}\n\n"
            f"- approved: {str(verdict.approved).lower()}\n"
            f"- fault_target: {verdict.fault_target}\n"
            f"- head: `{state.head_sha}`\n\n"
            f"### Review\n\n{_redacted(verdict.review)}\n\n"
            f"### Findings\n\n{findings}\n"
        )
        await self.github.create_issue_comment(
            state.admission.repo, state.pr.number, body
        )

    async def _gate_adopted_pr_push(self, state: _State) -> None:
        """Gate a head-changing push on an adopted PR (#274 part 2).

        Unlike _ensure_draft (best-effort, for the repair loop),
        this gate is authoritative and fail-closed: the PR is
        re-read, and the push proceeds only if it is open (not
        merged, not closed), on the expected head branch and base
        (_read_pr verifies shape), not auto-merge armed, and
        verified draft. A ready PR is converted to draft and
        re-read to verify draft, like the canary draft proof in
        _ship. Any other state, or a convert that fails or cannot
        be verified, stalls before the push -- never push first
        and check later. A PR created by this run is not adopted
        and is not gated.
        """
        if not state.pr_adopted:
            return
        assert state.pr is not None
        pr = await self._read_pr(state)
        if pr.is_merged or pr.is_closed:
            raise PipelineStall(
                f"adopted PR #{pr.number} is "
                f"{'merged' if pr.is_merged else 'closed'}; "
                "refusing to push to its branch"
            )
        if pr.auto_merge_armed:
            raise PipelineStall(
                f"adopted PR #{pr.number} is auto-merge armed; "
                "refusing to push to its branch"
            )
        if not pr.draft:
            await self._check_not_cancelled(state)
            try:
                await self.github.convert_pull_request_to_draft(
                    state.admission.repo, pr.number
                )
            except Exception as exc:
                raise PipelineStall(
                    f"adopted PR #{pr.number} could not be "
                    f"converted to draft before push: {exc}"
                ) from exc
            pr = await self._read_pr(state)
            if (
                pr.is_merged
                or pr.is_closed
                or pr.auto_merge_armed
                or not pr.draft
            ):
                raise PipelineStall(
                    f"adopted PR #{pr.number} could not be verified "
                    "open, unarmed, and draft before push; "
                    "refusing to push to its branch"
                )

    async def _ensure_pr(self, state: _State) -> None:
        """Open/update the draft PR. Called only after tests pass."""
        if state.pr is not None:
            state.pr = await self.github.read_pull_request(
                state.admission.repo, state.pr.number
            )
            self._verify_pr_shape(state, state.pr)
            return
        assert state.issue is not None
        await self._check_not_cancelled(state)
        body = (
            f"Closes #{state.issue.number}\n\n"
            f"{state.build_summary}\n\n"
            f"Admission: {state.admission.admission_id}"
        )
        try:
            state.pr = await self.github.create_pull_request(
                state.admission.repo,
                title=f"#{state.issue.number}: {state.issue.title}"[:256],
                head=state.admission.branch,
                base=state.admission.base_branch,
                body=body,
                draft=True,
            )
        except Exception:
            existing = await self.github.list_pull_requests_by_head(
                state.admission.repo, state.admission.branch
            )
            if not existing:
                raise
            state.pr = await self.github.read_pull_request(
                state.admission.repo, existing[0].number
            )
        self._verify_pr_shape(state, state.pr)
        if state.pr.head_sha != state.head_sha:
            raise PipelineStall(
                "PR head is not the tested head after push; "
                "refusing to review an untested head"
            )

    async def _ensure_draft(self, state: _State) -> None:
        """A PR needing repair goes (back) to draft, verified.

        Best-effort on the stall path: a convert failure must not
        mask the findings that caused the repair, so it is
        recorded as a finding instead of raised.
        """
        if state.pr is None:
            return
        try:
            pr = await self.github.read_pull_request(
                state.admission.repo, state.pr.number
            )
            state.pr = pr
            if pr.is_merged or pr.is_closed or pr.draft:
                return
            state.pr = await self.github.convert_pull_request_to_draft(
                state.admission.repo, pr.number
            )
            if not state.pr.draft:
                state.findings = [
                    *state.findings,
                    f"PR #{pr.number} could not be verified draft "
                    "before repair; it may still be ready at the "
                    "superseded head",
                ]
        except Exception as exc:
            state.findings = [
                *state.findings,
                f"converting PR to draft before repair failed: {exc}",
            ]

    async def _test_gate(
        self, state: _State, workspace: GitWorkspace
    ) -> SuiteResult:
        await self._check_not_cancelled(state)
        self._check_deadline(state)
        # Tests run against the committed candidate tree, never
        # the working copy (issue #225): materialize HEAD, ship
        # that tree to the test sandbox, and fingerprint it. The
        # sandbox reports the fingerprint it materialized; archive
        # filtering (protected files, unsafe symlinks) or any
        # other divergence makes them differ, and proof is refused
        # rather than asserted (issue #9). A repair cycle cannot
        # fix divergence, so this stalls, not retries.
        with tempfile.TemporaryDirectory() as tmp:
            materialized = Path(tmp) / "candidate"
            await workspace.materialize_candidate(materialized)
            candidate = await asyncio.to_thread(
                tree_fingerprint, materialized
            )
            session = await self.sandbox_factory(
                materialized, state.admission, state.deadline
            )
            try:
                result = await session.run_tests(
                    self.config.test_command,
                    timeout=min(
                        _TEST_TIMEOUT_SECONDS, self._remaining(state)
                    ),
                )
            finally:
                await session.close()
        if result.tested_fingerprint != candidate:
            raise PipelineStall(
                "tested-tree gate: sandbox tree fingerprint "
                f"{result.tested_fingerprint} != candidate tree "
                f"fingerprint {candidate}; the suite did not run "
                "on the exact tree to ship"
            )
        return result

    async def _review(
        self, state: _State, workspace: GitWorkspace
    ) -> Verdict:
        await self._check_not_cancelled(state)
        await self.gate.check_admission()
        assert state.issue is not None
        diff = await workspace.diff(state.admission.base_branch)
        plan_text = (
            state.plan.model_dump_json(indent=2)
            if state.plan is not None
            else "(verify-only: no plan; judge against the issue)"
        )
        prompt = (
            f"Issue #{state.issue.number}: {state.issue.title}\n\n{state.issue.body}\n\n"
            f"Plan:\n{plan_text}\n\nHead: {state.head_sha}\nTree: {state.tree_sha}\n"
            f"Tested tree: {state.tested_tree_sha}\n"
            f"Builder summary:\n{state.build_summary}\n\n"
            f"Scope expansions (files outside plan, builder-justified):\n"
            + ("\n".join(
                f"- {e.path}: {e.justification}"
                for e in state.scope_expansions
            ) or "(none)")
            + f"\n\nDiff:\n{diff}\n\n"
            "Review the diff as instructed."
        )
        result = await run_role(
            self.agents.reviewer,
            prompt,
            role=Role.REVIEWER,
            streamed=Role.REVIEWER in self.agents.streamed_roles,
            deps=AdmissionDeps(
                admission_id=state.admission.admission_id, role=Role.REVIEWER
            ),
            timeout=self._remaining(state),
            usage_limits=NO_USAGE_LIMITS,
        )
        # Typed verdict (issue #295): the fields route, the
        # `review` prose is posted to the PR unparsed.
        return result.output

    async def _read_pr(self, state: _State) -> PullRequest:
        assert state.pr is not None
        pr = await self.github.read_pull_request(
            state.admission.repo, state.pr.number
        )
        self._verify_pr_shape(state, pr)
        state.pr = pr
        return pr

    async def _approval_blocker(
        self, state: _State, pr: PullRequest, head: str
    ) -> tuple[str | None, bool]:
        """(blocker, terminal); blocker None iff approved at head.

        Terminal means polling cannot fix it: a write
        collaborator's outstanding changes-requested. Missing or
        stale-head approval is not terminal -- the approver acts
        after the PR is ready, so ship polls for it.

        The reviewer LLM's verdict is not this approval (issue
        #10): crew PRs are App-authored and approved by a write
        collaborator (muse-code-agent). Latest decisive review per
        account decides;
        COMMENTED/PENDING reviews decide nothing. An approval on
        another head, by the PR author, or by an account without
        write permission at ship time does not count, and a write
        collaborator's outstanding changes-requested blocks even
        alongside someone else's approval.
        """
        assert state.pr is not None
        reviews = await self.github.list_reviews(
            state.admission.repo, state.pr.number
        )
        latest: dict[str, Review] = {}
        for review in reviews:
            login = review.author_login
            if login is None or login == pr.author_login:
                continue
            if review.state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login] = review
        approved: list[str] = []
        stale: list[str] = []
        for login, review in sorted(latest.items()):
            permission = await self.github.collaborator_permission(
                state.admission.repo, login
            )
            if permission not in ("admin", "write"):
                continue
            if review.state == "CHANGES_REQUESTED":
                return (
                    f"collaborator {login} requested changes; PR is "
                    "ready awaiting collaborator re-review, not armed",
                    True,
                )
            if review.state == "APPROVED":
                if review.commit_id == head:
                    approved.append(login)
                else:
                    stale.append(login)
        if approved:
            return None, False
        if stale:
            return (
                "collaborator approval is for a superseded head "
                f"({', '.join(stale)}), not {head}; PR is ready "
                "awaiting collaborator approval of the reviewed "
                "head, not armed",
                False,
            )
        return (
            "no write-collaborator approval of the reviewed head "
            f"{head} on PR #{pr.number}; PR is ready awaiting "
            "collaborator approval, not armed",
            False,
        )

    @staticmethod
    def _check_state(
        pr: PullRequest, runs: list[CheckRun]
    ) -> tuple[list[str], list[str]]:
        """(blockers, waiting) for CI + mergeability at this head.

        Conclusion sets ported from the old crew's
        tools._pr_check_state: success/skipped/neutral pass;
        failure/error/cancelled/timed_out/action_required/
        startup_failure/stale block; anything else waits. No
        checks reported yet waits -- a subset or an empty list
        must never read as green on the ship path.
        """
        blockers: list[str] = []
        waiting: list[str] = []
        if pr.mergeable is False or pr.mergeable_state == "dirty":
            blockers.append("merge conflict with the base branch")
        elif pr.mergeable is None:
            waiting.append("GitHub has not confirmed mergeability")
        if not runs:
            waiting.append("no CI checks reported yet")
        for run in runs:
            conclusion = (run.conclusion or "").lower()
            if run.status == "completed" and conclusion in (
                "failure",
                "error",
                "cancelled",
                "timed_out",
                "action_required",
                "startup_failure",
                "stale",
            ):
                blockers.append(f"CI {conclusion}: {run.name}")
            elif run.status != "completed" or conclusion not in (
                "success",
                "skipped",
                "neutral",
            ):
                waiting.append(f"CI {run.status}: {run.name}")
        return blockers, waiting

    async def _sleep_watch(self, state: _State) -> bool:
        """Sleep one poll; False when the watch bound is spent.

        The bound is the remaining task time and the hard
        deadline, whichever ends first. Expiry is a pending
        outcome (READY/ARMED, journaled, issue open), never a
        blind arm and never a stall tag on delivered work.
        """
        try:
            self.gate.check_deadline()
        except AdmissionsBlockedError:
            return False
        remaining = state.deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(self.config.ship_poll_seconds, remaining))
        return True

    async def _watch_checks(
        self, state: _State, head: str
    ) -> tuple[str, list[str]]:
        """Watch CI at the approved head: green/blocked/pending/
        merged/closed. Port of the old crew's _wait_for_checks,
        which waited for the exact pushed head to turn green
        before arming, bounded by the delivery limits."""
        while True:
            await self._check_not_cancelled(state)
            pr = await self._read_pr(state)
            if pr.head_sha != head:
                raise PipelineStall(
                    "PR head moved during CI watch; refusing to "
                    "ship an unreviewed head"
                )
            if pr.is_merged:
                return "merged", []
            if pr.is_closed:
                return "closed", []
            runs = await self.github.list_check_runs(
                state.admission.repo, head
            )
            blockers, waiting = self._check_state(pr, runs)
            if blockers:
                return "blocked", blockers
            if not waiting:
                return "green", []
            if not await self._sleep_watch(state):
                return "pending", waiting

    async def _watch_approval(
        self, state: _State, head: str
    ) -> tuple[str, str | None]:
        """Poll for collaborator approval at the reviewed head.

        The approver acts after the PR is ready, so a single
        check at ship time always races them. Same watch bound
        and cadence as _watch_checks. Returns (kind, blocker):
        approved / changes_requested (terminal, stop polling) /
        pending (bound spent) / merged / closed.
        """
        while True:
            await self._check_not_cancelled(state)
            pr = await self._read_pr(state)
            if pr.head_sha != head:
                raise PipelineStall(
                    "PR head moved during approval watch; refusing "
                    "to ship an unreviewed head"
                )
            if pr.is_merged:
                return "merged", None
            if pr.is_closed:
                return "closed", None
            blocker, terminal = await self._approval_blocker(
                state, pr, head
            )
            if blocker is None:
                return "approved", None
            if terminal:
                return "changes_requested", blocker
            if not await self._sleep_watch(state):
                return "pending", blocker

    async def _watch_armed(
        self, state: _State, head: str
    ) -> TaskOutcome:
        """Watch an armed PR to merged/closed, or report ARMED
        pending when the watch bound is spent. Armed is journaled
        as armed, never as merged; the issue stays open and the
        fence record owns the arm for kill/reconcile."""
        while True:
            await self._check_not_cancelled(state)
            pr = await self._read_pr(state)
            if pr.head_sha != head:
                return await self._stall(
                    state,
                    "PR head moved after arming; review the new head",
                )
            if pr.is_merged:
                return await self._outcome(state, TaskStatus.MERGED)
            if pr.is_closed:
                return await self._outcome(state, TaskStatus.CLOSED_UNMERGED)
            if not pr.auto_merge_armed:
                return await self._stall(
                    state,
                    "auto-merge is no longer armed and the PR is "
                    "not merged; refusing to re-arm over a disarm",
                )
            if not await self._sleep_watch(state):
                state.findings = [
                    *state.findings,
                    "auto-merge armed at the approved head; merge "
                    "not yet verified when the watch bound expired. "
                    "Pending delivery: revisit until merged, "
                    "closed, or disarmed; the issue stays open",
                ]
                return await self._outcome(state, TaskStatus.ARMED)

    async def _ship(
        self, state: _State, workspace: GitWorkspace
    ) -> TaskOutcome | list[str]:
        """Ship, or return builder-repairable ship blockers.

        Deliberate choice (issue #10): with arming off, delivery
        is a human/collaborator merge handoff (READY). With
        arming on, delivery is verified fenced shipping: mark
        ready -> verify collaborator approval at head -> watch
        CI green -> fence-arm -> watch to merged. An arm failure
        decides from PR state reads only and never falls back to
        a direct merge. Pending approval/CI
        is READY, pending merge is ARMED; both are journaled
        outcomes with the issue left open for revisit, and
        `Closes #...` in the PR body is never the verification.
        A verified draft that was never marked ready -- the
        queue canary, or the hard deadline passing before
        mark-ready -- is VERIFIED_DRAFT, not READY.
        """
        assert state.pr is not None
        head = await workspace.head_sha()
        tree = await workspace.tree_sha()
        # Re-measure the ship tree against the fingerprint measured
        # in the test sandbox; comparing git tree SHAs alone was
        # the tautology issue #9 removes.
        ship_fingerprint = await asyncio.to_thread(
            tree_fingerprint, workspace.root
        )
        if (
            state.tested_tree_sha != tree
            or state.head_sha != head
            or state.tested_fingerprint != ship_fingerprint
        ):
            return await self._stall(
                state, "tested-tree gate: reviewed/tested tree is not the ship tree"
            )
        pr = await self._read_pr(state)
        if pr.head_sha != head:
            return await self._stall(
                state, "PR head moved after review; refusing to arm unreviewed head"
            )
        if self.config.queue_canary:
            # Scripted canary ship = verified draft, full stop.
            # Never mark ready, never arm, whatever the arming
            # switch says; the operator script verifies this
            # marker + the draft PR, then cleans both up.
            if pr.is_merged or pr.is_closed:
                return await self._stall(
                    state,
                    "queue canary PR merged/closed before draft proof",
                )
            await self._check_not_cancelled(state)
            if not pr.draft:
                pr = await self.github.convert_pull_request_to_draft(
                    state.admission.repo, pr.number
                )
                state.pr = pr
                self._verify_pr_shape(state, pr)
            if pr.draft is not True or pr.head_sha != head:
                return await self._stall(
                    state,
                    "queue canary PR could not be verified draft "
                    "at the reviewed head",
                )
            _LOG.info(
                "%s",
                format_marker(
                    "pr_draft",
                    admission=state.admission.admission_id,
                    issue=(
                        f"{state.admission.repo}"
                        f"#{state.admission.issue_number}"
                    ),
                    pr=pr.number,
                    head=head,
                ),
            )
            state.findings = [
                *state.findings,
                "queue canary: PR verified draft at the reviewed "
                "head; arming forced off, operator cleanup closes "
                "the PR and issue",
            ]
            return await self._outcome(state, TaskStatus.VERIFIED_DRAFT)
        if pr.is_merged:
            return await self._outcome(state, TaskStatus.MERGED)
        if pr.is_closed:
            return await self._outcome(state, TaskStatus.CLOSED_UNMERGED)
        already_armed = pr.auto_merge_armed

        if self.config.auto_merge_arming:
            # Past the hard deadline, refuse to ship: outcome is
            # REFUSED via run_task, PR stays open and unarmed for
            # the owner (issue #19). Already-merged/closed above
            # are not shipping, so they stand.
            self._check_deadline(state)
        else:
            try:
                self.gate.check_deadline()
            except AdmissionsBlockedError:
                state.findings = [
                    *state.findings,
                    "hard deadline passed; PR left as-is at the "
                    "reviewed head, awaiting manual merge",
                ]
                return await self._outcome(state, TaskStatus.VERIFIED_DRAFT)

        await self._check_not_cancelled(state)
        # Mark ready only now: tests passed and the reviewer
        # verdict approved this head. The old crew marked ready
        # in record_sign_off after approval; here the LLM verdict
        # and the collaborator approval are separate, and ready
        # is what asks the collaborator to approve.
        if pr.draft:
            try:
                pr = await self.github.mark_pull_request_ready(
                    state.admission.repo, pr.number
                )
                state.pr = pr
                self._verify_pr_shape(state, pr)
            except Exception:
                pr = await self._read_pr(state)
                if pr.draft:
                    raise
            if pr.head_sha != head or pr.draft:
                return await self._stall(
                    state,
                    "mark-ready verification failed: PR is not "
                    "ready at the reviewed head",
                )

        if not self.config.auto_merge_arming:
            state.findings = [
                *state.findings,
                "auto-merge arming is off "
                "(VARSITY_AUTO_MERGE_ARMING is not 'on'); PR is ready "
                "at the reviewed head, awaiting collaborator "
                "approval and manual merge",
            ]
            return await self._outcome(state, TaskStatus.READY)

        kind, blocker = await self._watch_approval(state, head)
        if kind == "merged":
            return await self._outcome(state, TaskStatus.MERGED)
        if kind == "closed":
            return await self._outcome(state, TaskStatus.CLOSED_UNMERGED)
        if blocker is not None:
            if kind == "pending":
                blocker = (
                    f"{blocker}; approval still pending when the "
                    "watch bound expired. PR is ready, not armed; "
                    "re-admit the issue to revisit shipping, or "
                    "merge manually"
                )
            state.findings = [*state.findings, blocker]
            if already_armed:
                state.findings = [
                    *state.findings,
                    "PR is already armed without verified "
                    "collaborator approval; disarm it through the "
                    "kill fence or manually -- not repaired over "
                    "a live arm",
                ]
                return await self._outcome(state, TaskStatus.ARMED)
            return await self._outcome(state, TaskStatus.READY)

        kind, detail = await self._watch_checks(state, head)
        if kind == "merged":
            return await self._outcome(state, TaskStatus.MERGED)
        if kind == "closed":
            return await self._outcome(state, TaskStatus.CLOSED_UNMERGED)
        if kind == "blocked":
            if already_armed:
                state.findings = [
                    *state.findings,
                    *detail,
                    "PR is already armed with CI/merge blockers; "
                    "it will not merge until they clear or it is "
                    "disarmed -- not repaired over a live arm",
                ]
                return await self._outcome(state, TaskStatus.ARMED)
            return detail
        if kind == "pending":
            state.findings = [
                *state.findings,
                "collaborator approval verified at the reviewed "
                "head; CI still pending when the watch bound "
                f"expired ({'; '.join(detail)}). PR is ready, "
                "not armed; re-admit the issue to revisit "
                "shipping, or merge manually",
            ]
            status = TaskStatus.ARMED if already_armed else TaskStatus.READY
            return await self._outcome(state, status)

        # CI green at the approved head. Re-verify approval and
        # PR shape: an approval dismissed or a base retargeted
        # during the CI watch must not ship.
        pr = await self._read_pr(state)
        if pr.head_sha != head or pr.draft:
            return await self._stall(
                state, "PR changed during CI watch; refusing to ship"
            )
        if pr.is_merged:
            return await self._outcome(state, TaskStatus.MERGED)
        if pr.is_closed:
            return await self._outcome(state, TaskStatus.CLOSED_UNMERGED)
        blocker, _ = await self._approval_blocker(state, pr, head)
        if blocker is not None:
            state.findings = [*state.findings, blocker]
            status = TaskStatus.ARMED if already_armed else TaskStatus.READY
            return await self._outcome(state, status)
        if already_armed or pr.auto_merge_armed:
            return await self._watch_armed(state, head)

        self._check_deadline(state)
        try:
            record = await self.fence.arm_auto_merge(
                state.admission.admission_id,
                repo=state.admission.repo,
                pr_number=pr.number,
                head_sha=head,
            )
            state.fence_state = record.state.value
        except AdmissionRefusedError as exc:
            pr = await self._read_pr(state)
            if pr.is_merged:
                state.fence_state = FenceState.ALREADY_MERGED.value
                return await self._outcome(
                    state,
                    TaskStatus.ALREADY_MERGED,
                    stall_reason=f"ALREADY_MERGED: cancel raced the arm: {exc}",
                )
            raise
        except Exception as exc:
            # Arm refused or response lost. The fence record is
            # ARMING with the PR recorded, so ship intent is
            # durable either way; state reads decide. No direct
            # merge outside the fence: a merged read is MERGED,
            # an armed read watches, anything else stalls.
            pr = await self._read_pr(state)
            if pr.is_merged:
                return await self._outcome(state, TaskStatus.MERGED)
            if pr.auto_merge_armed:
                return await self._watch_armed(state, head)
            return await self._stall(
                state,
                f"arm auto-merge failed: {exc}; no direct merge "
                "was attempted",
            )
        return await self._watch_armed(state, head)

    async def _stall(
        self,
        state: _State,
        reason: str,
        *,
        workspace: GitWorkspace | None = None,
        error: Exception | None = None,
    ) -> TaskOutcome:
        if error is not None and state.evidence_error is None:
            state.evidence_error = (
                f"{state.stage}: {type(error).__name__}: {error}"
            )
        if workspace is not None:
            # Any stall with a workspace: preserve what was left
            # before the wipe, whatever stage failed. A push
            # failure is a finding, never a mask for the stall.
            state.evidence = True
            branch = stall_branch_name(
                state.admission.issue_number, state.admission.admission_id
            )
            try:
                await self._check_not_cancelled(state)
                await workspace.push_stall_evidence(
                    branch,
                    f"WIP stall evidence #{state.admission.issue_number}: "
                    f"{reason}"[:120],
                )
                state.evidence_branch = branch
            except Exception as exc:
                state.findings = [
                    *state.findings,
                    f"stall evidence push failed: {type(exc).__name__}: {exc}",
                ]
        prescription = await self._audit(state, reason)
        return await self._outcome(
            state,
            TaskStatus.STALLED,
            stall_reason=reason,
            prescription=prescription,
        )

    async def _audit(self, state: _State, reason: str) -> Prescription | None:
        if state.issue is None:
            return None
        try:
            await self._check_not_cancelled(state)
            await self.gate.check_admission()
            self._stage(state, "audit", "start")
            prompt = (
                f"Issue #{state.issue.number}: {state.issue.title}\n\n"
                f"{state.issue.body}\n\nStall: {reason}\n"
                f"Findings:\n" + "\n".join(state.findings)
                + "\nPlan:\n"
                + (
                    state.plan.model_dump_json(indent=2)
                    if state.plan is not None
                    else "(none)"
                )
            )
            result = await run_role(
                self.agents.auditor,
                prompt,
                role=Role.AUDITOR,
                streamed=Role.AUDITOR in self.agents.streamed_roles,
                deps=AdmissionDeps(
                    admission_id=state.admission.admission_id, role=Role.AUDITOR
                ),
                timeout=self._remaining(state),
                usage_limits=NO_USAGE_LIMITS,
            )
            return result.output
        except Exception as exc:
            # Original stall stands; auditor never masks it. The
            # failure itself is evidence: record why there is no
            # prescription instead of silently returning null.
            _LOG.warning(
                "auditor failed admission=%s: %s: %s",
                state.admission.admission_id,
                type(exc).__name__,
                exc,
            )
            state.findings = [
                *state.findings,
                f"auditor failed, no prescription: "
                f"{type(exc).__name__}: {exc}",
            ]
            return None

    async def _outcome(
        self,
        state: _State,
        status: TaskStatus,
        *,
        stall_reason: str | None = None,
        prescription: Prescription | None = None,
    ) -> TaskOutcome:
        cost_by_role: dict[str, Decimal] = {}
        estimated_by_role: dict[str, bool] = {}
        malformed_events = 0
        total = Decimal(0)
        cost_unknown = False
        if self.config.queue_canary:
            # Scripted FunctionModels only (gate=None wiring is
            # enforced in build_role_agents): no provider call
            # exists, so $0 is known exactly -- not a missing
            # ledger entry dressed up as zero.
            cost_by_role = {
                role.value: Decimal(0)
                for role in (
                    Role.PLANNER,
                    Role.BUILDER,
                    Role.REVIEWER,
                    Role.AUDITOR,
                )
            }
            state.findings = [
                *state.findings,
                "queue canary: scripted models, model cost $0 known",
            ]
        else:
            try:
                report = await self.gate.cost_report(state.admission.admission_id)
                malformed_events = report.malformed_events
                admission_cost = report.by_admission.get(state.admission.admission_id)
                if admission_cost is None:
                    cost_unknown = True
                    state.findings = [
                        *state.findings,
                        "cost unknown: no ledger entry for this admission; "
                        "total_cost_usd is not evidence of zero spend",
                    ]
                else:
                    cost_by_role = {
                        role: bucket.usd
                        for role, bucket in sorted(admission_cost.by_role.items())
                    }
                    estimated_by_role = {
                        role: bucket.estimated
                        for role, bucket in sorted(admission_cost.by_role.items())
                    }
                    total = admission_cost.usd
            except Exception as exc:
                cost_unknown = True
                state.findings = [
                    *state.findings,
                    f"cost unknown: cost report unavailable "
                    f"({type(exc).__name__}: {exc}); "
                    "total_cost_usd is not evidence of zero spend",
                ]
            # Recorded entries are a subtotal while this admission's
            # unresolved-request flag stands: a later request may have
            # billed without a ledger entry (issue #82). A flag read
            # failure is unknown, never exact.
            try:
                unresolved = await self.gate.unresolved_for(
                    state.admission.admission_id
                )
            except Exception as exc:
                unresolved = None
                if not cost_unknown:
                    cost_unknown = True
                    state.findings = [
                        *state.findings,
                        "cost unknown: unresolved-request flag unreadable "
                        f"({type(exc).__name__}: {exc}); recorded "
                        "total_cost_usd is a subtotal, not an exact total",
                    ]
            if unresolved is not None and not cost_unknown:
                cost_unknown = True
                state.findings = [
                    *state.findings,
                    "cost unknown: unresolved model request "
                    f"{unresolved.request_id} (role {unresolved.role}) "
                    "may have billed without a ledger entry; recorded "
                    "total_cost_usd is a subtotal, not an exact total",
                ]
        _LOG.info(
            "stage=settle role=none admission=%s issue=%s#%d status=%s pr=%s "
            "total_cost_usd=%s cost_unknown=%s final_stage=%s",
            state.admission.admission_id,
            state.admission.repo,
            state.admission.issue_number,
            status,
            state.pr.number if state.pr else None,
            total,
            cost_unknown,
            state.stage,
        )
        return TaskOutcome(
            status=status,
            admission_id=state.admission.admission_id,
            repo=state.admission.repo,
            issue_number=state.admission.issue_number,
            task_branch=state.admission.branch,
            pr_number=state.pr.number if state.pr else None,
            pr_url=state.pr.html_url if state.pr else None,
            head_sha=state.head_sha,
            tree_sha=state.tree_sha,
            tested_tree_sha=state.tested_tree_sha,
            tested_fingerprint=state.tested_fingerprint,
            cost_by_role=cost_by_role,
            estimated_by_role=estimated_by_role,
            malformed_events=malformed_events,
            cost_unknown=cost_unknown,
            total_cost_usd=total,
            findings=state.findings,
            stall_reason=stall_reason,
            prescription=prescription,
            evidence_branch=state.evidence_branch,
            evidence_report=(
                _redacted(state.build_summary)
                if state.evidence and state.build_summary
                else None
            ),
            evidence_test_output=(
                _redacted(state.test_output)
                if state.evidence and state.test_output
                else None
            ),
            evidence_error=(
                _redacted(state.evidence_error)
                if state.evidence and state.evidence_error
                else None
            ),
            fence_state=state.fence_state,
        )

    def _remaining(self, state: _State) -> float:
        remaining = state.deadline - time.monotonic()
        if remaining <= 0:
            raise PipelineStall("task time limit exceeded")
        return remaining

    def _check_deadline(self, state: _State) -> None:
        # Both clocks: hang-safety task timeout (above) and the
        # absolute hard deadline. A run admitted before the cutoff
        # must not test or ship after it (issue #19).
        self.gate.check_deadline()
        self._remaining(state)


async def run_task(admission: Admission, pipeline: Pipeline) -> TaskOutcome:
    """Module entrypoint; slice C constructs the Pipeline once."""
    return await pipeline.run_task(admission)
