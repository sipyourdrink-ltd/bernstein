"""A batch agent that changed nothing: its idle task is retried, the others keep their verdict.

A task that has to change files is refused when its agent left the worktree as
it was. A sibling that needed no change is not refused for that: the shared
branch is empty, so there is no refused work that could land with it.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.models import AgentSession, OrchestratorConfig

from bernstein.core.tasks import task_lifecycle, unchanged_work
from bernstein.core.tasks.unchanged_work import EMPTY_DIFF_SIGNAL
from tests.unit.test_batch_agent_reap import _Server
from tests.unit.test_batch_agent_reap_worktree import _closed, _commit, _git, _kept, _merged, _retries
from tests.unit.test_orchestrator import _build_orchestrator, _mock_adapter

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.orchestration.orchestrator import Orchestrator

_SID = "backend-batch"

#: Two ways a task can pass although nothing changed.
_RESEARCH = {"task_type": "research"}
_SIGNALS = {"completion_signals": [{"type": "path_exists", "value": ".gitignore"}]}


@pytest.fixture(autouse=True)
def _no_settle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")


class _TypedServer(_Server):
    """Tasks that are all done, with the given fields on top of the defaults."""

    def __init__(self, tasks: dict[str, dict[str, Any]]) -> None:
        super().__init__(**dict.fromkeys(tasks, "done"))
        self.fields = tasks

    def _task(self, task_id: str) -> dict[str, object]:
        return super()._task(task_id) | self.fields[task_id]


def _idle_batch(tmp_path: Path, tasks: dict[str, dict[str, Any]]) -> tuple[Orchestrator, Path, _TypedServer]:
    """An agent reported all of *tasks* done and left its worktree as it was."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitignore").write_text(".sdd/\ntemplates/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "checkout", "-q", "-b", "run")

    server = _TypedServer(tasks)
    config = OrchestratorConfig(
        max_agents=6, max_tasks_per_agent=3, server_url="http://testserver", merge_strategy="direct"
    )
    orch = _build_orchestrator(repo, httpx.MockTransport(server.handler), adapter=_mock_adapter(), config=config)
    spawner = orch._spawner
    spawner._worktree_paths[_SID] = spawner._worktree_mgr.create(_SID)  # type: ignore[union-attr]
    spawner._worktree_roots[_SID] = repo.resolve()
    orch._agents[_SID] = AgentSession(
        id=_SID, role="backend", pid=11, task_ids=list(tasks), status="working", spawn_ts=time.time()
    )
    for task_id in tasks:
        orch._task_to_session[task_id] = _SID
    return orch, repo, server


@pytest.mark.parametrize("passing", [_RESEARCH, _SIGNALS], ids=["needs-no-diff", "signals-pass"])
@pytest.mark.parametrize("order", [("T-1", "T-2"), ("T-2", "T-1")], ids=["passed-first", "idle-first"])
def test_a_passed_task_is_not_sent_back_for_its_idle_sibling(
    tmp_path: Path, passing: dict[str, Any], order: tuple[str, str]
) -> None:
    fields = {"T-1": passing, "T-2": {}}
    orch, repo, server = _idle_batch(tmp_path, {task_id: fields[task_id] for task_id in order})

    result = orch.tick()

    assert result.verified == ["T-1"]
    assert result.verification_failures == [("T-2", [EMPTY_DIFF_SIGNAL])]
    assert _closed(server) == ["/tasks/T-1/close {}"]
    assert server.gave_away("T-1") == []
    assert len(_retries(server)) == 1
    assert "without changing anything" in _retries(server)[0]
    assert _merged(repo) == {".gitignore"}
    assert orch._spawner.get_worktree_path(_SID) is None


def test_a_commit_made_while_the_agent_is_stopped_is_not_merged(tmp_path: Path) -> None:
    """The idle task was refused, so what its agent still commits has not been checked."""
    orch, repo, server = _idle_batch(tmp_path, {"T-1": _RESEARCH, "T-2": {}})
    worktree = orch._spawner.get_worktree_path(_SID)
    assert worktree is not None
    real = orch._spawner.reap_completed_agent

    def reap(*args: Any, **kwargs: Any) -> Any:
        _commit(worktree, "late.txt")
        return real(*args, **kwargs)

    with patch.object(orch._spawner, "reap_completed_agent", side_effect=reap) as reaped:
        assert orch.tick().verified == ["T-1"]

    assert reaped.call_count == 1
    assert len(_retries(server)) == 1
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "late.txt")


