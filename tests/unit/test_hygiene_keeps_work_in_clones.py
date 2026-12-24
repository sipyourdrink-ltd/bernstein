"""Cleanup must not remove work in clones and submodules, in worktrees that people made, or in tickets.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from bernstein.cli.commands.stop_cmd import return_claimed_to_open
from bernstein.core.agents.agent_lifecycle import _save_partial_work
from bernstein.core.git import salvage
from bernstein.core.git.git_basic import safe_push
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.git_pr import merge_with_conflict_detection
from bernstein.core.git.incremental_merge import incremental_merge_files
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.orchestration.drain import AgentDrainStatus, DrainCoordinator
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree, worktree_fingerprint
from tests.unit._human_work_helpers import (
    SWEEPS,
    _all_saved,
    _cleanup_command,
    _clone_of_a_release,
    _commit,
    _commit_in_drain,
    _drain,
    _edit,
    _git,
    _identity,
    _locked,
    _spawner_without_a_manager_for,
    _worktree,
    _worktree_with_a_submodule,
    needs_permissions,
)
from tests.unit._human_work_helpers import own_ignore_list as own_ignore_list
from tests.unit._human_work_helpers import repo as repo
from tests.unit._human_work_helpers import repo_with_deps as repo_with_deps

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.mark.parametrize("sweep", SWEEPS)
def test_commits_of_a_removed_submodule_keep_the_worktree(repo: Path, sweep: str) -> None:
    worktree = _worktree_with_a_submodule(repo)
    _git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    _commit(worktree / "vendor")
    mine = _git(worktree / "vendor", "rev-parse", "HEAD")
    _git(worktree, "rm", "-f", "vendor")
    _git(worktree, "commit", "-m", "remove the submodule")
    history = Path(_git(worktree, "rev-parse", "--absolute-git-dir")) / "modules" / "vendor"

    SWEEPS[sweep](repo)

    assert _git(repo, f"--git-dir={history}", f"--work-tree={repo}", "cat-file", "-t", mine) == "commit"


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


def _fast_forward_to_a_worktree(clone: Path) -> None:
    _git(clone, "switch", "main")
    _git(clone, "worktree", "add", "-b", "fix", "../fix")
    _commit(clone.parent / "fix")
    _git(clone, "merge", "fix")


def _pull_from_a_second_clone(clone: Path) -> None:
    _git(clone, "switch", "main")
    _git(clone, "clone", str(clone), "../fix")
    _commit(clone.parent / "fix")
    _git(clone, "pull", "--ff-only", "../fix", "main")
    shutil.rmtree(clone.parent / "fix")


def _checkout_from_a_worktree(clone: Path) -> None:
    _git(clone, "worktree", "add", "--detach", "../fix")
    _commit(clone.parent / "fix")
    _git(clone, "checkout", "--detach", _git(clone.parent / "fix", "rev-parse", "HEAD"))


def _reset_to_a_worktree(clone: Path) -> None:
    _git(clone, "switch", "main")
    _git(clone, "worktree", "add", "--detach", "../fix")
    _commit(clone.parent / "fix")
    _git(clone, "reset", "--hard", _git(clone.parent / "fix", "rev-parse", "HEAD"))


def _pull_from_a_named_clone(clone: Path) -> None:
    _git(clone, "switch", "main")
    _git(clone, "clone", _git(clone, "remote", "get-url", "origin"), "../fix")
    _commit(clone.parent / "fix")
    _git(clone, "remote", "add", "mine", "../fix")
    _git(clone, "pull", "--ff-only", "mine", "main")
    shutil.rmtree(clone.parent / "fix")


def _become_a_clone_of_the_clone(clone: Path) -> None:
    _git(clone, "switch", "main")
    _commit(clone)
    original = clone.rename(clone.parent / "fix")
    _git(original, "clone", str(original), str(clone))
    shutil.rmtree(original)


def _shallow_fetch_from_a_second_clone(clone: Path) -> None:
    _git(clone, "clone", _git(clone, "remote", "get-url", "origin"), "../fix")
    _commit(clone.parent / "fix")
    _git(clone, "fetch", "--depth", "1", (clone.parent / "fix").as_uri(), "main")
    _git(clone, "checkout", "FETCH_HEAD")
    shutil.rmtree(clone.parent / "fix")


def _outside(clone: Path) -> Path:
    """Return a place next to the project."""
    return Path(_git(clone, "remote", "get-url", "origin")).parent / "view"


def _pull_from_a_linked_worktree_outside(clone: Path) -> None:
    _git(clone, "switch", "main")
    _git(clone, "worktree", "add", "--detach", str(_outside(clone)))
    _commit(_outside(clone))
    _git(clone, "pull", "--ff-only", str(_outside(clone)), "HEAD")


def _pull_from_a_clone_outside_that_borrows(clone: Path) -> None:
    _git(clone, "switch", "main")
    _commit(clone)
    _git(clone, "clone", "--shared", str(clone), str(_outside(clone)))
    _git(clone, "pull", "--ff-only", str(_outside(clone)), "main")


def _tag_after_a_fast_forward(clone: Path) -> None:
    _fast_forward_to_a_worktree(clone)
    _git(clone, "tag", "mine")


@pytest.mark.parametrize("sweep", SWEEPS)
@pytest.mark.parametrize(
    "arrive",
    [
        _fast_forward_to_a_worktree,
        _pull_from_a_second_clone,
        _checkout_from_a_worktree,
        _reset_to_a_worktree,
        _pull_from_a_named_clone,
        _become_a_clone_of_the_clone,
        _shallow_fetch_from_a_second_clone,
        _pull_from_a_linked_worktree_outside,
        _pull_from_a_clone_outside_that_borrows,
        _tag_after_a_fast_forward,
    ],
    ids=lambda arrive: arrive.__name__,
)
def test_a_commit_that_reached_a_clone_without_a_remote_keeps_the_worktree(
    repo_with_deps: Path, sweep: str, arrive: Callable[[Path], None]
) -> None:
    clone = _clone_of_a_release(repo_with_deps, _worktree(repo_with_deps))
    arrive(clone)
    mine = _git(clone, "rev-parse", "HEAD")
    assert _git(clone, "log", "-1", "--format=%s") == "x"
    # Only the clone itself has it now.
    if (clone.parent / "fix").exists():
        _git(clone, "worktree", "remove", "../fix")
    for branch in _git(clone, "branch", "--list", "fix").split():
        _git(clone, "branch", "-D", branch)

    SWEEPS[sweep](repo_with_deps)

    assert _git(clone, "cat-file", "-t", mine) == "commit"


def _pulled(repo: Path, clone: Path) -> None:
    """The remote got a commit, and after that a release that is on none of its branches."""
    upstream = repo.parent / "upstream.git"
    _git(clone, "switch", "main")
    newer = _git(upstream, *_identity("commit-tree", "-p", "main", "-m", "newer", "main^{tree}"))
    _git(upstream, "update-ref", "refs/heads/main", newer)
    _git(clone, "pull", "--ff-only")
    _git(clone, "checkout", "v1")


def _fetched_from_a_path(repo: Path, clone: Path) -> None:
    upstream = repo.parent / "upstream.git"
    loose = _git(upstream, *_identity("commit-tree", "-p", "main", "-m", "loose", "main^{tree}"))
    _git(upstream, "update-ref", "refs/changes/1", loose)
    _git(clone, "fetch", str(upstream), "refs/changes/1")
    _git(clone, "checkout", "FETCH_HEAD")


def _cloned_from_a_cache(repo: Path, clone: Path) -> None:
    """Some build tools keep a bare clone in the build directory and clone from that."""
    shutil.rmtree(clone)
    _git(repo, "clone", "--mirror", str(repo.parent / "upstream.git"), str(clone.parent / "cache.git"))
    _git(repo, "clone", str(clone.parent / "cache.git"), str(clone))
    _git(clone, "checkout", "v1")


@pytest.mark.parametrize(
    "update", [_pulled, _fetched_from_a_path, _cloned_from_a_cache], ids=lambda update: update.__name__
)
def test_a_clone_that_was_updated_from_its_remote_does_not_keep_the_worktree(
    repo_with_deps: Path, update: Callable[[Path, Path], None]
) -> None:
    worktree = _worktree(repo_with_deps)
    update(repo_with_deps, _clone_of_a_release(repo_with_deps, worktree))

    assert _drain(repo_with_deps) == 1

    assert not worktree.exists()


@pytest.mark.parametrize(
    ("note", "known"),
    [
        ("branch 'main' of https://example.com/a", True),
        ("branch 'main' of git@example.com:a/b", True),
        ("https://example.com/a", True),
        ("branch 'main' of ../../outside", True),
        ("branch 'main' of ../../list of things", True),
        ("branch 'main' of ../../bare", True),  # Git leaves out the ``.git`` of ``bare.git``.
        ("branch 'main' of ../../bundle", True),
        ("branch 'main' of ../../borrows", False),
        ("branch 'main' of ../../borrows-from-that", False),
        ("branch 'main' of ../inside", False),
        ("branch 'main' of ../../gone", False),
        ("branch 'main' of .", False),
        ("branch 'main' of C:/gone", False),
        ("", False),
    ],
)
def test_only_a_fetch_from_outside_shows_that_a_commit_is_known(tmp_path: Path, note: str, known: bool) -> None:
    for name in ("agent", "agent/clone", "agent/inside", "outside", "list of things"):
        _git(tmp_path, "init", name)
    _git(tmp_path, "init", "--bare", "bare.git")
    (tmp_path / "bundle").touch()
    _git(tmp_path, "clone", "--shared", "agent/inside", "borrows")
    _git(tmp_path, "clone", "--shared", "borrows", "borrows-from-that")

    assert salvage._exists_outside(note, tmp_path / "agent" / "clone", tmp_path / "agent") is known


@pytest.mark.parametrize("sweep", SWEEPS)
@pytest.mark.parametrize("damage", ["missing", "empty"])
def test_a_branch_that_cannot_be_read_keeps_the_worktree(repo_with_deps: Path, sweep: str, damage: str) -> None:
    """The commit below its last one is not pushed either, and can still be read."""
    clone = _clone_of_a_release(repo_with_deps, _worktree(repo_with_deps))
    _git(clone, "switch", "-c", "fix", "main")
    _commit(clone)
    mine = _git(clone, "rev-parse", "HEAD")
    _git(clone, *_identity("commit", "--allow-empty", "--no-gpg-sign", "-m", "last"))
    last = _git(clone, "rev-parse", "HEAD")
    _git(clone, "switch", "main")
    _git(clone, "tag", "-d", "v1")  # Nothing else is left that no branch of the remote has.
    stored = clone / ".git" / "objects" / last[:2] / last[2:]
    stored.unlink()
    if damage == "empty":
        stored.touch()

    SWEEPS[sweep](repo_with_deps)

    assert _git(clone, "cat-file", "-t", mine) == "commit"


# --- Clones that build tools make -------------------------------------------------------------


@pytest.mark.parametrize("sweep", [name for name in SWEEPS if name != "hygiene"])
def test_a_clone_of_a_release_does_not_keep_the_worktree(repo_with_deps: Path, sweep: str) -> None:
    worktree = _worktree(repo_with_deps)
    _clone_of_a_release(repo_with_deps, worktree)

    SWEEPS[sweep](repo_with_deps)

    assert not worktree.exists()


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_commit_made_in_a_clone_keeps_the_worktree(repo_with_deps: Path, sweep: str) -> None:
    worktree = _worktree(repo_with_deps)
    clone = _clone_of_a_release(repo_with_deps, worktree)
    _commit(clone)
    _git(clone, "tag", "mine")

    SWEEPS[sweep](repo_with_deps)

    assert _git(clone, "log", "-1", "--format=%s", "mine") == "x"


def test_gc_says_beforehand_that_a_clone_with_work_keeps_the_worktree(repo_with_deps: Path) -> None:
    worktree = _worktree(repo_with_deps)
    clone = _clone_of_a_release(repo_with_deps, worktree)
    _edit(clone)

    (row,) = classify_worktrees(repo_with_deps, measure_size=False)

    assert not row.is_reapable
    assert not reap_worktree(repo_with_deps, row)
    assert worktree.exists()
    assert reap_worktree(repo_with_deps, row, force_unsaved=True)
    assert not worktree.exists()


@pytest.mark.parametrize("address", ["/", "file:///", "file://[path]/dep", "file:///%00"])
def test_a_remote_with_an_odd_address_does_not_stop_the_look_at_worktrees(repo_with_deps: Path, address: str) -> None:
    """``git remote add local "$DEPS/"`` gives the first one when the variable is not set."""
    with_work = _clone_of_a_release(repo_with_deps, _worktree(repo_with_deps))
    clean = _worktree(repo_with_deps, "s-2") / "deps" / "tool"
    _git(repo_with_deps, "clone", "--no-tags", _git(with_work, "remote", "get-url", "origin"), str(clean))
    for clone in (with_work, clean):
        _git(clone, "remote", "add", "local", address)
    _commit(with_work)
    _worktree(repo_with_deps, "s-3")

    rows = classify_worktrees(repo_with_deps, measure_size=False)

    assert {row.path.name: row.is_reapable for row in rows} == {"s-1": False, "s-2": True, "s-3": True}


def test_a_name_that_is_not_utf8_does_not_stop_the_look_at_worktrees(repo: Path) -> None:
    """An old zip brings such a name, and ``core.quotePath=false`` makes git print it as it is."""
    _git(repo, "config", "core.quotePath", "false")
    worktree = _worktree(repo)
    _worktree(repo, "s-2")
    blob = _git(worktree, "rev-parse", "HEAD:.gitignore")
    # Only in the index: macOS does not take the name for a file.
    entry = f"100644 {blob}\t".encode() + b"\xe9.txt\0"
    subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=worktree, input=entry, check=True)

    rows = classify_worktrees(repo, measure_size=False)

    assert {row.path.name: row.is_reapable for row in rows} == {"s-1": False, "s-2": True}
    # ``gc --yes`` asks once more for its audit entry.
    assert worktree_fingerprint(worktree).dirty


def test_a_clean_worktree_in_a_directory_that_is_not_utf8_is_seen_as_clean(repo: Path, tmp_path: Path) -> None:
    try:
        odd = tmp_path / os.fsdecode(b"\xe9")
        odd.mkdir()
    except (OSError, ValueError):
        pytest.skip("this file system takes only UTF-8 names")
    worktree = odd / "s-1"
    _git(repo, "worktree", "add", "--detach", str(worktree))

    fingerprint = worktree_fingerprint(worktree)

    assert (fingerprint.head_sha, fingerprint.dirty) == (_git(repo, "rev-parse", "HEAD"), False)


def test_worktrees_below_a_folder_that_a_macos_app_named_are_ours(repo: Path, tmp_path: Path) -> None:
    """Such a name has "u" and its dots as two characters. Git on macOS prints them as one."""
    folder = tmp_path / "Mu\u0308ller"
    folder.mkdir()
    repo = repo.rename(folder / "app")
    with_work, clean = _worktree(repo), _worktree(repo, "s-2")
    (with_work / "new.txt").write_text("work", encoding="utf-8")

    rows = classify_worktrees(repo, measure_size=False)

    assert {row.path.name: row.is_reapable for row in rows} == {"s-1": False, "s-2": True}
    assert salvage.save_before_commit(repo, with_work, "s-1").salvaged
    run_hygiene(repo)
    assert clean.exists(), "hygiene leaves the worktrees that git lists"
    manager = WorktreeManager(repo)
    assert sorted(manager.list_active()) == ["s-1", "s-2"], "`bernstein cleanup` looks only at these"
    manager.cleanup("s-2")
    assert with_work.exists()
    assert not clean.exists()


def test_a_project_path_typed_in_another_form_leads_to_the_same_worktrees(repo: Path, tmp_path: Path) -> None:
    folder = tmp_path / "Mu\u0308ller"
    folder.mkdir()
    repo.rename(folder / "app")
    typed = tmp_path / "M\u00fcller" / "app"
    if not typed.exists():
        pytest.skip("on this file system the two forms are two names")
    with_work, clean = _worktree(typed), _worktree(typed, "s-2")
    (with_work / "new.txt").write_text("work", encoding="utf-8")

    rows = classify_worktrees(typed, measure_size=False)

    assert {row.path.name: row.is_reapable for row in rows} == {"s-1": False, "s-2": True}
    WorktreeManager(typed).cleanup("s-2")
    assert with_work.exists()
    assert not clean.exists()


def test_a_process_with_an_odd_argument_does_not_hide_the_agents_from_the_drain(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any program on the computer can have such an argument; the agents still have to hear that they must save."""
    listing = tmp_path / "listing"
    listing.write_bytes(b"4000001 play \xe9.mp3\n" + f"4000002 agent {repo}/.sdd/worktrees/s-1\n".encode())
    fake = tmp_path / "bin" / "ps"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\ncat '{listing}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    drain = DrainCoordinator(repo)

    asyncio.run(drain._discover_orphan_agents())

    assert [agent.session_id for agent in drain._agents] == ["orphan-4000002"]


