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
from bernstein.core.models import AgentSession

from bernstein.core.tasks import task_lifecycle
from tests.unit.test_batch_agent_reap import _Server
from tests.unit.test_orchestrator import _build_orchestrator, _mock_adapter

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.orchestration.orchestrator import Orchestrator

_SID = "backend-batch"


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

    server = _Server(T_1="done", T_2="claimed")
    adapter = _mock_adapter()
    orch = _build_orchestrator(repo, httpx.MockTransport(server.handler), adapter=adapter)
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
    adapter.is_alive.return_value = False


def _time_out(orch: Orchestrator, session: AgentSession, adapter: MagicMock) -> None:
    session.spawn_ts = time.time() - 100_000
    session.heartbeat_ts = time.time() - 1_000


def _merged(repo: Path) -> set[str]:
    return set(_git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())


def _kept(repo: Path, name: str) -> bool:
    """True when some salvage or graveyard ref still holds *name*."""
    refs = _git(repo, "for-each-ref", "--format=%(refname)").splitlines()
    return any(
        name in _git(repo, "ls-tree", "-r", "--name-only", ref).splitlines() for ref in refs if ref != "refs/heads/main"
    )


@pytest.mark.parametrize("stop", [_exit, _time_out], ids=["exits", "times-out"])
def test_accepted_task_merges_without_the_uncommitted_files(tmp_path: Path, stop) -> None:  # type: ignore[no-untyped-def]
    orch, session, adapter, repo, server = _setup(tmp_path)
    stop(orch, session, adapter)

    with patch.object(task_lifecycle, "_run_verification_gates", wraps=task_lifecycle._run_verification_gates) as gates:
        orch.tick()

    assert [call.args[1].id for call in gates.call_args_list] == ["T-1"]
    assert {"one.txt", "two-committed.txt"} <= _merged(repo)
    assert "two-uncommitted.txt" not in _merged(repo)
    assert _kept(repo, "two-uncommitted.txt")
    assert server.gave_away("T-2") != []


@pytest.mark.parametrize("stop", [_exit, _time_out], ids=["exits", "times-out"])
def test_refused_task_merges_nothing(tmp_path: Path, stop) -> None:  # type: ignore[no-untyped-def]
    orch, session, adapter, repo, server = _setup(tmp_path)
    stop(orch, session, adapter)

    with patch.object(task_lifecycle, "_run_verification_gates", return_value=(False, None)):
        orch.tick()

    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "one.txt")
    assert _kept(repo, "two-uncommitted.txt")
    assert server.gave_away("T-2") != []


def test_rejected_approval_merges_nothing(tmp_path: Path) -> None:
    orch, session, adapter, repo, _server = _setup(tmp_path)
    gate = MagicMock()
    gate.evaluate.return_value = MagicMock(rejected=True, resolution="rejected")
    orch._approval_gate = gate
    _exit(orch, session, adapter)

    orch.tick()

    gate.evaluate.assert_called_once()
    assert _merged(repo) == {".gitignore"}
    assert _kept(repo, "two-uncommitted.txt")
