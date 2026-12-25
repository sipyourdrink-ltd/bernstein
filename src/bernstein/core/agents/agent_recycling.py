"""Idle detection, stale checks, signal management.

Extracted from ``agent_lifecycle`` - recycling idle agents, processing
kill signals, sending shutdown signals, and stale/stall detection.
"""

from __future__ import annotations

import contextlib
import logging
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bernstein.core import heartbeat as heartbeat_protocol  # type: ignore[attr-defined]  # meta-path redirect
from bernstein.core.agents.agent_reaping import (
    _dispose_dead_worktree,
    _post_progress,
    _propagate_abort_to_children,
    _save_partial_work,
)
from bernstein.core.agents.idle_detection import withdraw_if_resumed
from bernstein.core.metrics import get_collector

if TYPE_CHECKING:
    from bernstein.core.models import AgentSession, Task

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Seconds to wait after sending SHUTDOWN before force-killing an idle agent.
_IDLE_GRACE_S: float = 30.0

#: Default no-heartbeat idle threshold (seconds).
#: CLI agents (claude, qwen) need time to boot, read context, and start
#: producing heartbeats - 90s was too aggressive and caused a death spiral.
_IDLE_HEARTBEAT_THRESHOLD_S: float = 300.0

#: Idle threshold used when evolve mode is active.
#: Was 120s which was too aggressive - agents killed before their first
#: stream-json event, causing a WIP-commit / resume / kill death spiral.
_IDLE_HEARTBEAT_THRESHOLD_EVOLVE_S: float = 300.0

#: Extended idle tolerance when the process is confirmed alive (PID running).
#: Gives slow-starting models (e.g. Claude Code thinking 2-5 min before first
#: event) extra runway before being recycled.
_IDLE_LIVENESS_EXTENSION_S: float = 600.0


# ---------------------------------------------------------------------------
# Idle agent detection and recycling
# ---------------------------------------------------------------------------


def _build_snapshot_indexes(
    tasks_snapshot: dict[str, list[Task]],
) -> tuple[set[str], dict[str, int], dict[str, int]]:
    """Build resolved IDs, open-per-role, and active-per-role indexes from snapshot."""
    resolved_ids: set[str] = set()
    for status in ("done", "failed", "blocked"):
        resolved_ids.update(t.id for t in tasks_snapshot.get(status, []))

    open_per_role: dict[str, int] = {}
    for t in tasks_snapshot.get("open", []):
        open_per_role[t.role] = open_per_role.get(t.role, 0) + 1

    active_per_role: dict[str, int] = {}
    for status in ("open", "claimed", "in_progress"):
        for t in tasks_snapshot.get(status, []):
            active_per_role[t.role] = active_per_role.get(t.role, 0) + 1

    return resolved_ids, open_per_role, active_per_role


def recycle_idle_agents(
    orch: Any,
    tasks_snapshot: dict[str, list[Task]],
) -> None:
    """Detect and recycle agents that are idle but consuming a slot.

    An agent is considered idle when:
    - All of its tasks are already resolved (done/failed) on the server
      while the process is still alive, OR
    - The process has not written a heartbeat for ``_IDLE_HEARTBEAT_THRESHOLD_S``
      seconds (60 s in evolve mode for faster agent turnover), OR
    - The agent's role has zero active tasks (open + claimed + in_progress),
      meaning the role is fully drained and the agent should exit so its
      slot can be used by under-served roles (rebalancing).

    Recycling protocol:
    1. Send SHUTDOWN signal - agent has 30 s to save WIP and exit cleanly.
    2. If still alive after 30 s → SIGKILL.
    3. Clear signal files and release the slot.

    Args:
        orch: Orchestrator instance.
        tasks_snapshot: Pre-fetched tasks bucketed by status from this tick.
    """
    now = time.time()
    resolved_ids, open_per_role, active_per_role = _build_snapshot_indexes(tasks_snapshot)
    hb_idle_s = _IDLE_HEARTBEAT_THRESHOLD_EVOLVE_S if orch._config.evolve_mode else _IDLE_HEARTBEAT_THRESHOLD_S
    completed_dir = orch._workdir / ".sdd" / "runtime" / "completed"

    for session in list(orch._agents.values()):
        if session.status == "dead":
            continue
        if not orch._spawner.check_alive(session):
            continue

        completion_file = completed_dir / session.id
        if completion_file.exists():
            logger.info("Agent %s has completion marker - reaping immediately", session.id)
            _reap_completed_agent(orch, session, completion_file)
            continue

        idle_reason = _detect_idle_reason(
            orch,
            session,
            now,
            hb_idle_s,
            resolved_ids,
            open_per_role,
            active_per_role,
        )
        if idle_reason is None:
            continue

        _recycle_or_kill(orch, session, now, idle_reason)