def test_a_worktree_that_cannot_be_probed_stays_and_the_others_are_looked_at(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = _worktree(repo)
    _worktree(repo, "s-2")

    def _look(path: Path) -> None:
        if path.name == broken.name:
            raise ValueError("no idea")

    monkeypatch.setattr("bernstein.core.worktrees.classifier.held_only_here", _look)

    with caplog.at_level("WARNING"):
        rows = classify_worktrees(repo, measure_size=False)

    assert {row.path.name: row.is_reapable for row in rows} == {"s-1": False, "s-2": True}
    assert f"Keeping {broken}: could not look for unsaved work in it: no idea" in caplog.text


def test_a_worktree_that_stays_adds_its_history_once(repo_with_deps: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _worktree(repo_with_deps)
    _edit(_clone_of_a_release(repo_with_deps, worktree))
    _commit(worktree)
    seconds = iter(range(10, 60))
    monkeypatch.setattr(
        "bernstein.core.git.worktree._graveyard_timestamp", lambda _now: f"20260101T0000{next(seconds)}Z"
    )

    def _copies_after_a_start() -> tuple[int, int]:
        WorktreeManager(repo_with_deps, salvage_push=False).cleanup_all_stale()
        refs = _git(repo_with_deps, "for-each-ref", "--format=%(refname)", "refs/graveyard/").splitlines()
        return len(refs), len(list((repo_with_deps / ".sdd" / "graveyard").glob("*.bundle")))

    assert [_copies_after_a_start() for _start in range(3)] == [(1, 1)] * 3
    _commit(worktree)
    assert _copies_after_a_start() == (2, 2)
    assert worktree.exists()


# --- The result of an accepted task -----------------------------------------------------------


@pytest.mark.parametrize("patched", [True, False])
def test_the_result_next_to_a_clone_is_committed(repo_with_deps: Path, patched: bool) -> None:
    worktree = _worktree(repo_with_deps)
    clone = _clone_of_a_release(repo_with_deps, worktree)
    if patched:
        _edit(clone)
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")

    assert _save_partial_work(Mock(get_worktree_path=Mock(return_value=worktree)), Mock(id="s-1", task_ids=[]))

    assert _git(worktree, "show", "HEAD:feature.py") == "feature"


def test_the_result_in_a_project_below_the_top_is_committed(repo: Path) -> None:
    """The agent had no worktree and worked in the checkout itself."""
    project = repo / "docs"
    (project / "guide.md").write_text("result\n", encoding="utf-8")

    assert _save_partial_work(Mock(get_worktree_path=Mock(return_value=project)), Mock(id="s-1", task_ids=[]))

    assert _git(repo, "show", "HEAD:docs/guide.md") == "result"


@pytest.mark.parametrize("inside", ["nothing", "a clean clone", "a repository with work"])
def test_only_a_merge_with_all_of_the_work_is_recorded(
    repo: Path, inside: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree(repo)
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    if inside == "a clean clone":
        _git(worktree, "clone", str(repo), "inner")
    elif inside == "a repository with work":
        _git(worktree, "init", "inner")
        (worktree / "inner" / "code.txt").write_text("not ours to commit\n", encoding="utf-8")
    complete = inside != "a repository with work"
    recorded: list[str] = []
    monkeypatch.setattr(
        "bernstein.core.replay.review_board.record_task_merged",
        lambda _recorder, *, task_id, **_details: recorded.append(task_id),
    )
    messages: list[str] = []
    spawner = Mock(
        get_worktree_path=Mock(return_value=worktree),
        reap_completed_agent=Mock(return_value=Mock(success=True, merge_commit="abc")),
    )

    assert _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)

    assert _git(worktree, "show", "--format=", "--name-only", "HEAD") == "feature.py"
    assert recorded == (["T-1"] if complete else [])
    assert ["inner/" in message for message in messages] == ([] if complete else [True])


def test_drain_commits_the_result_next_to_a_repository(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    _git(worktree, "init", "inner")
    (worktree / "inner" / "code.txt").write_text("only copy\n", encoding="utf-8")
    drain = DrainCoordinator(repo)

    assert drain._try_commit_worktree(
        AgentDrainStatus(session_id="s-1", role="backend", pid=0, status="exited", worktree_path=str(worktree))
    )
    assert _drain(repo) == 0

    assert _git(worktree, "show", "--format=", "--name-only", "HEAD") == "feature.py"
    assert (worktree / "inner" / "code.txt").read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("pushed", [True, False])
@pytest.mark.parametrize("way", ["drain", "session"])
def test_a_result_with_a_submodule_commit_is_committed_only_when_others_can_get_it(
    repo: Path, way: str, pushed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree_with_a_submodule(repo)
    _git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    _git(worktree, "config", "-f", ".gitmodules", "submodule.vendor.ignore", "none")
    _git(worktree, "commit", "-am", "show changes of the submodule")
    _commit(worktree / "vendor")
    if pushed:
        _git(worktree / "vendor", "push", "origin", "HEAD:refs/heads/fix")
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    before = _git(worktree, "rev-parse", "HEAD")
    recorded: list[str] = []
    monkeypatch.setattr(
        "bernstein.core.replay.review_board.record_task_merged",
        lambda _recorder, *, task_id, **_details: recorded.append(task_id),
    )
    messages: list[str] = []
    spawner = Mock(
        get_worktree_path=Mock(return_value=worktree),
        reap_completed_agent=Mock(return_value=Mock(success=True, merge_commit="abc")),
    )

    if way == "drain":
        committed = _commit_in_drain(repo, worktree)
    else:
        committed = _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)
        assert recorded == (["T-1"] if pushed else [])
        assert ["on no remote" in message for message in messages] == ([] if pushed else [True])

    assert committed is pushed
    assert (_git(worktree, "rev-parse", "HEAD") != before) is pushed


def test_a_result_that_git_does_not_show_is_reported(
    repo: Path, own_ignore_list: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    (worktree / "auth").mkdir()
    (worktree / "auth" / "login.py").write_text("feature\n", encoding="utf-8")
    recorded: list[str] = []
    monkeypatch.setattr(
        "bernstein.core.replay.review_board.record_task_merged",
        lambda _recorder, *, task_id, **_details: recorded.append(task_id),
    )
    messages: list[str] = []
    spawner = Mock(
        get_worktree_path=Mock(return_value=worktree),
        reap_completed_agent=Mock(return_value=Mock(success=True, merge_commit="abc")),
    )

    assert _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)

    assert _git(worktree, "show", "HEAD:feature.py") == "feature"
    assert recorded == []
    assert ["auth/login.py" in message for message in messages] == [True]


@pytest.mark.parametrize(
    "state", [".sdd/runs/s-1/journal.jsonl", ".claude/scheduled_tasks.json", ".claude/settings.local.json"]
)
def test_state_of_the_runner_does_not_prevent_the_record_of_a_merge(
    repo: Path, own_ignore_list: Path, state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Kimchi adapter writes the first one into every worktree. It is saved, but nobody asked for it."""
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = manager.create("s-1")
    (worktree / "feature.py").write_text("feature\n", encoding="utf-8")
    (worktree / state).parent.mkdir(parents=True, exist_ok=True)
    (worktree / state).write_bytes(b"{}\n")
    # What ``bernstein init`` writes; the ``.sdd/`` of the fixture would hide the file from us as well.
    (worktree / ".gitignore").write_text(".sdd/runtime/\n", encoding="utf-8")
    recorded: list[str] = []
    monkeypatch.setattr(
        "bernstein.core.replay.review_board.record_task_merged",
        lambda _recorder, *, task_id, **_details: recorded.append(task_id),
    )
    messages: list[str] = []
    spawner = Mock(
        get_worktree_path=Mock(return_value=worktree),
        reap_completed_agent=Mock(return_value=Mock(success=True, merge_commit="abc")),
    )

    assert _save_partial_work(spawner, Mock(id="s-1", task_ids=["T-1"]), report=messages.append)
    manager.cleanup("s-1")

    assert (recorded, messages) == (["T-1"], [])
    assert not worktree.exists()
    assert b"{}\n" in {content for _name, content in _all_saved(repo)}


def test_drain_leaves_the_worktrees_that_people_made(repo: Path) -> None:
    mine = repo / ".claude" / "worktrees" / "mine"
    ours = repo / ".claude" / "worktrees" / "s-1"
    _git(repo, "worktree", "add", "-b", "feature/mine", str(mine))
    _git(repo, "worktree", "add", "-b", "agent/s-1", str(ours))

    assert _drain(repo) == 1

    assert mine.exists()
    assert not ours.exists()


def _worktree_of_a_person(repo: Path, linked: bool) -> Path:
    base = repo / ".sdd" / "worktrees"
    if linked:
        theirs = repo.parent / "mine"
        theirs.mkdir()
        base.parent.mkdir()
        base.symlink_to(theirs, target_is_directory=True)
    (repo / ".gitignore").write_text(".sdd/\n*.ignored\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ignore")
    _git(repo, "worktree", "add", "-b", "feature", str(base / "s-1"))
    (base / "s-1" / "secrets.ignored").write_text("only copy\n", encoding="utf-8")
    return base / "s-1"


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("sweep", [*SWEEPS, "command", "without salvage"])
def test_a_worktree_that_a_person_made_stays(repo: Path, sweep: str, linked: bool) -> None:
    """Git counts it as clean, so nothing would save the ignored file."""
    theirs = _worktree_of_a_person(repo, linked)
    commit = _git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "not merged")
    _git(repo, "branch", "agent/s-1", commit)
    more = {
        "command": _cleanup_command,
        "without salvage": lambda repo: WorktreeManager(repo, salvage_on_cleanup=False).cleanup("s-1"),
    }

    {**SWEEPS, **more}[sweep](repo)

    assert (theirs / "secrets.ignored").read_text(encoding="utf-8") == "only copy\n"
    assert _git(theirs, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "agent/s-1") == commit


@pytest.mark.parametrize("sweep", ["stale", "session", "drain", "spawner", "gc"])
@pytest.mark.parametrize("head", [["switch", "-c", "feature"], ["switch", "--detach"]])
def test_our_worktree_is_removed_whatever_branch_the_agent_took(repo: Path, sweep: str, head: list[str]) -> None:
    ours = WorktreeManager(repo, salvage_push=False).create("s-1")
    (repo / ".sdd" / "worktrees" / ".locks" / "s-1.lock").unlink()
    _git(ours, *head)

    SWEEPS[sweep](repo)

    assert not ours.exists()


def test_a_worktree_is_ours_also_without_our_exclude_list(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bernstein.core.git.worktree._ensure_worktree_local_excludes", Mock())
    manager = WorktreeManager(repo, salvage_push=False)
    ours = manager.create("s-1")
    _git(ours, "switch", "-c", "feature")

    manager.cleanup("s-1")

    assert not ours.exists()


def test_a_restored_snapshot_is_ours(repo: Path) -> None:
    from bernstein.core.sandbox.snapshot import resume_worktree_snapshot

    restored = repo / ".sdd" / "worktrees" / "s-1"
    resume_worktree_snapshot(repo, _git(repo, "rev-parse", "HEAD"), restored)

    WorktreeManager(repo, salvage_push=False).cleanup("s-1")

    assert not restored.exists()


def test_a_worktree_with_a_broken_git_file_stays_without_salvage(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_text("only copy\n", encoding="utf-8")
    (worktree / ".git").write_text("gitdir: /gone\n", encoding="utf-8")

    WorktreeManager(repo, salvage_on_cleanup=False).cleanup("s-1")

    assert (worktree / "local.cfg").read_text(encoding="utf-8") == "only copy\n"
    assert _git(repo, "branch", "--list", "agent/s-1")


def test_a_worktree_made_inside_ours_is_not_ours(repo: Path) -> None:
    """Git copies the settings of the worktree it runs in, among them the path of our exclude list."""
    ours = WorktreeManager(repo, salvage_push=False).create("s-1")
    theirs = repo / ".sdd" / "worktrees" / "mine"
    _git(ours, "worktree", "add", "-b", "feature", str(theirs))

    assert salvage.made_by_us(ours, "s-1")
    assert not salvage.made_by_us(theirs, "mine")


@pytest.mark.parametrize("sweep", [*SWEEPS, "command"])
def test_an_agent_branch_of_another_session_does_not_make_a_worktree_ours(repo: Path, sweep: str) -> None:
    theirs = _worktree_of_a_person(repo, linked=False)
    _git(theirs, "switch", "-c", "agent/of-somebody")

    {**SWEEPS, "command": _cleanup_command}[sweep](repo)

    assert (theirs / "secrets.ignored").read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("sweep", [name for name in SWEEPS if name != "hygiene"])  # It skips what git has a record of.
@pytest.mark.parametrize(
    "steps",
    [
        [["switch", "-c", "agent/other"]],
        [["switch", "-c", "feature"], ["switch", "-c", "agent/other"]],
        [["branch", "-m", "agent/other"]],
    ],
    ids=["switched", "switched twice", "renamed"],
)
def test_a_worktree_of_an_earlier_version_goes_also_from_another_branch(
    repo: Path, sweep: str, steps: list[list[str]]
) -> None:
    """Nothing in it but the log of HEAD shows that it is ours."""
    ours = repo / ".sdd" / "worktrees" / "s-1"
    _git(repo, "worktree", "add", "-b", "agent/s-1", str(ours))
    for step in steps:
        _git(ours, *step)

    SWEEPS[sweep](repo)

    assert not ours.exists()


@pytest.mark.parametrize("sweep", [*SWEEPS, "command"])
@pytest.mark.parametrize("last", ["feature", "agent/other"])
def test_a_visit_to_the_branch_of_an_agent_does_not_make_a_worktree_ours(repo: Path, sweep: str, last: str) -> None:
    theirs = _worktree_of_a_person(repo, linked=False)
    _git(repo, "branch", "agent/other")
    _git(theirs, "switch", "-c", "agent/s-1")
    _git(theirs, "switch", last)

    {**SWEEPS, "command": _cleanup_command}[sweep](repo)

    assert (theirs / "secrets.ignored").read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("pointer", [None, "gitdir: /nowhere\n"])
def test_gc_by_force_leaves_a_directory_that_git_cannot_answer_for(repo: Path, dry: bool, pointer: str | None) -> None:
    from click.testing import CliRunner

    from bernstein.cli.commands.worktrees_cmd import worktrees_group

    # Without a .git in the directory git answers for the checkout around it.
    _git(repo, "switch", "-c", "agent/s-1")
    theirs = repo / ".sdd" / "worktrees" / "s-1"
    theirs.mkdir(parents=True)
    (theirs / "secrets.ignored").write_text("only copy\n", encoding="utf-8")
    if pointer is not None:
        (theirs / ".git").write_text(pointer, encoding="utf-8")
    (row,) = classify_worktrees(repo, measure_size=False)

    args = ["gc", "--workdir", str(repo), "--yes", "--force-unsaved", *(["--dry"] if dry else [])]
    result = CliRunner().invoke(worktrees_group, args, env={"COLUMNS": "1000"})

    assert result.exit_code == 0, result.output
    assert f"Preserving {theirs}" in result.output
    assert not reap_worktree(repo, row, force_unsaved=True)
    assert (theirs / "secrets.ignored").read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("dry", [True, False])
def test_gc_by_force_leaves_a_worktree_that_a_person_made(repo: Path, dry: bool) -> None:
    from click.testing import CliRunner

    from bernstein.cli.commands.worktrees_cmd import worktrees_group

    theirs = _worktree_of_a_person(repo, linked=False)
    ours = _worktree(repo, "s-2")
    (ours / "own.txt").write_text("not saved\n", encoding="utf-8")
    (row,) = (row for row in classify_worktrees(repo, measure_size=False) if row.session_id == "s-1")

    args = ["gc", "--workdir", str(repo), "--yes", "--force-unsaved", *(["--dry"] if dry else [])]
    result = CliRunner().invoke(worktrees_group, args, env={"COLUMNS": "1000"})

    assert result.exit_code == 0, result.output
    assert f"Preserving {theirs}" in result.output
    assert ours.exists() == dry
    assert not reap_worktree(repo, row, force_unsaved=True)
    assert (theirs / "secrets.ignored").read_text(encoding="utf-8") == "only copy\n"


def _start_merge(repo: Path) -> None:
    _git(repo, "switch", "-c", "other")
    (repo / "local.cfg").write_text("other\n", encoding="utf-8")
    _git(repo, "commit", "-am", "other")
    _git(repo, "switch", "main")
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")
    _git(repo, "commit", "-am", "mine")
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, "merge", "other")
    (repo / "local.cfg").write_text("resolved by hand\n", encoding="utf-8")


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("step", ["merge", "incremental merge", "push"])
def test_a_merge_that_someone_has_not_finished_is_not_aborted(
    repo: Path, tmp_path: Path, step: str, staged: bool
) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "agent.txt").write_text("agent\n", encoding="utf-8")
    _git(repo, "add", "agent.txt")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "init", "--bare", str(tmp_path / "remote"))
    _git(repo, "remote", "add", "origin", str(tmp_path / "remote"))
    _git(repo, "push", "origin", "agent/s-1:main")
    _git(repo, "switch", "main")
    _start_merge(repo)
    if staged:
        _git(repo, "add", "local.cfg")
    before = _git(repo, "status", "--porcelain")

    if step == "merge":
        assert not merge_with_conflict_detection(repo, "agent/s-1").success
    elif step == "push":
        assert not safe_push(repo, "main").ok
    else:
        assert not incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["agent.txt"]).success

    assert _git(repo, "status", "--porcelain") == before
    assert (repo / ".git" / "MERGE_HEAD").exists()
    assert (repo / "local.cfg").read_text(encoding="utf-8") == "resolved by hand\n"


def test_a_finished_session_saves_what_its_commit_drops(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only staged\n")
    _git(worktree, "add", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"edited\n")

    assert _save_partial_work(Mock(get_worktree_path=Mock(return_value=worktree)), Mock(id="s-1", task_ids=[]))

    assert _git(worktree, "show", "HEAD:local.cfg") == "edited"
    (staged,) = (repo / ".sdd" / "runtime" / "salvage").glob("*/staged.patch")
    _git(repo, "apply", str(staged))
    assert (repo / "local.cfg").read_bytes() == b"only staged\n"


def test_a_finished_session_does_not_commit_what_it_cannot_copy(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"edited\n")
    (repo / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    (repo / ".sdd" / "runtime" / "salvage").write_text("no directory", encoding="utf-8")

    assert not _save_partial_work(Mock(get_worktree_path=Mock(return_value=worktree)), Mock(id="s-1", task_ids=[]))

    assert _git(worktree, "log", "-1", "--format=%s") == "seed"
    assert _git(worktree, "status", "--porcelain") == "M local.cfg"


@needs_permissions
@pytest.mark.parametrize("closed", [".", ".."])
def test_a_worktree_we_may_not_enter_does_not_stop_the_drain(repo: Path, closed: str) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only copy\n")

    with _locked((worktree / closed).resolve()):
        assert not _commit_in_drain(repo, worktree)
        assert _drain(repo) == 0
        _spawner_without_a_manager_for(repo, worktree)
        assert not [row for row in classify_worktrees(repo, measure_size=False) if row.is_reapable]

    assert (worktree / "local.cfg").read_bytes() == b"only copy\n"


# --- What an incremental merge commits ---------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "mode", "content"),
    [
        ("core.fileMode=false", "100755", b"#!/bin/sh\n"),
        ("core.symlinks=false", "120000", b"local.cfg"),
        ("core.autocrlf=true", "100644", b"one\r\ntwo\r\n"),
    ],
)
def test_an_incremental_merge_commits_what_the_agent_committed(
    repo: Path, setting: str, mode: str, content: bytes
) -> None:
    """With these settings, usual on Windows, the file on disk differs from the one in the commit."""
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=content, check=True, capture_output=True
    ).stdout.decode()
    _git(repo, "switch", "-c", "agent/s-1")
    _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob.strip()},new")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "switch", "-f", "main")
    _git(repo, "config", *setting.split("="))

    assert incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["new"]).success

    assert _git(repo, "ls-tree", "HEAD", "new") == _git(repo, "ls-tree", "agent/s-1", "new")
    assert _git(repo, "status", "--porcelain") == ""


def test_an_incremental_merge_below_the_top_commits_the_file_it_was_asked_for(repo: Path) -> None:
    (repo / "guide.md").write_text("another file\n", encoding="utf-8")
    _git(repo, "add", "guide.md")
    _git(repo, "commit", "-m", "same name")
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "docs" / "guide.md").write_text("agent\n", encoding="utf-8")
    _git(repo, "commit", "-am", "agent")
    _git(repo, "switch", "main")
    project = repo / "docs"

    assert incremental_merge_files(project, project / ".sdd" / "runtime", "s-1", ["guide.md"]).success

    assert _git(repo, "show", "HEAD:docs/guide.md") == "agent"
    assert _git(repo, "show", "HEAD:guide.md") == "another file"
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.skipif(sys.platform == "win32", reason="the hook is a shell script")
def test_an_incremental_merge_leaves_nothing_behind_when_a_hook_reformats(repo: Path) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "local.cfg").write_text("agent   \n", encoding="utf-8")
    _git(repo, "commit", "-am", "agent")
    _git(repo, "switch", "main")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho agent > local.cfg\ngit add local.cfg\n", encoding="utf-8")
    hook.chmod(0o755)

    assert incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["local.cfg"]).success

    assert _git(repo, "show", "HEAD:local.cfg") == "agent"
    assert _git(repo, "status", "--porcelain") == ""


# --- Tickets -----------------------------------------------------------------------------------


@pytest.mark.parametrize("stop", ["hard stop", "drain"])
def test_a_ticket_saved_again_after_we_took_it_survives(
    repo: Path, stop: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backlog = repo / ".sdd" / "backlog"
    for name in ("claimed", "open"):
        (backlog / name).mkdir(parents=True)
        (backlog / name / "T-1.yaml").write_text(f"{name}\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    with caplog.at_level("WARNING"):
        if stop == "drain":
            DrainCoordinator(repo)._move_tickets()
        else:
            assert return_claimed_to_open() == 0

    assert (backlog / "open" / "T-1.yaml").read_text(encoding="utf-8") == "open\n"
    assert (backlog / "claimed" / "T-1.yaml").read_text(encoding="utf-8") == "claimed\n"
    assert "T-1.yaml" in caplog.text


def test_a_ticket_survives_when_the_directories_are_the_same(repo: Path) -> None:
    backlog = repo / ".sdd" / "backlog"
    (backlog / "open").mkdir(parents=True)
    (backlog / "open" / "T-1.yaml").write_text("only copy\n", encoding="utf-8")
    (backlog / "claimed").symlink_to(backlog / "open", target_is_directory=True)

    DrainCoordinator(repo)._move_tickets()

    assert (backlog / "open" / "T-1.yaml").read_text(encoding="utf-8") == "only copy\n"


def test_a_ticket_in_another_encoding_does_not_stop_the_drain(repo: Path) -> None:
    claimed = repo / ".sdd" / "backlog" / "claimed"
    claimed.mkdir(parents=True)
    (claimed / "T-1.yaml").write_bytes("# Prüfen\n".encode("latin-1"))
    (claimed / "T-2.yaml").write_text("# Check\n", encoding="utf-8")

    DrainCoordinator(repo)._move_tickets()

    assert not list(claimed.iterdir())
    assert len(list((repo / ".sdd" / "backlog").glob("*/T-*.yaml"))) == 2


def test_a_ticket_with_the_same_first_word_as_a_closed_one_goes_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = repo / ".sdd" / "backlog"
    for name in ("claimed/feat-x.md", "claimed/2026-05-07-b.md", "closed/feat-foo.md", "closed/2026-05-07-a.md"):
        (backlog / name).parent.mkdir(parents=True, exist_ok=True)
        (backlog / name).write_text(name, encoding="utf-8")
    monkeypatch.chdir(repo)

    assert return_claimed_to_open() == 2

    assert (backlog / "open" / "feat-x.md").read_text(encoding="utf-8") == "claimed/feat-x.md"
    assert (backlog / "open" / "2026-05-07-b.md").is_file()


def test_another_version_of_a_closed_ticket_is_kept_next_to_it(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backlog = repo / ".sdd" / "backlog"
    for name in ("claimed", "closed"):
        (backlog / name).mkdir(parents=True)
        (backlog / name / "12-a.md").write_text(name, encoding="utf-8")
    monkeypatch.chdir(repo)

    assert return_claimed_to_open() == 0

    assert (backlog / "closed" / "12-a.md").read_text(encoding="utf-8") == "closed"
    assert (backlog / "closed" / "12-a-2.md").read_text(encoding="utf-8") == "claimed"
    assert not list((backlog / "claimed").iterdir())
