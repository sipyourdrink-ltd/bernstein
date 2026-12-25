"""Cleanup must not remove files and repositories that ``git status`` does not mention.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bernstein.core.git.worktree import WorktreeManager, WorktreeSetupConfig
from tests.unit._human_work_helpers import (
    SWEEPS,
    _all_saved,
    _clone_of_a_release,
    _commit,
    _drain,
    _git,
    _identity,
    _saved,
    _worktree,
)
from tests.unit._human_work_helpers import own_ignore_list as own_ignore_list
from tests.unit._human_work_helpers import repo as repo
from tests.unit._human_work_helpers import repo_with_deps as repo_with_deps

if TYPE_CHECKING:
    from collections.abc import Callable


# --- What git does not mention -----------------------------------------------------------------


@pytest.mark.parametrize("sweep", SWEEPS)
@pytest.mark.parametrize("name", ["auth/login.py", ".env", ".claude/settings.local.json", ".sdd/notes.md"])
def test_a_new_file_that_only_our_list_hides_is_saved(repo: Path, own_ignore_list: Path, sweep: str, name: str) -> None:
    (repo / ".gitignore").unlink()
    _git(repo, "commit", "-am", "ignore nothing")
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (repo / ".sdd" / "worktrees" / ".locks" / "s-1.lock").unlink()
    file = worktree / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"only copy\n")
    assert _git(worktree, "status", "--porcelain") == ""

    SWEEPS[sweep](repo)

    if worktree.exists():
        assert sweep in {"hygiene", "gc"}
        assert file.read_bytes() == b"only copy\n"
    else:
        assert _saved(repo, "untracked.json") == {name: b"only copy\n"}


def test_a_file_that_the_person_ignores_as_well_goes(repo: Path, own_ignore_list: Path) -> None:
    own_ignore_list.write_text(".env\n", encoding="utf-8")
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = manager.create("s-1")
    (worktree / ".env").write_bytes(b"ignored\n")

    manager.cleanup("s-1")

    assert not worktree.exists()
    assert not (repo / ".sdd" / "runtime" / "salvage").exists()


@pytest.mark.parametrize("edited", [True, False])
def test_a_file_we_copied_into_the_worktree_is_saved_only_when_edited(repo: Path, edited: bool) -> None:
    (repo / "bernstein.yaml").write_bytes(b"theirs\n")
    manager = WorktreeManager(repo, WorktreeSetupConfig(copy_files=("bernstein.yaml",)), salvage_push=False)
    copy = manager.create("s-1") / "bernstein.yaml"
    assert copy.read_bytes() == b"theirs\n"
    if edited:
        copy.write_bytes(b"only copy\n")

    manager.cleanup("s-1")

    assert not copy.exists()
    if edited:
        assert _saved(repo, "untracked.json") == {"bernstein.yaml": b"only copy\n"}
    else:
        assert not (repo / ".sdd" / "runtime" / "salvage").exists()


@pytest.mark.parametrize("sweep", SWEEPS)
def test_no_sweep_removes_a_repository_in_an_ignored_directory(repo: Path, sweep: str) -> None:
    (repo / ".gitignore").write_text(".sdd/\n.claude/\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ignore .claude")
    worktree = _worktree(repo)
    inner = worktree / ".claude" / "worktrees" / "sub"
    _git(worktree, "worktree", "add", "-b", "sub", str(inner))
    (inner / "local.cfg").write_bytes(b"only copy\n")
    assert _git(worktree, "status", "--porcelain") == ""

    SWEEPS[sweep](repo)

    assert (inner / "local.cfg").read_bytes() == b"only copy\n"


def test_a_pushed_clone_in_an_ignored_directory_does_not_keep_the_worktree(repo: Path) -> None:
    (repo / ".gitignore").write_text(".sdd/\ndeps/\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ignore deps")
    worktree = _worktree(repo)
    _git(worktree, "clone", str(repo), "deps/tool")

    assert _drain(repo) == 1


@pytest.mark.parametrize("sweep", SWEEPS)
def test_edits_that_git_put_aside_keep_the_worktree(repo: Path, sweep: str) -> None:
    worktree = _worktree(repo)
    _git(worktree, "switch", "-c", "other")
    (worktree / "docs" / "guide.md").write_text("other\n", encoding="utf-8")
    _git(worktree, "commit", "-am", "other")
    _git(worktree, "switch", "agent/s-1")
    (worktree / "docs" / "guide.md").write_text("agent\n", encoding="utf-8")
    _git(worktree, "commit", "-am", "agent")
    (worktree / "local.cfg").write_text("only copy\n", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        _git(worktree, "merge", "--autostash", "other")
    assert (worktree / "local.cfg").read_text(encoding="utf-8") == "committed\n"

    SWEEPS[sweep](repo)

    _git(worktree, "merge", "--abort")
    assert (worktree / "local.cfg").read_text(encoding="utf-8") == "only copy\n"


# --- Repositories that git does not mention ---------------------------------------------------


def _autostash_in_a_clone(repo: Path, worktree: Path) -> Path:
    clone = _clone_of_a_release(repo, worktree)
    _git(clone, *_identity("checkout", "-b", "other", "HEAD~1"))
    (clone / "docs" / "guide.md").write_text("other\n", encoding="utf-8")
    _git(clone, *_identity("commit", "--no-gpg-sign", "-am", "other"))
    _git(clone, "push", "origin", "other")
    _git(clone, "checkout", "-b", "mine", "v1")
    (clone / "docs" / "guide.md").write_text("mine\n", encoding="utf-8")
    _git(clone, *_identity("commit", "--no-gpg-sign", "-am", "mine"))
    _git(clone, "push", "origin", "mine")
    (clone / "local.cfg").write_text("only copy\n", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        _git(clone, *_identity("merge", "--autostash", "other"))
    _git(clone, "checkout", "--ours", "docs/guide.md")
    _git(clone, "add", "docs/guide.md")
    return clone


def _repository_over_tracked_files(_repo: Path, worktree: Path) -> Path:
    inner = worktree / "docs"
    _git(inner, "init", "-b", "main")
    _git(inner, "add", "-A")
    _git(inner, *_identity("commit", "--no-gpg-sign", "-m", "only copy"))
    return inner


def _worktree_of_a_clone(repo: Path, worktree: Path) -> Path:
    clone = _clone_of_a_release(repo, worktree)
    inner = worktree / "deps" / "tool-2"
    _git(clone, "worktree", "add", "-b", "mine", str(inner))
    _commit(inner)
    return inner


@pytest.mark.parametrize("sweep", SWEEPS)
@pytest.mark.parametrize(
    "work", [_autostash_in_a_clone, _repository_over_tracked_files, _worktree_of_a_clone], ids=lambda w: w.__name__
)
def test_work_in_a_repository_that_git_does_not_mention_keeps_the_worktree(
    repo_with_deps: Path, sweep: str, work: Callable[[Path, Path], Path]
) -> None:
    worktree = _worktree(repo_with_deps)
    inner = work(repo_with_deps, worktree)
    assert _git(worktree, "status", "--porcelain") == ""

    SWEEPS[sweep](repo_with_deps)

    assert (inner / ".git").exists()


def _empty(_repo: Path, inner: Path) -> None:
    _git(inner.parent, "init", str(inner))


def _fetched_by_id(repo: Path, inner: Path) -> None:
    """What tools do that pin a dependency to a commit. No branch or tag names it."""
    _empty(repo, inner)
    _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    _git(inner, "fetch", "--depth", "1", repo.as_uri(), _git(repo, "rev-parse", "HEAD~1"))
    _git(inner, "checkout", "FETCH_HEAD")


def _shallow(repo: Path, inner: Path) -> None:
    _git(repo, "clone", "--depth", "1", repo.as_uri(), str(inner))
    _git(inner, "checkout", "--detach")


@pytest.mark.parametrize("place", ["deps/tool", "visible/tool"])
@pytest.mark.parametrize("make", [_empty, _fetched_by_id, _shallow])
@pytest.mark.parametrize("sweep", ["stale", "session", "drain", "spawner"])
def test_a_repository_with_nothing_of_its_own_does_not_keep_the_worktree(
    repo_with_deps: Path, sweep: str, make: Callable[[Path, Path], None], place: str
) -> None:
    worktree = _worktree(repo_with_deps)
    (worktree / place).parent.mkdir()
    make(repo_with_deps, worktree / place)

    SWEEPS[sweep](repo_with_deps)

    assert not worktree.exists()


@pytest.mark.parametrize("make", [_fetched_by_id, _shallow])
def test_a_commit_on_top_of_a_shallow_history_keeps_the_worktree(
    repo_with_deps: Path, make: Callable[[Path, Path], None]
) -> None:
    worktree = _worktree(repo_with_deps)
    inner = worktree / "deps" / "tool"
    inner.parent.mkdir()
    make(repo_with_deps, inner)
    _commit(inner)

    assert _drain(repo_with_deps) == 0
    assert _git(inner, "log", "-1", "--format=%s") == "x"


def test_a_clean_worktree_of_the_project_inside_does_not_keep_the_worktree(repo_with_deps: Path) -> None:
    """Its branch stays in the project, also when it is not pushed."""
    worktree = _worktree(repo_with_deps)
    inner = worktree / "deps" / "sub"
    _git(worktree, "worktree", "add", "-b", "sub", str(inner))
    _commit(inner)

    assert _drain(repo_with_deps) == 1
    assert _git(repo_with_deps, "log", "-1", "--format=%s", "sub") == "x"


@pytest.mark.parametrize("sweep", SWEEPS)
@pytest.mark.parametrize("name", [".env", "auth/login.py"])
@pytest.mark.parametrize("place", ["deps/sub", "visible/sub", "../sub"])
def test_a_file_that_a_worktree_made_in_ours_hides_survives(
    repo_with_deps: Path, own_ignore_list: Path, sweep: str, name: str, place: str
) -> None:
    """``git worktree add`` copies our exclude setting, so ``git add -A`` leaves the file out there as well."""
    repo = repo_with_deps
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (repo / ".sdd" / "worktrees" / ".locks" / "s-1.lock").unlink()
    inner = Path(os.path.normpath(worktree / place))
    _git(worktree, "worktree", "add", "-b", "sub", str(inner))
    (inner / name).parent.mkdir(exist_ok=True)
    (inner / name).write_bytes(b"only copy\n")
    assert _git(inner, "status", "--porcelain") == ""

    SWEEPS[sweep](repo)

    if inner.exists():
        assert (inner / name).read_bytes() == b"only copy\n"
    else:
        assert b"only copy\n" in {content for _name, content in _all_saved(repo)}


def test_a_hidden_file_in_a_worktree_of_a_clone_inside_ours_survives(repo_with_deps: Path) -> None:
    """Bernstein also ran in the clone, and its worktree there has an exclude list of its own."""
    worktree = _worktree(repo_with_deps)
    clone = _clone_of_a_release(repo_with_deps, worktree)
    inner = WorktreeManager(clone, salvage_push=False).create("s-9")
    (inner / ".env").write_bytes(b"only copy\n")

    assert _drain(repo_with_deps) == 0

    assert (inner / ".env").read_bytes() == b"only copy\n"