def _detect_idle_reason(
    orch: Any,
    session: AgentSession,
    now: float,
    hb_idle_s: float,
    resolved_ids: set[str],
    open_per_role: dict[str, int],
    active_per_role: dict[str, int],
) -> str | None:
    """Determine why an agent is idle, or return None if it is not.

    Args:
        orch: Orchestrator instance.
        session: Agent session to check.
        now: Current Unix timestamp.
        hb_idle_s: Heartbeat idle threshold in seconds.
        resolved_ids: Set of resolved task IDs.
        open_per_role: Count of open tasks per role.
        active_per_role: Count of active tasks per role.

    Returns:
        A reason string, or None if the agent is not idle.
    """
    # Case 1: all tasks already resolved on server
    if session.task_ids and all(tid in resolved_ids for tid in session.task_ids):
        return "task_already_resolved"

    # Case 2: stale heartbeat
    hb = orch._signal_mgr.read_heartbeat(session.id)
    if hb is not None and (now - hb.timestamp) >= hb_idle_s:
        hb_age = now - hb.timestamp
        pid = session.pid
        if pid is not None and _is_process_alive(pid) and hb_age < _IDLE_LIVENESS_EXTENSION_S:
            return None  # still alive, within extended window

        # Liveness gate (issue #4314): a stale heartbeat FILE must not
        # out-vote heartbeat_escalation's own liveness verdict for the same
        # agent. heartbeat.py's _escalate_heartbeat declines to SIGTERM a
        # stuck agent whose log/git tree changed within the grace window;
        # this recycler used to ignore that signal entirely and SIGKILL the
        # SAME agent seconds later for heartbeat-file age alone, so whichever
        # of the two disagreeing subsystems was harsher always won - agents
        # got killed mid-edit. Reuse the exact verdict heartbeat_escalation
        # uses so the two paths can no longer disagree.
        # _agent_has_fresh_liveness_signal always logs the per-signal ages it
        # checked (its own "liveness_judgment" line), so a recycle decision
        # here is diagnosable the same way a deferred escalation already is.
        has_fresh_liveness = heartbeat_protocol._agent_has_fresh_liveness_signal(orch, session)
        if has_fresh_liveness and heartbeat_protocol._liveness_signal_may_defer(hb_age):
            logger.info(
                "agent_recycling: NOT recycling agent %s despite heartbeat age %.0fs -- "
                "fresh log/git liveness signal within grace window (same verdict "
                "heartbeat_escalation uses)",
                session.id,
                hb_age,
            )
            return None
        return f"no_heartbeat_{int(hb_idle_s)}s"

    # Case 3: no assigned tasks and role queue empty
    if not session.task_ids and open_per_role.get(session.role, 0) == 0:
        return "role_queue_empty_no_tasks"

    # Case 4: role fully drained (rebalancing)
    if active_per_role.get(session.role, 0) == 0:
        return "role_drained_rebalance"

    return None


