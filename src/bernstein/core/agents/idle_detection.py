"""Idle agent cost elimination - detect and kill agents with no activity.

Detects agents that are idle (not producing output) and kills them to save cost.
If agent log hasn't grown in 3 minutes AND no git changes in worktree: assume stuck.
Reclaim slot, requeue task.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from bernstein.core.git.agent_worktree import agent_git

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.agents.agent_log_aggregator import AgentLogAggregator

logger = logging.getLogger(__name__)

#: Default idle timeout in seconds (3 minutes).
DEFAULT_IDLE_TIMEOUT_SECONDS = 180


@dataclass(frozen=True)
class IdleDetectionResult:
    """Result of idle detection for an agent session."""

    session_id: str
    is_idle: bool
    idle_seconds: float
    reason: str
    log_lines_unchanged: bool
    git_changes_detected: bool


def detect_idle_agent(
    session_id: str,
    workdir: Path | None,
    aggregator: AgentLogAggregator,
    idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS,
    last_known_log_lines: dict[str, int] | None = None,
    *,
    quiet_since: dict[str, float] | None = None,
    git_states: dict[str, str] | None = None,
) -> IdleDetectionResult:
    """Detect if an agent is idle based on log file growth and git activity.

    An agent is considered idle if:
    - Log file hasn't grown in idle_timeout_seconds (default 180s / 3 min)
    - No new commits or file changes in the agent's checkout

    Args:
        session_id: Agent session identifier.
        workdir: Checkout the agent works in. None skips the git check.
        aggregator: AgentLogAggregator instance for log parsing.
        idle_timeout_seconds: Seconds of inactivity before considering idle.
        last_known_log_lines: Previous log line counts by session.
        quiet_since: Monotonic starts of the observed quiet intervals. Pass both
            dictionaries to track samples across calls. Without a timing baseline
            the elapsed interval is unknown and cannot trigger shutdown.
        git_states: Last seen git state by session. Without it git activity
            is not checked.

    Returns:
        IdleDetectionResult with detection status and reason.
    """
    # Check log file growth
    log_summary = aggregator.parse_log(session_id)
    current_lines = log_summary.total_lines

    log_unchanged = (
        current_lines > 0 and last_known_log_lines is not None and current_lines == last_known_log_lines.get(session_id)
    )
    git_changes = _check_git_changes(workdir, session_id, git_states)
    idle_seconds = 0.0
    if quiet_since is not None and last_known_log_lines is not None:
        # A tick can run long or back off. Measure elapsed time from the last
        # observed activity, using the same log sample for both baselines.
        now = time.monotonic()
        if log_summary.last_activity_line <= 0:
            quiet_since.pop(session_id, None)
        elif not log_unchanged or git_changes:
            quiet_since[session_id] = now
        else:
            idle_seconds = now - quiet_since.setdefault(session_id, now)
        last_known_log_lines[session_id] = current_lines

    is_idle = (
        log_unchanged
        and not git_changes
        and quiet_since is not None
        and log_summary.last_activity_line > 0
        and idle_seconds >= idle_timeout_seconds
    )

    if is_idle:
        reason = f"log_unchanged_{idle_seconds:.0f}s_no_git_changes"
    elif log_unchanged and git_changes:
        reason = "log_unchanged_but_git_activity"
    elif log_unchanged:
        reason = "log_unchanged_waiting_for_timeout"
    elif not git_changes:
        reason = "git_quiet_but_log_growing"
    else:
        reason = "active"

    return IdleDetectionResult(
        session_id=session_id,
        is_idle=is_idle,
        idle_seconds=idle_seconds,
        reason=reason,
        log_lines_unchanged=log_unchanged,
        git_changes_detected=git_changes,
    )


def _agent_checkout(orch: Any, session_id: str) -> Path | None:
    """Return the checkout the agent works in, or None if its worktree is gone.

    An agent without a worktree of its own works in the main checkout. Changes
    made there by others count for it too, since git cannot tell them apart.
    """
    path = orch._spawner.get_worktree_path(session_id)
    if path is None or path == orch._workdir:
        return orch._workdir
    # Worktrees live inside the main checkout, so git run in a leftover
    # directory would report on the main checkout instead.
    return path if (path / ".git").exists() else None


def _git_state(checkout: Path) -> str | None:
    """Fingerprint HEAD and the uncommitted files, or None if git fails."""
    try:
        git_args, git_env = agent_git(
            [
                # Refreshing the index would lock it against the agent's own git.
                "--no-optional-locks",
                "status",
                "--porcelain=v2",
                "--branch",
                "-z",
                "--no-renames",
                "--untracked-files=all",
                "--",
                ".",
                # Bernstein's own logs and state, not the agent's work.
                ":(exclude).sdd",
            ],
            checkout,
        )
        result = subprocess.run(
            ["git", *git_args],
            cwd=checkout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            **git_env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None

    digest = hashlib.sha256()
    # Number of fields before the path, by record type.
    fields = {"1": 8, "u": 10, "?": 1}
    for record in result.stdout.split("\0"):
        kind = record[:1]
        if kind == "#" and not record.startswith("# branch.oid "):
            continue  # the upstream distance moves on a fetch
        digest.update(f"{record}\0".encode("utf-8", "replace"))
        if kind in fields:
            # Status alone does not show a second edit to the same file.
            try:
                info = (checkout / record.split(" ", fields[kind])[-1]).lstat()
            except OSError:
                continue
            digest.update(f"{info.st_mtime_ns} {info.st_size}\0".encode())
    return digest.hexdigest()


def _check_git_changes(checkout: Path | None, session_id: str, git_states: dict[str, str] | None = None) -> bool:
    """Check whether the agent's checkout changed since the last sample.

    Uncommitted files alone are not activity: an agent that hangs in the middle
    of an edit leaves them behind. The first sample counts as a change.

    Args:
        checkout: Checkout the agent works in, or None if it has none.
        session_id: Agent session identifier.
        git_states: Last seen state by session, updated in place.

    Returns:
        True if a commit or a file change was detected, False otherwise.
    """
    if checkout is None or git_states is None:
        return False
    state = _git_state(checkout)
    if state is None:
        logger.debug("Failed to check git changes for session %s", session_id)
        return False
    changed = git_states.get(session_id) != state
    git_states[session_id] = state
    return changed


def _sample_session(orch: Any, session: Any, aggregator: AgentLogAggregator) -> IdleDetectionResult:
    """Sample one agent and withdraw its quiet-log request if it is active again."""
    result = detect_idle_agent(
        session_id=session.id,
        workdir=_agent_checkout(orch, session.id),
        aggregator=aggregator,
        idle_timeout_seconds=getattr(orch._config, "idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS),
        last_known_log_lines=orch._last_known_log_lines,
        quiet_since=orch._log_quiet_since,
        git_states=orch._idle_git_states,
    )
    # A log that vanished is no sign of life.
    log_moved = not result.log_lines_unchanged and orch._last_known_log_lines[session.id] > 0
    if log_moved or result.git_changes_detected:
        _withdraw_request(orch, session.id)
    return result


def _withdraw_request(orch: Any, session_id: str) -> None:
    """Forget the quiet-log shutdown request, unless the recycler has made its own."""
    sent_ts, reason = orch._log_quiet_requests.pop(session_id, (None, None))
    if sent_ts is None or orch._idle_shutdown_ts.get(session_id) != sent_ts:
        return
    del orch._idle_shutdown_ts[session_id]
    if reason is not None:
        orch._signal_mgr.withdraw_shutdown(session_id, reason)
    logger.info("Agent %s is active again - idle shutdown request withdrawn", session_id)


def withdraw_if_resumed(orch: Any, session: Any) -> bool:
    """Withdraw a pending quiet-log request if the agent worked since the last sample.

    Args:
        orch: Orchestrator instance.
        session: Agent session that is about to be killed.

    Returns:
        True if the request was withdrawn, False if it stands or another check made it.
    """
    from bernstein.core.agents.agent_log_aggregator import AgentLogAggregator

    request = getattr(orch, "_log_quiet_requests", {}).get(session.id)
    if request is None or request[0] != orch._idle_shutdown_ts.get(session.id):
        return False
    _sample_session(orch, session, AgentLogAggregator(orch._workdir))
    return session.id not in orch._idle_shutdown_ts


def integrate_idle_detection(orch: Any) -> dict[str, int] | None:
    """Integrate idle detection into orchestrator tick.

    Scans all alive agents and returns dict of session_id -> last_known_lines
    for tracking log growth across ticks.

    Args:
        orch: Orchestrator instance.

    Returns:
        Updated last_known_log_lines dict, or None if not configured.
    """
    from bernstein.core.agents.agent_log_aggregator import AgentLogAggregator

    # Initialize tracking dicts on orchestrator if not present
    if not hasattr(orch, "_last_known_log_lines"):
        orch._last_known_log_lines = {}  # type: ignore[attr-defined]
    if not hasattr(orch, "_log_quiet_since"):
        orch._log_quiet_since = {}
    if not hasattr(orch, "_idle_git_states"):
        orch._idle_git_states = {}
    if not hasattr(orch, "_idle_shutdown_ts"):
        orch._idle_shutdown_ts = {}
    # Requests made here, by session: the time, and the reason in the signal
    # file, or None if that file replaced a signal from another caller.
    if not hasattr(orch, "_log_quiet_requests"):
        orch._log_quiet_requests = {}

    # Forget ended sessions so their timestamps cannot age a new baseline.
    live_ids = {session.id for session in orch._agents.values() if session.status != "dead"}
    for sid in set(orch._last_known_log_lines) - live_ids:
        orch._log_quiet_since.pop(sid, None)
        orch._last_known_log_lines.pop(sid, None)
        orch._idle_git_states.pop(sid, None)
        orch._log_quiet_requests.pop(sid, None)

    aggregator = AgentLogAggregator(orch._workdir)
    idle_sessions: list[tuple[Any, IdleDetectionResult]] = []

    for session in orch._agents.values():
        if session.status == "dead":
            continue

        result = _sample_session(orch, session, aggregator)

        if result.is_idle and session.id not in orch._idle_shutdown_ts:
            idle_sessions.append((session, result))
            logger.info(
                "Agent %s was idle for %.0fs - requesting shutdown (reason: %s)",
                session.id,
                result.idle_seconds,
                result.reason,
            )

    # Handle idle sessions
    for session, result in idle_sessions:
        # Send SHUTDOWN signal
        task_title = ", ".join(session.task_ids) if session.task_ids else "unknown task"
        replaces_other = orch._signal_mgr.has_shutdown(session.id)
        try:
            orch._signal_mgr.write_shutdown(session.id, reason=result.reason, task_title=task_title)
        except OSError:
            logger.warning("Could not send idle shutdown to %s", session.id, exc_info=True)
            continue

        # The recycler compares this timestamp with wall time. Preserve the
        # original grace period across subsequent quiet ticks.
        sent_ts = time.time()
        orch._idle_shutdown_ts[session.id] = sent_ts
        orch._log_quiet_requests[session.id] = (sent_ts, None if replaces_other else result.reason)

    return orch._last_known_log_lines  # type: ignore[return-value]
