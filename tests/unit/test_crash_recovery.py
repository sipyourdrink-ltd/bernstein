"""Tests for crash recovery - orphaned agent detection and resume.

Tests cover:
- OrchestratorConfig has recovery fields with defaults
- spawn_for_resume uses a preserved worktree path
- spawn_for_resume prompt includes crash context and changed files
- max_crash_retries is enforced (task fails after limit)
- restart strategy cleans up worktree and spawns fresh
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.models import (
    AgentSession,
    Complexity,
    OrchestratorConfig,
    Scope,
    Task,
    TaskStatus,
    TaskType,
)
from bernstein.core.orchestrator import Orchestrator
from bernstein.core.spawner import AgentSpawner

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.core.agents.response_style import render_style_addendum
from bernstein.core.cost.model_call_ledger import ModelCallLedger

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_task(
    *,
    id: str = "T-001",
    role: str = "backend",
    title: str = "Implement feature X",
    description: str = "Write the code.",
    status: str = "open",
) -> Task:
    return Task(
        id=id,
        title=title,
        description=description,
        role=role,
        scope=Scope.MEDIUM,
        complexity=Complexity.MEDIUM,
        status=TaskStatus(status),
        task_type=TaskType.STANDARD,
    )


def _task_as_dict(task: Task) -> dict:
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "role": task.role,
        "priority": task.priority,
        "scope": task.scope.value,
        "complexity": task.complexity.value,
        "estimated_minutes": task.estimated_minutes,
        "status": task.status.value,
        "depends_on": task.depends_on,
        "owned_files": task.owned_files,
        "assigned_agent": task.assigned_agent,
        "result_summary": task.result_summary,
        "task_type": task.task_type.value,
        "completion_signals": [],
        "progress_log": [],
        "version": 1,
        "mcp_servers": [],
    }


def _mock_adapter(pid: int = 42) -> MagicMock:
    adapter = MagicMock(spec=CLIAdapter)
    adapter.name.return_value = "crash-recovery-fixture"
    adapter.spawn.return_value = SpawnResult(pid=pid, proc=None, log_path=None)
    adapter.is_alive.return_value = True
    adapter.is_rate_limited.return_value = False
    return adapter


def _make_spawner(tmp_path: Path, adapter: CLIAdapter | None = None) -> AgentSpawner:
    if adapter is None:
        adapter = _mock_adapter()
    return AgentSpawner(
        adapter=adapter,
        templates_dir=tmp_path / "templates",
        workdir=tmp_path,
        default_model="mock-model",
    )


# ---------------------------------------------------------------------------
# 1. Config defaults
# ---------------------------------------------------------------------------


def test_orchestrator_config_has_recovery_field():
    """OrchestratorConfig should expose recovery strategy with default 'resume'."""
    config = OrchestratorConfig()
    assert config.recovery == "resume"


def test_orchestrator_config_has_max_crash_retries_field():
    """OrchestratorConfig should expose max_crash_retries with default 2."""
    config = OrchestratorConfig()
    assert config.max_crash_retries == 2


def test_orchestrator_config_recovery_accepts_all_strategies():
    """recovery should accept 'resume', 'restart', and 'escalate'."""
    for strategy in ("resume", "restart", "escalate"):
        cfg = OrchestratorConfig(recovery=strategy)
        assert cfg.recovery == strategy


# ---------------------------------------------------------------------------
# 2. spawn_for_resume - uses provided worktree path
# ---------------------------------------------------------------------------


def test_spawn_for_resume_uses_provided_worktree(tmp_path: Path):
    """spawn_for_resume must spawn the agent in the preserved worktree directory."""
    adapter = _mock_adapter()
    spawner = _make_spawner(tmp_path, adapter)

    task = _make_task()
    worktree_path = tmp_path / ".sdd" / "worktrees" / "old-session"
    worktree_path.mkdir(parents=True)

    session = spawner.spawn_for_resume([task], worktree_path=worktree_path, changed_files=[])

    row = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert row is not None and row.adapter_id == "crash-recovery-fixture"
    adapter.spawn.assert_called_once()
    call_kwargs = adapter.spawn.call_args
    assert (
        call_kwargs.kwargs["workdir"] == worktree_path
        or call_kwargs.args[1] == worktree_path
        or (len(call_kwargs.args) > 1 and call_kwargs.args[1] == worktree_path)
    )


def test_spawn_for_resume_does_not_create_new_worktree(tmp_path: Path):
    """spawn_for_resume should not create a new worktree; it reuses the preserved one."""
    adapter = _mock_adapter()
    spawner = _make_spawner(tmp_path, adapter)
    spawner._use_worktrees = True  # even with worktrees enabled, resume must not create a new one
    spawner._worktree_mgr = MagicMock()

    task = _make_task()
    worktree_path = tmp_path / ".sdd" / "worktrees" / "preserved"
    worktree_path.mkdir(parents=True)

    spawner.spawn_for_resume([task], worktree_path=worktree_path, changed_files=[])

    spawner._worktree_mgr.create.assert_not_called()


# ---------------------------------------------------------------------------
# 3. spawn_for_resume - prompt includes crash context
# ---------------------------------------------------------------------------


def test_spawn_for_resume_prompt_mentions_crash(tmp_path: Path):
    """spawn_for_resume prompt must tell the agent the previous agent crashed."""
    adapter = _mock_adapter()
    spawner = _make_spawner(tmp_path, adapter)

    task = _make_task()
    worktree_path = tmp_path / ".sdd" / "worktrees" / "crash-wt"
    worktree_path.mkdir(parents=True)

    spawner.spawn_for_resume([task], worktree_path=worktree_path, changed_files=[])

    prompt = adapter.spawn.call_args.kwargs.get("prompt") or adapter.spawn.call_args.args[0]
    assert "crashed" in prompt.lower() or "previous agent" in prompt.lower()


def test_spawn_for_resume_prompt_includes_changed_files(tmp_path: Path):
    """spawn_for_resume prompt must list the files changed by the crashed agent."""
    adapter = _mock_adapter()
    spawner = _make_spawner(tmp_path, adapter)

    task = _make_task()
    worktree_path = tmp_path / ".sdd" / "worktrees" / "crash-wt2"
    worktree_path.mkdir(parents=True)
    changed = ["src/foo.py", "tests/test_foo.py"]

    spawner.spawn_for_resume([task], worktree_path=worktree_path, changed_files=changed)

    prompt = adapter.spawn.call_args.kwargs.get("prompt") or adapter.spawn.call_args.args[0]
    for f in changed:
        assert f in prompt


# ---------------------------------------------------------------------------
# 3b. spawn_for_resume - system_addendum (issue #3565)
# ---------------------------------------------------------------------------


def test_spawn_for_resume_forwards_system_addendum(tmp_path: Path):
    """A resumed agent must still receive its completion/heartbeat
    instructions via ``system_addendum``.

    Before the fix, ``spawn_for_resume`` bypassed the response-style
    resolution ``_spawn_for_tasks_internal`` performs and called
    ``adapter.spawn()`` without ``system_addendum`` at all, so it silently
    defaulted to ``""`` - the crashed-then-resumed agent could run to
    completion but never be seen to finish.
    """
    adapter = _mock_adapter()
    spawner = AgentSpawner(
        adapter=adapter,
        templates_dir=tmp_path / "templates",
        workdir=tmp_path,
        default_model="mock-model",
        role_model_policy={"backend": {"model": "mock-model", "response_style": "terse"}},
    )

    task = _make_task()
    worktree_path = tmp_path / ".sdd" / "worktrees" / "resume-addendum"
    worktree_path.mkdir(parents=True)

    spawner.spawn_for_resume([task], worktree_path=worktree_path, changed_files=[])

    addendum = adapter.spawn.call_args.kwargs["system_addendum"]
    assert addendum
    assert render_style_addendum("terse", workdir=tmp_path) == addendum


def _find_task_by_id(task_store: list[dict], tid: str) -> dict | None:
    """Find a task dict in the store by ID."""
    for t in task_store:
        if t["id"] == tid:
            return t
    return None


def _set_task_status(task_store: list[dict], tid: str, status: str) -> None:
    """Set the status of a task in the store."""
    task = _find_task_by_id(task_store, tid)
    if task is not None:
        task["status"] = status


def _handle_get_request(request: httpx.Request, task_store: list[dict]) -> httpx.Response:
    """Handle GET requests in the mock transport."""
    if request.url.path == "/tasks":
        return httpx.Response(200, json=task_store)
    if "/tasks/" in request.url.path:
        tid = request.url.path.split("/tasks/")[1]
        task = _find_task_by_id(task_store, tid)
        if task is not None:
            return httpx.Response(200, json=task)
        return httpx.Response(404, json={"detail": "not found"})
    return httpx.Response(404, json={"detail": "unhandled"})


def _handle_post_request(request: httpx.Request, task_store: list[dict]) -> httpx.Response:
    """Handle POST requests in the mock transport."""
    path = request.url.path
    if path == "/tasks":
        body = json.loads(request.content)
        new_task = body | {
            "id": f"retry-{len(task_store)}",
            "status": "open",
            "completion_signals": [],
            "progress_log": [],
            "version": 1,
            "mcp_servers": [],
        }
        task_store.append(new_task)
        return httpx.Response(201, json=new_task)

    status_actions = {"/fail": "failed", "/complete": "done", "/block": "blocked"}
    for suffix, status in status_actions.items():
        if suffix in path:
            tid = path.split("/tasks/")[1].replace(suffix, "")
            _set_task_status(task_store, tid, status)
            return httpx.Response(200, json={"ok": True})

    return httpx.Response(404, json={"detail": "unhandled"})


def _route_mock_request(request: httpx.Request, task_store: list[dict]) -> httpx.Response:
    """Route a mock HTTP request to the appropriate handler."""
    if request.method == "GET":
        return _handle_get_request(request, task_store)
    if request.method == "POST":
        return _handle_post_request(request, task_store)
    return httpx.Response(404, json={"detail": "unhandled"})


# ---------------------------------------------------------------------------
# 4. Orchestrator crash tracking - crash count incremented
# ---------------------------------------------------------------------------


def _make_orchestrator(
    tmp_path: Path,
    *,
    recovery: str = "resume",
    max_crash_retries: int = 2,
    tasks: list[dict] | None = None,
) -> tuple[Orchestrator, list[dict]]:
    """Build an orchestrator with an httpx mock transport."""
    task_store: list[dict] = list(tasks or [])

    def _handler(request: httpx.Request) -> httpx.Response:
        return _route_mock_request(request, task_store)

    transport = httpx.MockTransport(_handler)
    client = httpx.Client(transport=transport)

    config = OrchestratorConfig(
        max_agents=2,
        poll_interval_s=1,
        server_url="http://localhost:8052",
        evolution_enabled=False,
        recovery=recovery,
        max_crash_retries=max_crash_retries,
    )
    adapter = _mock_adapter()
    spawner = _make_spawner(tmp_path, adapter)
    with (
        patch("bernstein.core.orchestration.orchestrator.build_manifest", return_value=MagicMock()),
        patch("bernstein.core.orchestration.orchestrator.save_manifest"),
    ):
        orch = Orchestrator(config=config, spawner=spawner, workdir=tmp_path, client=client)
    return orch, task_store


def test_orchestrator_increments_crash_count_on_agent_death(tmp_path: Path):
    """_crash_counts[task_id] should be 1 after the first agent crash."""
    task = _make_task(id="T-crash-1", status="claimed")
    orch, _ = _make_orchestrator(
        tmp_path,
        tasks=[_task_as_dict(task)],
    )

    session = AgentSession(id="s-crashed", role="backend", pid=1234, task_ids=["T-crash-1"])
    session.status = "working"  # alive from orchestrator's perspective
    orch._agents["s-crashed"] = session
    orch._task_to_session["T-crash-1"] = "s-crashed"

    # check_alive returns False → simulates crash detection
    orch._spawner.check_alive = MagicMock(return_value=False)  # type: ignore[assignment]

    orch._refresh_agent_states({"claimed": [task], "open": [], "done": [], "failed": []})

    assert orch._crash_counts.get("T-crash-1", 0) == 1


# ---------------------------------------------------------------------------
# 5. max_crash_retries enforced - task fails after limit
# ---------------------------------------------------------------------------


def test_orchestrator_fails_task_after_max_crash_retries(tmp_path: Path):
    """Task should be failed permanently once _crash_counts[task_id] >= max_crash_retries."""
    task = _make_task(id="T-exhaust", status="claimed")
    task_dict = _task_as_dict(task)
    # audit-017: retry_count is the typed source of truth - no markers.
    task_dict["retry_count"] = 2
    task_dict["max_retries"] = 2

    orch, task_store = _make_orchestrator(
        tmp_path,
        max_crash_retries=2,
        tasks=[task_dict],
    )

    session = AgentSession(id="s-exhaust", role="backend", pid=999, task_ids=["T-exhaust"])
    session.status = "working"
    orch._agents["s-exhaust"] = session
    orch._task_to_session["T-exhaust"] = "s-exhaust"
    # Pre-set crash count to max so next crash triggers permanent failure
    orch._crash_counts["T-exhaust"] = 2

    # check_alive returns False → triggers crash detection
    orch._spawner.check_alive = MagicMock(return_value=False)  # type: ignore[assignment]

    orch._refresh_agent_states({"claimed": [Task.from_dict(task_dict)], "open": [], "done": [], "failed": []})

    # Task should now be failed in the store
    statuses = {t["id"]: t["status"] for t in task_store}
    assert statuses.get("T-exhaust") == "failed"


# ---------------------------------------------------------------------------
# 6. resume strategy - spawn_for_resume called with preserved worktree
# ---------------------------------------------------------------------------


def test_orchestrator_calls_spawn_for_resume_when_worktree_preserved(tmp_path: Path):
    """With recovery='resume', after a crash the orchestrator should call
    spawn_for_resume with the crashed agent's worktree path."""
    task = _make_task(id="T-resume", status="open")
    orch, _task_store = _make_orchestrator(
        tmp_path,
        recovery="resume",
        tasks=[_task_as_dict(task)],
    )

    # Inject a preserved worktree for this task
    wt_path = tmp_path / ".sdd" / "worktrees" / "old-wt"
    wt_path.mkdir(parents=True)
    orch._preserved_worktrees["T-resume"] = wt_path

    # Patch spawn_for_resume so we can assert it's called
    orch._spawner.spawn_for_resume = MagicMock(  # type: ignore[method-assign]
        return_value=AgentSession(id="s-resume", role="backend", pid=123, task_ids=["T-resume"])
    )

    # Mock spawn_for_tasks to raise (should NOT be called in resume path)
    orch._spawner.spawn_for_tasks = MagicMock(side_effect=AssertionError("spawn_for_tasks must not be called"))  # type: ignore[method-assign]

    # Tick should pick up the open task and call spawn_for_resume
    orch.tick()

    orch._spawner.spawn_for_resume.assert_called_once()
    call_kwargs = orch._spawner.spawn_for_resume.call_args
    # The worktree_path argument should be the preserved one
    assert call_kwargs.kwargs.get("worktree_path") == wt_path or (
        len(call_kwargs.args) > 1 and call_kwargs.args[1] == wt_path
    )


