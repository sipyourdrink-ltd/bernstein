"""Agent inspection routes - logs, kill signals, and SSE output streams."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import StreamingResponse

from bernstein.core.routes._sse import SSE_RESPONSES
from bernstein.core.server import AgentKillResponse, AgentLogsResponse, read_log_tail

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

router = APIRouter()

# Maximum idle poll ticks before the SSE stream closes when the session has no
# log file (prevents an infinite hang on an id that never produces one).
_MAX_IDLE_TICKS = 30
_POLL_INTERVAL = 1.0
# Once the log exists the stream stays open through quiet stretches: the web UI
# reconnects whenever a stream ends and appends the replayed log to what it
# already shows, so closing after half a minute of silence (a long model call,
# a session that has finished) made every line appear again and again. A
# comment line every ``_KEEPALIVE_TICKS`` polls keeps proxies from timing the
# connection out; ``_MAX_QUIET_TICKS`` still bounds a stream nobody reads.
_MAX_QUIET_TICKS = 3600
_KEEPALIVE_TICKS = 15

# Session-id sanitiser - only allow chars that can legitimately appear in an
# agent session id (role, dashes, hex). Blocks path traversal payloads such as
# ``../../etc/passwd`` and absolute paths like ``/etc/shadow``.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")

# Synthetic session ids are emitted as "<role>-<task_short>" by the fallback
# path in :func:`list_agents` and never correspond to a real log file.
_SYNTHETIC_PREFIX = "synthetic-"

# Map TaskStatus → AgentSession-like status string the GUI understands.
_TASK_TO_AGENT_STATUS: dict[str, str] = {
    "open": "idle",
    "claimed": "spawning",
    "in_progress": "running",
    "done": "completed",
    "closed": "completed",
    "failed": "failed",
    "blocked": "stalled",
    "waiting_for_subtasks": "stalled",
    "cancelled": "dead",
    "orphaned": "dead",
    "pending_approval": "merging",
    "planned": "idle",
}


def _runtime_dir(request: Request) -> Path:
    return request.app.state.runtime_dir  # type: ignore[no-any-return]


def _validate_session_id(session_id: str) -> None:
    """Reject any session_id that could escape the runtime dir.

    Raises:
        HTTPException 400 when the value contains path separators or other
        characters not permitted in a session identifier.
    """
    if not _SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")


def _is_synthetic(session_id: str) -> bool:
    return session_id.startswith(_SYNTHETIC_PREFIX)


# ---------------------------------------------------------------------------
# GET /agents - list of all known agent sessions (web GUI list view)
# ---------------------------------------------------------------------------


def _task_store(request: Request) -> Any:
    return request.app.state.store


def _cost_for_role(store: Any, role: str) -> float:
    """Best-effort role-aggregated cost lookup that never raises."""
    try:
        getter = getattr(store, "cost_by_role", None)
        if getter is None:
            return 0.0
        costs = getter()
        if isinstance(costs, dict):
            value = costs.get(role)
            if isinstance(value, (int, float)):
                return float(value)
    # bot-ack: pre-existing-1723 (best-effort cost lookup; never raise on GUI)
    except Exception:
        return 0.0
    return 0.0


def _first_task_title(store: Any, task_ids: list[str]) -> str | None:
    """Title of the first task a session holds (best-effort GUI enrichment)."""
    if not task_ids or not hasattr(store, "get_task"):
        return None
    try:
        t = store.get_task(task_ids[0])
        if t is not None:
            return getattr(t, "title", None)
    # bot-ack: pre-existing-1723 (task lookup is best-effort enrichment)
    except Exception:
        return None
    return None


def _token_meter(tokens_in: int, tokens_out: int) -> dict[str, int]:
    """The fields the web UI's per-session token meter is drawn from.

    The drawer reads a total and its split into prompt, context and tools, and
    shows zeros for a field that is missing. Input tokens are the prompt;
    nothing here knows how they divide into context and tool output, so those
    two stay absent rather than guessed.
    """
    return {"tokens_total": tokens_in + tokens_out, "tokens_prompt": tokens_in}


def _serialize_agent(store: Any, sid: str, s: Any, now: float) -> dict[str, Any]:
    spawn_ts = getattr(s, "spawn_ts", 0.0) or 0.0
    duration_ms = max(0, int((now - spawn_ts) * 1000)) if spawn_ts else None
    task_ids = list(getattr(s, "task_ids", []) or [])
    current_task_title = _first_task_title(store, task_ids)
    role = getattr(s, "role", "")
    tokens_used = int(getattr(s, "tokens_used", 0) or 0)
    tokens_in = int(getattr(s, "tokens_in", 0) or 0) or tokens_used
    tokens_out = int(getattr(s, "tokens_out", 0) or 0)
    return {
        "id": sid,
        "session_id": sid,
        "name": getattr(s, "name", None) or sid,
        "role": role,
        "status": getattr(s, "status", "starting"),
        "spawn_ts": spawn_ts,
        "heartbeat_ts": getattr(s, "heartbeat_ts", 0.0),
        "duration_ms": duration_ms,
        "tokens_used": tokens_used,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        **_token_meter(tokens_in, tokens_out),
        "context_utilization_pct": getattr(s, "context_utilization_pct", 0.0),
        "task_ids": task_ids,
        "current_task_id": task_ids[0] if task_ids else None,
        "current_task_title": current_task_title,
        "current_task": current_task_title,  # alias the GUI uses
        "model": getattr(getattr(s, "model_config", None), "name", None),
        "provider": getattr(s, "provider", None),
        "cost_usd": _cost_for_role(store, role),
        "exit_code": getattr(s, "exit_code", None),
        "synthetic": False,
    }


def _synthesize_agents_from_tasks(store: Any, now: float, tenant_id: str) -> list[dict[str, Any]]:
    """Fabricate one agent entry per claimed/in-progress task in *tenant_id*.

    Mock adapters never call ``TaskStore.heartbeat()``, so ``store.agents`` is
    empty even when the orchestrator has obviously claimed work. Without this
    fallback the GUI would render an empty grid and the "live" counter would
    perpetually read zero, despite the backlog clearly being in flight.

    Each fabricated entry carries the id and title of the task it was built
    from, so ``tenant_id`` is required rather than defaulted and is pushed
    into ``list_tasks``: a row outside the scope never becomes an entry.
    """
    if not hasattr(store, "list_tasks"):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for status_value in ("claimed", "in_progress"):
        try:
            tasks = store.list_tasks(status=status_value, tenant_id=tenant_id)
        # bot-ack: pre-existing-1723 (best-effort task synthesis for GUI fallback)
        except Exception:
            tasks = []
        for t in tasks:
            role = getattr(t, "role", "") or "agent"
            task_id = str(getattr(t, "id", "") or "")
            if not task_id:
                continue
            short = task_id.replace("-", "")[:8]
            sid = f"{_SYNTHETIC_PREFIX}{role}-{short}"
            if sid in seen:
                continue
            seen.add(sid)
            claimed_at = getattr(t, "claimed_at", None) or getattr(t, "created_at", None) or 0.0
            duration_ms = max(0, int((now - claimed_at) * 1000)) if claimed_at else None
            agent_status = _TASK_TO_AGENT_STATUS.get(status_value, "running")
            out.append(
                {
                    "id": sid,
                    "session_id": sid,
                    "name": f"{role}-{short}",
                    "role": role,
                    "status": agent_status,
                    "spawn_ts": claimed_at,
                    "heartbeat_ts": 0.0,
                    "duration_ms": duration_ms,
                    "tokens_used": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "context_utilization_pct": 0.0,
                    "task_ids": [task_id],
                    "current_task_id": task_ids_first(t),
                    "current_task_title": getattr(t, "title", None),
                    "current_task": getattr(t, "title", None),
                    "model": getattr(t, "model", None),
                    "provider": None,
                    "cost_usd": _cost_for_role(store, role),
                    "exit_code": None,
                    "synthetic": True,
                }
            )
    return out


def task_ids_first(task: Any) -> str | None:
    """Return the task ID as a string, or None if it is empty or absent."""
    return str(getattr(task, "id", "")) or None


# How old the orchestrator's session snapshot may be before it is not trusted:
# it is rewritten every tick, so a file this old belongs to a run that is gone.
_SNAPSHOT_MAX_AGE_S = 300.0

# Orchestrator session status (``runtime/agents.json``) -> the vocabulary the GUI
# grid is drawn in (the one :data:`_TASK_TO_AGENT_STATUS` speaks); any other
# status is already in it and passes through. A finished session ("dead") is
# told apart by its exit code.
_SESSION_TO_AGENT_STATUS: dict[str, str] = {
    "starting": "spawning",
    "working": "running",
}

# Grid statuses of a session that is over, as opposed to one still at work.
_FINISHED_STATUSES = frozenset({"completed", "dead", "failed"})


def _read_session_snapshot(runtime_dir: Path, now: float) -> list[dict[str, Any]]:
    """Return the session rows of the orchestrator's latest ``agents.json``.

    The orchestrator rewrites the file every tick with every session it tracks,
    whatever adapter spawned it. A missing, unreadable or stale file yields no
    rows rather than an error: callers fall back to the next source.
    """
    path = runtime_dir / "agents.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    written_at = payload.get("ts")
    if isinstance(written_at, (int, float)) and now - float(written_at) > _SNAPSHOT_MAX_AGE_S:
        return []
    rows = payload.get("agents")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("task_ids", []), list)]


def _session_usage(runtime_dir: Path, sid: str, model: str | None, tokens_used: int) -> tuple[int, int, float]:
    """Tokens in/out and cost of one session, from its ``.tokens`` sidecar.

    The sidecar is the record every adapter that reports usage appends to, and
    the one the orchestrator itself prices live spend from, so the card shows
    the tokens the cost tracker books. The cost is what the agent reported on
    its records, when it did, and the tokens priced for the session's model
    otherwise. A session with no sidecar keeps the orchestrator's own running
    total (as input tokens, like a store session) and no cost.
    """
    from bernstein.core.cost.cost import read_tokens_sidecar_reported_cost_usd, read_tokens_sidecar_totals
    from bernstein.core.cost.model_prices import price_model_usage

    sidecar = runtime_dir / f"{sid}.tokens"
    tokens_in, tokens_out = read_tokens_sidecar_totals(sidecar)
    if tokens_in == 0 and tokens_out == 0:
        return tokens_used, 0, 0.0
    reported = read_tokens_sidecar_reported_cost_usd(sidecar)
    cost_usd = reported if reported is not None else price_model_usage(model or "", tokens_in, tokens_out).cost_usd
    return tokens_in, tokens_out, cost_usd


def _mtime(path: Path) -> float:
    """Modification time of *path*, or 0.0 when it does not exist."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _serialize_session_row(
    store: Any,
    runtime_dir: Path,
    row: dict[str, Any],
    sid: str,
    now: float,
) -> dict[str, Any]:
    """Shape one orchestrator session row like :func:`_serialize_agent` does."""
    raw_status = str(row.get("status") or "idle")
    exit_code = row.get("exit_code")
    finished = raw_status == "dead"
    status = _SESSION_TO_AGENT_STATUS.get(raw_status, raw_status)
    if finished:
        status = "completed" if exit_code == 0 else "dead"

    spawn_ts = float(row.get("spawn_ts") or 0.0)
    heartbeat_ts = _mtime(runtime_dir / "heartbeats" / f"{sid}.json")
    if finished:
        # A finished session has no heartbeat file any more; its last sign of
        # life is the last thing it wrote, and that is where its clock stops.
        heartbeat_ts = max(heartbeat_ts, _mtime(runtime_dir / f"{sid}.tokens"), _mtime(runtime_dir / f"{sid}.log"))
        ended_ts = heartbeat_ts
    else:
        ended_ts = now
    duration_ms = max(0, int((ended_ts - spawn_ts) * 1000)) if spawn_ts and ended_ts >= spawn_ts else None

    task_ids = [str(task_id) for task_id in (row.get("task_ids") or [])]
    title = _first_task_title(store, task_ids)
    model = row.get("model") if isinstance(row.get("model"), str) else None
    tokens_in, tokens_out, cost_usd = _session_usage(runtime_dir, sid, model, int(row.get("tokens_used") or 0))
    return {
        "id": sid,
        "session_id": sid,
        "name": sid,
        "role": str(row.get("role") or ""),
        "status": status,
        "spawn_ts": spawn_ts,
        "heartbeat_ts": heartbeat_ts,
        "duration_ms": duration_ms,
        "tokens_used": tokens_in + tokens_out,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        **_token_meter(tokens_in, tokens_out),
        "context_utilization_pct": float(row.get("context_utilization_pct") or 0.0),
        "task_ids": task_ids,
        "current_task_id": task_ids[0] if task_ids else None,
        "current_task_title": title,
        "current_task": title,
        "model": model,
        "provider": row.get("provider") if isinstance(row.get("provider"), str) else None,
        "cost_usd": round(cost_usd, 6),
        "exit_code": exit_code if isinstance(exit_code, int) else None,
        "synthetic": False,
    }


