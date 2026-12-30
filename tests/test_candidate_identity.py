"""Candidate identity (issue #225): tested tree == committed tree.

Four parts: committed-tree materialization, one archive/symlink/
.env policy both directions, machine-readable (-z) git paths, and
branch-lookup cardinality.
"""

import os
import subprocess
from pathlib import Path

import pytest

from varsity.pipeline import (
    LocalGitWorkspace,
    PipelineStall,
    parse_branch_lookup,
)
from varsity.sandbox_worker import (
    export_tree_archive,
    extract_tree_archive,
    make_checkout_archive,
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


async def _no_token() -> str:
    raise AssertionError("no network operation expected")


def _repo(tmp_path: Path) -> LocalGitWorkspace:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "app.py").write_text("print('committed')\n")
    script = root / "run.sh"
    script.write_text("#!/bin/sh\ntrue\n")
    script.chmod(0o755)
    os.symlink("app.py", root / "link.py")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return LocalGitWorkspace(root, token_provider=_no_token)


async def test_materialize_candidate_is_committed_tree_only(
    tmp_path: Path,
) -> None:
    workspace = _repo(tmp_path)
    root = workspace.root
    # Dirty workspace: uncommitted edit, staged-but-uncommitted
    # file, untracked file, committed file deleted in worktree.
    (root / "app.py").write_text("print('dirty')\n")
    (root / "staged.py").write_text("staged\n")
    _git(root, "add", "staged.py")
    (root / "untracked.py").write_text("untracked\n")
    (root / "run.sh").unlink()

    dest = tmp_path / "candidate"
    await workspace.materialize_candidate(dest)

    assert (dest / "app.py").read_text() == "print('committed')\n"
    assert not (dest / "staged.py").exists()
    assert not (dest / "untracked.py").exists()
    assert (dest / "run.sh").exists()
    assert os.access(dest / "run.sh", os.X_OK)
    assert (dest / "link.py").is_symlink()
    assert os.readlink(dest / "link.py") == "app.py"
    assert not (dest / ".git").exists()
    # Workspace itself untouched by materialization.
    assert (root / "app.py").read_text() == "print('dirty')\n"


def test_archive_policy_same_both_directions(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "app.py").write_text("print('hi')\n")
    (tree / ".env").write_text("SECRET=x\n")
    (tree / "src" / ".env.local").write_text("SECRET=y\n")
    (tree / "id_rsa").write_text("key\n")
    # Escaping and absolute symlinks: dropped both directions.
    os.symlink("../../etc/passwd", tree / "escape")
    os.symlink("/etc/passwd", tree / "absolute")
    # In-tree symlink through .. : kept, and extract accepts what
    # the exporter included (same verdict both sides).
    os.symlink("../app.py", tree / "src" / "link.py")

    for archive in (make_checkout_archive(tree), export_tree_archive(tree)):
        dest = tmp_path / f"out-{len(archive)}"
        extract_tree_archive(archive, dest)
        assert (dest / "app.py").exists()
        assert not (dest / ".env").exists()
        assert not (dest / "src" / ".env.local").exists()
        assert not (dest / "id_rsa").exists()
        assert not (dest / "escape").is_symlink()
        assert not (dest / "absolute").is_symlink()
        assert os.readlink(dest / "src" / "link.py") == "../app.py"


def test_extract_refuses_escaping_link(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("x\n")
    archive = export_tree_archive(tree)
    # Hand-build the escaping variant the exporter would never emit:
    # extract is the trust boundary and must refuse it itself.
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("src/link.py")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../etc/passwd"
        tar.addfile(info)
    with pytest.raises(ValueError, match="escapes"):
        extract_tree_archive(buffer.getvalue(), tmp_path / "dest")
    extract_tree_archive(archive, tmp_path / "ok")


async def test_git_paths_with_space_quote_newline(tmp_path: Path) -> None:
    workspace = _repo(tmp_path)
    root = workspace.root
    weird = 'sp ace "quoted".py'
    newline = "line\nbreak.py"
    (root / weird).write_text("weird\n")
    (root / newline).write_text("newline\n")

    changed = await workspace._changed_paths()
    assert weird in changed
    assert newline in changed

    head = await workspace.commit([weird, newline], "add weird names")
    assert head is not None
    listed = await workspace.list_files()
    assert weird in listed
    assert newline in listed


def test_branch_lookup_cardinality() -> None:
    branch = "crew/task-1"
    sha = "a" * 40
    # 0 tokens: absent.
    assert parse_branch_lookup("", branch) is False
    # 2 tokens, exact ref: present.
    assert parse_branch_lookup(f"{sha}\trefs/heads/{branch}\n", branch) is True
    # 1 token: malformed.
    with pytest.raises(PipelineStall, match="branch lookup"):
        parse_branch_lookup(f"{sha}\n", branch)
    # 3 tokens: malformed.
    with pytest.raises(PipelineStall, match="branch lookup"):
        parse_branch_lookup(f"{sha} refs/heads/{branch} extra\n", branch)
    # 4 tokens: two matches (tail-match decoy) -- never guess.
    with pytest.raises(PipelineStall, match="branch lookup"):
        parse_branch_lookup(
            f"{sha}\trefs/heads/{branch}\n{sha}\trefs/heads/x/refs/heads/{branch}\n",
            branch,
        )
    # 2 tokens naming a decoy ref only: not this branch.
    with pytest.raises(PipelineStall, match="branch lookup"):
        parse_branch_lookup(f"{sha}\trefs/heads/x/refs/heads/{branch}\n", branch)
