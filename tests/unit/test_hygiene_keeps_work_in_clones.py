"""Cleanup must not remove commits that only a clone has, and tidy clones must not keep a worktree.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bernstein.core.git import salvage
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.orchestration.drain import DrainCoordinator
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree, worktree_fingerprint
from tests.unit._human_work_helpers import (
    SWEEPS,
    _clone_of_a_release,
    _commit,
    _drain,
    _edit,
    _git,
    _identity,
    _worktree,
)
from tests.unit._human_work_helpers import repo as repo
from tests.unit._human_work_helpers import repo_with_deps as repo_with_deps

if TYPE_CHECKING:
    from collections.abc import Callable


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