def _scoped_snapshot_rows(request: Request, runtime_dir: Path, now: float) -> list[tuple[str, dict[str, Any]]]:
    """The snapshot's sessions this caller may see, as ``(session_id, row)`` pairs in snapshot order.

    A row is dropped when its id could not be requested back (log, stream,
    kill), when it repeats an earlier id, or when it names a task outside the
    caller's tenant scope: the sessions carry no tenant of their own and are
    placed by the tasks they name.
    """
    from bernstein.core.routes.task_crud import task_ids_outside_tenant_scope

    rows = _read_session_snapshot(runtime_dir, now)
    if not rows:
        return []
    out_of_scope = task_ids_outside_tenant_scope(
        request,
        [str(task_id) for row in rows for task_id in (row.get("task_ids") or [])],
    )
    picked: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in rows:
        sid = str(row.get("id") or "")
        if not _SESSION_ID_RE.match(sid) or _is_synthetic(sid) or sid in seen:
            continue
        if any(str(task_id) in out_of_scope for task_id in (row.get("task_ids") or [])):
            continue
        picked.append((sid, row))
        seen.add(sid)
    return picked


def _row_finished(row: dict[str, Any]) -> bool:
    """Whether a snapshot row is a session that is over (what the grid draws as completed, dead or failed)."""
    raw_status = str(row.get("status") or "idle")
    return _SESSION_TO_AGENT_STATUS.get(raw_status, raw_status) in _FINISHED_STATUSES


