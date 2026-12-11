"""GET /agents lists the sessions the orchestrator tracks, not only those that POSTed a heartbeat.

CLI and mock adapters report liveness through heartbeat files and usage through the
``.tokens`` sidecar. Nothing relays either to the task store, so ``store.agents`` stays
empty for them and the grid used to be drawn from claimed tasks alone: every card
synthetic (spawning, zero tokens, no log to open). The orchestrator's per-tick
snapshot (``runtime/agents.json``) names every session it spawned, under the id its
log is filed by; the route now reads it before it falls back to tasks, and GET /health
counts the same live sessions instead of reporting no agents next to a full grid.
"""

from __future__ import annotations

import json
import os
import time
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient

from bernstein.core.cost.model_prices import price_model_usage
from bernstein.core.server import create_app
from bernstein.core.server.server_models import TaskCreate

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from fastapi import FastAPI

SESSION_ID = "backend-0a1b2c3d"
TASK_TITLE = "Add idempotency keys to POST /charges"


@pytest.fixture()
def tmp_runtime(tmp_path: Path) -> Path:
    runtime = tmp_path / ".sdd" / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "tasks.jsonl").write_text("")
    return runtime


@pytest.fixture()
def app(tmp_runtime: Path) -> FastAPI:
    return create_app(jsonl_path=tmp_runtime / "tasks.jsonl")


def _session_row(session_id: str = SESSION_ID, **overrides: Any) -> dict[str, Any]:
    """One entry of the orchestrator's ``agents.json``, shaped like the real writer's."""
    row: dict[str, Any] = {
        "id": session_id,
        "role": "backend",
        "status": "working",
        "exit_code": None,
        "model": "mock",
        "task_ids": [],
        "pid": 4242,
        "spawn_ts": time.time() - 30,
        "provider": None,
        "tokens_used": 0,
        "context_utilization_pct": 0.0,
    }
    row.update(overrides)
    return row


