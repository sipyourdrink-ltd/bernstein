"""A batch agent that stops early has its finished task checked before any merge.

Real repository and worktree: the dead-agent path must not commit or merge the
work of the unfinished task ahead of the gates and approval of the finished one.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.git_ops import PullRequestResult
from bernstein.core.models import AgentSession, OrchestratorConfig, Task

from bernstein.core.approval import ApprovalGate, ApprovalMode
from bernstein.core.orchestration.orchestrator import TickResult
from bernstein.core.quality.quality_gates import QualityGateCheckResult, QualityGatesResult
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


def _kill_request(orch: Orchestrator, session: AgentSession, _adapter: MagicMock) -> None:
    kill_file = orch._workdir / ".sdd" / "runtime" / f"{session.id}.kill"
    kill_file.write_text("1", encoding="utf-8")
    # Called here because the tick does not read these files itself.
    orch._check_kill_signals(TickResult())
    assert session.status == "dead"


def _over_token_budget(orch: Orchestrator, session: AgentSession, _adapter: MagicMock) -> None:
    session.token_budget = 100
    # The count is read again from this file on every tick.
    tokens_file = orch._workdir / ".sdd" / "runtime" / f"{session.id}.tokens"
    tokens_file.write_text(json.dumps({"ts": time.time(), "in": 600, "out": 400}) + "\n", encoding="utf-8")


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


_STOPS = pytest.mark.parametrize("stop", [_kill_request, _over_token_budget], ids=["kill-request", "token-budget"])


@_STOPS
def test_stopped_agent_has_its_done_task_checked_and_merged(tmp_path: Path, stop) -> None:  # type: ignore[no-untyped-def]
    orch, session, adapter, repo, server = _setup(tmp_path)
    assert orch._held_done_tasks == {"T-1"}
    real_gates = task_lifecycle._run_verification_gates
    merged_at_check: list[set[str]] = []

    def check(*args: object, **kwargs: object) -> object:
        merged_at_check.append(_merged(repo))
        return real_gates(*args, **kwargs)  # type: ignore[arg-type]

    stop(orch, session, adapter)
    with patch.object(task_lifecycle, "_run_verification_gates", side_effect=check) as gates:
        verified = _tick(orch)

    assert session.status == "dead"
    assert verified == ["T-1"]
    assert [call.args[1].id for call in gates.call_args_list] == ["T-1"]
    assert merged_at_check == [{".gitignore"}]
    assert {"one.txt", "two-committed.txt"} <= _merged(repo)
    assert "two-uncommitted.txt" not in _merged(repo)
    assert _kept(repo, "two-uncommitted.txt")
    assert orch._spawner.get_worktree_path(_SID) is None
    assert not orch._held_done_tasks
    assert len(_retries(server)) == 1


@_STOPS
def test_stopped_agent_whose_done_task_is_refused_merges_nothing(tmp_path: Path, stop) -> None:  # type: ignore[no-untyped-def]
    orch, session, adapter, repo, server = _setup(tmp_path)
    stop(orch, session, adapter)

    with patch.object(task_lifecycle, "_run_verification_gates", return_value=(False, None)) as gates:
        assert _tick(orch) == []

    assert gates.call_count == 1
    assert server.statuses["T-1"] == "open"
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")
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


@pytest.mark.parametrize("unfinished", ["claimed", "in_progress"])
def test_closing_a_held_task_disposes_of_its_dead_agent(tmp_path: Path, unfinished: str) -> None:
    orch, session, adapter, repo, server = _setup(tmp_path)
    assert "T-1" in orch._held_done_tasks
    _exit(orch, session, adapter)
    server.statuses.update({"T-1": "closed", "T-2": unfinished})

    assert orch.tick().verified == []

    assert session.status == "dead"
    assert not orch._held_done_tasks
    assert "T-1" not in orch._task_to_session
    assert orch._spawner.get_worktree_path(_SID) is None
    assert _SID not in orch._worktree_holders({})
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-uncommitted.txt")

    _tick(orch)
    assert len(_retries(server)) == 1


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


def _created(server: _Server) -> list[str]:
    return [w for w in server.writes if w.startswith("/tasks {")]


def _closed(server: _Server) -> list[str]:
    return [w for w in server.writes if w.endswith("/close {}")]


@pytest.mark.parametrize("bad", ["T-1", "T-2"], ids=["failing-first", "passing-first"])
def test_shared_branch_gets_no_gate_repair(tmp_path: Path, bad: str) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    health = MagicMock(wraps=orch._record_provider_health)
    orch._record_provider_health = health  # type: ignore[method-assign]

    def gates(o, task, session, result):  # type: ignore[no-untyped-def]
        passed = task.id != bad
        check = QualityGateCheckResult(gate="tests", passed=passed, blocked=not passed, detail="1 failed")
        return passed, QualityGatesResult(task_id=task.id, passed=passed, gate_results=[check])

    with patch.object(task_lifecycle, "_run_quality_gates", side_effect=gates):
        assert orch.tick().verified == []

    assert not _created(server)
    assert orch._preserved_worktrees == {}
    assert [server.statuses[tid] for tid in ("T-1", "T-2")] == ["open", "open"]
    assert _merged(repo) == {".gitignore"}
    assert orch._spawner.get_worktree_path(_SID) is None
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-uncommitted.txt")
    # The passing task is refused with its sibling, so it is not counted a success.
    assert [call.kwargs["success"] for call in health.call_args_list] == [False]


def _pr_gate(repo: Path) -> tuple[ApprovalGate, MagicMock]:
    create = MagicMock(return_value=PullRequestResult(success=True, pr_url="https://example.com/pr/1"))
    gate = ApprovalGate(
        mode=ApprovalMode.PR,
        workdir=repo,
        auto_merge=False,
        _push_branch_fn=MagicMock(return_value=MagicMock(ok=True)),
        _create_pr_fn=create,
    )
    return gate, create


def test_two_passing_tasks_open_one_pull_request(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    orch._approval_gate, create = _pr_gate(repo)

    with caplog.at_level(logging.INFO, logger=task_lifecycle.__name__):
        orch.tick()

    create.assert_called_once()
    body = create.call_args.kwargs["body"]
    for task_id in ("T-1", "T-2"):
        assert f"- `{task_id}`: Implement feature X\n" in body
        assert f"PR created for task {task_id}: https://example.com/pr/1" in caplog.text
    assert "The same agent also had" not in body
    assert _merged(repo) == {".gitignore"}
    assert not _closed(server)


def test_the_pull_request_names_a_failed_task_of_the_same_agent(tmp_path: Path) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    server.statuses["T-2"] = "failed"
    orch._approval_gate, create = _pr_gate(repo)

    orch.tick()

    create.assert_called_once()
    body = create.call_args.kwargs["body"]
    assert "The same agent also had `T-2`. This branch may hold unfinished commits for that work." in body
    assert "- `T-2`" not in body


def test_no_pull_request_when_a_later_task_is_rejected(tmp_path: Path) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    # Mixed risk: the first task goes by pull request, a person rejects the second.
    gate = MagicMock()
    gate.evaluate.side_effect = lambda task, **_kw: MagicMock(approved=False, rejected=task.id == "T-2")
    orch._approval_gate = gate

    orch.tick()

    assert gate.evaluate.call_count == 2
    gate.create_pr.assert_not_called()
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")


def test_merge_conflict_closes_neither_task(tmp_path: Path) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    (repo / "one.txt").write_text("2\n", encoding="utf-8")
    _git(repo, "add", "one.txt")
    _git(repo, "commit", "-q", "-m", "other work")
    reap = MagicMock(wraps=orch._spawner.reap_completed_agent)
    orch._spawner.reap_completed_agent = reap  # type: ignore[method-assign]

    orch.tick()

    assert reap.call_count == 1
    assert len(_created(server)) == 1
    assert "[CONFLICT]" in _created(server)[0]
    assert not _closed(server)
    assert (repo / "one.txt").read_text(encoding="utf-8") == "2\n"
    assert "two-committed.txt" not in _merged(repo)
    assert _kept(repo, "two-committed.txt")


def test_interrupted_check_of_one_task_merges_neither(tmp_path: Path) -> None:
    orch, _session, _adapter, repo, server = _setup(tmp_path)
    _finish_both(orch, server)

    def gates(o, task, session, result, passed):  # type: ignore[no-untyped-def]
        if task.id == "T-2":
            raise RuntimeError("gate crashed")
        return True, None

    reap = MagicMock(wraps=orch._spawner.reap_completed_agent)
    orch._spawner.reap_completed_agent = reap  # type: ignore[method-assign]
    with patch.object(task_lifecycle, "_run_verification_gates", side_effect=gates):
        assert orch.tick().verified == []

    assert [call.kwargs["skip_merge"] for call in reap.call_args_list] == [True]
    assert [server.statuses[tid] for tid in ("T-1", "T-2")] == ["open", "open"]
    assert _merged(repo) == {".gitignore"}
    # The worktree stays for inspection.
    assert orch._spawner.get_worktree_path(_SID) is not None
    assert "one.txt" in _git(repo, "ls-tree", "-r", "--name-only", f"agent/{_SID}")


def test_error_on_a_shared_branch_leaves_earlier_tasks_settled(tmp_path: Path) -> None:
    orch, _session, _adapter, _repo, server = _setup(tmp_path)
    _finish_both(orch, server)
    server.statuses["T-3"] = "done"
    tasks = [Task.from_dict(server._task(tid)) for tid in ("T-3", "T-1", "T-2")]
    real = task_lifecycle._check_completed_task

    def check(o, task, *args, **kwargs):  # type: ignore[no-untyped-def]
        if task.id == "T-2":
            raise RuntimeError("boom")
        return real(o, task, *args, **kwargs)

    result = TickResult()
    with patch.object(task_lifecycle, "_check_completed_task", side_effect=check), pytest.raises(RuntimeError):
        task_lifecycle.process_completed_tasks(orch, tasks, result)

    assert result.verified == ["T-3"]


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