def orchestrator_session_counts(request: Request) -> tuple[int, int]:
    """Count the orchestrator's sessions as ``(tracked, live)``.

    The sessions :func:`list_agents` falls back to when nothing registered over
    HTTP, narrowed the same way to the caller's tenant scope but only counted:
    ``/health`` is probed often and has no use for each session's usage and
    clocks. *live* is every tracked session that is not over. ``(0, 0)`` when
    the orchestrator has written no usable snapshot.
    """
    runtime_dir = getattr(request.app.state, "runtime_dir", None)
    if runtime_dir is None:
        return 0, 0
    rows = _scoped_snapshot_rows(request, runtime_dir, time.time())
    return len(rows), sum(1 for _sid, row in rows if not _row_finished(row))


def _agents_from_session_snapshot(request: Request, store: Any, now: float) -> list[dict[str, Any]]:
    """List the sessions the orchestrator tracks, as real (non-synthetic) agents.

    CLI adapters report liveness through heartbeat *files* and usage through the
    ``.tokens`` sidecar, not through ``POST /agents/{id}/heartbeat``, so the
    task store never learns about them; the orchestrator, which spawned them,
    does. Its per-tick snapshot carries each session's real id, role, status,
    model and tasks, and the same id names the session's log, so the card can
    open it.

    Narrowed to the caller's tenant scope like the store's own sessions: a row
    is placed by the tasks it names.
    """
    runtime_dir = _runtime_dir(request)
    out: list[dict[str, Any]] = []
    for sid, row in _scoped_snapshot_rows(request, runtime_dir, now):
        try:
            out.append(_serialize_session_row(store, runtime_dir, row, sid, now))
        except (TypeError, ValueError):
            # A row the orchestrator wrote half-way is not worth a failed page.
            continue
    # The grid draws cards in payload order and opens the first one. The
    # orchestrator keeps a session in its snapshot for a while after it ends, so
    # in spawn order the cards on top would all be finished ones: live sessions
    # go first (the one furthest along leading), then the finished, newest first.
    live = sorted((a for a in out if a["status"] not in _FINISHED_STATUSES), key=lambda a: a["spawn_ts"])
    finished = sorted((a for a in out if a["status"] in _FINISHED_STATUSES), key=lambda a: a["spawn_ts"], reverse=True)
    return live + finished


