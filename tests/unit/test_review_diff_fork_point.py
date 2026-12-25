"""Review-board diff capture covers committed task work (#2365).

The capture used to diff the worktree against its own ``HEAD``, which is
empty for any agent that commits its work. These tests run real ``git``.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from bernstein.core.agents.agent_lifecycle import _save_partial_work
from bernstein.core.replay.journal import EventJournal, load_events
from bernstein.core.replay.review_board import project_run, read_task_diff
from bernstein.core.tasks.models import AgentSession
from bernstein.core.tasks.task_lifecycle import _get_git_diff_text_in_worktree, _worktree_fork_point

if TYPE_CHECKING:
    from pathlib import Path


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _repo_with_task_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.email", "test@example.invalid")
    _git(main, "config", "user.name", "test")
    (main / "base.txt").write_text("base\n", encoding="utf-8")
    _git(main, "add", "base.txt")
    _git(main, "commit", "-q", "-m", "base")
    worktree = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "agent/sess-1", str(worktree))
    return main, worktree


def test_diff_includes_committed_and_uncommitted_task_work(tmp_path: Path) -> None:
    main, worktree = _repo_with_task_worktree(tmp_path)
    (worktree / "committed.txt").write_text("from a commit\n", encoding="utf-8")
    _git(worktree, "add", "committed.txt")
    _git(worktree, "commit", "-q", "-m", "agent work")
    (worktree / "base.txt").write_text("base\nuncommitted edit\n", encoding="utf-8")

    diff = _get_git_diff_text_in_worktree(worktree)

    assert "committed.txt" in diff
    assert "+from a commit" in diff
    assert "+uncommitted edit" in diff
    assert _worktree_fork_point(worktree) == _git(main, "rev-parse", "HEAD")


def test_diff_excludes_main_checkout_progress_after_the_fork(tmp_path: Path) -> None:
    main, worktree = _repo_with_task_worktree(tmp_path)
    (main / "other.txt").write_text("landed on main meanwhile\n", encoding="utf-8")
    _git(main, "add", "other.txt")
    _git(main, "commit", "-q", "-m", "other task")
    (worktree / "mine.txt").write_text("task change\n", encoding="utf-8")
    _git(worktree, "add", "mine.txt")
    _git(worktree, "commit", "-q", "-m", "agent work")

    diff = _get_git_diff_text_in_worktree(worktree)

    assert "mine.txt" in diff
    assert "other.txt" not in diff


def test_fork_point_falls_back_to_head_outside_a_repo(tmp_path: Path) -> None:
    assert _worktree_fork_point(tmp_path) == "HEAD"
    assert _get_git_diff_text_in_worktree(tmp_path) == ""


def test_lifecycle_captures_the_diff_before_the_reap_can_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The completion seam journals the diff before ``reap_completed_agent``.

    The reap merges the task branch back; once it has, the main checkout
    already contains the work and the fork point no longer isolates it.
    """
    from bernstein.core.tasks import task_lifecycle

    monkeypatch.setattr(task_lifecycle, "_close_completed_task", lambda *_a, **_k: None)
    monkeypatch.setattr(task_lifecycle, "seal_evidence_on_completion", lambda *_a, **_k: None)
    monkeypatch.setattr(
        task_lifecycle,
        "_get_git_diff_text_in_worktree",
        lambda _wt: "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n",
    )
    recorder = EventJournal("run-order", tmp_path / ".sdd")
    seen: dict[str, list[str]] = {}

    def _reap(*_a: object, **_k: object) -> None:
        seen["events_at_reap"] = [row["event"] for row in load_events(recorder.path).events]

    orch = SimpleNamespace(
        _spawner=SimpleNamespace(
            reap_completed_agent=_reap,
            cleanup_worktree=lambda _sid: None,
            get_worktree_path=lambda _sid: tmp_path / "wt",
        ),
        _workdir=tmp_path,
        _config=SimpleNamespace(ab_test=False),
        _recorder=recorder,
    )
    session = SimpleNamespace(id="sess-1", status="dead", exit_code=0, task_ids=["t-1"])

    task_lifecycle._reap_and_cleanup_session(
        orch,
        SimpleNamespace(id="t-1", metadata={}),
        session,
        None,
        janitor_passed=True,
        skip_merge=True,
        _completion_data=None,
        cache_diff_lines=0,
    )

    assert "task_diff_captured" in seen["events_at_reap"]


def test_salvage_merge_journals_the_task_diff_before_merging(tmp_path: Path) -> None:
    """An agent that exits without a signal is merged by ``_save_partial_work``.

    That path never reaches the task-lifecycle completion seam, so it must
    capture the diff itself - and before the merge, while the fork point
    still separates the task's work from the main checkout.
    """
    main, worktree = _repo_with_task_worktree(tmp_path)
    (worktree / "notes.md").write_text("agent note\n", encoding="utf-8")
    _git(worktree, "add", "notes.md")
    _git(worktree, "commit", "-q", "-m", "agent work")

    sdd = tmp_path / "sdd"
    recorder = EventJournal("run-salvage", sdd)
    recorder.record("task_claimed", task_id="t-1", agent_id="sess-1")

    def _merge(*_a: object, **_k: object) -> SimpleNamespace:
        # The real reap merges the branch; by then the diff must be captured.
        _git(main, "merge", "-q", "--no-edit", "agent/sess-1")
        return SimpleNamespace(success=True, merge_commit=_git(main, "rev-parse", "HEAD"))

    spawner = SimpleNamespace(get_worktree_path=lambda _sid: worktree, reap_completed_agent=_merge)
    session = AgentSession(id="sess-1", role="qa", task_ids=["t-1"])

    _save_partial_work(spawner, session, recorder=recorder, reason="orphan_no_signals")

    events = [row["event"] for row in load_events(recorder.path).events]
    assert events.index("task_diff_captured") < events.index("task_merged")
    projection = project_run(sdd, "run-salvage")
    assert projection is not None
    card = projection.board["columns"]["merged"][0]
    assert card["diff"]["added"] == 1
    stored = read_task_diff(sdd, "run-salvage", "t-1")
    assert stored is not None
    assert "+agent note" in stored[0]
