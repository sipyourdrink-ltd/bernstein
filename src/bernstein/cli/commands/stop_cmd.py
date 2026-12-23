"""Stop commands: soft/hard stop, shutdown signals, session save, ticket recovery."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Iterable

import click

from bernstein.cli.helpers import (
    SDD_PID_SERVER,
    SDD_PID_SPAWNER,
    SDD_PID_WATCHDOG,
    SERVER_URL,
    auth_headers,
    console,
    is_alive,
    kill_pid_hard,
    print_banner,
    read_pid,
    sigkill_pid,
)
from bernstein.core.observability.icons import get_icons
from bernstein.core.process_utils import cmdline_matches, process_cwd
from bernstein.core.runtime_state import read_supervisor_state

_LABEL_TASK_SERVER = "Task server"
_AGENTS_JSON_PATH = ".sdd/runtime/agents.json"
_YAML_GLOB = "*.yaml"


def stop_active_tunnels() -> int:
    """Enumerate active tunnels via the registry and SIGTERM each PID.

    Called during ``bernstein stop`` so tunnels started via
    ``bernstein tunnel start`` do not outlive the orchestrator.

    Returns:
        Number of tunnels signalled.
    """
    try:
        from bernstein.core.tunnels.drivers import register_default_drivers
        from bernstein.core.tunnels.process_guard import terminate_tunnel_process_with_reason
        from bernstein.core.tunnels.registry import TunnelRegistry
    except ImportError:
        return 0
    reg = TunnelRegistry()
    register_default_drivers(reg)
    providers = reg.providers()
    count = 0
    for handle in reg.list_active():
        _signaled, reason = terminate_tunnel_process_with_reason(handle, providers=providers)
        if reason == "unreadable_cmdline":
            console.print(
                f"[yellow]Removed tunnel {handle.name} ({handle.provider}) from registry; "
                f"did not signal pid {handle.pid} because its command line could not be read.[/yellow]"
            )
        reg.destroy(handle.name)
        count += 1
    return count


# ---------------------------------------------------------------------------
# Shared helpers used by stop and the main CLI group
# ---------------------------------------------------------------------------


def _unregister_mcp_discovery(workdir: Path) -> None:
    """Remove the Bernstein entry from .claude/mcp.json on shutdown.

    Prevents stale MCP server references in Claude Code sessions after
    Bernstein has stopped.

    Args:
        workdir: Project root directory.
    """
    mcp_path = workdir / ".claude" / "mcp.json"
    if not mcp_path.exists():
        return
    try:
        data = json.loads(mcp_path.read_text())
    except (ValueError, OSError):
        return
    # A valid JSON document need not be an object, and mcpServers need not be
    # a map: null, lists, strings and scalars all decode cleanly and would then
    # raise from .get(), the membership test, or .pop() - outside the
    # suppress(OSError) below. Shutdown has nothing to clean up in any of those
    # shapes, so treat them as a no-op and leave the file untouched rather than
    # rewriting something this command did not create.
    if not isinstance(data, dict):
        return
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "bernstein" not in servers:
        return
    servers.pop("bernstein")
    data["mcpServers"] = servers
    with contextlib.suppress(OSError):
        mcp_path.write_text(json.dumps(data, indent=2) + "\n")


def write_shutdown_signals(reason: str = "User requested stop") -> list[str]:
    """Write SHUTDOWN signal files for all active agents.

    Creates a ``SHUTDOWN`` file in ``.sdd/runtime/signals/{session_id}/``
    for each agent listed in ``agents.json``.  Agents that poll for signal
    files will see this and save their work before exiting.

    Args:
        reason: Human-readable reason written into the signal file.

    Returns:
        List of session IDs that were signaled.
    """
    signals_dir = Path(".sdd/runtime/signals")
    agents_json = Path(_AGENTS_JSON_PATH)
    signaled: list[str] = []
    if not agents_json.exists():
        return signaled
    with contextlib.suppress(OSError, ValueError):
        agent_data = json.loads(agents_json.read_text())
        for agent in agent_data.get("agents", []):
            session_id: str = agent.get("id", "")
            if session_id:
                sig_dir = signals_dir / session_id
                sig_dir.mkdir(parents=True, exist_ok=True)
                (sig_dir / "SHUTDOWN").write_text(
                    f"# SHUTDOWN\nReason: {reason}\nSave your work, commit WIP, and exit.\n"
                )
                signaled.append(session_id)
    return signaled


def return_claimed_to_open() -> int:
    """Move all claimed backlog tickets back to open.

    Files in ``.sdd/backlog/claimed/`` are moved to ``.sdd/backlog/open/``
    so they can be picked up by the next run.  Files whose ticket number
    already exists in ``backlog/closed/`` (i.e. duplicate of a completed
    task) are silently deleted instead.

    Returns:
        Number of files moved back to open.
    """
    claimed_dir = Path(".sdd/backlog/claimed")
    open_dir = Path(".sdd/backlog/open")
    if not claimed_dir.exists():
        return 0

    open_dir.mkdir(parents=True, exist_ok=True)

    closed_nums: set[str] = set()
    closed_dir = Path(".sdd/backlog/closed")
    if closed_dir.exists():
        closed_nums = {f.name.split("-")[0] for f in (*closed_dir.glob(_YAML_GLOB), *closed_dir.glob("*.md"))}
    # Also check backlog/done/ which some codepaths use
    done_dir = Path(".sdd/backlog/done")
    if done_dir.exists():
        closed_nums |= {f.name.split("-")[0] for f in (*done_dir.glob(_YAML_GLOB), *done_dir.glob("*.md"))}

    count = 0
    for f in (*claimed_dir.glob(_YAML_GLOB), *claimed_dir.glob("*.md")):
        if not f.exists():
            continue
        num = f.name.split("-")[0]
        with contextlib.suppress(FileNotFoundError):
            if num in closed_nums:
                f.unlink()  # already completed - remove duplicate
            else:
                f.rename(open_dir / f.name)
                count += 1
    return count


def save_session_on_stop(workdir: Path) -> None:
    """Persist session state to disk so the next run can resume quickly.

    Queries the running task server for current task statuses and writes a
    proper ``session.json`` snapshot via the session module.  Falls back to
    a lightweight ``session_state.json`` diagnostic file if the server is
    unreachable.

    Args:
        workdir: Project root directory containing ``.sdd/``.
    """
    # Try to save a rich session.json (used by bootstrap for fast resume)
    saved_proper = False
    with contextlib.suppress(Exception):
        import httpx as _httpx

        from bernstein.core.session import SessionState, save_session

        resp = _httpx.get(f"{SERVER_URL}/tasks", timeout=3.0, headers=auth_headers())
        resp.raise_for_status()
        body = resp.json()
        task_list: list[dict[str, Any]]
        if isinstance(body, dict) and "tasks" in body:
            task_list = cast("list[dict[str, Any]]", body["tasks"])
        elif isinstance(body, list):
            task_list = cast("list[dict[str, Any]]", body)
        else:
            task_list = []
        done_ids = [t["id"] for t in task_list if t.get("status") == "done"]
        pending_ids = [t["id"] for t in task_list if t.get("status") in ("claimed", "in_progress")]
        # Persist still-open tasks too (issue #2798): they were dropped
        # entirely before, so a resumed run had no record of the work queued
        # when the operator stopped it and could self-declare complete.
        open_ids = [t["id"] for t in task_list if t.get("status") == "open"]
        state = SessionState(
            saved_at=time.time(),
            goal="",
            completed_task_ids=done_ids,
            pending_task_ids=pending_ids,
            open_task_ids=open_ids,
            cost_spent=0.0,
        )
        save_session(workdir, state)
        saved_proper = True

    if not saved_proper:
        # Fallback: lightweight diagnostic snapshot (not used by resume logic)
        runtime_dir = workdir / ".sdd" / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        fallback: dict[str, Any] = {
            "stopped_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "open_tasks": sum(1 for _ in (workdir / ".sdd" / "backlog" / "open").glob(_YAML_GLOB))
            if (workdir / ".sdd" / "backlog" / "open").exists()
            else 0,
            "claimed_tasks": sum(1 for _ in (workdir / ".sdd" / "backlog" / "claimed").glob(_YAML_GLOB))
            if (workdir / ".sdd" / "backlog" / "claimed").exists()
            else 0,
        }
        (runtime_dir / "session_state.json").write_text(json.dumps(fallback, indent=2))


def recover_orphaned_claims() -> int:
    """On startup, return claimed tickets from dead sessions to open.

    Since we are starting a fresh run, any tickets still in
    ``backlog/claimed/`` are orphaned from a previous session and should
    be returned to ``backlog/open/`` so they can be picked up again.

    Returns:
        Number of tickets returned to open.
    """
    return return_claimed_to_open()


def sigint_handler(signum: int, frame: Any) -> None:
    """Handle Ctrl+C: save state, return claimed tickets, then exit.

    This handler is installed while the dashboard is running so that an
    interactive Ctrl+C still persists session state and avoids orphaning
    claimed tickets.

    Args:
        signum: Signal number (always ``SIGINT``).
        frame: Current stack frame (unused).
    """
    console.print("\n[yellow]Ctrl+C received - saving state...[/yellow]")
    with contextlib.suppress(OSError):
        save_session_on_stop(Path.cwd())
    moved = return_claimed_to_open()
    if moved:
        console.print(f"[dim]Returned {moved} claimed ticket(s) to open.[/dim]")
    console.print("[yellow]Use 'bernstein stop' for graceful shutdown.[/yellow]")
    raise SystemExit(130)


def register_sigint_handler() -> None:
    """Install :func:`sigint_handler` for ``SIGINT``."""
    signal.signal(signal.SIGINT, sigint_handler)


# ---------------------------------------------------------------------------
# Soft / hard stop implementation
# ---------------------------------------------------------------------------


def _get_phase_icon(status: str, icons: object) -> str:
    """Return the icon for a drain phase status."""
    running = "..." if sys.platform == "win32" else "\u23f3"
    done = getattr(icons, "check", "+")
    failed = getattr(icons, "cross", "x")
    return {"running": running, "done": done}.get(status, failed)


def _format_agent_status_line(agents: object, icons: object) -> str | None:
    """Format a one-line agent status summary for the wait phase."""
    if not isinstance(agents, list) or not agents:
        return None
    running = "..." if sys.platform == "win32" else "\u23f3"
    done = getattr(icons, "check", "+")
    failed = getattr(icons, "cross", "x")
    commit = "[w]" if sys.platform == "win32" else "\U0001f4dd"
    sym_map = {"running": running, "exited": done, "killed": failed, "committing": commit}
    parts: list[str] = []
    for a_obj in cast("list[object]", agents):
        sid = getattr(a_obj, "session_id", "?")
        st = getattr(a_obj, "status", "?")
        parts.append(f"{sym_map.get(st, '?')} {sid}")
    return " | ".join(parts) if parts else None


def soft_stop(timeout: int) -> None:
    """Graceful drain via DrainCoordinator.

    Args:
        timeout: Maximum seconds to wait for agents to exit gracefully.
    """
    import asyncio

    from bernstein.core.drain import DrainConfig, DrainCoordinator

    workdir = Path.cwd()
    config = DrainConfig(wait_timeout_s=timeout)
    coordinator = DrainCoordinator(workdir, config=config)

    _last_phase: dict[str, int] = {"number": 0}

    def on_update(phase: object, agents: object) -> None:
        _icons = get_icons()
        number = getattr(phase, "number", 0)
        name = getattr(phase, "name", "")
        detail = getattr(phase, "detail", "")
        status = getattr(phase, "status", "")

        if number != _last_phase["number"]:
            if _last_phase["number"] > 0:
                print()
            icon = _get_phase_icon(status, _icons)
            print(f"  {icon} Phase {number}/6: {name}", flush=True)
            _last_phase["number"] = number

        if detail:
            print(f"\r    {detail}    ", end="", flush=True)

        if name == "wait":
            line = _format_agent_status_line(agents, _icons)
            if line:
                print(f"\r    {line}    ", end="", flush=True)

    report = asyncio.run(coordinator.run(callback=on_update))
    print()  # final newline

    # Print summary.
    merged_count = sum(1 for m in report.merges if m.action == "merged")
    console.print("\n[bold]Drain complete:[/bold]")
    console.print(f"  Tasks: {report.tasks_done} done, {report.tasks_partial} partial")
    console.print(f"  Merged: {merged_count} branches")
    console.print(f"  Cleanup: {report.worktrees_removed} worktrees, {report.branches_deleted} branches")
    console.print(f"  Duration: {report.total_duration_s:.0f}s")


def _kill_agent_pid(pid: int, label: str, killed: set[int]) -> None:
    """SIGKILL an agent process, verify death, and track the PID."""
    if pid in killed or not is_alive(pid):
        killed.add(pid)
        return
    dead = sigkill_pid(pid)
    killed.add(pid)
    if dead:
        console.print(f"[red]Killed agent {label} (PID {pid}).[/red]")
    else:
        console.print(f"[yellow]Agent {label} (PID {pid}) resisted SIGKILL.[/yellow]")


def _kill_named_pid(pid: int, label: str, killed: set[int]) -> None:
    """SIGKILL a non-agent process and track the PID."""
    if pid in killed or not is_alive(pid):
        killed.add(pid)
        return
    dead = sigkill_pid(pid)
    killed.add(pid)
    if dead:
        console.print(f"[red]Killed {label} (PID {pid}).[/red]")
    else:
        console.print(f"[yellow]{label} (PID {pid}) resisted SIGKILL - may need manual cleanup.[/yellow]")


def _kill_pid_file(path: str, label: str, killed: set[int]) -> None:
    """Kill a PID-file-managed process and include it in the killed set."""
    pid = read_pid(path)
    if pid is not None and is_alive(pid):
        killed.add(pid)
    kill_pid_hard(path, label)


def _collect_pids_from_agents_json(killed: set[int]) -> None:
    """Source A: kill agent PIDs from agents.json."""
    agents_json = Path(_AGENTS_JSON_PATH)
    if not agents_json.exists():
        return
    with contextlib.suppress(OSError, ValueError):
        agent_data = json.loads(agents_json.read_text())
        for agent in agent_data.get("agents", []):
            pid = agent.get("pid")
            if pid and is_alive(pid):
                _kill_agent_pid(pid, agent.get("id", "?"), killed)


def _extract_pids_from_meta(meta: dict[str, Any]) -> list[int]:
    """Extract valid PIDs from a metadata dict."""
    pids: list[int] = []
    for key in ("worker_pid", "child_pid", "pid"):
        raw = meta.get(key)
        if raw is None:
            continue
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid:
            pids.append(pid)
    return pids


def _collect_pids_from_metadata(killed: set[int]) -> None:
    """Source B: kill worker + child PIDs from .sdd/runtime/pids/*.json."""
    pids_dir = Path(".sdd/runtime/pids")
    if not pids_dir.is_dir():
        return
    for pid_file in pids_dir.glob("*.json"):
        try:
            meta = json.loads(pid_file.read_text())
        except (OSError, ValueError):
            continue
        label = meta.get("session", pid_file.stem)
        for pid in _extract_pids_from_meta(meta):
            if pid not in killed and is_alive(pid):
                _kill_agent_pid(pid, label, killed)
        pid_file.unlink(missing_ok=True)


def _collect_pids_from_supervisor_state(killed: set[int]) -> None:
    """Source C: kill the server from supervisor state when pid files are missing."""
    snapshot = read_supervisor_state(Path(".sdd"))
    if snapshot is None or snapshot.current_pid <= 0:
        return
    if snapshot.current_pid not in killed and is_alive(snapshot.current_pid):
        _kill_named_pid(snapshot.current_pid, _LABEL_TASK_SERVER, killed)


@dataclass(frozen=True)
class _ProcessSnapshot:
    """Minimal process metadata used for hard-stop fallback matching."""

    pid: int
    ppid: int
    pgid: int
    command: str


def _list_process_snapshots() -> list[_ProcessSnapshot]:
    """Return a best-effort snapshot of all local processes."""
    if sys.platform == "win32":
        return _list_process_snapshots_windows()
    return _list_process_snapshots_unix()


def _parse_windows_process_csv(csv_text: str) -> list[_ProcessSnapshot]:
    """Parse ``ConvertTo-Csv`` output of ``ProcessId, ParentProcessId, CommandLine``.

    Uses the stdlib ``csv`` reader rather than a manual ``split('","')`` because
    ``CommandLine`` routinely contains commas and quotes (paths, flag values)
    that a naive split mis-parses; ``ConvertTo-Csv`` emits RFC4180-style
    quoting (embedded quotes doubled) that ``csv`` decodes correctly.
    """
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    if len(rows) < 2:
        return []
    snapshots: list[_ProcessSnapshot] = []
    for row in rows[1:]:  # header: ProcessId,ParentProcessId,CommandLine
        if len(row) < 3:
            continue
        try:
            pid = int(row[0])
            ppid = int(row[1]) if row[1] else 0
        except ValueError:
            continue
        snapshots.append(_ProcessSnapshot(pid=pid, ppid=ppid, pgid=0, command=row[2] or ""))
    return snapshots


def _list_process_snapshots_windows() -> list[_ProcessSnapshot]:
    """Windows: use PowerShell/CIM to list processes with their full command line.

    Queries ``Win32_Process`` directly for ``ProcessId``, ``ParentProcessId``,
    and ``CommandLine``. An earlier version of this probe selected ``Path``
    (just the executable, e.g. ``python.exe``) from ``Get-Process`` instead of
    the actual command line, so none of the argv markers
    ``_classify_repo_process`` matches on (``--watchdog``, the heartbeat/
    worktree path prefixes, ...) were ever present in ``command`` -- the
    process-scan fallback could not identify a repo-owned watchdog,
    orchestrator, or task server on Windows at all (issue #3312).
    """
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance -ClassName Win32_Process | "
                "Select-Object ProcessId, ParentProcessId, CommandLine | "
                "ConvertTo-Csv -NoTypeInformation",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return []
        return _parse_windows_process_csv(result.stdout)
    return []


def _list_process_snapshots_unix() -> list[_ProcessSnapshot]:
    """Unix: use ps to list processes."""
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid=,pgid=,command="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []

    snapshots: list[_ProcessSnapshot] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(maxsplit=3)
        if len(parts) != 4:
            continue
        try:
            snapshots.append(
                _ProcessSnapshot(
                    pid=int(parts[0]),
                    ppid=int(parts[1]),
                    pgid=int(parts[2]),
                    command=parts[3],
                )
            )
        except ValueError:
            continue
    return snapshots


def _watchdog_names_workdir(command: str, workdir: Path) -> bool:
    """Whether *command* embeds *workdir* via the watchdog's own ``--workdir`` marker.

    ``process_cwd()`` has no working implementation on Windows - it shells out
    to ``lsof``, which does not exist there - so the live-cwd cross-check the
    other infra kinds fall back on can never positively confirm anything on
    that platform, and an orphaned watchdog (its pidfile overwritten by a
    later run, or never written) was unreachable by the process-scan fallback
    (issue #3312). ``_start_watchdog`` now writes ``--workdir <path>`` into its
    own launch argv, so ownership can be read straight off the command line -
    the same technique already used for heartbeat/worktree orphans - with no
    cwd probe needed at all.
    """
    return cmdline_matches(command, (str(workdir),))


def _classify_repo_process(
    snapshot: Any,
    workdir: Path,
    heartbeat_prefix: str,
    worktree_prefix: str,
) -> tuple[str, str] | None:
    """Return ``(kind, label)`` for a repo-owned process, else ``None``.

    ``kind`` is ``"agent"`` for orphaned worktree/heartbeat processes (matched
    purely by command-line marker, no cwd probe) or ``"infra"`` for the
    orchestrator/server/watchdog - which must additionally run with a cwd
    inside this project, so a sibling checkout's server is never touched.  The
    watchdog gets one extra, cwd-probe-free path first (see
    :func:`_watchdog_names_workdir`) because it is the only infra kind whose
    launch argv self-declares its workdir.
    """
    command = snapshot.command

    if heartbeat_prefix in command or worktree_prefix in command:
        return "agent", f"orphan-{snapshot.pid}"

    # Matches the launcher argv in ``_start_watchdog`` (issue #2795): the watchdog
    # runs as ``python -m bernstein.core.orchestration.bootstrap --watchdog``.
    is_watchdog = "bernstein.core.orchestration.bootstrap" in command and "--watchdog" in command
    is_orchestrator = "bernstein.core.orchestrator" in command
    is_server = "uvicorn bernstein.core.server:app" in command

    if not (is_watchdog or is_orchestrator or is_server):
        return None

    if is_watchdog and _watchdog_names_workdir(command, workdir):
        return "infra", "Watchdog"

    if process_cwd(snapshot.pid) != workdir:
        return None

    if is_watchdog:
        return "infra", "Watchdog"
    if is_orchestrator:
        return "infra", "Spawner"
    return "infra", _LABEL_TASK_SERVER


def _classify_and_kill_process(
    snapshot: Any,
    workdir: Path,
    heartbeat_prefix: str,
    worktree_prefix: str,
    killed: set[int],
) -> None:
    """Classify a process snapshot and kill it if it belongs to this repo."""
    classified = _classify_repo_process(snapshot, workdir, heartbeat_prefix, worktree_prefix)
    if classified is None:
        return
    kind, label = classified
    if kind == "agent":
        _kill_agent_pid(snapshot.pid, label, killed)
    else:
        _kill_named_pid(snapshot.pid, label, killed)


def _reap_process_group(pgid: int, killed: set[int], member_pids: Iterable[int] = ()) -> None:
    """SIGKILL an entire process group, guarding against pgid reuse.

    Never signals ``pgid <= 0`` (which would broadcast to the caller's whole
    session/group) or the caller's own group. Only groups whose *leader* we
    positively identified as repo-owned reach here. ``member_pids`` are recorded
    in *killed* so the post-sweep summary counts only PIDs later confirmed
    terminated (see :func:`_count_reaped`) rather than every PID we signalled.
    """
    if not hasattr(os, "killpg"):
        return
    my_pgid = os.getpgrp() if hasattr(os, "getpgrp") else -1
    if pgid <= 0 or pgid == my_pgid:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        # pgid anchors on a leader we already classified as ours (Sonar S4828).
        os.killpg(pgid, signal.SIGKILL)  # NOSONAR python:S4828
    for pid in member_pids:
        if pid > 0:
            killed.add(pid)


def _reap_repo_process_groups(killed: set[int]) -> None:
    """Reap surviving process *groups* owned by this repo (issue #2874).

    Per-PID kills miss a grandchild a worker re-parented into its own process
    group (e.g. a disowned ``while true; curl`` heartbeat loop). This sweep
    ``os.killpg``s each group whose *leader* (``pid == pgid``) we positively
    identify as repo-owned, so a detached grandchild dies with its group.
    Anchoring only on a group leader keeps the target reuse-safe: the pgid
    cannot have been recycled by an unrelated group while its original leader
    is still present in the same scan.
    """
    if sys.platform == "win32" or not hasattr(os, "killpg"):
        return
    workdir = Path.cwd()
    heartbeat_prefix = str(workdir / ".sdd" / "runtime" / "heartbeats")
    worktree_prefix = str(workdir / ".sdd" / "worktrees")
    snapshots = _list_process_snapshots()
    members: dict[int, list[int]] = {}
    for snapshot in snapshots:
        members.setdefault(snapshot.pgid, []).append(snapshot.pid)
    for snapshot in snapshots:
        if snapshot.pid != snapshot.pgid:
            continue  # anchor only on the group leader (reuse-safe)
        if _classify_repo_process(snapshot, workdir, heartbeat_prefix, worktree_prefix) is None:
            continue
        _reap_process_group(snapshot.pgid, killed, members.get(snapshot.pgid, ()))


def _collect_repo_processes(killed: set[int]) -> None:
    """Source D: scan repo-owned runtime processes when PID files are gone.

    Two-pass scan:

    1. First pass: classify each process by command-line markers (heartbeat
       path, worktree path, orchestrator/server/watchdog binary).
    2. Second pass: kill any zsh/bash/sh subshells whose parent was killed in
       pass 1 OR whose command line references ``.sdd/runtime/``.  This
       cleans up the disowned ``while true; do curl … done &`` heartbeat
       loops left behind when the agent that spawned them dies - those used
       to keep POSTing to ``/hooks/<session-id>`` with stale Bearer tokens,
       flooding ``server.log`` with 401s long after ``bernstein stop``.
    """
    workdir = Path.cwd()
    my_pid = os.getpid()
    heartbeat_prefix = str(workdir / ".sdd" / "runtime" / "heartbeats")
    worktree_prefix = str(workdir / ".sdd" / "worktrees")
    runtime_prefix = str(workdir / ".sdd" / "runtime")

    snapshots = _list_process_snapshots()
    for snapshot in snapshots:
        if snapshot.pid in killed or snapshot.pid == my_pid:
            continue
        _classify_and_kill_process(snapshot, workdir, heartbeat_prefix, worktree_prefix, killed)

    # Second pass: orphan-shell cleanup.  Detect shells/curls whose argv or
    # parent points back into the repo's runtime tree and were missed by the
    # first pass because their command line doesn't start with the
    # heartbeat path (e.g. ``sh -c 'curl ... /hooks/<id>'`` spawned via
    # disown).
    killed_after_first_pass = frozenset(killed)
    for snapshot in snapshots:
        if snapshot.pid in killed or snapshot.pid == my_pid:
            continue
        cmd = snapshot.command
        is_shell_or_curl = any(tok in cmd for tok in (" -c ", "/bin/sh", "/bin/zsh", "/bin/bash", "curl "))
        references_runtime = runtime_prefix in cmd
        parent_was_ours = snapshot.ppid in killed_after_first_pass
        if (is_shell_or_curl and references_runtime) or (is_shell_or_curl and parent_was_ours):
            _kill_agent_pid(snapshot.pid, f"orphan-shell-{snapshot.pid}", killed)


def _kill_port_holder(port: int, killed: set[int]) -> None:
    """Kill whatever process is holding a port (last resort)."""
    with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):
        pids = _find_port_pids_win32(port) if sys.platform == "win32" else _find_port_pids_unix(port)
        for pid in pids:
            if pid not in killed:
                _kill_named_pid(pid, f"Port {port} holder", killed)


def _find_port_pids_win32(port: int) -> list[int]:
    """Find PIDs holding a port on Windows via netstat."""
    result = subprocess.run(
        ["netstat", "-ano"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )
    pids: list[int] = []
    for line in result.stdout.splitlines():
        if f":{port}" not in line or "LISTENING" not in line:
            continue
        parts = line.split()
        if parts:
            try:
                pids.append(int(parts[-1]))
            except ValueError:
                continue
    return pids


def _find_port_pids_unix(port: int) -> list[int]:
    """Find PIDs holding a port on Unix via lsof."""
    result = subprocess.run(
        ["lsof", "-ti", f":{port}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )
    pids: list[int] = [int(line.strip()) for line in result.stdout.strip().splitlines()]
    return pids


def _cleanup_runtime_artifacts() -> None:
    """Remove stale PID files and agents.json so the next stop is clean.

    Files that the repository tracks stay: someone committed those.
    """
    from bernstein.core.git.git_hygiene import is_tracked, tracked_runtime_files

    tracked = tracked_runtime_files(Path())
    if tracked is None:
        return
    runtime = Path(".sdd/runtime")
    signals = [path for path in (runtime / "signals").rglob("*") if path.is_symlink() or not path.is_dir()]
    for path in (
        Path(_AGENTS_JSON_PATH),
        runtime / "draining",
        runtime / "supervisor_state.json",
        runtime / "watchdog_state.json",
        runtime / "bernstein.pid",
        Path(SDD_PID_SERVER),
        Path(SDD_PID_SPAWNER),
        Path(SDD_PID_WATCHDOG),
        *(runtime / "pids").glob("*.json"),
        *signals,
    ):
        if not is_tracked(path, tracked):
            path.unlink(missing_ok=True)
    if not any(is_tracked(path, tracked) for path in signals):
        shutil.rmtree(runtime / "signals", ignore_errors=True)


def _count_reaped(killed_pids: set[int]) -> int:
    """Count collected PIDs confirmed terminated after the kill sweep.

    Every collector adds a PID it attempted to ``killed_pids``, including PIDs
    that were already dead or that resisted SIGKILL. Reporting the raw set size
    over-states what was actually reaped (issue #2800); count only PIDs that are
    no longer alive.
    """
    return sum(1 for pid in killed_pids if not is_alive(pid))


def hard_stop() -> None:
    """Hard stop: SIGKILL everything, best-effort save, return tickets."""
    # 1. Best-effort session save while server is still alive
    try:
        save_session_on_stop(Path.cwd())
        console.print("[dim]Session state saved (best-effort).[/dim]")
    except OSError:
        console.print("[yellow]Could not save session state.[/yellow]")

    # 2. Kill infrastructure: watchdog, spawner, server
    killed_pids: set[int] = set()
    _kill_pid_file(SDD_PID_WATCHDOG, "Watchdog", killed_pids)
    _kill_pid_file(SDD_PID_SPAWNER, "Spawner", killed_pids)
    _kill_pid_file(SDD_PID_SERVER, _LABEL_TASK_SERVER, killed_pids)
    _collect_pids_from_supervisor_state(killed_pids)
    _kill_port_holder(8052, killed_pids)  # last resort: kill whatever holds the port

    # 3. Kill all spawned agents and repo-owned leftovers
    _collect_pids_from_agents_json(killed_pids)
    _collect_pids_from_metadata(killed_pids)
    _collect_repo_processes(killed_pids)
    # Reap whole process groups so a grandchild re-parented into its own group
    # (disowned heartbeat/curl loops) dies with its leader (#2874).
    _reap_repo_process_groups(killed_pids)

    # 4. Verification sweep - re-scan and retry anything still alive
    time.sleep(0.1)
    survivors: list[int] = [p for p in killed_pids if is_alive(p)]
    if survivors:
        console.print(f"[yellow]Retrying {len(survivors)} survivor(s)...[/yellow]")
        for pid in survivors:
            _kill_named_pid(pid, f"survivor-{pid}", killed_pids)
    _collect_repo_processes(killed_pids)

    # 5. Tear down active tunnels (op-003)
    try:
        n = stop_active_tunnels()
        if n:
            console.print(f"[dim]Stopped {n} tunnel(s).[/dim]")
    except Exception as exc:
        console.print(f"[yellow]Could not stop tunnels: {exc}[/yellow]")

    # 6. Clean up stale runtime artifacts
    _cleanup_runtime_artifacts()

    # 7. Return claimed tickets to open
    try:
        moved = return_claimed_to_open()
        if moved:
            console.print(f"[dim]Returned {moved} claimed ticket(s) to open.[/dim]")
    except OSError:
        console.print("[yellow]Could not return claimed tickets.[/yellow]")

    # Remove Bernstein from .claude/mcp.json so stale references are cleaned up
    _unregister_mcp_discovery(Path.cwd())

    reaped = _count_reaped(killed_pids)
    resisted = len(killed_pids) - reaped
    if reaped:
        console.print(f"\n[red]Bernstein stopped (hard) - killed {reaped} process(es).[/red]")
        if resisted:
            console.print(f"[yellow]{resisted} process(es) resisted SIGKILL and may still be running.[/yellow]")
    elif resisted:
        console.print(
            f"\n[yellow]Bernstein stop (hard) - {resisted} process(es) resisted SIGKILL "
            "and may still be running.[/yellow]"
        )
    else:
        console.print("\n[red]Bernstein stopped (hard) - no processes were running.[/red]")


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@click.command("stop")
@click.option(
    "--timeout",
    default=30,
    show_default=True,
    help="Seconds to wait for agents (soft stop).",
)
@click.option(
    "--force",
    "--hard",
    is_flag=True,
    default=False,
    help="Hard stop: kill immediately without waiting.",
)
def stop(timeout: int, force: bool) -> None:
    """Stop all agents and the task server.

    Default (soft stop): writes SHUTDOWN signal files so agents can save
    their work, waits up to ``--timeout`` seconds, saves session state,
    returns claimed tickets to open, then kills remaining processes with
    SIGTERM.

    With ``--force`` / ``--hard``: skips signal files and waiting, kills
    everything immediately with SIGKILL, then does best-effort session
    save and ticket recovery.
    """
    print_banner()

    if force:
        console.print("[bold red]Hard stop - killing everything immediately...[/bold red]\n")
        hard_stop()
    else:
        console.print("[bold]Soft stop - giving agents time to save...[/bold]\n")
        soft_stop(timeout)
        _unregister_mcp_discovery(Path.cwd())
        try:
            n = stop_active_tunnels()
            if n:
                console.print(f"[dim]Stopped {n} tunnel(s).[/dim]")
        except Exception as exc:
            console.print(f"[yellow]Could not stop tunnels: {exc}[/yellow]")