@router.get("/agents")
def list_agents(request: Request) -> list[dict[str, Any]]:
    """Return a flat list of agent sessions for the web GUI grid.

    Sessions come from the first source that has any:

    1. ``TaskStore.agents`` - sessions that registered themselves with
       ``POST /agents/{id}/heartbeat``.
    2. The orchestrator's session snapshot (``runtime/agents.json``) - every
       session it spawned and still tracks, with its real id, status, model,
       tasks and token usage. This is how CLI and mock adapters, which
       heartbeat through files, show up as live agents. Live sessions come
       first, then finished ones (the grid opens the first card).
    3. One synthesised entry per claimed/in-progress task, marked with
       ``"synthetic": true``. That keeps the GUI grid populated when work is
       obviously in flight but nothing reports a session (no snapshot yet, or
       one too old to trust) and avoids the dreaded "0 sessions" empty state.

    Every branch renders the id and title of the task a session is on, so every
    branch narrows to the caller's tenant scope: the live sessions carry no
    tenant of their own and are placed by the task they name, while the
    synthesised entries are built from a scoped read in the first place.
    """
    from bernstein.core.routes.task_crud import _resolve_request_tenant_scope, task_ids_outside_tenant_scope

    store = _task_store(request)
    sessions = getattr(store, "agents", {}) or {}

    now = time.time()
    out_of_scope = task_ids_outside_tenant_scope(
        request,
        [str(task_id) for s in sessions.values() for task_id in (getattr(s, "task_ids", None) or [])],
    )
    out: list[dict[str, Any]] = [
        _serialize_agent(store, sid, s, now)
        for sid, s in sessions.items()
        if not any(str(task_id) in out_of_scope for task_id in (getattr(s, "task_ids", None) or []))
    ]

    if not out:
        out = _agents_from_session_snapshot(request, store, now)

    if not out:
        out = _synthesize_agents_from_tasks(store, now, _resolve_request_tenant_scope(request))

    return out


