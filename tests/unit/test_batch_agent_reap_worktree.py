"""A batch agent that stops early has its finished task checked before any merge.

Real repository and worktree: the dead-agent path must not commit or merge the
work of the unfinished task ahead of the gates and approval of the finished one.
"""

from __future__ import annotations

import subprocess
import time
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.models import AgentSession, OrchestratorConfig

from bernstein.core.approval import ApprovalGate, ApprovalMode
from bernstein.core.tasks import task_lifecycle
from tests.unit.test_batch_agent_reap import _Server
from tests.unit.test_orchestrator import _build_orchestrator, _mock_adapter

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.orchestration.orchestrator import Orchestrator

_SID = "backend-batch"


@pytest.fixture(autouse=True)
def _no_settle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick with only finished tasks otherwise sleeps before confirming the run is over."""
    monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def _commit(cwd: Path, name: str) -> None:
    (cwd / name).write_text("1\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", name)


def _setup(tmp_path: Path) -> tuple[Orchestrator, AgentSession, MagicMock, Path, _Server]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitignore").write_text(".sdd/\ntemplates/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "seed")
    # Agent work is never merged onto the default branch without an override.
    _git(repo, "checkout", "-q", "-b", "run")

    server = _Server(T_1="done", T_2="claimed")
    adapter = _mock_adapter()
    # Direct merge: the default strategy opens a pull request, and there is no remote here.
    config = OrchestratorConfig(
        max_agents=6, max_tasks_per_agent=3, server_url="http://testserver", merge_strategy="direct"
    )
    orch = _build_orchestrator(repo, httpx.MockTransport(server.handler), adapter=adapter, config=config)
    spawner = orch._spawner
    worktree = spawner._worktree_mgr.create(_SID)  # type: ignore[union-attr]
    spawner._worktree_paths[_SID] = worktree
    spawner._worktree_roots[_SID] = repo.resolve()

    session = AgentSession(
        id=_SID, role="backend", pid=11, task_ids=["T-1", "T-2"], status="working", spawn_ts=time.time()
    )
    orch._agents[_SID] = session
    for task_id in session.task_ids:
        orch._task_to_session[task_id] = _SID

    _commit(worktree, "one.txt")
    assert orch.tick().verified == []
    _commit(worktree, "two-committed.txt")
    (worktree / "two-uncommitted.txt").write_text("half\n", encoding="utf-8")
    return orch, session, adapter, repo, server


def _exit(orch: Orchestrator, session: AgentSession, adapter: MagicMock) -> None:
    # Only this agent's process: one the orchestrator starts afterwards stays up.
    adapter.is_alive.side_effect = lambda pid: pid != session.pid


def _time_out(orch: Orchestrator, session: AgentSession, adapter: MagicMock) -> None:
    session.spawn_ts = time.time() - 100_000
    session.heartbeat_ts = time.time() - 1_000


def _merged(repo: Path) -> set[str]:
    return set(_git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())


def _kept(repo: Path, name: str) -> bool:
    """True when some salvage or graveyard ref still holds *name*."""
    refs = _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/salvage", "refs/graveyard").splitlines()
    return any(name in _git(repo, "ls-tree", "-r", "--name-only", ref).splitlines() for ref in refs)


def _tick(orch: Orchestrator, times: int = 12) -> list[str]:
    """Tick past a normal tick, where stale claims are released."""
    verified: list[str] = []
    for _ in range(times):
        verified += orch.tick().verified
    return verified


def _redo_and_land(orch: Orchestrator, repo: Path, server: _Server) -> None:
    """The agent the orchestrator started for the reopened task finishes it."""
    redo = orch._task_to_session["T-1"]
    assert redo != _SID
    assert orch._agents[redo].status != "dead"
    worktree = orch._spawner.get_worktree_path(redo)
    assert worktree is not None
    _commit(worktree, "redo.txt")
    server.statuses["T-1"] = "done"

    with patch.object(task_lifecycle, "_run_verification_gates", wraps=task_lifecycle._run_verification_gates) as gates:
        assert _tick(orch) == ["T-1"]

    assert gates.call_count == 1
    assert "redo.txt" in _merged(repo)


def _retries(server: _Server) -> list[str]:
    return [w for w in server.writes if w.startswith("/tasks/T-2/fail")]


@pytest.mark.parametrize("stop", [_exit, _time_out], ids=["exits", "times-out"])
def test_accepted_task_merges_without_the_uncommitted_files(tmp_path: Path, stop) -> None:  # type: ignore[no-untyped-def]
    orch, session, adapter, repo, server = _setup(tmp_path)
    stop(orch, session, adapter)

    with patch.object(task_lifecycle, "_run_verification_gates", wraps=task_lifecycle._run_verification_gates) as gates:
        verified = _tick(orch)

    assert verified == ["T-1"]
    assert [call.args[1].id for call in gates.call_args_list] == ["T-1"]
    assert gates.call_args.args[2] is session
    assert {"one.txt", "two-committed.txt"} <= _merged(repo)
    assert "two-uncommitted.txt" not in _merged(repo)
    assert _kept(repo, "two-uncommitted.txt")
    assert orch._spawner.get_worktree_path(_SID) is None
    assert len(_retries(server)) == 1


def test_refused_task_is_checked_once_and_its_redo_is_checked_and_merged(tmp_path: Path) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    _exit(orch, session, adapter)

    with patch.object(task_lifecycle, "_run_verification_gates", return_value=(False, None)) as gates:
        assert _tick(orch) == []

    assert gates.call_count == 1
    assert server.statuses["T-1"] == "open"
    assert "T-1" not in orch._processed_done_tasks
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-uncommitted.txt")
    assert orch._spawner.get_worktree_path(_SID) is None
    assert len(_retries(server)) == 1

    _redo_and_land(orch, repo, server)


def test_rejected_approval_merges_nothing(tmp_path: Path) -> None:
    orch, session, adapter, repo, _server = _setup(tmp_path)
    gate = MagicMock()
    gate.evaluate.return_value = MagicMock(rejected=True, resolution="rejected")
    orch._approval_gate = gate
    _exit(orch, session, adapter)

    _tick(orch)

    gate.evaluate.assert_called_once()
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "two-uncommitted.txt")
    assert orch._spawner.get_worktree_path(_SID) is None


def test_closing_a_held_task_disposes_of_its_dead_agent(tmp_path: Path) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    assert "T-1" in orch._held_done_tasks
    _exit(orch, session, adapter)
    server.statuses["T-1"] = "closed"

    assert orch.tick().verified == []

    assert session.status == "dead"
    assert not orch._held_done_tasks
    assert "T-1" not in orch._task_to_session
    assert "T-2" not in orch._task_to_session
    assert orch._spawner.get_worktree_path(_SID) is None
    assert _SID not in orch._worktree_holders({})
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-uncommitted.txt")


def test_reopened_held_task_runs_again(tmp_path: Path) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    _exit(orch, session, adapter)
    server.statuses["T-1"] = "open"

    assert _tick(orch) == []
    assert not orch._held_done_tasks
    assert orch._task_to_session.get("T-1") != _SID
    assert "T-1" not in orch._processed_done_tasks
    assert orch._spawner.get_worktree_path(_SID) is None
    assert _merged(repo) == {".gitignore"}

    _redo_and_land(orch, repo, server)


def _finish_both(orch: Orchestrator, server: _Server) -> None:
    """The agent commits the rest of its work and reports the second task done too."""
    worktree = orch._spawner.get_worktree_path(_SID)
    assert worktree is not None
    _git(worktree, "add", "two-uncommitted.txt")
    _git(worktree, "commit", "-q", "-m", "rest")
    server.statuses["T-2"] = "done"


@pytest.mark.parametrize("refused", ["T-1", "T-2", None])
def test_two_tasks_done_together_land_only_if_both_pass(tmp_path: Path, refused: str | None) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    had_worktree: list[bool] = []

    def gates(o, task, session, result, passed):  # type: ignore[no-untyped-def]
        had_worktree.append(o._spawner.get_worktree_path(session.id) is not None)
        return task.id != refused, None

    reap = MagicMock(wraps=orch._spawner.reap_completed_agent)
    orch._spawner.reap_completed_agent = reap  # type: ignore[method-assign]
    with patch.object(task_lifecycle, "_run_verification_gates", side_effect=gates):
        verified = orch.tick().verified

    assert had_worktree == [True, True]
    assert reap.call_count == 1
    if refused is None:
        assert verified == ["T-1", "T-2"]
        assert {"one.txt", "two-committed.txt", "two-uncommitted.txt"} <= _merged(repo)
    else:
        assert verified == []
        assert _merged(repo) == {".gitignore"}
        assert [server.statuses[tid] for tid in ("T-1", "T-2")] == ["open", "open"]
        assert not [w for w in server.writes if w.endswith("/close {}")]
        assert _kept(repo, "one.txt")
        assert _kept(repo, "two-uncommitted.txt")


def test_approval_rejected_for_the_second_task_merges_nothing(tmp_path: Path) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    gate = MagicMock()
    gate.evaluate.side_effect = lambda task, **_kw: MagicMock(rejected=task.id == "T-2", approved=True)
    orch._approval_gate = gate

    orch.tick()

    assert gate.evaluate.call_count == 2
    assert _merged(repo) == {".gitignore"}
    assert not [w for w in server.writes if w.endswith("/close {}")]
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-uncommitted.txt")


@pytest.mark.parametrize("both", [True, False], ids=["both-done", "agent-exits"])
def test_no_pull_request_keeps_the_commits(tmp_path: Path, both: bool) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    # The repository has no remote, so the push for the pull request fails.
    orch._approval_gate = ApprovalGate(mode=ApprovalMode.PR, workdir=repo)
    if both:
        _finish_both(orch, server)
    else:
        _exit(orch, session, adapter)

    with patch("time.sleep"):
        _tick(orch, 1)

    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-committed.txt")
    assert _kept(repo, "two-uncommitted.txt")


def test_held_task_waits_out_an_unreadable_server(tmp_path: Path) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    _exit(orch, session, adapter)
    server.down = True

    assert orch.tick().verified == []
    assert session.status == "dead"
    assert orch._task_to_session["T-1"] == _SID
    assert orch._spawner.get_worktree_path(_SID) is not None
    assert _merged(repo) == {".gitignore"}

    server.down = False
    assert _tick(orch) == ["T-1"]
    assert "one.txt" in _merged(repo)
