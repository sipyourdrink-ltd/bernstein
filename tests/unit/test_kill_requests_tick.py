"""A ``.kill`` request is carried out by the orchestrator's tick."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from bernstein.core.models import AgentSession, ModelConfig
from fastapi.testclient import TestClient

from bernstein.core.defaults import ORCHESTRATOR
from bernstein.core.server.server_app import create_app
from tests.unit.test_orchestrator import _build_orchestrator

_SID = "backend-0a1b2c3d"


def _healthy(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=[] if request.url.path == "/tasks" else {})


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down", request=request)


def _setup(tmp_path: Path, handler=_healthy):
    orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler))
    session = AgentSession(
        id=_SID, role="backend", pid=12345, status="working", model_config=ModelConfig("mock-model", "high")
    )
    orch._agents[_SID] = session
    kill_file = tmp_path / ".sdd" / "runtime" / f"{_SID}.kill"
    kill_file.parent.mkdir(parents=True, exist_ok=True)
    kill_file.write_text("1")
    return orch, session, kill_file


def _stop(session: AgentSession) -> None:
    session.status = "dead"


@pytest.mark.parametrize(
    ("handler", "tick_count"),
    [(_healthy, 0), (_unreachable, 0), (_unreachable, ORCHESTRATOR.normal_tick_phase - 1)],
    ids=["healthy", "task-fetch-fails", "health-check-fails"],
)
def test_tick_stops_the_agent_named_by_a_kill_file(tmp_path: Path, handler, tick_count: int) -> None:
    orch, session, kill_file = _setup(tmp_path, handler)
    orch._tick_count = tick_count
    with (
        patch.object(orch._spawner, "check_alive", side_effect=lambda s: s.status != "dead"),
        patch.object(orch._spawner, "kill", side_effect=_stop) as kill,
    ):
        result = orch.tick()

    kill.assert_called_once_with(session)
    assert _SID in result.reaped
    assert not kill_file.exists()


def test_kill_that_raises_is_retried_and_does_not_end_the_tick(tmp_path: Path) -> None:
    orch, _, kill_file = _setup(tmp_path, _unreachable)
    with (
        patch.object(orch._spawner, "check_alive", side_effect=lambda s: s.status != "dead"),
        patch.object(orch._spawner, "kill", side_effect=[OSError("no"), None]) as kill,
    ):
        first = orch.tick()
        assert kill_file.exists()
        assert _SID not in first.reaped
        assert any(error.startswith("fetch_all") for error in first.errors)
        second = orch.tick()

    assert kill.call_count == 2
    assert _SID in second.reaped
    assert not kill_file.exists()


def test_agent_that_already_exited_is_not_killed(tmp_path: Path) -> None:
    orch, _, kill_file = _setup(tmp_path, _unreachable)
    with (
        patch.object(orch._spawner, "check_alive", return_value=False),
        patch.object(orch._spawner, "kill") as kill,
    ):
        result = orch.tick()

    kill.assert_not_called()
    assert _SID not in result.reaped
    assert not kill_file.exists()


def test_kill_file_for_an_unknown_session_touches_no_agent(tmp_path: Path) -> None:
    orch, _, kill_file = _setup(tmp_path)
    stale = kill_file.with_name("backend-ffffffff.kill")
    kill_file.rename(stale)
    with (
        patch.object(orch._spawner, "check_alive", return_value=True),
        patch.object(orch._spawner, "kill") as kill,
    ):
        orch.tick()

    kill.assert_not_called()
    assert not stale.exists()


def test_a_request_to_the_endpoint_stops_the_agent_at_the_next_tick(tmp_path: Path) -> None:
    orch, session, kill_file = _setup(tmp_path)
    kill_file.unlink()
    app = create_app(jsonl_path=tmp_path / ".sdd" / "runtime" / "tasks.jsonl", enforce_loopback_host=False)

    response = TestClient(app).post(f"/agents/{_SID}/kill")
    assert response.json()["kill_requested"] is True
    assert kill_file.exists()

    with (
        patch.object(orch._spawner, "check_alive", side_effect=lambda s: s.status != "dead"),
        patch.object(orch._spawner, "kill", side_effect=_stop) as kill,
    ):
        orch.tick()

    kill.assert_called_once_with(session)
    assert not kill_file.exists()
