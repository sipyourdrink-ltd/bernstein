"""A run that cannot write its journal holds work, and the gap stays visible (issue #8476)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from bernstein.core.agents import agent_lifecycle
from bernstein.core.replay import journal as journal_mod
from bernstein.core.replay.journal import (
    ALLOW_JOURNAL_GAPS_FILE,
    JOURNAL_GAP_EVENT,
    JOURNAL_GAP_MARKER,
    EventJournal,
    JournalCoverageStatus,
    JournalIncompleteError,
    load_events,
    seal_journal_into_spine,
    verify_journal,
)
from bernstein.core.tasks import task_lifecycle
from bernstein.core.tasks.models import TaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Make journal appends fail while ``disk.broken`` is set."""
    state = SimpleNamespace(broken=False)
    real: Callable[..., Any] = journal_mod._open_verified_append_fd

    def _open(*args: Any, **kwargs: Any) -> Any:
        if state.broken:
            raise PermissionError(13, "read-only")
        return real(*args, **kwargs)

    monkeypatch.setattr(journal_mod, "_open_verified_append_fd", _open)
    return state


@pytest.fixture
def journal(tmp_path: Path) -> EventJournal:
    result = EventJournal("run-1", tmp_path / ".sdd")
    result.record("first")
    return result


def _orch(journal: EventJournal, **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        _recorder=journal,
        _spawner=SimpleNamespace(_adapter=None),
        is_shutting_down=lambda: False,
        **extra,
    )


def test_recovered_journal_records_the_gap_and_is_not_complete(journal: EventJournal, disk: SimpleNamespace) -> None:
    disk.broken = True
    journal.record("lost-1")
    journal.record("lost-2")
    assert journal.write_blocked
    assert journal.lost_events == 2

    disk.broken = False
    journal.record("after")

    events = load_events(journal.path).events
    assert [row["event"] for row in events] == ["first", JOURNAL_GAP_EVENT, "after"]
    assert events[1]["lost_events"] == 2
    assert not journal.write_blocked
    assert not journal.path.with_name(JOURNAL_GAP_MARKER).exists()
    assert journal.event_count() == 3
    result = verify_journal(journal.path)
    assert result.chain_consistent
    assert result.coverage is JournalCoverageStatus.PARTIAL
    assert "2 event(s) were lost" in result.errors[0]


def test_journal_that_never_recovers_is_not_complete_and_is_not_sealed(
    journal: EventJournal, disk: SimpleNamespace, tmp_path: Path
) -> None:
    disk.broken = True
    journal.record("lost")

    assert verify_journal(journal.path).coverage is JournalCoverageStatus.PARTIAL
    with pytest.raises(JournalIncompleteError):
        seal_journal_into_spine(journal, lineage_root=tmp_path / "lineage", hmac_key=b"k", actor="test")


def test_resume_after_a_restart_still_records_the_gap(
    journal: EventJournal, disk: SimpleNamespace, tmp_path: Path
) -> None:
    disk.broken = True
    journal.record("lost")
    disk.broken = False

    resumed = EventJournal.resume("run-1", tmp_path / ".sdd")
    resumed.record("after")
    again = EventJournal.resume("run-1", tmp_path / ".sdd")
    again.record("last")

    assert [row["event"] for row in load_events(journal.path).events] == ["first", JOURNAL_GAP_EVENT, "after", "last"]
    assert verify_journal(journal.path).coverage is JournalCoverageStatus.PARTIAL


def test_gap_row_starts_on_its_own_line_after_a_partial_write(journal: EventJournal, disk: SimpleNamespace) -> None:
    disk.broken = True
    journal.record("lost")
    with journal.path.open("ab") as handle:
        handle.write(b'{"event": "lo')
    disk.broken = False
    journal.record("after")

    result = verify_journal(journal.path)
    assert [row["event"] for row in load_events(journal.path).events] == ["first", JOURNAL_GAP_EVENT, "after"]
    assert result.chain_consistent
    assert result.coverage is JournalCoverageStatus.PARTIAL


def test_healthy_journal_stays_complete(journal: EventJournal) -> None:
    journal.record("second")
    result = verify_journal(journal.path)
    assert result.coverage is JournalCoverageStatus.COMPLETE
    assert result.errors == []


def test_no_agent_starts_until_writing_works_again(journal: EventJournal, disk: SimpleNamespace) -> None:
    orch = _orch(journal)
    assert task_lifecycle._pre_spawn_checks_pass(orch, 0)
    disk.broken = True
    journal.record("tick_start")
    assert not task_lifecycle._pre_spawn_checks_pass(orch, 0)
    disk.broken = False
    journal.record("tick_start")
    assert task_lifecycle._pre_spawn_checks_pass(orch, 0)


def test_operator_can_let_the_run_go_on(journal: EventJournal, disk: SimpleNamespace, tmp_path: Path) -> None:
    disk.broken = True
    journal.record("tick_start")
    allow = tmp_path / ".sdd" / ALLOW_JOURNAL_GAPS_FILE
    allow.parent.mkdir(parents=True)
    allow.touch()
    assert task_lifecycle._pre_spawn_checks_pass(_orch(journal), 0)
    assert journal.lost_events == 1


def test_finished_tasks_wait_for_the_journal(
    journal: EventJournal, disk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged: list[str] = []

    def _process(_orch: Any, task: Any, _futures: Any, _result: Any) -> None:
        merged.append(task.id)
        if task.id == "t1" and merged == ["t1"]:
            disk.broken = True
            journal.record("lost while t1 merges")

    monkeypatch.setattr(task_lifecycle, "_process_single_completed_task", _process)
    monkeypatch.setattr(task_lifecycle, "_enqueue_alive_exit_janitor_pass", lambda *_a, **_k: None)
    orch = _orch(journal, _processed_done_tasks={})
    tasks: Any = [SimpleNamespace(id=tid, status=TaskStatus.DONE) for tid in ("t1", "t2")]

    task_lifecycle.process_completed_tasks(orch, tasks, None)
    task_lifecycle.process_completed_tasks(orch, tasks, None)
    assert merged == ["t1"]

    disk.broken = False
    journal.record("tick_start")
    task_lifecycle.process_completed_tasks(orch, tasks, None)
    assert merged == ["t1", "t2"]


def test_dead_agent_with_accepted_work_keeps_its_worktree(
    journal: EventJournal, disk: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk.broken = True
    journal.record("lost")
    monkeypatch.setattr(agent_lifecycle, "_has_accepted_task", lambda *_a: True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    spawner = MagicMock()
    spawner.get_worktree_path.return_value = worktree
    session: Any = SimpleNamespace(id="s1", role="backend", task_ids=["t1"])
    orch = SimpleNamespace(_recorder=journal, _spawner=spawner, _preserved_worktrees={})

    agent_lifecycle._dispose_dead_worktree(orch, session, reason="dead_agent")

    spawner.reap_completed_agent.assert_called_once_with(session, skip_merge=True, defer_cleanup=True)
    spawner.cleanup_worktree.assert_not_called()


def test_replay_verify_reports_the_run_as_incomplete(
    journal: EventJournal, disk: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bernstein.cli.commands.advanced_cmd import _replay_verify_journal

    disk.broken = True
    journal.record("lost")
    disk.broken = False
    journal.record("after")

    with pytest.raises(SystemExit) as exc:
        _replay_verify_journal(run_id="run-1", sdd_dir=str(tmp_path / ".sdd"), as_json=True)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["coverage"] == "partial"
