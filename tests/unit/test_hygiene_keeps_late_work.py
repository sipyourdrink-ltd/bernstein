"""Cleanup must not remove work that is written while it runs.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from bernstein.core.git import salvage
from bernstein.core.git.worktree import WorktreeManager
from tests.unit._human_work_helpers import (
    SWEEPS,
    _all_saved,
    _clone_of_a_release,
    _commit,
    _drain,
    _git,
    _hide_edit,
    _worktree,
)
from tests.unit._human_work_helpers import own_ignore_list as own_ignore_list
from tests.unit._human_work_helpers import repo as repo
from tests.unit._human_work_helpers import repo_with_deps as repo_with_deps

if TYPE_CHECKING:
    from collections.abc import Callable


# --- What changes while we work ----------------------------------------------------------------


@pytest.mark.parametrize(
    "hook",
    [
        None,
        pytest.param("exit 1", marks=pytest.mark.skipif(sys.platform == "win32", reason="the hook is a shell script")),
    ],
)
@pytest.mark.parametrize("sweep", [name for name in SWEEPS if name != "hygiene"])
def test_work_saved_after_the_copy_survives(
    repo: Path, own_ignore_list: Path, sweep: str, hook: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (repo / ".sdd" / "worktrees" / ".locks" / "s-1.lock").unlink()
    if hook is not None:
        script = repo / ".git" / "hooks" / "pre-commit"
        script.parent.mkdir(exist_ok=True)
        script.write_text(f"#!/bin/sh\n{hook}\n", encoding="utf-8")
        script.chmod(0o755)
    if sweep != "gc":  # It leaves a worktree with changes alone from the start.
        (worktree / "local.cfg").write_bytes(b"early\n")
    late = {("local.cfg", b"late\n"), ("late.txt", b"late\n"), (".env", b"late\n")}
    real = salvage.prepare_removal

    def then_someone_saves(*args: object, **kwargs: object) -> object:
        saved = real(*args, **kwargs)  # type: ignore[arg-type]
        monkeypatch.setattr(salvage, "prepare_removal", real)
        for name, content in late:
            (worktree / name).write_bytes(content)
        return saved

    monkeypatch.setattr(salvage, "prepare_removal", then_someone_saves)

    SWEEPS[sweep](repo)

    assert salvage.prepare_removal is real, "the sweep did not go through remove_worktree"
    if worktree.exists():
        assert {(name, (worktree / name).read_bytes()) for name, _content in late} == late
    else:
        assert late <= _all_saved(repo)


def _late_env(worktree: Path) -> Callable[[], object]:
    (worktree / ".env").write_bytes(b"late\n")
    return lambda: (worktree / ".env").read_bytes()


def _late_hidden_edit(worktree: Path) -> Callable[[], object]:
    _git(worktree, "update-index", "--skip-worktree", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"late\n")
    return lambda: (worktree / "local.cfg").read_bytes()


def _late_edit_in_a_clone(worktree: Path) -> Callable[[], object]:
    (worktree / "deps" / "tool" / "local.cfg").write_bytes(b"late\n")
    return lambda: (worktree / "deps" / "tool" / "local.cfg").read_bytes()


def _late_commit_in_a_clone(worktree: Path) -> Callable[[], object]:
    _commit(worktree / "deps" / "tool")
    return lambda: _git(worktree / "deps" / "tool", "log", "-1", "--format=%s").encode() and b"late\n"


@pytest.mark.parametrize("work", [_late_env, _late_hidden_edit, _late_edit_in_a_clone, _late_commit_in_a_clone])
@pytest.mark.parametrize("sweep", [name for name in SWEEPS if name != "hygiene"])
def test_late_work_that_git_does_not_show_survives(
    repo_with_deps: Path,
    own_ignore_list: Path,
    sweep: str,
    work: Callable[[Path], Callable[[], object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``git worktree remove`` accepts each of these, so that git alone must not decide."""
    repo = repo_with_deps
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (repo / ".sdd" / "worktrees" / ".locks" / "s-1.lock").unlink()
    _clone_of_a_release(repo, worktree)
    real = salvage.prepare_removal
    read: list[Callable[[], object]] = []

    def then_someone_saves(*args: object, **kwargs: object) -> object:
        saved = real(*args, **kwargs)  # type: ignore[arg-type]
        monkeypatch.setattr(salvage, "prepare_removal", real)
        read.append(work(worktree))
        assert _git(worktree, "status", "--porcelain") == ""
        return saved

    monkeypatch.setattr(salvage, "prepare_removal", then_someone_saves)

    SWEEPS[sweep](repo)

    assert len(read) == 1, "the sweep did not go through remove_worktree"
    if worktree.exists():
        assert read[0]() == b"late\n"
    else:
        assert b"late\n" in {content for _name, content in _all_saved(repo)}