def test_a_commit_made_during_the_checks_sends_both_back(tmp_path: Path) -> None:
    """The branch is not empty any more, and the idle task was refused before that."""
    orch, repo, server = _idle_batch(tmp_path, {"T-2": {}, "T-1": _RESEARCH})
    worktree = orch._spawner.get_worktree_path(_SID)
    assert worktree is not None

    def gates(o: Any, task: Any, session: Any, result: Any, passed: bool) -> tuple[bool, None]:
        if task.id == "T-1":
            _commit(worktree, "late.txt")
        return passed, None

    with patch.object(task_lifecycle, "_run_verification_gates", side_effect=gates):
        assert orch.tick().verified == []

    assert _closed(server) == []
    assert server.statuses["T-1"] == "open"
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "late.txt")


def test_a_worktree_that_cannot_be_read_again_sends_both_back(tmp_path: Path) -> None:
    """The first reading said "no change"; the commit after it is seen by nobody."""
    orch, repo, server = _idle_batch(tmp_path, {"T-2": {}, "T-1": _RESEARCH})
    worktree = orch._spawner.get_worktree_path(_SID)
    assert worktree is not None
    real = unchanged_work.worktree_changed
    broken: list[bool] = []

    def gates(o: Any, task: Any, session: Any, result: Any, passed: bool) -> tuple[bool, None]:
        if task.id == "T-1":
            _commit(worktree, "late.txt")
            broken.append(True)
        return passed, None

    def read(path: Any) -> bool | None:
        if broken:
            raise OSError("git did not answer")
        return real(path)

    with (
        patch.object(task_lifecycle, "_run_verification_gates", side_effect=gates),
        patch.object(unchanged_work, "worktree_changed", side_effect=read),
    ):
        assert orch.tick().verified == []

    assert broken
    assert _closed(server) == []
    assert server.statuses["T-1"] == "open"
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "late.txt")


def test_no_pull_request_is_opened_for_an_empty_branch(tmp_path: Path) -> None:
    orch, _repo, server = _idle_batch(tmp_path, {"T-1": _RESEARCH, "T-2": {}})
    gate = MagicMock(mode="pr")
    gate.evaluate.return_value = MagicMock(rejected=False, approved=False)
    orch._approval_gate = gate

    with patch.object(task_lifecycle, "_create_approval_pr") as opened:
        assert orch.tick().verified == ["T-1"]

    assert gate.evaluate.call_count == 1
    opened.assert_not_called()
    assert _closed(server) == ["/tasks/T-1/close {}"]
    assert len(_retries(server)) == 1


def test_a_failed_check_still_sends_the_others_back(tmp_path: Path) -> None:
    missing = {"completion_signals": [{"type": "path_exists", "value": "missing.txt"}]}
    orch, _repo, server = _idle_batch(tmp_path, {"T-1": _RESEARCH, "T-2": {}, "T-3": missing})

    assert orch.tick().verified == []

    assert _closed(server) == []
    assert server.statuses["T-1"] == "open"


def test_only_the_passed_task_is_put_to_approval(tmp_path: Path) -> None:
    orch, _repo, server = _idle_batch(tmp_path, {"T-1": _RESEARCH, "T-2": {}})
    gate = MagicMock()
    gate.evaluate.return_value = MagicMock(rejected=True, resolution="rejected")
    orch._approval_gate = gate

    orch.tick()

    assert [call.args[0].id for call in gate.evaluate.call_args_list] == ["T-1"]
    assert _closed(server) == []
    assert server.gave_away("T-1") == []
    assert len(_retries(server)) == 1