# ---------------------------------------------------------------------------
# 7. restart strategy - no worktree preserved
# ---------------------------------------------------------------------------


def test_orchestrator_does_not_preserve_worktree_on_restart(tmp_path: Path):
    """With recovery='restart', the orchestrator should NOT put a worktree in
    _preserved_worktrees after a crash."""
    task = _make_task(id="T-restart", status="claimed")
    orch, _ = _make_orchestrator(
        tmp_path,
        recovery="restart",
        tasks=[_task_as_dict(task)],
    )

    session = AgentSession(id="s-restart", role="backend", pid=555, task_ids=["T-restart"])
    session.status = "working"
    orch._agents["s-restart"] = session
    orch._task_to_session["T-restart"] = "s-restart"

    # Simulate a preserved worktree in the spawner
    wt_path = tmp_path / ".sdd" / "worktrees" / "s-restart"
    wt_path.mkdir(parents=True)
    orch._spawner._worktree_paths["s-restart"] = wt_path  # type: ignore[attr-defined]

    # check_alive returns False → triggers crash detection
    orch._spawner.check_alive = MagicMock(return_value=False)  # type: ignore[assignment]

    orch._refresh_agent_states({"claimed": [task], "open": [], "done": [], "failed": []})

    assert "T-restart" not in orch._preserved_worktrees


