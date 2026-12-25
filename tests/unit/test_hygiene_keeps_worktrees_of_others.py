"""Cleanup must not remove worktrees that people made or that are only out of reach.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from bernstein.core.agents.spawner_worktree import prune_orphan_worktrees
from bernstein.core.config.platform_compat import process_alive
from bernstein.core.git import salvage
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.orchestration.drain import DrainCoordinator
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree
from tests.unit._human_work_helpers import (
    CLEANERS,
    SWEEPS,
    _cleanup_command,
    _drain,
    _gc,
    _git,
    _locked,
    _prune,
    _worktree,
    needs_permissions,
)
from tests.unit._human_work_helpers import repo as repo

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


# --- What cannot be read --------------------------------------------------------------------


@pytest.fixture(scope="module")
def one_file_for_two_tests(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("shared") / "worktrees"
    path.write_text("only copy\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("test", ["first", "second"])
def test_a_later_test_on_the_same_path_is_warned_too(
    one_file_for_two_tests: Path, test: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        salvage.worktree_directories(one_file_for_two_tests)

    assert str(one_file_for_two_tests) in caplog.text


@contextlib.contextmanager
def _moved_away(base: Path, stand_in: Callable[[Path], object]) -> Iterator[None]:
    away = base.rename(base.parent.parent.parent / "away")
    stand_in(base)
    try:
        yield
    finally:
        base.unlink()
        away.rename(base)


@contextlib.contextmanager
def _not_mounted(disk: Path) -> Iterator[None]:
    """Leave the empty directory that is at the place of a disk while it is not mounted."""
    away = disk.rename(disk.with_name("away"))
    disk.mkdir()
    try:
        yield
    finally:
        disk.rmdir()
        away.rename(disk)


OUT_OF_REACH = {
    "locked": lambda base: _locked(base),
    "cannot be entered": lambda base: _locked(base, 0o600),
    "one worktree locked": lambda base: _locked(base / "s-1"),
    "state directory locked": lambda base: _locked(base.parent),
    "disk not mounted": lambda base: _moved_away(base, lambda at: at.symlink_to(at.parent / "not-mounted")),
    "link to itself": lambda base: _moved_away(base, lambda at: at.symlink_to(at)),
    "regular file": lambda base: _moved_away(base, lambda at: at.write_text("", encoding="utf-8")),
}


def _orphans(repo: Path) -> None:
    managers = {repo: WorktreeManager(repo, salvage_push=False)}
    prune_orphan_worktrees(set(), worktree_managers=managers, worktree_paths={}, worktree_roots={})


def _last_phase_of_a_drain(repo: Path) -> None:
    async def nothing() -> None:
        """Do not look for a server of the person who runs the tests."""

    drain = DrainCoordinator(repo)
    drain._stop_infrastructure = drain._cancel_drain_mode = nothing  # type: ignore[method-assign]
    asyncio.run(drain._phase_cleanup())


PRUNERS = {
    "cleanup command": _cleanup_command,
    "hygiene": run_hygiene,
    "stale": SWEEPS["stale"],
    "orphans": _orphans,
    "drain": _last_phase_of_a_drain,
    "gc": _gc,
}


@needs_permissions
@pytest.mark.parametrize("prune", PRUNERS)
@pytest.mark.parametrize("why", OUT_OF_REACH)
def test_git_does_not_forget_a_worktree_that_is_only_out_of_reach(repo: Path, why: str, prune: str) -> None:
    mine = _worktree(repo)
    _git(mine, "checkout", "--detach")
    _git(mine, "commit", "--allow-empty", "-m", "on no branch")
    commit = _git(mine, "rev-parse", "HEAD")
    (mine / "local.cfg").write_text("only staged\n", encoding="utf-8")
    _git(mine, "add", "local.cfg")
    (mine / "local.cfg").write_text("committed\n", encoding="utf-8")
    _worktree(repo, "s-2")

    with OUT_OF_REACH[why](mine.parent), contextlib.suppress(PermissionError):
        PRUNERS[prune](repo)

    assert _git(mine, "rev-parse", "HEAD") == commit
    assert _git(mine, "show", ":local.cfg") == "only staged"


@needs_permissions
@pytest.mark.parametrize("why", ["locked", "disk not mounted"])
def test_git_does_not_forget_a_worktree_elsewhere_that_may_be_out_of_reach(repo: Path, why: str) -> None:
    """The one that was deleted is forgotten all the same, or its place could not be used again."""
    theirs = repo.parent / "disk" / "mine"
    _git(repo, "worktree", "add", "--detach", str(theirs))
    _git(theirs, "commit", "--allow-empty", "-m", "on no branch")
    commit = _git(theirs, "rev-parse", "HEAD")
    shutil.rmtree(_worktree(repo))
    kept = _worktree(repo, "s-2")

    with _locked(theirs) if why == "locked" else _not_mounted(theirs.parent):
        run_hygiene(repo)

    assert _git(theirs, "rev-parse", "HEAD") == commit
    assert _git(kept, "status", "--porcelain") == ""
    assert "[agent/s-1]" not in _git(repo, "worktree", "list")


@pytest.mark.parametrize("deleted", ["s-1", "."])
def test_git_forgets_a_worktree_that_somebody_deleted(repo: Path, deleted: str) -> None:
    base = _worktree(repo).parent
    shutil.rmtree(base / deleted)

    run_hygiene(repo)

    assert "[agent/s-1]" not in _git(repo, "worktree", "list")


def test_nothing_prunes_without_that_check() -> None:
    source = Path(salvage.__file__).parents[2]
    found = [path.name for path in source.rglob("*.py") if '"worktree", "prune"' in path.read_text(encoding="utf-8")]

    assert found == ["salvage.py"]


@needs_permissions
@pytest.mark.parametrize("clean", CLEANERS)
def test_a_link_to_a_place_we_may_not_read_is_removed(repo: Path, clean: str) -> None:
    notes = repo / "private" / "notes.md"
    notes.parent.mkdir()
    notes.write_text("only copy\n", encoding="utf-8")
    link = repo / ".sdd" / "runtime" / "agents.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(notes)

    with _locked(notes.parent):
        CLEANERS[clean](repo)

    assert not link.is_symlink()
    assert notes.read_text(encoding="utf-8") == "only copy\n"


@needs_permissions
@pytest.mark.parametrize("clean", CLEANERS)
@pytest.mark.parametrize("folder", [".sdd/runtime", ".sdd/runtime/pids", ".sdd/runtime/signals", ".sdd/worktrees"])
def test_a_directory_we_may_not_read_does_not_stop_the_cleanup(repo: Path, clean: str, folder: str) -> None:
    (repo / ".sdd" / "runtime").mkdir(parents=True)
    file = repo / folder / "s-1.txt"
    file.parent.mkdir(exist_ok=True)
    file.write_text("only copy\n", encoding="utf-8")

    with _locked(file.parent):
        CLEANERS[clean](repo)

    assert file.read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("sweep", ["hygiene", "stale", "session", "drain", "gc"])
def test_a_file_in_the_place_of_the_worktrees_survives(
    repo: Path, sweep: str, caplog: pytest.LogCaptureFixture
) -> None:
    notes = repo / ".sdd" / "worktrees"
    notes.parent.mkdir()
    notes.write_text("only copy\n", encoding="utf-8")

    with caplog.at_level("WARNING"):
        SWEEPS[sweep](repo)

    assert notes.read_text(encoding="utf-8") == "only copy\n"
    assert sweep == "session" or str(notes) in caplog.text


@needs_permissions
@pytest.mark.parametrize("record", [".sdd/worktrees/.locks/s-1.lock", ".sdd/runtime/pids/s-1.json"])
@pytest.mark.parametrize("sweep", ["prune", "stale", "gc"])
def test_a_worktree_stays_when_nobody_can_tell_who_uses_it(repo: Path, sweep: str, record: str) -> None:
    worktree = _worktree(repo)
    path = repo / record
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")

    with _locked(path):
        (SWEEPS | {"prune": _prune})[sweep](repo)

    assert worktree.exists()


def test_a_process_we_may_not_signal_is_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("asks the kernel in another way")
    monkeypatch.setattr(os, "kill", Mock(side_effect=PermissionError(1, "Operation not permitted")))

    assert process_alive(4242)


@pytest.mark.parametrize("sweep", ["hygiene", "stale", "session", "drain", "spawner"])
def test_a_git_file_with_more_than_the_pointer_stays(repo: Path, sweep: str) -> None:
    pointer = repo / ".sdd" / "worktrees" / "s-1" / ".git"
    pointer.parent.mkdir(parents=True)
    pointer.write_bytes(b"gitdir: /gone\nmy note\n")

    SWEEPS[sweep](repo)

    assert pointer.read_bytes() == b"gitdir: /gone\nmy note\n"


# --- Worktrees that people made ---------------------------------------------------------------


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