def _reap_completed_agent(orch: Any, session: AgentSession, completion_file: Path) -> None:
    """Immediately reap an agent that wrote a completion marker.

    Called when the wrapper script detected a ``result`` event in the
    stream-json output and wrote a marker file.  Unlike the normal
    SHUTDOWN -> grace-period -> SIGKILL path, this sends SIGTERM directly
    because the agent has already finished its work.

    Args:
        orch: Orchestrator instance.
        session: The completed agent session.
        completion_file: Path to the completion marker (cleaned up after reap).
    """
    # Same recorder and a true reason as the dead-agent and orphan paths: a
    # salvage merge that happens here is a recovery merge too, and a journal
    # that only saw two of the four salvage paths was reporting the other two
    # as "no merge happened" (#5271 review, F1).
    call_id = getattr(session, "model_call_id", "")
    outcome = (
        orch._spawner.completion_marker_outcome(session, completion_file)
        if isinstance(call_id, str) and call_id
        else None
    )
    from bernstein.core.agents.agent_lifecycle import has_held_tasks

    held = has_held_tasks(orch, session)
    if not held:
        _save_partial_work(
            orch._spawner,
            session,
            recorder=getattr(orch, "_recorder", None),
            reason="completed",
            report=partial(_post_progress, orch, session),
        )
    remove_marker = outcome is None
    with contextlib.suppress(Exception):
        if outcome is None:
            orch._spawner.kill(session)
        else:
            remove_marker = orch._spawner.kill_with_model_call_outcome(session, outcome)
    # Bug fix (2026-07-04): every forced-kill path must reap the session's
    # backgrounded heartbeat shell loop (see heartbeat.py's
    # _reap_session_heartbeat_loop / Defect-10), not just the two stall-kill
    # paths inside heartbeat.py itself - otherwise the loop outlives the
    # agent it was monitoring.
    with contextlib.suppress(Exception):
        heartbeat_protocol._reap_session_heartbeat_loop(orch, session, reason="completed_reap")
    _propagate_abort_to_children(orch, session.id)
    orch._idle_shutdown_ts.pop(session.id, None)
    with contextlib.suppress(OSError):
        orch._signal_mgr.clear_signals(session.id)
    if remove_marker:
        with contextlib.suppress(OSError):
            completion_file.unlink()
    # Preserve the runner transcript/manifest BEFORE the worktree (and the
    # ``.sdd/runtime/<session_id>*.log`` inside it) is destroyed. D2 MiniMax
    # attempt-3 (2026-07-03): the manager completed cleanly, was reaped via
    # this idle-recycle path, and its runner log - the only artifact carrying
    # its usage/usage_missing cost diagnostics - was deleted with the
    # worktree because only the crash paths in agent_lifecycle.py preserved
    # logs. Mirrors agent_lifecycle.py's _handle_dead_agent/reap paths.
    # Imported lazily: agent_lifecycle re-imports this module at its EOF for
    # back-compat re-exports, so a top-level import here would deepen the
    # existing agent_recycling <-> agent_lifecycle cycle.
    from bernstein.core.agents.agent_lifecycle import _preserve_runner_logs

    _preserved_dir = _preserve_runner_logs(orch, session)
    logger.info(
        "Runner log preservation before worktree cleanup for completed agent %s: %s",
        session.id,
        _preserved_dir if _preserved_dir is not None else "nothing to preserve",
    )
    if not held:
        with contextlib.suppress(Exception):
            orch._spawner.cleanup_worktree(session.id)
    get_collector().end_agent(session.id)


def _recycle_or_kill(orch: Any, session: AgentSession, now: float, reason: str) -> None:
    """Send SHUTDOWN or SIGKILL to an idle agent.

    On first call: writes the SHUTDOWN signal file and records the timestamp.
    On subsequent calls once grace period elapsed: force-kills the process and
    clears the tracking entry.

    Args:
        orch: Orchestrator instance.
        session: The idle agent session.
        now: Current Unix timestamp.
        reason: Human-readable reason for recycling (used in log and signal).
    """
    shutdown_sent_ts: float = orch._idle_shutdown_ts.get(session.id, 0.0)
    # The quiet-log check samples only every few ticks, so its request may
    # predate work it has not seen yet. Then this reason needs its own grace.
    if shutdown_sent_ts and now - shutdown_sent_ts >= _IDLE_GRACE_S and withdraw_if_resumed(orch, session):
        shutdown_sent_ts = 0.0

    if shutdown_sent_ts == 0:
        # First detection - send SHUTDOWN and record timestamp
        task_title = ", ".join(session.task_ids) if session.task_ids else "unknown task"
        with contextlib.suppress(OSError):
            orch._signal_mgr.write_shutdown(session.id, reason=reason, task_title=task_title)
        orch._idle_shutdown_ts[session.id] = now
        logger.info(
            "Idle agent %s detected (%s) - SHUTDOWN signal sent, waiting %ds",
            session.id,
            reason,
            int(_IDLE_GRACE_S),
        )
    elif now - shutdown_sent_ts >= _IDLE_GRACE_S:
        # Grace period elapsed - force-kill
        logger.warning(
            "Recycled idle agent %s (%s - no exit after %ds SHUTDOWN grace)",
            session.id,
            reason,
            int(_IDLE_GRACE_S),
        )
        # Killed before its worktree is disposed of, so the process cannot
        # write into the tree while it is committed and kept.
        with contextlib.suppress(Exception):
            orch._spawner.kill(session)
        # Bug fix (2026-07-04): reap the heartbeat loop on every forced kill
        # (see _reap_completed_agent above for full rationale).
        with contextlib.suppress(Exception):
            heartbeat_protocol._reap_session_heartbeat_loop(orch, session, reason="idle_recycle_kill")
        _propagate_abort_to_children(orch, session.id)
        orch._idle_shutdown_ts.pop(session.id, None)
        with contextlib.suppress(OSError):
            orch._signal_mgr.clear_signals(session.id)
        # Preserve the runner transcript/manifest BEFORE the worktree is
        # destroyed (same rationale as _reap_completed_agent above; mirrors
        # agent_lifecycle.py's crash-path preservation). Lazy import: see
        # _reap_completed_agent for the cycle rationale.
        from bernstein.core.agents.agent_lifecycle import _preserve_runner_logs

        _preserved_dir = _preserve_runner_logs(orch, session)
        logger.info(
            "Runner log preservation before worktree cleanup for recycled agent %s: %s",
            session.id,
            _preserved_dir if _preserved_dir is not None else "nothing to preserve",
        )
        # Merged only as an accepted attempt; any other attempt's work is kept
        # on a salvage ref (#6539). The idle reason is written on that row.
        try:
            _dispose_dead_worktree(orch, session, reason=reason)
        except Exception:
            logger.exception("Worktree disposal failed for recycled agent %s", session.id)
        get_collector().end_agent(session.id)