# ---------------------------------------------------------------------------
# 8. escalate strategy - marks task BLOCKED after max_crash_retries exceeded
# ---------------------------------------------------------------------------


def test_escalate_strategy_blocks_task_when_crash_limit_exceeded(tmp_path: Path):
    """With recovery='escalate', a task that crashes >= max_crash_retries times
    should be marked BLOCKED (not failed or retried)."""
    task = _make_task(id="T-escalate", status="claimed")
    task_dict = _task_as_dict(task)
    orch, task_store = _make_orchestrator(
        tmp_path,
        recovery="escalate",
        max_crash_retries=2,
        tasks=[task_dict],
    )

    session = AgentSession(id="s-escalate", role="backend", pid=111, task_ids=["T-escalate"])
    session.status = "working"
    orch._agents["s-escalate"] = session
    orch._task_to_session["T-escalate"] = "s-escalate"
    # Pre-set crash count at max so next crash triggers escalation
    orch._crash_counts["T-escalate"] = 2

    orch._spawner.check_alive = MagicMock(return_value=False)  # type: ignore[assignment]

    orch._refresh_agent_states({"claimed": [Task.from_dict(task_dict)], "open": [], "done": [], "failed": []})

    # Task should be BLOCKED, not failed
    statuses = {t["id"]: t["status"] for t in task_store}
    assert statuses.get("T-escalate") == "blocked"


