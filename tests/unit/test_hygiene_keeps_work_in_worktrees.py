"""Cleanup must not remove work from a worktree that is in use, out of reach or changed at the last moment.

The shared set-up is in ``_human_work_helpers``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from bernstein.cli.commands.stop_cmd import _cleanup_runtime_artifacts
from bernstein.core.agents.spawner_worktree import prune_orphan_worktrees
from bernstein.core.config.platform_compat import process_alive
from bernstein.core.git import salvage
from bernstein.core.git.git_basic import TrackedFiles
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.incremental_merge import incremental_merge_files
from bernstein.core.git.worktree import WorktreeManager, WorktreeSetupConfig, write_worktree_lock
from bernstein.core.git.worktree_claude_md import write_claude_md
from bernstein.core.orchestration.drain import DrainCoordinator
from bernstein.core.persistence.disk_retention import prune_old_agent_logs, prune_old_runs, prune_old_wal_files
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree
from tests.unit._human_work_helpers import (
    RESTORES,
    SWEEPS,
    _all_saved,
    _cleanup_command,
    _clone_of_a_release,
    _commit,
    _commit_in_drain,
    _drain,
    _gc,
    _git,
    _hard_stop,
    _hide_edit,
    _identity,
    _locked,
    _prune,
    _saved,
    _state,
    _worktree,
    needs_permissions,
)
from tests.unit._human_work_helpers import own_ignore_list as own_ignore_list
from tests.unit._human_work_helpers import repo as repo
from tests.unit._human_work_helpers import repo_with_deps as repo_with_deps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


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


CLEANERS = {
    "hygiene": lambda repo: run_hygiene(repo, full=True),
    "drain": lambda repo: DrainCoordinator(repo)._clean_runtime(),
    "hard stop": _hard_stop,
}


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


# --- Versions that only the index holds -----------------------------------------------------


def _conflict(worktree: Path) -> dict[int, bytes]:
    versions = {1: b"base\n", 2: b"only in stage two\r\n", 3: b"only in stage three\0"}
    lines = f"0 {'0' * 40}\tlocal.cfg\n"
    for stage, content in versions.items():
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=worktree, input=content, check=True, capture_output=True
        ).stdout.decode()
        lines += f"100644 {blob.strip()} {stage}\tlocal.cfg\n"
    subprocess.run(["git", "update-index", "--index-info"], cwd=worktree, input=lines.encode(), check=True)
    (worktree / "local.cfg").write_bytes(b"half resolved\n")
    return versions


def _saved_conflicts(repo: Path) -> dict[int, bytes]:
    (path,) = (repo / ".sdd" / "runtime" / "salvage").glob("*/conflicts.json")
    entries = json.loads(path.read_text(encoding="utf-8"))["files"]
    assert {entry["path"] for entry in entries} == {"local.cfg"}
    return {int(entry["stage"]): base64.b64decode(entry["base64"]) for entry in entries}


@pytest.mark.parametrize("sweep", SWEEPS)
def test_both_sides_of_a_merge_conflict_are_saved(repo: Path, sweep: str) -> None:
    worktree = _worktree(repo)
    versions = _conflict(worktree)

    SWEEPS[sweep](repo)

    if worktree.exists():
        assert sweep in {"hygiene", "gc"}
        assert len(_git(worktree, "ls-files", "--unmerged").splitlines()) == 3
    else:
        assert _saved_conflicts(repo) == versions
        assert _saved(repo, "modified.json") == {"local.cfg": b"half resolved\n"}


def test_a_conflict_that_cannot_be_read_keeps_the_worktree(repo: Path) -> None:
    worktree = _worktree(repo)
    blob = "1" * 40
    lines = f"0 {'0' * 40}\tlocal.cfg\n100644 {blob} 2\tlocal.cfg\n"
    subprocess.run(["git", "update-index", "--index-info"], cwd=worktree, input=lines.encode(), check=True)

    SWEEPS["stale"](repo)

    assert worktree.exists()
    assert not list((repo / ".sdd" / "runtime" / "salvage").glob("*"))


def test_drain_saves_what_its_commit_drops(repo: Path) -> None:
    (repo / ".gitattributes").write_text("local.cfg text eol=lf\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "attributes")
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only staged\n")
    _git(worktree, "add", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"edited\r\n")

    assert _commit_in_drain(repo, worktree)
    assert _drain(repo) == 1

    assert _saved(repo, "modified.json") == {"local.cfg": b"edited\r\n"}
    (staged,) = (repo / ".sdd" / "runtime" / "salvage").glob("*/staged.patch")
    _git(repo, "apply", str(staged))
    assert (repo / "local.cfg").read_bytes() == b"only staged\n"


def test_drain_saves_a_merge_conflict_before_its_commit_ends_it(repo: Path) -> None:
    worktree = _worktree(repo)
    versions = _conflict(worktree)

    assert _commit_in_drain(repo, worktree)

    assert _saved_conflicts(repo) == versions


def test_drain_does_not_commit_what_it_cannot_copy(repo: Path) -> None:
    worktree = _worktree(repo)
    (worktree / "local.cfg").write_bytes(b"only staged\n")
    _git(worktree, "add", "local.cfg")
    (worktree / "local.cfg").write_bytes(b"edited\n")
    (repo / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    (repo / ".sdd" / "runtime" / "salvage").write_text("no directory", encoding="utf-8")

    assert not _commit_in_drain(repo, worktree)

    assert _git(worktree, "show", ":local.cfg") == "only staged"
    assert _git(worktree, "log", "-1", "--format=%s") == "seed"


@pytest.mark.parametrize("place", [".", ".sdd/worktrees/orphan"])
def test_drain_commits_nothing_in_the_main_checkout(repo: Path, place: str) -> None:
    (repo / place).mkdir(parents=True, exist_ok=True)
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")

    assert not _commit_in_drain(repo, repo / place)

    assert _git(repo, "log", "-1", "--format=%s") == "seed"
    assert _git(repo, "status", "--porcelain") == "M local.cfg"


def test_an_incremental_merge_leaves_other_staged_files_alone(repo: Path) -> None:
    _git(repo, "switch", "-c", "agent/s-1")
    (repo / "agent.txt").write_text("agent\n", encoding="utf-8")
    _git(repo, "add", "agent.txt")
    _git(repo, "commit", "-m", "agent")
    _git(repo, "switch", "main")
    (repo / "local.cfg").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", "local.cfg")
    runtime = repo / ".sdd" / "runtime"

    assert incremental_merge_files(repo, runtime, "s-1", ["agent.txt"]).success
    # Another session asks for a file that is the same on both branches.
    _git(repo, "branch", "agent/s-2", "agent/s-1")
    assert incremental_merge_files(repo, runtime, "s-2", ["agent.txt"]).success

    assert _git(repo, "show", "HEAD:agent.txt") == "agent"
    assert _git(repo, "show", "HEAD:local.cfg") == "committed"
    assert _git(repo, "diff", "--cached", "--name-only") == "local.cfg"


# --- What cannot be read --------------------------------------------------------------------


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
    assert "s-1" not in _git(repo, "worktree", "list")


@pytest.mark.parametrize("deleted", ["s-1", "."])
def test_git_forgets_a_worktree_that_somebody_deleted(repo: Path, deleted: str) -> None:
    base = _worktree(repo).parent
    shutil.rmtree(base / deleted)

    run_hygiene(repo)

    assert "s-1" not in _git(repo, "worktree", "list")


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