@pytest.mark.parametrize("problem", ["git does not answer", "no temporary directory"])
@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_look_that_fails_does_not_stop_a_sweep(
    repo: Path, own_ignore_list: Path, sweep: str, problem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    (repo / ".sdd" / "worktrees" / ".locks" / "s-1.lock").unlink()
    (worktree / ".env").write_bytes(b"only copy\n")
    other = _worktree(repo, "s-2")
    if problem == "git does not answer":
        real = salvage._common_dir

        def _fails_for_one(checkout: Path) -> Path:
            if checkout.name == "s-1":
                raise OSError("timed out")
            return real(checkout)

        monkeypatch.setattr(salvage, "_common_dir", _fails_for_one)
    else:
        _hide_edit(worktree)
        monkeypatch.setattr(salvage.tempfile, "TemporaryDirectory", Mock(side_effect=OSError("disk full")))

    SWEEPS[sweep](repo)

    assert (worktree / ".env").read_bytes() == b"only copy\n"
    # Hygiene leaves registered worktrees alone, and the session is the other one.
    assert other.exists() == (sweep in ("hygiene", "session"))


@pytest.mark.parametrize("work", [_late_env, _late_hidden_edit], ids=lambda work: work.__name__)
def test_a_save_during_the_last_walk_survives(
    repo: Path,
    own_ignore_list: Path,
    work: Callable[[Path], Callable[[], object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk through all directories is the slowest part of the last look."""
    worktree = WorktreeManager(repo, salvage_push=False).create("s-1")
    real = salvage.held_only_here
    calls = 0

    def then_someone_saves(path: Path) -> str | None:
        nonlocal calls
        answer = real(path)
        calls += 1
        if calls == 2:  # The first one belongs to the copy.
            work(worktree)
        return answer

    monkeypatch.setattr(salvage, "held_only_here", then_someone_saves)

    assert _drain(repo) == 1

    assert calls > 2
    assert b"late\n" in {content for _name, content in _all_saved(repo)}


# --- Worktrees that do not come to rest -------------------------------------------------------


def _copies(repo: Path) -> int:
    return len(list((repo / ".sdd" / "runtime" / "salvage").glob("s-1-*")))


@pytest.mark.skipif(sys.platform == "win32", reason="the hook is a shell script")
@pytest.mark.parametrize("verdict", [0, 1])
def test_a_hook_that_writes_a_report_does_not_keep_the_worktree(repo: Path, verdict: int) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only copy\n")
    script = repo / ".git" / "hooks" / "pre-commit"
    script.parent.mkdir(exist_ok=True)
    script.write_text(f"#!/bin/sh\necho run >> report.xml\nexit {verdict}\n", encoding="utf-8")
    script.chmod(0o755)

    assert _drain(repo) == 1

    assert not worktree.exists()
    assert ("local.cfg", b"only copy\n") in _all_saved(repo)
    assert _copies(repo) <= 3


def test_a_worktree_that_a_process_writes_to_is_not_copied(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _worktree(repo)
    log = worktree / "server.log"
    log.write_bytes(b"start\n")

    def _write_a_line(_seconds: float) -> None:
        before = log.stat().st_mtime_ns
        log.write_bytes(log.read_bytes() + b"line\n")
        os.utime(log, ns=(before + 1_000_000, before + 1_000_000))

    # The clock follows the file, so a slow computer does not make the last line look old.
    clock = Mock(time=lambda: log.stat().st_mtime_ns / 1e9, sleep=_write_a_line)
    monkeypatch.setattr(salvage, "time", clock)

    for _pass in range(3):
        assert _drain(repo) == 0

    assert log.read_bytes().startswith(b"start\nline\n")
    assert _copies(repo) == 0
    assert _git(repo, "branch", "--list", "salvage/*") == ""


def test_a_worktree_that_changes_while_it_is_saved_is_not_copied_at_every_pass(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree(repo)
    notes = worktree / "notes.txt"
    notes.write_bytes(b"0")
    real = salvage.prepare_removal

    def then_it_changes(*args: object, **kwargs: object) -> object:
        saved = real(*args, **kwargs)  # type: ignore[arg-type]
        notes.write_bytes(notes.read_bytes() + b"+")
        return saved

    monkeypatch.setattr(salvage, "prepare_removal", then_it_changes)

    for _pass in range(3):
        assert _drain(repo) == 0

    assert notes.read_bytes() == b"0+++"
    assert _copies(repo) == 3
    # Once nobody writes any more it goes.
    monkeypatch.setattr(salvage, "prepare_removal", real)
    an_hour_ago = notes.stat().st_mtime - 3600
    os.utime(notes, (an_hour_ago, an_hour_ago))
    assert _drain(repo) == 1
    assert ("notes.txt", b"0+++") in _all_saved(repo)