def test_escalate_strategy_does_not_retry_when_limit_exceeded(tmp_path: Path):
    """With recovery='escalate' at limit, no new retry task should be created."""
    task = _make_task(id="T-esc-no-retry", status="claimed")
    task_dict = _task_as_dict(task)
    orch, task_store = _make_orchestrator(
        tmp_path,
        recovery="escalate",
        max_crash_retries=1,
        tasks=[task_dict],
    )

    session = AgentSession(id="s-esc-nr", role="backend", pid=222, task_ids=["T-esc-no-retry"])
    session.status = "working"
    orch._agents["s-esc-nr"] = session
    orch._task_to_session["T-esc-no-retry"] = "s-esc-nr"
    orch._crash_counts["T-esc-no-retry"] = 1  # at limit

    orch._spawner.check_alive = MagicMock(return_value=False)  # type: ignore[assignment]

    initial_count = len(task_store)
    orch._refresh_agent_states({"claimed": [Task.from_dict(task_dict)], "open": [], "done": [], "failed": []})

    # No new retry task should have been created
    assert len(task_store) == initial_count


# ---------------------------------------------------------------------------
# 9. orphan worktree recovery on startup
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason="Method _restore_orphaned_worktrees not yet implemented")
def test_orchestrator_restores_preserved_worktree_from_metadata(tmp_path: Path):
    """On startup, if a worktree has task metadata and the task is open/claimed,
    the orchestrator should populate _preserved_worktrees so resume can proceed."""
    task = _make_task(id="T-orphan-meta", status="open")
    orch, _ = _make_orchestrator(tmp_path, tasks=[_task_as_dict(task)])

    # Simulate a worktree left by a crashed agent with task metadata
    wt_path = tmp_path / ".sdd" / "worktrees" / "orphaned-session"
    wt_path.mkdir(parents=True)
    meta_file = wt_path / ".bernstein_task_ids.json"
    meta_file.write_text(json.dumps(["T-orphan-meta"]))

    # Call the startup scan method
    orch._restore_orphaned_worktrees()

    assert orch._preserved_worktrees.get("T-orphan-meta") == wt_path