# ---------------------------------------------------------------------------
# Kill signal processing
# ---------------------------------------------------------------------------


def check_kill_signals(orch: Any, result: Any) -> None:
    """Process ``.kill`` signal files from the runtime directory.

    For each ``<session_id>.kill`` file, stops the matching live agent and
    removes the file.  A file for an unknown session, or for an agent that is
    already dead or has exited, is removed without a kill, so an exit is still
    handled as usual.  A file whose kill raised stays for the next tick.

    Args:
        orch: Orchestrator instance.
        result: Current tick result to record reaped agents.
    """
    runtime_dir = orch._workdir / ".sdd" / "runtime"
    if not runtime_dir.is_dir():
        return
    for kill_file in runtime_dir.glob("*.kill"):
        session_id = kill_file.stem
        try:
            _apply_kill_signal(orch, result, session_id)
        except Exception:
            logger.exception("Could not stop agent %s; retrying next tick", session_id)
            continue
        with contextlib.suppress(OSError):
            kill_file.unlink()


def _apply_kill_signal(orch: Any, result: Any, session_id: str) -> None:
    """Stop the agent named by one kill request, if it is running."""
    session = orch._agents.get(session_id)
    if session is None:
        logger.warning("Kill signal for unknown session %r dropped", session_id)
        return
    if session.status == "dead" or not orch._spawner.check_alive(session):
        return
    logger.info("Kill signal received for %s, terminating", session_id)
    orch._spawner.kill(session)
    result.reaped.append(session_id)
    # Bug fix (2026-07-04): reap the heartbeat loop on every forced kill
    # (see _reap_completed_agent above for full rationale).
    with contextlib.suppress(Exception):
        heartbeat_protocol._reap_session_heartbeat_loop(orch, session, reason="kill_signal")
    with contextlib.suppress(Exception):
        _propagate_abort_to_children(orch, session_id)


def send_shutdown_signals(orch: Any, reason: str, stagger_delay_s: float = 0.0) -> None:
    """Write SHUTDOWN signal files to all currently active agents.

    Called when ``bernstein stop`` is issued or the budget is hit so
    agents can save WIP before the orchestrator exits.

    When *stagger_delay_s* > 0, signals are sent one at a time with a
    ``time.sleep(stagger_delay_s)`` gap between each agent.  This prevents
    a thundering-herd of simultaneous merge attempts during drain mode.

    Args:
        orch: Orchestrator instance.
        reason: Human-readable reason for the shutdown.
        stagger_delay_s: Seconds to wait between consecutive SHUTDOWN signals.
            Default 0 means all signals are sent without delay (original
            behaviour, preserving backward compatibility).
    """
    active = [s for s in orch._agents.values() if s.status != "dead"]
    for idx, session in enumerate(active):
        task_title = ", ".join(session.task_ids) if session.task_ids else "unknown task"
        with contextlib.suppress(OSError):
            orch._signal_mgr.write_shutdown(session.id, reason=reason, task_title=task_title)
        if stagger_delay_s > 0 and idx < len(active) - 1:
            time.sleep(stagger_delay_s)


# ---------------------------------------------------------------------------
# Stale agent detection
# ---------------------------------------------------------------------------


