"""Removing a worktree must not remove the only record of what the agent did.

Two things live only in the worktree: the runner log (``.sdd/`` is ignored by
git, so salvage never sees it) and uncommitted work. These tests use a real
repository and real worktrees, because the loss happens in ``git worktree
remove --force``.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from bernstein.core.agents.spawner_worktree import (
    cleanup_artifact_workspace,
    cleanup_worktree,
    create_artifact_workspace,
    prune_orphan_worktrees,
)
from bernstein.core.git import git_hygiene, salvage
from bernstein.core.git.git_basic import GitResult, run_git
from bernstein.core.git.salvage import SalvageResult
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.orchestration.drain import DrainCoordinator
from bernstein.core.tasks.models import AgentSession, Task, TaskStatus
from bernstein.core.tasks.task_lifecycle import _reap_and_cleanup_session
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree

SESSION_ID = "backend-deadbeef"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitignore").write_text(".sdd/\n.claude/\n", encoding="utf-8")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")
    return root


def _add_worktree(repo: Path, base: str, name: str, branch: str) -> Path:
    path = repo / base / "worktrees" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", branch, str(path))
    return path


def _write_runner_log(worktree: Path, session_id: str) -> None:
    runtime = worktree / ".sdd" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / f"{session_id}.log").write_text("transcript\n", encoding="utf-8")
    (runtime / f"{session_id}.manifest.json").write_text("{}", encoding="utf-8")


def _kept_logs(repo: Path, session_id: str) -> list[str]:
    kept = repo / ".sdd" / "runtime" / "agent_logs" / session_id
    return sorted(p.name for p in kept.iterdir()) if kept.is_dir() else []


# ---------------------------------------------------------------------------
# WorktreeManager.cleanup and the completion path that ends in it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("janitor_passed", [True, False])
def test_completion_cleanup_keeps_the_runner_log(repo: Path, janitor_passed: bool) -> None:
    """A finished task leaves its transcript behind, accepted or not."""
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)
    spawner = SimpleNamespace(
        reap_completed_agent=lambda _session, **_kwargs: None,
        get_worktree_path=lambda _sid: worktree if worktree.exists() else None,
        cleanup_worktree=manager.cleanup,
        default_adapter_name="mock",
    )
    orch = SimpleNamespace(
        _spawner=spawner,
        _workdir=repo,
        _config=SimpleNamespace(ab_test=False),
        _post_bulletin=lambda *_args, **_kwargs: None,
    )
    session = AgentSession(id=SESSION_ID, role="backend", pid=1, task_ids=["t1"], status="working")
    task = Task(id="t1", title="x", description="d", role="backend", status=TaskStatus.DONE)

    _reap_and_cleanup_session(orch, task, session, None, janitor_passed, True, None, 0)

    assert not worktree.exists()
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.log", f"{SESSION_ID}.manifest.json"]
    kept = repo / ".sdd" / "runtime" / "agent_logs" / SESSION_ID / f"{SESSION_ID}.log"
    assert kept.read_text(encoding="utf-8") == "transcript\n"


def test_manager_cleanup_takes_the_newer_log_over_an_earlier_copy(repo: Path) -> None:
    """A dead agent's log is copied early for the retry decision; later lines still count."""
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)
    salvage.preserve_runner_logs(repo, worktree, SESSION_ID)
    log = worktree / ".sdd" / "runtime" / f"{SESSION_ID}.log"
    log.write_text("transcript\nlast words\n", encoding="utf-8")

    manager.cleanup(SESSION_ID)

    kept = repo / ".sdd" / "runtime" / "agent_logs" / SESSION_ID / f"{SESSION_ID}.log"
    assert kept.read_text(encoding="utf-8") == "transcript\nlast words\n"


def test_manager_cleanup_keeps_a_container_log_next_to_the_adapter_log(repo: Path) -> None:
    """Containers and the bridge log to ``.sdd/logs`` under the same file name."""
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)
    (worktree / ".sdd" / "logs").mkdir()
    (worktree / ".sdd" / "logs" / f"{SESSION_ID}.log").write_text("container\n", encoding="utf-8")

    manager.cleanup(SESSION_ID)

    kept = repo / ".sdd" / "runtime" / "agent_logs" / SESSION_ID
    assert (kept / f"{SESSION_ID}.log").read_text(encoding="utf-8") == "transcript\n"
    assert (kept / "logs" / f"{SESSION_ID}.log").read_text(encoding="utf-8") == "container\n"