@pytest.mark.skip(reason="Method _restore_orphaned_worktrees not yet implemented")
def test_orchestrator_skips_worktrees_without_metadata(tmp_path: Path):
    """Worktrees without task metadata files should not be added to preserved_worktrees."""
    orch, _ = _make_orchestrator(tmp_path)

    wt_path = tmp_path / ".sdd" / "worktrees" / "no-meta-session"
    wt_path.mkdir(parents=True)
    # No .bernstein_task_ids.json file

    orch._restore_orphaned_worktrees()

    assert len(orch._preserved_worktrees) == 0


@pytest.mark.skip(reason="Worktree task metadata not yet implemented in spawner")
def test_spawn_for_tasks_writes_task_metadata_to_worktree(tmp_path: Path):
    """After spawning with worktrees enabled, a .bernstein_task_ids.json file
    should exist in the created worktree so crash recovery can restore it."""

    adapter = _mock_adapter()
    spawner = _make_spawner(tmp_path, adapter)
    spawner._use_worktrees = True

    wt_path = tmp_path / ".sdd" / "worktrees" / "test-session"

    task = _make_task(id="T-meta-write")

    with patch.object(spawner, "_worktree_mgr") as mock_wt_mgr:
        mock_wt_mgr.create.return_value = wt_path
        wt_path.mkdir(parents=True)

        spawner.spawn_for_tasks([task])

    meta_file = wt_path / ".bernstein_task_ids.json"
    assert meta_file.exists()
    task_ids = json.loads(meta_file.read_text())
    assert "T-meta-write" in task_ids


