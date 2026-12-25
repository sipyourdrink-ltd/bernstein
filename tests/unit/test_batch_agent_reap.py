"""An agent holding several tasks is not stopped before it has finished all of them.

A batch agent reports each task with its own request. Processing the first one
merges the agent's branch and stops the agent, so it has to wait for the rest.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import httpx
import pytest
from bernstein.core.models import AgentSession

from bernstein.core.orchestration.orchestrator_cleanup import drain_before_cleanup
from tests.unit.test_orchestrator import (
    _build_orchestrator,
    _make_task,
    _mock_adapter,
    _task_as_dict,
)

if TYPE_CHECKING:
    from bernstein.core.orchestration.orchestrator import Orchestrator

_TICKS = 12  # more than one normal tick, where stale claims are released


@pytest.fixture(autouse=True)
def _no_settle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick with only finished tasks otherwise sleeps before confirming the run is over."""
    monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")


class _Server:
    """The part of the task server these runs read, with a log of its writes."""

    def __init__(self, **statuses: str) -> None:
        self.statuses = {tid.replace("_", "-"): status for tid, status in statuses.items()}
        self.writes: list[str] = []
        self.down = False

    def _task(self, task_id: str) -> dict[str, object]:
        return _task_as_dict(_make_task(id=task_id, status=self.statuses[task_id]))

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if self.down:
            raise httpx.ConnectError("down", request=request)
        if request.method != "GET":
            self.writes.append(f"{path} {request.content.decode()}")
            task_id, _, action = path.removeprefix("/tasks/").partition("/")
            if task_id in self.statuses and action in ("fail", "reopen"):
                self.statuses[task_id] = "failed" if action == "fail" else "open"
            # A created task needs an id: gate repair and conflict resolution read it.
            return httpx.Response(200, json={"id": "NEW-1"} if path == "/tasks" else {})
        if path == "/status":
            # A normal tick stops early when this fails, before stale claims are released.
            return httpx.Response(200, json={})
        if path == "/tasks":
            wanted = request.url.params.get("status")
            return httpx.Response(200, json=[self._task(t) for t, s in self.statuses.items() if wanted in (None, s)])
        task_id = path.removeprefix("/tasks/")
        if task_id in self.statuses:
            return httpx.Response(200, json=self._task(task_id))
        return httpx.Response(404)

    def gave_away(self, task_id: str) -> list[str]:
        """Writes that fail, retry or requeue *task_id*."""
        return [w for w in self.writes if task_id in w and "/close" not in w]


def _run(tmp_path: Path, server: _Server) -> tuple[Orchestrator, AgentSession, MagicMock, MagicMock]:
    adapter = _mock_adapter()
    orch = _build_orchestrator(tmp_path, httpx.MockTransport(server.handler), adapter=adapter)
    session = AgentSession(id="backend-batch", role="backend", pid=11, task_ids=["T-1", "T-2"], status="working")
    orch._agents[session.id] = session
    for task_id in session.task_ids:
        orch._task_to_session[task_id] = session.id
    reap = MagicMock(wraps=orch._spawner.reap_completed_agent)
    orch._spawner.reap_completed_agent = reap  # type: ignore[method-assign]
    return orch, session, adapter, reap


def _tick(orch: Orchestrator, times: int = 1) -> list[str]:
    verified: list[str] = []
    for _ in range(times):
        verified += orch.tick().verified
    return verified


@pytest.mark.parametrize("unfinished", ["claimed", "in_progress", "suspended"])
def test_first_completion_leaves_the_agent_and_its_other_task_alone(tmp_path: Path, unfinished: str) -> None:
    server = _Server(T_1="done", T_2=unfinished)
    orch, session, _adapter, reap = _run(tmp_path, server)

    verified = _tick(orch, _TICKS)

    assert session.status != "dead"
    reap.assert_not_called()
    assert verified == []
    assert server.gave_away("T-2") == []

    server.statuses["T-2"] = "done"
    verified = _tick(orch, _TICKS)

    assert sorted(verified) == ["T-1", "T-2"]
    assert session.status == "dead"
    assert reap.call_count == 1


def test_both_done_in_one_tick_are_processed_at_once(tmp_path: Path) -> None:
    orch, session, _adapter, reap = _run(tmp_path, _Server(T_1="done", T_2="done"))

    assert sorted(_tick(orch)) == ["T-1", "T-2"]
    assert session.status == "dead"
    assert reap.call_count == 1


def test_a_failed_sibling_holds_nothing_back(tmp_path: Path) -> None:
    orch, session, _adapter, reap = _run(tmp_path, _Server(T_1="done", T_2="failed"))

    assert _tick(orch) == ["T-1"]
    assert session.status == "dead"
    assert reap.call_count == 1


@pytest.mark.parametrize("unfinished", ["claimed", "in_progress"])
def test_an_agent_that_dies_releases_the_held_task(tmp_path: Path, unfinished: str) -> None:
    server = _Server(T_1="done", T_2=unfinished)
    orch, session, adapter, _reap = _run(tmp_path, server)
    assert _tick(orch) == []

    adapter.is_alive.return_value = False
    verified = _tick(orch, _TICKS)

    assert verified == ["T-1"]
    assert session.status == "dead"
    assert server.gave_away("T-2") != []
    assert orch._held_done_tasks == set()


def test_drain_processes_a_held_task_of_an_agent_that_does_not_exit(tmp_path: Path) -> None:
    orch, _session, _adapter, reap = _run(tmp_path, _Server(T_1="done", T_2="claimed"))
    assert _tick(orch) == []

    drain_before_cleanup(orch, timeout_s=0.0)

    assert "T-1" in orch._processed_done_tasks
    assert reap.call_count == 1
    assert orch._held_done_tasks == set()


def test_drain_processes_a_held_task_of_an_agent_that_exits(tmp_path: Path) -> None:
    orch, _session, adapter, reap = _run(tmp_path, _Server(T_1="done", T_2="claimed"))
    assert _tick(orch) == []
    adapter.is_alive.return_value = False

    drain_before_cleanup(orch, timeout_s=5.0)

    assert "T-1" in orch._processed_done_tasks
    assert reap.call_count == 1