def test_manager_cleanup_goes_on_when_the_log_cannot_be_kept(repo: Path, caplog: pytest.LogCaptureFixture) -> None:
    manager = WorktreeManager(repo, salvage_push=False)
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)
    # A file where the directory should go: mkdir fails.
    (repo / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    (repo / ".sdd" / "runtime" / "agent_logs").write_text("", encoding="utf-8")

    with caplog.at_level("WARNING"):
        manager.cleanup(SESSION_ID)

    assert not worktree.exists()
    assert any(SESSION_ID in r.getMessage() and "log" in r.getMessage().lower() for r in caplog.records)


def test_one_log_that_cannot_be_copied_does_not_cost_the_others(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)
    real_copy = shutil.copy2

    def _copy(src: Path, dest: Path) -> object:
        if src.suffix == ".log":
            raise PermissionError("denied")
        return real_copy(src, dest)

    monkeypatch.setattr(salvage.shutil, "copy2", _copy)

    assert salvage.preserve_runner_logs(repo, worktree, SESSION_ID) is not None
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.manifest.json"]


def test_manager_with_salvage_off_keeps_nothing(repo: Path) -> None:
    manager = WorktreeManager(repo, salvage_on_cleanup=False)
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)

    manager.cleanup(SESSION_ID)

    assert not worktree.exists()
    assert _kept_logs(repo, SESSION_ID) == []


# ---------------------------------------------------------------------------
# Removals that do not go through WorktreeManager
# ---------------------------------------------------------------------------


def test_worktrees_gc_keeps_the_runner_log(repo: Path) -> None:
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    _write_runner_log(worktree, SESSION_ID)
    [row] = classify_worktrees(repo)

    assert reap_worktree(repo, row, dry_run=True) is True
    assert _kept_logs(repo, SESSION_ID) == []
    assert reap_worktree(repo, row) is True

    assert not worktree.exists()
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.log", f"{SESSION_ID}.manifest.json"]


def test_hygiene_keeps_the_log_of_a_directory_git_does_not_know(repo: Path) -> None:
    stale = repo / ".sdd" / "worktrees" / SESSION_ID
    stale.mkdir(parents=True)
    _write_runner_log(stale, SESSION_ID)

    assert git_hygiene.run_hygiene(repo)["worktrees_cleaned"] == 1

    assert not stale.exists()
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.log", f"{SESSION_ID}.manifest.json"]


def test_hygiene_leaves_live_worktrees_when_sdd_is_a_link(repo: Path, tmp_path: Path) -> None:
    """Git lists real paths, so the linked path must not make a worktree look stale."""
    other_disk = tmp_path / "other-disk"
    other_disk.mkdir()
    (repo / ".sdd").symlink_to(other_disk, target_is_directory=True)
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    (worktree / "new.py").write_text("x = 1\n", encoding="utf-8")

    assert git_hygiene.run_hygiene(repo, active_session_ids={SESSION_ID})["worktrees_cleaned"] == 0

    assert (worktree / "new.py").read_text(encoding="utf-8") == "x = 1\n"