# ---------------------------------------------------------------------------
# GET /agents/comparison - pairwise compare two sessions for the GUI overlay
# ---------------------------------------------------------------------------


@router.get("/agents/comparison")
def agents_comparison(
    request: Request,
    left: str | None = None,
    right: str | None = None,
) -> dict[str, Any]:
    """Return the {left, right, series} shape the GUI comparison overlay
    expects.

    The legacy version of this endpoint returned ``{"agents": [...]}``, which
    silently produced an empty render in the comparison drawer. We now look
    each session up by id, return the same agent dicts the grid uses, and
    emit a placeholder ``series`` (Phase 2 will populate it from metrics).
    """
    agents = list_agents(request)
    by_id = {a["session_id"]: a for a in agents}
    return {
        "left": by_id.get(left or ""),
        "right": by_id.get(right or ""),
        "series": [],
        "agents": agents,
    }


# ---------------------------------------------------------------------------
# GET /agents/{session_id}/logs
# ---------------------------------------------------------------------------


@router.get(
    "/agents/{session_id}/logs",
    responses={404: {"description": "No log for session"}},
)
def agent_logs(
    request: Request,
    session_id: str,
    tail_bytes: int = 0,
) -> AgentLogsResponse:
    """Return the log content for a running or finished agent session.

    Args:
        session_id: Agent session identifier (e.g. ``backend-abc12345``).
        tail_bytes: When > 0, only the last *tail_bytes* of the file are
            returned (partial leading line is stripped).  0 means full file.

    Returns:
        JSON with ``session_id``, ``content`` string, and ``size`` in bytes.

    Raises:
        HTTPException: 400 when session_id contains illegal characters,
            404 when no log file exists for the session.
    """
    _validate_session_id(session_id)
    if _is_synthetic(session_id):
        # Synthetic agents have no on-disk log - return an empty payload
        # rather than 404 so the GUI can render a friendly placeholder.
        return AgentLogsResponse(session_id=session_id, content="", size=0)
    runtime_dir = _runtime_dir(request)
    log_path = runtime_dir / f"{session_id}.log"
    if not log_path.exists():
        raise HTTPException(status_code=404, detail=f"No log for session {session_id!r}")

    size = log_path.stat().st_size
    offset = max(0, size - tail_bytes) if tail_bytes > 0 else 0
    content = read_log_tail(log_path, offset)

    return AgentLogsResponse(session_id=session_id, content=content, size=size)