def check_stale_agents(orch: Any) -> None:
    """Delegate stale-heartbeat checks to the shared heartbeat module."""
    heartbeat_protocol.check_stale_agents(orch)


# ---------------------------------------------------------------------------
# Stall detection via progress snapshots
# ---------------------------------------------------------------------------


def check_stalled_tasks(orch: Any) -> None:
    """Delegate stall checks to the shared heartbeat module."""
    heartbeat_protocol.check_stalled_tasks(orch)


# ---------------------------------------------------------------------------
# Loop and deadlock detection
# ---------------------------------------------------------------------------


def _poll_file_mtimes(orch: Any, detector: Any, lock_mgr: Any) -> None:
    """Poll modification times for files locked by active agents."""
    file_mtime_cache: dict[str, float] = getattr(orch, "_loop_mtime_cache", {})
    if not hasattr(orch, "_loop_mtime_cache"):
        orch._loop_mtime_cache = file_mtime_cache  # type: ignore[attr-defined]

    for lock in lock_mgr.all_locks():
        candidate = orch._workdir / lock.file_path
        if not candidate.exists():
            candidate = Path(lock.file_path)
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue

        last = file_mtime_cache.get(lock.file_path, 0.0)
        if mtime > last:
            detector.record_edit(lock.agent_id, lock.file_path, mtime)
            file_mtime_cache[lock.file_path] = mtime


def _recover_loops(orch: Any, detector: Any, lock_mgr: Any) -> None:
    """Kill agents caught in edit loops and release their locks."""
    for loop in detector.detect_loops():
        session = orch._agents.get(loop.agent_id)
        if session is None or session.status == "dead":
            continue
        logger.warning(
            "Loop detected: agent %s edited '%s' %d times in %.0fs - killing agent",
            loop.agent_id,
            loop.file_path,
            loop.edit_count,
            loop.window_seconds,
        )
        with contextlib.suppress(Exception):
            orch._spawner.kill(session)
        # Bug fix (2026-07-04): reap the heartbeat loop on every forced kill
        # (see _reap_completed_agent above for full rationale).
        with contextlib.suppress(Exception):
            heartbeat_protocol._reap_session_heartbeat_loop(orch, session, reason="edit_loop_kill")
        _propagate_abort_to_children(orch, loop.agent_id)
        detector.clear_wait(loop.agent_id)
        if lock_mgr is not None:
            lock_mgr.release(loop.agent_id)


def check_loops_and_deadlocks(orch: Any) -> None:
    """Detect and recover from agent edit loops and file-lock deadlocks.

    **Loop detection** - polls modification times of files currently locked by
    active agents.  When a file's mtime advances since the last poll, the edit
    is recorded.  If the same agent edits the same file more than
    :data:`~bernstein.core.loop_detector.LOOP_EDIT_THRESHOLD` times within the
    detection window, the agent is killed so the task can be retried.

    **Deadlock detection** - builds a wait-for graph from the
    :class:`~bernstein.core.file_locks.FileLockManager` and any pending
    lock-wait entries recorded via
    :meth:`~bernstein.core.loop_detector.LoopDetector.record_lock_wait`.
    When a cycle is found, the lock held by the *oldest* agent in the cycle is
    released to break the deadlock.

    This function is a no-op when the orchestrator has no ``_loop_detector``
    attribute (e.g. in tests that do not set it up).

    Args:
        orch: Orchestrator instance.
    """
    from bernstein.core.loop_detector import LoopDetector  # noqa: TC001

    detector: LoopDetector | None = getattr(orch, "_loop_detector", None)
    if detector is None:
        return

    lock_mgr = getattr(orch, "_lock_manager", None)

    # ---- 1. Poll file modification times for loop detection ----------------
    if lock_mgr is not None:
        _poll_file_mtimes(orch, detector, lock_mgr)

    # ---- 2. Loop recovery --------------------------------------------------
    _recover_loops(orch, detector, lock_mgr)

    # ---- 3. Deadlock recovery ----------------------------------------------
    if lock_mgr is None:
        return

    for deadlock in detector.detect_deadlocks(lock_mgr):
        logger.warning(
            "%s - releasing locks for victim agent %s",
            deadlock.description,
            deadlock.victim_agent_id,
        )
        lock_mgr.release(deadlock.victim_agent_id)
        detector.clear_wait(deadlock.victim_agent_id)


def _is_process_alive(pid: int) -> bool:
    """Check if a process with the given PID is still running."""
    from bernstein.core.platform_compat import process_alive

    return process_alive(pid)