def test_hygiene_removes_nothing_when_git_cannot_list_worktrees(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    (worktree / "new.py").write_text("x = 1\n", encoding="utf-8")

    def _run_git(args: list[str], cwd: Path, **kwargs: Any) -> GitResult:
        if args[:2] == ["worktree", "list"]:
            return GitResult(returncode=-9, stdout="", stderr="killed")
        return run_git(args, cwd, **kwargs)

    monkeypatch.setattr(git_hygiene, "run_git", _run_git)

    assert git_hygiene.run_hygiene(repo)["worktrees_cleaned"] == 0
    assert (worktree / "new.py").read_text(encoding="utf-8") == "x = 1\n"


def test_spawner_without_a_manager_keeps_the_runner_log(repo: Path) -> None:
    worktree = repo / ".sdd" / "worktrees" / SESSION_ID
    worktree.mkdir(parents=True)
    _write_runner_log(worktree, SESSION_ID)

    cleanup_worktree(
        SESSION_ID,
        worktree_roots={},
        worktree_paths={SESSION_ID: worktree},
        worktree_managers={},
        worktree_mgr=None,
        workdir=repo,
    )

    assert not worktree.exists()
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.log", f"{SESSION_ID}.manifest.json"]


@pytest.mark.parametrize("orphaned", [False, True])
def test_artifact_workspace_removal_keeps_the_runner_log(repo: Path, orphaned: bool) -> None:
    """A session without a git worktree logs to its plain workspace directory."""
    workspace = create_artifact_workspace(repo, SESSION_ID)
    _write_runner_log(workspace, SESSION_ID)

    if orphaned:
        manager = WorktreeManager(repo, salvage_push=False)
        prune_orphan_worktrees(set(), worktree_managers={repo: manager}, worktree_paths={}, worktree_roots={})
    else:
        cleanup_artifact_workspace(SESSION_ID, artifact_workdirs={SESSION_ID: workspace})

    assert not workspace.exists()
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.log", f"{SESSION_ID}.manifest.json"]


# ---------------------------------------------------------------------------
# Drain: worktrees with no live agent behind them
# ---------------------------------------------------------------------------


def _drain_cleanup(repo: Path) -> DrainCoordinator:
    """Run the drain cleanup phase without touching real processes or a server."""
    coordinator = DrainCoordinator(repo)
    with (
        patch.object(coordinator, "_stop_infrastructure", new=AsyncMock()),
        patch.object(coordinator, "_cancel_drain_mode", new=AsyncMock()),
    ):
        asyncio.run(coordinator._phase_cleanup())
    return coordinator


def test_drain_saves_leftover_work_and_log_before_removal(repo: Path, tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    (worktree / "README.md").write_text("seed\nedited\n", encoding="utf-8")
    (worktree / "new.py").write_text("x = 1\n", encoding="utf-8")
    _write_runner_log(worktree, SESSION_ID)

    coordinator = _drain_cleanup(repo)

    assert not worktree.exists()
    branch = f"salvage/{SESSION_ID}"
    assert _git(repo, "show", f"{branch}:new.py") == "x = 1"
    assert _git(repo, "show", f"{branch}:README.md") == "seed\nedited"
    assert _kept_logs(repo, SESSION_ID) == [f"{SESSION_ID}.log", f"{SESSION_ID}.manifest.json"]
    # Shutting down must not publish anything.
    assert _git(origin, "for-each-ref") == ""
    assert SESSION_ID in coordinator._phases[5].detail


def test_drain_leaves_unsaved_work_that_is_not_on_an_agent_branch(repo: Path) -> None:
    """``.claude/worktrees`` is swept too, but salvage only renames ``agent/*`` branches."""
    worktree = _add_worktree(repo, ".claude", "side-quest", "worktree-side-quest")
    (worktree / "README.md").write_text("seed\nedited\n", encoding="utf-8")
    (worktree / "pkg").mkdir()
    (worktree / "pkg" / "mod.py").write_text("y = 2\n", encoding="utf-8")

    coordinator = _drain_cleanup(repo)

    assert (worktree / "README.md").read_text(encoding="utf-8") == "seed\nedited\n"
    assert (worktree / "pkg" / "mod.py").read_text(encoding="utf-8") == "y = 2\n"
    assert _git(repo, "branch", "--list", "worktree-side-quest") != ""
    assert ".claude/worktrees/side-quest" in coordinator._phases[5].detail
    # It stays where it is, so repeated stops must not pile up copies of it.
    assert not (repo / ".sdd" / "runtime" / "salvage").exists()


def test_drain_leaves_a_worktree_git_cannot_read(repo: Path) -> None:
    """A broken gitdir link hides whether there is work inside, so nothing is deleted."""
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    (worktree / "new.py").write_text("x = 1\n", encoding="utf-8")
    (worktree / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")

    _drain_cleanup(repo)

    assert (worktree / "new.py").read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.parametrize(
    "outcome",
    [
        {"return_value": SalvageResult(salvaged=False, had_changes=True, errors=["disk full"])},
        {"side_effect": RuntimeError("git hung")},
    ],
)
def test_drain_leaves_the_worktree_when_its_work_cannot_be_saved(repo: Path, outcome: dict[str, Any]) -> None:
    """Same rule as for branches: no rescue, no deletion (#4677)."""
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    (worktree / "new.py").write_text("x = 1\n", encoding="utf-8")

    with patch.object(salvage, "salvage_worktree", **outcome):
        coordinator = _drain_cleanup(repo)

    assert (worktree / "new.py").read_text(encoding="utf-8") == "x = 1\n"
    assert _git(repo, "branch", "--list", f"agent/{SESSION_ID}") != ""
    assert SESSION_ID in coordinator._phases[5].detail


def test_drain_leaves_a_worktree_with_a_repository_inside(repo: Path) -> None:
    """``git add`` records a link to an inner repository and none of its files."""
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")
    inner = worktree / "tools" / "new project"
    inner.mkdir(parents=True)
    _git(inner, "init", "-b", "main")
    (inner / "a.py").write_text("a = 1\n", encoding="utf-8")
    _git(inner, "add", "-A")
    _git(inner, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "--no-gpg-sign", "-m", "inner")
    (worktree / "tools" / "plain.py").write_text("p = 1\n", encoding="utf-8")

    coordinator = _drain_cleanup(repo)

    assert (inner / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert coordinator._salvaged == []
    assert SESSION_ID in coordinator._phases[5].detail


def test_drain_removes_a_clean_worktree_without_a_salvage(repo: Path) -> None:
    worktree = _add_worktree(repo, ".sdd", SESSION_ID, f"agent/{SESSION_ID}")

    coordinator = _drain_cleanup(repo)

    assert not worktree.exists()
    assert not (repo / ".sdd" / "runtime" / "salvage").exists()
    assert coordinator._phases[5].detail == "1 worktree removed, 1 branch deleted"


def test_drain_does_not_save_the_operators_own_edits(repo: Path) -> None:
    """Git answers for the enclosing checkout inside a directory it does not know."""
    (repo / "README.md").write_text("seed\noperator edit\n", encoding="utf-8")
    stale = repo / ".sdd" / "worktrees" / "stale"
    stale.mkdir(parents=True)
    _write_runner_log(stale, "stale")

    _drain_cleanup(repo)

    assert not stale.exists()
    assert _kept_logs(repo, "stale") == ["stale.log", "stale.manifest.json"]
    saved = [p for p in (repo / ".sdd" / "runtime" / "salvage").rglob("*") if p.is_file()]
    assert sorted(p.name for p in saved) == ["stale.log", "stale.manifest.json"]
    assert _git(repo, "branch", "--list", "salvage/*") == ""
    assert (repo / "README.md").read_text(encoding="utf-8") == "seed\noperator edit\n"