# ---------------------------------------------------------------------------
# File locks stay only with live sessions
# ---------------------------------------------------------------------------


def test_refresh_releases_file_locks_no_live_session_holds(tmp_path: Path):
    """A killed session and a session of an earlier orchestrator process lose their locks.

    ``spawner.kill()`` marks the session dead itself, so the dead-agent path
    never runs for it, and a lock persisted by an earlier process names a
    session this orchestrator never tracked. Either lock would refuse every
    retry of its task until the lock TTL.
    """
    orch, _ = _make_orchestrator(tmp_path)
    live = AgentSession(id="s-live", role="backend", pid=1, task_ids=["T-live"])
    live.status = "working"
    killed = AgentSession(id="s-killed", role="backend", pid=2, task_ids=["T-killed"])
    killed.status = "dead"
    orch._agents.update({"s-live": live, "s-killed": killed})
    orch._lock_manager.acquire(["src/live.py"], agent_id="s-live", task_id="T-live")
    orch._lock_manager.acquire(["src/killed.py"], agent_id="s-killed", task_id="T-killed")
    orch._lock_manager.acquire(["src/previous.py"], agent_id="s-previous-run", task_id="T-prev")
    orch._spawner.check_alive = MagicMock(return_value=True)  # type: ignore[assignment]

    orch._refresh_agent_states({"claimed": [], "open": [], "done": [], "failed": []})

    assert [lock.file_path for lock in orch._lock_manager.all_locks()] == ["src/live.py"]


def test_refresh_keeps_file_locks_of_batch_sessions(tmp_path: Path):
    """Batch-API sessions are tracked outside ``_agents``; their locks stay."""
    orch, _ = _make_orchestrator(tmp_path)
    orch._batch_sessions = {"s-batch": AgentSession(id="s-batch", role="backend", task_ids=["T-batch"])}
    orch._lock_manager.acquire(["src/batch.py"], agent_id="s-batch", task_id="T-batch")

    orch._refresh_agent_states({"claimed": [], "open": [], "done": [], "failed": []})

    assert [lock.agent_id for lock in orch._lock_manager.all_locks()] == ["s-batch"]
