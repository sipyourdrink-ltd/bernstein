"""Cleanup must not remove work from a worktree that is in use, tracked by the repository or not what it seems.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bernstein.cli.commands.stop_cmd import _cleanup_runtime_artifacts
from bernstein.core.git.git_basic import TrackedFiles
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.incremental_merge import incremental_merge_files
from bernstein.core.git.worktree import write_worktree_lock
from bernstein.core.git.worktree_claude_md import write_claude_md
from bernstein.core.orchestration.drain import DrainCoordinator
from bernstein.core.persistence.disk_retention import prune_old_agent_logs, prune_old_runs, prune_old_wal_files
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree
from tests.unit._human_work_helpers import (
    CLEANERS,
    RESTORES,
    SWEEPS,
    _gc,
    _git,
    _hide_edit,
    _prune,
    _saved,
    _state,
    _worktree,
)
from tests.unit._human_work_helpers import repo as repo

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.mark.parametrize("sweep", ["hygiene", "stale", "gc"])
@pytest.mark.parametrize("registered", [True, False])
def test_no_background_sweep_touches_a_worktree_in_use(repo: Path, sweep: str, registered: bool) -> None:
    worktree = repo / ".sdd" / "worktrees" / "s-1"
    if registered:
        _worktree(repo)
    else:
        (worktree / ".sdd" / "runtime").mkdir(parents=True)
        (worktree / ".sdd" / "runtime" / "s-1.log").write_text("live\n", encoding="utf-8")
    write_worktree_lock(repo, "s-1", pid=os.getppid())

    SWEEPS[sweep](repo)

    assert worktree.is_dir()


@pytest.mark.parametrize("full", [True, False])
def test_hygiene_leaves_the_directory_of_an_active_session(repo: Path, full: bool) -> None:
    log = repo / ".sdd" / "worktrees" / "s-1" / ".sdd" / "runtime" / "s-1.log"
    log.parent.mkdir(parents=True)
    log.write_text("live\n", encoding="utf-8")
    write_worktree_lock(repo, "s-1", pid=os.getpid())

    assert run_hygiene(repo, full=full, active_session_ids={"s-1"})["worktrees_cleaned"] == 0
    assert log.is_file()

    assert run_hygiene(repo, full=full, active_session_ids=set())["worktrees_cleaned"] == 1


@pytest.mark.parametrize("content", ["[]", '"text"', '{"pid": null}', '{"pid": [1]}', "{", ""])
def test_a_broken_lock_does_not_stop_a_sweep(repo: Path, content: str) -> None:
    write_worktree_lock(repo, "s-1", pid=os.getpid()).write_text(content, encoding="utf-8")
    pids = repo / ".sdd" / "runtime" / "pids"
    pids.mkdir(parents=True)
    (pids / "s-1.json").write_text(content, encoding="utf-8")

    for sweep in (_prune, *SWEEPS.values()):
        worktree = _worktree(repo)
        sweep(repo)
        assert not worktree.exists() or sweep in (run_hygiene, _gc)
        if worktree.exists():
            _git(repo, "worktree", "remove", "--force", str(worktree))
        _git(repo, "worktree", "prune")
        if _git(repo, "branch", "--list", "agent/s-1"):
            _git(repo, "branch", "-D", "agent/s-1")


def test_drain_does_not_report_its_own_locks(repo: Path) -> None:
    _worktree(repo)
    lock = write_worktree_lock(repo, "s-1", pid=99999999)
    drain = DrainCoordinator(repo)

    assert asyncio.run(drain._remove_all_worktrees()) == 1

    assert drain._left_in_place == []
    assert not lock.exists()


def test_a_shim_that_quotes_an_earlier_one_is_still_ours(repo: Path) -> None:
    quoted = write_claude_md(repo, [], session_id="s-1", role="backend", workdir=repo).read_text(encoding="utf-8")
    write_claude_md(repo, [], session_id="s-2", role="backend", workdir=repo, extra_instructions=quoted)

    run_hygiene(repo)

    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == "project rules\n"


# --- What the repository tracks is not a leftover ------------------------------------------


def _track(repo: Path, name: str, content: bytes) -> Path:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    _git(repo, "add", "-f", "--", name)
    _git(repo, "commit", "-m", f"track {name}")
    _git(repo, "update-index", "--skip-worktree", "--", name)
    return path


@pytest.mark.parametrize("sweep", ["session", "drain"])
def test_a_tracked_lock_survives(repo: Path, sweep: str) -> None:
    lock = _track(repo, ".sdd/worktrees/.locks/s-1.lock", b'{"pid": 99999999}')
    lock.write_bytes(b'{"pid": 99999999, "note": "only copy"}')
    worktree = _worktree(repo)

    SWEEPS[sweep](repo)

    assert not worktree.exists()
    assert lock.read_bytes() == b'{"pid": 99999999, "note": "only copy"}'


@pytest.mark.parametrize("full", [True, False])
def test_a_tracked_log_that_the_new_one_begins_with_survives(repo: Path, full: bool) -> None:
    mine = _track(repo, ".sdd/runtime/agent_logs/s-1/s-1.log", b"committed\n")
    mine.write_bytes(b"local\n")
    log = repo / ".sdd" / "worktrees" / "s-1" / ".sdd" / "runtime" / "s-1.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"local\nrunner output\n")

    assert run_hygiene(repo, full=full)["worktrees_cleaned"] == 1

    assert mine.read_bytes() == b"local\n"
    assert (mine.parent / "s-1-2.log").read_bytes() == b"local\nrunner output\n"


@pytest.mark.parametrize(
    ("name", "prune"),
    [
        (".sdd/runtime/agent_logs/s-1/s-1.log", prune_old_agent_logs),
        (".sdd/runs/r-1/notes.md", prune_old_runs),
        (".sdd/runtime/wal/r-1.wal.jsonl", prune_old_wal_files),
    ],
)
def test_retention_spares_tracked_files(repo: Path, name: str, prune: Callable[..., object]) -> None:
    mine = _track(repo, name, b"committed\n")
    mine.write_bytes(b"local\n")
    old = repo / name.replace("s-1", "s-2").replace("r-1", "r-2")
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"leftover\n")

    prune(repo / ".sdd", retention_count=0)

    assert mine.read_bytes() == b"local\n"
    assert not old.exists()


def test_retention_deletes_nothing_when_git_cannot_answer(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = repo / ".sdd" / "runtime" / "agent_logs" / "s-1"
    old.mkdir(parents=True)
    monkeypatch.setattr("bernstein.core.git.git_basic.run_git_z", lambda *_args, **_kwargs: (None, "timed out"))

    _scanned, deleted, errors = prune_old_agent_logs(repo / ".sdd", retention_count=0)

    assert old.is_dir()
    assert deleted == []
    assert errors


@pytest.mark.parametrize("stop", ["hard stop", "drain", "hygiene"])
def test_a_directory_named_like_a_runtime_file_does_not_stop_the_cleanup(
    repo: Path, stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = repo / ".sdd" / "runtime" / "agents.json" / "notes.txt"
    notes.parent.mkdir(parents=True)
    notes.write_text("only copy\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    if stop == "hard stop":
        _cleanup_runtime_artifacts()
    elif stop == "drain":
        DrainCoordinator(repo)._clean_runtime()
    else:
        run_hygiene(repo, full=True)

    assert notes.read_text(encoding="utf-8") == "only copy\n"


# --- A registration is not proof ------------------------------------------------------------


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_repository_in_the_place_of_a_worktree_survives(repo: Path, sweep: str) -> None:
    worktree = _worktree(repo)
    (worktree / ".git").unlink()
    _git(worktree, "init", "-b", "main")
    _git(worktree, "config", "user.email", "test@example.com")
    _git(worktree, "config", "user.name", "Test User")
    _git(worktree, "config", "commit.gpgsign", "false")
    (worktree / "own.txt").write_text("only copy\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "own work")

    SWEEPS[sweep](repo)

    assert (worktree / "own.txt").read_text(encoding="utf-8") == "only copy\n"
    assert _git(worktree, "log", "-1", "--format=%s") == "own work"


@pytest.mark.parametrize("sweep", SWEEPS)
def test_commits_on_no_branch_keep_the_worktree(repo: Path, sweep: str) -> None:
    worktree = _worktree(repo)
    _git(worktree, "checkout", "--detach")
    (worktree / "own.txt").write_text("only copy\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "own work")

    SWEEPS[sweep](repo)

    assert (worktree / "own.txt").exists()


def test_a_worktree_with_a_user_since_it_was_classified_stays(repo: Path) -> None:
    worktree = _worktree(repo)
    (row,) = classify_worktrees(repo, measure_size=False)
    write_worktree_lock(repo, "s-1", pid=os.getppid())

    assert not reap_worktree(repo, row, force_unsaved=True)

    assert worktree.exists()


# --- The copy holds the bytes ---------------------------------------------------------------


@pytest.mark.parametrize("hide", [True, False])
def test_the_copy_has_the_line_endings_that_git_normalizes(repo: Path, hide: bool) -> None:
    (repo / ".gitattributes").write_text("local.cfg text eol=lf\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "attributes")
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"edited\r\n")
    if hide:
        _git(worktree, "update-index", "--skip-worktree", "local.cfg")

    SWEEPS["stale"](repo)

    assert not worktree.exists()
    assert _saved(repo, "modified.json") == {"local.cfg": b"edited\r\n"}


def test_a_failed_copy_leaves_the_index_bits(repo: Path) -> None:
    worktree = _worktree(repo)
    mine = _hide_edit(worktree)
    before = mine.read_bytes()
    nested = worktree / "nested"
    nested.mkdir()
    _git(nested, "init")
    (nested / "own.txt").write_text("only copy\n", encoding="utf-8")

    SWEEPS["stale"](repo)

    assert mine.read_bytes() == before
    assert _git(worktree, "ls-files", "-v", "local.cfg") == "S local.cfg"


def _stage_text(repo: Path) -> None:
    (repo / "CLAUDE.md").write_text("staged rules\n", encoding="utf-8")
    _git(repo, "add", "CLAUDE.md")


def _stage_mode(repo: Path) -> None:
    _git(repo, "update-index", "--chmod=+x", "CLAUDE.md")


def _stage_deletion(repo: Path) -> None:
    _git(repo, "rm", "--cached", "CLAUDE.md")


def _leave_unmerged(repo: Path) -> None:
    _git(repo, "switch", "-c", "side")
    (repo / "CLAUDE.md").write_text("side\n", encoding="utf-8")
    _git(repo, "commit", "-am", "side")
    _git(repo, "switch", "main")
    (repo / "CLAUDE.md").write_text("ours\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ours")
    subprocess.run(["git", "merge", "side"], cwd=repo, capture_output=True, check=False)


@pytest.mark.parametrize("restore", RESTORES)
@pytest.mark.parametrize("change", [_stage_text, _stage_mode, _stage_deletion, _leave_unmerged])
def test_a_staged_claude_md_stays_with_the_shim(repo: Path, restore: str, change: Callable[[Path], None]) -> None:
    change(repo)
    shim = write_claude_md(repo, [], session_id="s-1", role="backend", workdir=repo)
    before = shim.read_bytes(), _state(repo)

    RESTORES[restore](repo)

    assert (shim.read_bytes(), _state(repo)) == before


# --- Input that is not what it should be ----------------------------------------------------


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.parametrize("name", ["s-1/.sdd/runtime/s-1.log", "s-1/.git", ".locks/s-1.lock", "../../CLAUDE.md"])
def test_a_named_pipe_does_not_block_hygiene(repo: Path, name: str) -> None:
    earlier = repo / ".sdd" / "runtime" / "agent_logs" / "s-1" / "s-1.log"
    earlier.parent.mkdir(parents=True)
    earlier.write_bytes(b"earlier\n")
    (repo / ".sdd" / "worktrees" / "s-1").mkdir(parents=True)
    pipe = repo / ".sdd" / "worktrees" / name
    pipe.parent.mkdir(parents=True, exist_ok=True)
    pipe.unlink(missing_ok=True)
    os.mkfifo(pipe)

    code = "import sys, pathlib; from bernstein.core.git.git_hygiene import run_hygiene; run_hygiene(pathlib.Path(sys.argv[1]))"
    subprocess.run([sys.executable, "-c", code, str(repo)], check=True, timeout=60)

    assert earlier.read_bytes() == b"earlier\n"


@pytest.mark.parametrize("pid", ["1e400", "9999999999999999999999999"])
@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_number_that_is_no_pid_does_not_stop_a_sweep(repo: Path, sweep: str, pid: str) -> None:
    worktree = _worktree(repo)
    write_worktree_lock(repo, "s-1", pid=1).write_text(f'{{"pid": {pid}}}', encoding="utf-8")
    record = repo / ".sdd" / "runtime" / "pids" / "s-1.json"
    record.parent.mkdir(parents=True)
    record.write_text(f'{{"worker_pid": {pid}}}', encoding="utf-8")

    SWEEPS[sweep](repo)

    assert worktree.exists() == (sweep == "hygiene")


def test_an_incremental_merge_stages_a_name_literally(repo: Path) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "*.cfg").write_text("agent\n", encoding="utf-8")
    _git(repo, "--literal-pathspecs", "add", "*.cfg")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "switch", "main")
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")

    assert incremental_merge_files(repo, repo / ".sdd" / "runtime", "s-1", ["*.cfg"]).success

    assert _git(repo, "show", "HEAD:local.cfg") == "committed"
    assert _git(repo, "show", "HEAD:*.cfg") == "agent"


def test_cleanup_counts_only_what_it_removed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from bernstein.cli.commands import maintenance_cmd

    gone, kept = _worktree(repo, "s-1"), _worktree(repo, "s-2")
    (kept / "nested").mkdir()
    _git(kept / "nested", "init")
    (kept / "nested" / "own.txt").write_text("only copy\n", encoding="utf-8")
    monkeypatch.setattr(maintenance_cmd, "_load_task_store", lambda _workdir: None)
    monkeypatch.setattr(maintenance_cmd, "_active_session_ids", lambda _store: set())

    result = CliRunner().invoke(maintenance_cmd.cleanup_cmd, ["--workdir", str(repo), "--yes"])

    assert result.exit_code == 0, result.output
    assert not gone.exists()
    assert kept.exists()
    assert "Removed 1 inactive worktree(s)" in " ".join(result.output.split())
    assert "s-2" in result.output


@pytest.mark.parametrize("base", ["link to itself", "link to nowhere", "regular file"])
def test_cleanup_claims_nothing_it_could_not_reach(repo: Path, monkeypatch: pytest.MonkeyPatch, base: str) -> None:
    from click.testing import CliRunner

    from bernstein.cli.commands import maintenance_cmd

    worktrees = _worktree(repo).parent
    away = worktrees.rename(repo.parent / "away")
    if base == "regular file":
        worktrees.write_text("", encoding="utf-8")
    else:
        worktrees.symlink_to(worktrees if base == "link to itself" else repo.parent / "not-mounted")
    monkeypatch.setattr(maintenance_cmd, "_load_task_store", lambda _workdir: None)
    monkeypatch.setattr(maintenance_cmd, "_active_session_ids", lambda _store: set())

    result = CliRunner().invoke(maintenance_cmd.cleanup_cmd, ["--workdir", str(repo), "--yes"])

    assert result.exit_code == 0, result.output
    assert "Removed 0 inactive worktree(s)" in " ".join(result.output.split())
    assert (away / "s-1" / ".git").is_file()
    assert "Not removed, the log says why: s-1" in " ".join(result.output.split())


# --- One file, several names ----------------------------------------------------------------


@pytest.mark.parametrize("clean", CLEANERS)
@pytest.mark.parametrize("name", [".sdd/runtime/AGENTS.JSON", ".SDD/Runtime/agents.json"])
def test_a_tracked_runtime_file_in_other_case_survives(repo: Path, clean: str, name: str) -> None:
    mine = _track(repo, name, b"{}")
    mine.write_bytes(b"only copy\n")
    (repo / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)

    CLEANERS[clean](repo)

    assert mine.read_bytes() == b"only copy\n"


@pytest.mark.parametrize("clean", CLEANERS)
def test_a_tracked_file_behind_a_linked_directory_survives(repo: Path, clean: str) -> None:
    mine = _track(repo, "docs/run/agents.json", b"{}")
    mine.write_bytes(b"only copy\n")
    leftover = mine.with_name("draining")
    leftover.write_bytes(b"draining")
    (repo / ".sdd").mkdir()
    (repo / ".sdd" / "runtime").symlink_to(mine.parent, target_is_directory=True)

    CLEANERS[clean](repo)

    assert mine.read_bytes() == b"only copy\n"
    assert leftover.exists() == (clean == "hygiene")


@pytest.mark.parametrize("sweep", ["session", "drain", "stale"])
def test_a_tracked_lock_in_other_case_survives(repo: Path, sweep: str) -> None:
    lock = _track(repo, ".sdd/worktrees/.locks/S-1.LOCK", b'{"pid": 99999999}')
    lock.write_bytes(b'{"pid": 99999999, "note": "only copy"}')
    worktree = _worktree(repo)

    SWEEPS[sweep](repo)

    assert not worktree.exists()
    assert lock.read_bytes() == b'{"pid": 99999999, "note": "only copy"}'


def test_a_tracked_log_in_other_case_is_not_overwritten(repo: Path) -> None:
    mine = _track(repo, ".sdd/runtime/agent_logs/s-1/S-1.LOG", b"committed\n")
    mine.write_bytes(b"local\n")
    log = repo / ".sdd" / "worktrees" / "s-1" / ".sdd" / "runtime" / "s-1.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"local\nrunner output\n")

    assert run_hygiene(repo)["worktrees_cleaned"] == 1

    assert mine.read_bytes() == b"local\n"


def test_names_are_compared_like_a_file_system_does(tmp_path: Path) -> None:
    tracked = TrackedFiles(tmp_path, ["Men\u00fc/Notes.md", "a/b.txt"])

    assert tracked.overlaps(tmp_path / "menu\u0308" / "NOTES.MD")
    assert tracked.overlaps(tmp_path / "MENU\u0308")
    assert tracked.overlaps(tmp_path / "a" / "b.txt" / "below")
    assert tracked.overlaps(tmp_path)
    assert not tracked.overlaps(tmp_path / "a" / "b.txt.bak")
    assert not tracked.overlaps(tmp_path / "a" / "b")


def test_retention_spares_a_directory_that_replaced_a_tracked_file(repo: Path) -> None:
    logs = _track(repo, ".sdd/runtime/agent_logs", b"committed\n")
    logs.unlink()
    notes = logs / "s-1" / "notes.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("only copy\n", encoding="utf-8")

    prune_old_agent_logs(repo / ".sdd", retention_count=0)

    assert notes.read_text(encoding="utf-8") == "only copy\n"


@pytest.mark.parametrize("sweep", ["hygiene", "stale", "session", "drain", "spawner"])
def test_a_leftover_directory_with_a_tracked_file_stays(repo: Path, sweep: str) -> None:
    mine = _track(repo, ".sdd/worktrees/s-1/.sdd/runtime/note", b"committed\n")
    mine.write_bytes(b"only copy\n")

    SWEEPS[sweep](repo)

    assert mine.read_bytes() == b"only copy\n"