def _write_snapshot(runtime: Path, rows: list[dict[str, Any]], *, written_at: float | None = None) -> None:
    payload = {"ts": time.time() if written_at is None else written_at, "agents": rows}
    (runtime / "agents.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_heartbeat(runtime: Path, session_id: str = SESSION_ID) -> None:
    beats = runtime / "heartbeats"
    beats.mkdir(exist_ok=True)
    (beats / f"{session_id}.json").write_text(json.dumps({"timestamp": time.time(), "status": "working"}))


def _append_usage(
    runtime: Path,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float | None,
    session_id: str = SESSION_ID,
) -> None:
    record: dict[str, Any] = {"ts": time.time(), "in": tokens_in, "out": tokens_out}
    if cost_usd is not None:
        record["cost_usd"] = cost_usd
    with (runtime / f"{session_id}.tokens").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _touch(path: Path, at: float) -> None:
    path.write_text("", encoding="utf-8")
    os.utime(path, (at, at))


async def _create_task(app: FastAPI, title: str) -> Any:
    return await app.state.store.create(TaskCreate(title=title, description="demo task", role="backend"))


async def _list_agents(app: FastAPI) -> list[dict[str, Any]]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/agents")
    assert response.status_code == 200
    body: list[dict[str, Any]] = response.json()
    return body


# ---------------------------------------------------------------------------
# A live session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrator_session_is_listed_as_a_running_agent(app: FastAPI, tmp_runtime: Path) -> None:
    task = await _create_task(app, TASK_TITLE)
    _write_snapshot(tmp_runtime, [_session_row(task_ids=[task.id])])
    _write_heartbeat(tmp_runtime)
    _append_usage(tmp_runtime, 1200, 150, 0.0045)
    _append_usage(tmp_runtime, 1100, 140, 0.0042)

    rows = await _list_agents(app)

    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == row["session_id"] == SESSION_ID
    assert row["synthetic"] is False
    assert row["status"] == "running"
    assert (row["tokens_in"], row["tokens_out"], row["tokens_used"]) == (2300, 290, 2590)
    # The drawer's token meter reads these two; without them it draws "0 tokens this run".
    assert (row["tokens_total"], row["tokens_prompt"]) == (2590, 2300)
    assert row["cost_usd"] == pytest.approx(0.0087)
    assert row["current_task_id"] == task.id
    assert row["current_task_title"] == TASK_TITLE
    assert row["model"] == "mock"
    assert abs(row["heartbeat_ts"] - time.time()) < 10
    assert 29_000 <= row["duration_ms"] < 60_000


@pytest.mark.asyncio
async def test_live_sessions_are_listed_before_finished_ones(app: FastAPI, tmp_runtime: Path) -> None:
    """The grid opens the first card: it must be a session at work, not the oldest finished one."""
    now = time.time()
    _write_snapshot(
        tmp_runtime,
        [
            _session_row("backend-done0001", status="dead", exit_code=0, spawn_ts=now - 400),
            _session_row("backend-done0002", status="dead", exit_code=0, spawn_ts=now - 300),
            _session_row("backend-live0001", status="working", spawn_ts=now - 90),
            _session_row("backend-live0002", status="working", spawn_ts=now - 200),
            _session_row("backend-new00001", status="starting", spawn_ts=now - 2),
            _session_row("backend-done0003", status="dead", exit_code=1, spawn_ts=now - 100),
        ],
    )

    rows = await _list_agents(app)

    # Live first, furthest along leading; then finished, most recent first.
    assert [row["id"] for row in rows] == [
        "backend-live0002",
        "backend-live0001",
        "backend-new00001",
        "backend-done0003",
        "backend-done0002",
        "backend-done0001",
    ]


@pytest.mark.asyncio
async def test_counters_move_between_polls(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(tmp_runtime, [_session_row()])
    _append_usage(tmp_runtime, 1200, 150, 0.0045)
    before = (await _list_agents(app))[0]

    _append_usage(tmp_runtime, 1100, 140, 0.0042)
    after = (await _list_agents(app))[0]

    assert after["tokens_used"] > before["tokens_used"]
    assert after["tokens_in"] > before["tokens_in"]
    assert after["cost_usd"] > before["cost_usd"]


@pytest.mark.asyncio
async def test_starting_session_is_spawning_and_other_statuses_pass_through(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(
        tmp_runtime,
        [
            _session_row("backend-aaaa0001", status="starting"),
            _session_row("backend-aaaa0002", status="idle"),
            _session_row("backend-aaaa0003", status="stalled"),
        ],
    )

    rows = await _list_agents(app)

    assert {row["id"]: row["status"] for row in rows} == {
        "backend-aaaa0001": "spawning",
        "backend-aaaa0002": "idle",
        "backend-aaaa0003": "stalled",
    }


# ---------------------------------------------------------------------------
# Usage and cost
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_without_a_sidecar_keeps_the_orchestrators_own_total(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(tmp_runtime, [_session_row(tokens_used=1234)])

    row = (await _list_agents(app))[0]

    assert (row["tokens_used"], row["tokens_in"], row["tokens_out"], row["cost_usd"]) == (1234, 1234, 0, 0.0)


@pytest.mark.asyncio
async def test_cost_is_priced_from_the_model_when_the_agent_reports_none(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(
        tmp_runtime,
        [_session_row("backend-priced01", model="sonnet"), _session_row("backend-unpriced", model="mock")],
    )
    for session_id in ("backend-priced01", "backend-unpriced"):
        _append_usage(tmp_runtime, 20_000, 2_000, None, session_id)

    rows = {row["id"]: row for row in await _list_agents(app)}

    assert rows["backend-priced01"]["cost_usd"] == pytest.approx(price_model_usage("sonnet", 20_000, 2_000).cost_usd)
    assert rows["backend-priced01"]["cost_usd"] > 0
    assert rows["backend-unpriced"]["cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_a_cost_the_agent_reports_wins_over_the_model_price(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(tmp_runtime, [_session_row(model="mock")])
    _append_usage(tmp_runtime, 20_000, 2_000, 0.09)

    row = (await _list_agents(app))[0]

    assert row["cost_usd"] == pytest.approx(0.09)


# ---------------------------------------------------------------------------
# A finished session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("exit_code", "expected"), [(0, "completed"), (1, "dead"), (None, "dead")])
async def test_finished_session_is_completed_or_dead_by_its_exit_code(
    app: FastAPI, tmp_runtime: Path, exit_code: int | None, expected: str
) -> None:
    spawned = time.time() - 600
    _write_snapshot(tmp_runtime, [_session_row(status="dead", exit_code=exit_code, spawn_ts=spawned)])
    _touch(tmp_runtime / f"{SESSION_ID}.log", spawned + 50)

    row = (await _list_agents(app))[0]

    assert row["status"] == expected
    assert row["exit_code"] == exit_code
    assert row["synthetic"] is False


@pytest.mark.asyncio
async def test_finished_session_stops_its_clock_at_the_last_thing_it_wrote(app: FastAPI, tmp_runtime: Path) -> None:
    """Its heartbeat file is gone; ``duration_ms`` must not keep growing, nor read zero."""
    spawned = time.time() - 600
    _write_snapshot(tmp_runtime, [_session_row(status="dead", exit_code=0, spawn_ts=spawned)])
    _touch(tmp_runtime / f"{SESSION_ID}.tokens", spawned + 40)
    _touch(tmp_runtime / f"{SESSION_ID}.log", spawned + 50)

    row = (await _list_agents(app))[0]

    assert row["duration_ms"] == pytest.approx(50_000, abs=1_000)
    assert row["heartbeat_ts"] == pytest.approx(spawned + 50, abs=1)


@pytest.mark.asyncio
async def test_finished_session_with_nothing_on_disk_has_no_duration(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(tmp_runtime, [_session_row(status="dead", exit_code=0)])

    row = (await _list_agents(app))[0]

    assert row["status"] == "completed"
    assert row["duration_ms"] is None


# ---------------------------------------------------------------------------
# Which source wins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_registered_with_the_store_win_over_the_snapshot(app: FastAPI, tmp_runtime: Path) -> None:
    app.state.store.heartbeat("registered-agent", "backend", "working")
    _write_snapshot(tmp_runtime, [_session_row()])

    rows = await _list_agents(app)

    assert [row["id"] for row in rows] == ["registered-agent"]


def _stale_snapshot(runtime: Path) -> None:
    _write_snapshot(runtime, [_session_row()], written_at=time.time() - 3600)


def _malformed_snapshot(runtime: Path) -> None:
    (runtime / "agents.json").write_text("{not json", encoding="utf-8")


def _wrong_shape_snapshot(runtime: Path) -> None:
    (runtime / "agents.json").write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")


def _absent_snapshot(runtime: Path) -> None:
    (runtime / "agents.json").unlink(missing_ok=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write_snapshot",
    [
        pytest.param(_stale_snapshot, id="stale"),
        pytest.param(_malformed_snapshot, id="malformed"),
        pytest.param(_wrong_shape_snapshot, id="wrong-shape"),
        pytest.param(_absent_snapshot, id="absent"),
    ],
)
async def test_an_unusable_snapshot_falls_back_to_the_claimed_tasks(
    app: FastAPI, tmp_runtime: Path, write_snapshot: Callable[[Path], None]
) -> None:
    task = await _create_task(app, "Rotate the webhook signing secret")
    await app.state.store.claim_by_id(task.id, claimed_by_session="s-1")
    write_snapshot(tmp_runtime)

    rows = await _list_agents(app)

    assert [row["synthetic"] for row in rows] == [True]
    assert rows[0]["current_task_id"] == task.id


@pytest.mark.asyncio
async def test_rows_that_cannot_be_requested_back_or_are_half_written_are_skipped(
    app: FastAPI, tmp_runtime: Path
) -> None:
    _write_snapshot(
        tmp_runtime,
        [
            _session_row("../../etc/passwd"),
            _session_row("synthetic-backend-1234abcd"),
            _session_row(""),
            _session_row("backend-halfdone", spawn_ts="soon"),
            _session_row("backend-badtasks", task_ids="not-a-list"),
            _session_row(SESSION_ID),
            _session_row(SESSION_ID),
        ],
    )

    rows = await _list_agents(app)

    assert [row["id"] for row in rows] == [SESSION_ID]


# ---------------------------------------------------------------------------
# /health counts the same sessions
# ---------------------------------------------------------------------------


async def _health(app: FastAPI) -> dict[str, Any]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.asyncio
async def test_health_counts_the_sessions_the_orchestrator_is_running(app: FastAPI, tmp_runtime: Path) -> None:
    """Nothing registers over HTTP for a CLI or mock adapter: /health read 0 agents next to a full grid."""
    _write_snapshot(
        tmp_runtime,
        [
            _session_row("backend-0000000a"),
            _session_row("qa-0000000b", status="starting"),
            _session_row("docs-0000000c", status="dead", exit_code=0),
        ],
    )

    body = await _health(app)

    assert body["agent_count"] == 2
    assert body["components"]["agents"] == {"status": "ok", "active": 2, "detail": "2 active"}


@pytest.mark.asyncio
async def test_health_counts_no_agents_without_a_usable_snapshot(app: FastAPI, tmp_runtime: Path) -> None:
    _stale_snapshot(tmp_runtime)

    body = await _health(app)

    assert body["agent_count"] == 0
    assert body["components"]["agents"] == {"status": "ok", "active": 0, "detail": "no active agents"}


@pytest.mark.asyncio
async def test_health_counts_registered_agents_before_the_snapshot(app: FastAPI, tmp_runtime: Path) -> None:
    """Same precedence as GET /agents: sessions that registered themselves are the ones counted."""
    app.state.store.heartbeat("registered-agent", "backend", "working")
    _write_snapshot(tmp_runtime, [_session_row("backend-0000000a"), _session_row("qa-0000000b")])

    body = await _health(app)

    assert body["agent_count"] == 1
    assert body["components"]["agents"]["active"] == 1


@pytest.mark.asyncio
async def test_health_and_the_grid_agree_on_the_live_sessions(app: FastAPI, tmp_runtime: Path) -> None:
    _write_snapshot(
        tmp_runtime,
        [
            _session_row("backend-0000000a"),
            _session_row("qa-0000000b", status="dead", exit_code=1),
            _session_row("../not-a-session"),
        ],
    )

    live = [row for row in await _list_agents(app) if row["status"] not in {"completed", "dead", "failed"}]
    body = await _health(app)

    assert body["agent_count"] == len(live) == 1


# ---------------------------------------------------------------------------
# "Open log full" for a listed session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_log_of_a_listed_session_opens(
    app: FastAPI, tmp_runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The id the grid lists is the id the log routes serve: the log opens instead of 'unavailable'."""
    from bernstein.core.routes import agents as agents_routes

    # The test transport returns only once the stream has ended; end it after one quiet poll.
    monkeypatch.setattr(agents_routes, "_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(agents_routes, "_MAX_QUIET_TICKS", 1)
    _write_snapshot(tmp_runtime, [_session_row()])
    (tmp_runtime / f"{SESSION_ID}.log").write_text(
        "mock agent · simulated work, no model is called\nPLAN · Add idempotency keys\n", encoding="utf-8"
    )
    listed = (await _list_agents(app))[0]["id"]
    streamed: list[str] = []
    event_names: list[str] = []

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        logs = await client.get(f"/agents/{listed}/logs")
        async with client.stream("GET", f"/agents/{listed}/stream") as stream:
            assert stream.status_code == 200
            async for raw in stream.aiter_lines():
                if raw.startswith("event: "):
                    event_names.append(raw[7:])
                if not raw.startswith("data: "):
                    continue
                payload = json.loads(raw[6:])
                assert payload.get("type") != "unavailable"
                if "line" in payload:
                    streamed.append(payload["line"])

    assert logs.status_code == 200
    assert "simulated work, no model is called" in logs.json()["content"]
    assert streamed == ["mock agent · simulated work, no model is called", "PLAN · Add idempotency keys"]
    # The Agents drawer's log pane only handles named ``log`` events.
    assert event_names == ["log", "log"]


def test_a_store_session_carries_the_same_token_meter_fields() -> None:
    """Sessions that heartbeat over HTTP get the meter fields too (input tokens fall back to the total)."""
    from types import SimpleNamespace

    from bernstein.core.routes.agents import _serialize_agent

    session = SimpleNamespace(
        role="backend", status="working", tokens_used=1000, tokens_in=0, tokens_out=0, task_ids=[]
    )

    row = _serialize_agent(SimpleNamespace(), "backend-store001", session, time.time())

    assert (row["tokens_in"], row["tokens_total"], row["tokens_prompt"]) == (1000, 1000, 1000)