# ---------------------------------------------------------------------------
# POST /agents/{session_id}/kill
# ---------------------------------------------------------------------------


@router.post("/agents/{session_id}/kill")
def agent_kill(request: Request, session_id: str) -> AgentKillResponse:
    """Request termination of an agent by writing a ``.kill`` signal file.

    The orchestrator polls for these files on each tick and calls
    ``spawner.kill(session)`` for the matching session.

    Args:
        session_id: Agent session to terminate.

    Returns:
        JSON with ``session_id`` and ``kill_requested: true``.

    Raises:
        HTTPException 400 when session_id contains illegal characters.
    """
    _validate_session_id(session_id)
    if _is_synthetic(session_id):
        # Synthetic sessions don't correspond to a real spawned process -
        # acknowledge the request so the UI doesn't show a hard failure,
        # but mark it as a no-op.
        return AgentKillResponse(session_id=session_id, kill_requested=False)
    runtime_dir = _runtime_dir(request)
    kill_file = runtime_dir / f"{session_id}.kill"
    kill_file.write_text(str(time.time()), encoding="utf-8")
    return AgentKillResponse(session_id=session_id, kill_requested=True)


# ---------------------------------------------------------------------------
# GET /agents/{session_id}/stream  (SSE)
# ---------------------------------------------------------------------------


@router.get("/agents/{session_id}/stream", response_class=StreamingResponse, responses=SSE_RESPONSES)
def agent_stream(request: Request, session_id: str) -> StreamingResponse:
    """Server-Sent Events stream of agent output for the given session.

    Replays all existing log content first, then tails the file for new
    lines.  Log lines are ``log`` events, the name the web UI's log pane
    listens for.  While the log exists the stream stays open through quiet
    stretches (a comment line every ``_KEEPALIVE_TICKS`` polls keeps proxies
    from timing it out) and closes after ``_MAX_QUIET_TICKS`` consecutive
    polls with no new data.  With no log file it closes after
    ``_MAX_IDLE_TICKS`` polls.

    For synthetic agents (no real log file) the stream emits a single
    ``unavailable`` event and closes immediately, avoiding an infinite
    reconnect loop in the browser.

    SSE event format::

        data: {"type": "connected", "session_id": "<id>"}

        event: log
        data: {"line": "<log line>"}

        : keepalive

        event: unavailable
        data: {"type": "unavailable", "reason": "synthetic", "session_id": "<id>"}

    Raises:
        HTTPException 400 when session_id contains illegal characters.
    """
    _validate_session_id(session_id)
    runtime_dir = _runtime_dir(request)
    log_path = runtime_dir / f"{session_id}.log"
    synthetic = _is_synthetic(session_id)

    async def _generate() -> AsyncGenerator[str, None]:
        yield f"data: {json.dumps({'type': 'connected', 'session_id': session_id})}\n\n"

        if synthetic:
            yield (
                "event: unavailable\n"
                f"data: {json.dumps({'type': 'unavailable', 'reason': 'synthetic', 'session_id': session_id})}\n\n"
            )
            return

        offset = 0
        idle_ticks = 0

        while True:
            if await request.is_disconnected():
                break

            if not log_path.exists():
                idle_ticks += 1
                if idle_ticks >= _MAX_IDLE_TICKS:
                    break
                await asyncio.sleep(_POLL_INTERVAL)
                continue

            content = read_log_tail(log_path, offset)
            # Recompute the offset *after* reading so we never skip bytes
            # written between ``stat()`` and ``read()``.
            new_offset = offset + len(content.encode("utf-8")) if content else log_path.stat().st_size

            if not content:
                idle_ticks += 1
                if idle_ticks >= _MAX_QUIET_TICKS:
                    break
                if idle_ticks % _KEEPALIVE_TICKS == 0:
                    yield ": keepalive\n\n"
                await asyncio.sleep(_POLL_INTERVAL)
                continue

            for line in content.splitlines():
                if line:
                    yield f"event: log\ndata: {json.dumps({'line': line})}\n\n"
            offset = new_offset
            idle_ticks = 0

            await asyncio.sleep(_POLL_INTERVAL)

    return StreamingResponse(_generate(), media_type="text/event-stream")
