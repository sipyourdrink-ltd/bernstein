"""Status and diagnostic commands: status, ps, doctor, commit-stats."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import click

if TYPE_CHECKING:
    from collections.abc import Mapping

from bernstein.cli.helpers import (
    BANNER,
    ServerAuthError,
    console,
    is_json,
    is_process_alive,
    print_json,
    server_get,
)
from bernstein.cli.status import collect_rate_limit_snapshots, render_status
from bernstein.cli.ui import make_console
from bernstein.core.agent_discovery import AgentCapabilities, DiscoveryResult, discover_agents_cached
from bernstein.core.checks.adapters import doctor_producer
from bernstein.core.process_utils import list_command_lines, process_cwd
from bernstein.tui.worker_badges import format_worker_badge, get_badge_for_worker

logger = logging.getLogger(__name__)

_NOT_AUTHENTICATED_MSG = "not authenticated"

_STORAGE_BACKEND_LABEL = "Storage backend"

_COMMIT_ATTRIBUTION_LABEL = "Commit attribution"


def _load_remote_agents_from_snapshot(runtime_dir: Path) -> list[dict[str, Any]]:
    """Load remote bridge-backed sessions from ``agents.json``."""
    state_path = runtime_dir / "agents.json"
    if not state_path.exists():
        return []
    try:
        data_raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data_raw, dict):
        return []
    agents_raw = data_raw.get("agents")
    if not isinstance(agents_raw, list):
        return []

    remote_agents: list[dict[str, Any]] = []
    for item in agents_raw:
        if not isinstance(item, dict):
            continue
        runtime_backend = item.get("runtime_backend", "local")
        if runtime_backend == "local":
            continue
        started_at = item.get("spawn_ts", 0)
        runtime_s = time.time() - started_at if isinstance(started_at, (int, float)) and started_at else 0
        minutes, secs = divmod(int(runtime_s), 60)
        hours, minutes = divmod(minutes, 60)
        runtime_str = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {secs:02d}s"
        remote_agents.append(
            {
                "session": item.get("id", "?"),
                "role": item.get("role", "?"),
                "command": f"[remote] {runtime_backend}",
                "model": item.get("model", "?"),
                "worker_pid": "remote",
                "child_pid": "-",
                "runtime": runtime_str,
                "started_at": started_at,
                "runtime_backend": runtime_backend,
                "bridge_session_key": item.get("bridge_session_key"),
                "bridge_run_id": item.get("bridge_run_id"),
            }
        )
    return remote_agents


def _match_discovered_agent(
    command: str,
    model: str,
    discovery: DiscoveryResult,
) -> AgentCapabilities | None:
    """Best-effort match of a running session to discovered agent metadata."""
    command_token = command.replace("[remote]", "").strip().split(" ", 1)[0].lower()
    command_token = Path(command_token).name
    for agent in discovery.agents:
        binary_name = Path(agent.binary).name.lower()
        if command_token and command_token in (agent.name.lower(), binary_name):
            return agent

    model_lower = model.lower()
    for agent in discovery.agents:
        if any(
            model_lower == available.lower() or model_lower in available.lower() for available in agent.available_models
        ):
            return agent
    return None


def _skill_badges(agent: AgentCapabilities | None) -> list[str]:
    """Render concise capability badges for ps/status output."""
    if agent is None:
        return []
    badges = [f"reasoning:{agent.reasoning_strength}"]
    if agent.supports_mcp:
        badges.append("mcp")
    badges.extend(agent.best_for[:2])
    return badges


def _worker_tier(agent: AgentCapabilities | None) -> str:
    """Map discovered cost tier to the worker badge tier palette."""
    if agent is None:
        return "paid"
    if agent.cost_tier == "free":
        return "free"
    if agent.cost_tier in {"cheap", "moderate", "expensive"}:
        return "paid"
    return "enterprise"


def _decorate_agent_rows(agents: list[dict[str, Any]]) -> None:
    """Attach worker badge and capability badges to ps output rows (in-place)."""
    try:
        discovery = discover_agents_cached()
    except Exception:
        return

    for agent in agents:
        matched = _match_discovered_agent(str(agent["command"]), str(agent["model"]), discovery)
        badge = get_badge_for_worker(
            worker_id=str(agent["session"]),
            role=str(agent["role"]),
            model=str(agent["model"]),
            tier=_worker_tier(matched),
        )
        agent["worker_badge"] = format_worker_badge(badge)
        agent["skill_badges"] = _skill_badges(matched)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@click.command("status")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output raw JSON.")
@click.option("--no-color", "no_color", is_flag=True, default=False, help="Disable colour output.")
@click.option(
    "--mode",
    "view_mode",
    type=click.Choice(["novice", "standard", "expert"], case_sensitive=False),
    default=None,
    help="Dashboard detail level (novice, standard, expert). Default: persisted or standard.",
)
def status(as_json: bool, no_color: bool, view_mode: str | None) -> None:
    """Task summary, active agents, cost estimate.

    \b
      bernstein status                  # Rich table output
      bernstein status --json           # machine-readable JSON
      bernstein status --mode expert    # show all details
      bernstein status --mode novice    # minimal output
    """
    from bernstein.core.view_mode import ViewMode, get_view_config, load_view_mode

    try:
        data = server_get("/status", raise_on_auth_error=True)
    except ServerAuthError:
        if as_json or is_json():
            print_json({"error": "Server is running but rejected credentials"})
        else:
            console.print(
                "[red]Server is running but rejected credentials.[/red] "
                "Run [bold]bernstein[/bold] in this workspace, or set BERNSTEIN_AUTH_TOKEN to match the server."
            )
        raise SystemExit(1) from None
    if data is None:
        if as_json or is_json():
            print_json({"error": "Cannot reach task server"})
        else:
            console.print(
                "[red]Cannot reach task server.[/red] Is Bernstein running? Run [bold]bernstein[/bold] to start."
            )
        raise SystemExit(1)

    # Attach the local rate-limit meter snapshots so JSON consumers see
    # the same surface the rendered panel uses. The server payload may
    # also carry an entry under ``rate_limit_meters``; we let local data
    # win when present because the orchestrator process owns the meter
    # state. The key is namespaced so legacy schema readers ignore it.
    snapshots = collect_rate_limit_snapshots()
    if snapshots:
        data["rate_limit_meters"] = snapshots

    # Attach the supervisor summary (stuck-count + oldest-stall age).
    # Operators reading ``bernstein status`` should not have to remember
    # the dedicated supervisor command to spot a wedged worker.
    data["supervisor"] = _supervisor_status_summary(Path.cwd())

    from bernstein.core.security.declaration_quarantine import DeclarationQuarantineStore

    data["quarantined_declarations"] = len(DeclarationQuarantineStore(Path.cwd()).load())

    if as_json or is_json():
        print_json(data)
        return

    # Resolve view mode: CLI flag > persisted > standard
    mode = ViewMode(view_mode.lower()) if view_mode is not None else load_view_mode(Path.cwd())
    vc = get_view_config(mode)

    # Detect non-TTY (piped output) or explicit --no-color
    force_no_color = no_color or not sys.stdout.isatty()
    con = make_console(no_color=force_no_color)
    con.print(BANNER, style="blue")

    render_status(data, console=con, view_config=vc)
    con.print(f"Quarantined declarations: {data['quarantined_declarations']}")

    supervisor_line = _supervisor_summary_line(Path.cwd())
    if supervisor_line:
        con.print(f"[dim]{supervisor_line}[/dim]")


def _supervisor_status_summary(workdir: Path) -> dict[str, Any]:
    """Return the supervisor stuck-count summary for ``bernstein status --json``.

    Returns an empty dict if the aggregator raises - the command must
    never fail on a missing or malformed runtime tree. Failures are
    logged so an operator can correlate an empty summary with a real
    cause instead of treating silence as healthy.
    """
    try:
        from bernstein.core.defaults import AGENT
        from bernstein.core.orchestration.supervisor_aggregator import (
            aggregator_snapshot,
            snapshot_to_dict,
        )

        snapshot = aggregator_snapshot(workdir, heartbeat_stale_s=AGENT.heartbeat_stale_s)
    except Exception:  # pragma: no cover - status must never error on this
        logger.exception("supervisor status summary failed")
        return {}
    return snapshot_to_dict(snapshot)


def _supervisor_summary_line(workdir: Path) -> str:
    """Return the one-line supervisor summary string for the human view."""
    try:
        from bernstein.core.defaults import AGENT
        from bernstein.core.orchestration.supervisor_aggregator import (
            aggregator_snapshot,
            format_summary_line,
        )

        snapshot = aggregator_snapshot(workdir, heartbeat_stale_s=AGENT.heartbeat_stale_s)
    except Exception:  # pragma: no cover - status must never error on this
        logger.exception("supervisor summary line render failed")
        return ""
    return format_summary_line(snapshot)


# ---------------------------------------------------------------------------
# ps - process visibility
# ---------------------------------------------------------------------------


def _collect_pid_agents(pid_path: Path) -> tuple[list[dict[str, Any]], list[Path]]:
    """Read PID files and return (live_agents, stale_files)."""
    agents: list[dict[str, Any]] = []
    stale_files: list[Path] = []
    if not pid_path.exists():
        return agents, stale_files

    for pid_file in sorted(pid_path.glob("*.json")):
        try:
            info = json.loads(pid_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        worker_pid = info.get("worker_pid", 0)
        child_pid = info.get("child_pid")
        # Probe the leaf child PID independently: an adapter leaf process can
        # outlive its worker briefly, and reporting on ``worker_pid`` alone made
        # ``ps`` go blind to a still-running agent (issue #2800).
        alive = (bool(worker_pid) and is_process_alive(worker_pid)) or (bool(child_pid) and is_process_alive(child_pid))
        if not alive:
            stale_files.append(pid_file)
            continue

        started_at = info.get("started_at", 0)
        runtime_s = time.time() - started_at if started_at else 0
        minutes, secs = divmod(int(runtime_s), 60)
        hours, minutes = divmod(minutes, 60)
        runtime_str = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {secs:02d}s"

        agents.append(
            {
                "session": info.get("session", "?"),
                "role": info.get("role", "?"),
                "command": info.get("command", "?"),
                "model": info.get("model", "?"),
                "worker_pid": worker_pid,
                "child_pid": child_pid,
                "runtime": runtime_str,
                "started_at": started_at,
            }
        )

    return agents, stale_files


def _ps_scan_workdir(pid_path: Path) -> Path:
    """Resolve the project root for the live scan from the PID directory.

    ``ps`` matches processes by their absolute ``.sdd`` path prefixes, so the
    scan needs the absolute project root. The default PID directory is
    ``<project>/.sdd/runtime/pids``; when the layout matches we walk up to the
    project root, otherwise we fall back to the current working directory.
    """
    resolved = pid_path.resolve()
    if resolved.name == "pids" and resolved.parent.name == "runtime" and resolved.parent.parent.name == ".sdd":
        return resolved.parent.parent.parent
    return Path.cwd()


def _classify_live_process(
    pid: int, command: str, workdir: Path, worktree_prefix: str, heartbeat_prefix: str
) -> str | None:
    """Return the role of a repo-owned process, or ``None`` when unrelated.

    Agents are matched by worktree/heartbeat path markers alone; the
    orchestrator, server, and watchdog must additionally run with a cwd inside
    this project so a sibling checkout's server is never attributed here.
    """
    if worktree_prefix in command or heartbeat_prefix in command:
        return "agent"
    is_watchdog = "bernstein.core.orchestration.bootstrap" in command and "--watchdog" in command
    is_spawner = "bernstein.core.orchestrator" in command
    is_server = "uvicorn bernstein.core.server:app" in command
    if not (is_watchdog or is_spawner or is_server):
        return None
    if process_cwd(pid) != workdir:
        return None
    if is_watchdog:
        return "watchdog"
    if is_spawner:
        return "spawner"
    return "server"


def _scan_live_agent_rows(workdir: Path, known_pids: set[int]) -> list[dict[str, Any]]:
    """Cross-check the OS process table for live repo-owned processes.

    PID files are the primary source, but ``hard_stop`` deletes them; this scan
    keeps ``ps`` honest by surfacing the orchestrator, server, watchdog, and
    agent processes that are still alive after the files are gone (#2874). PIDs
    already covered by a PID-file row are skipped. Each candidate's liveness is
    re-probed so a process that exited between the ``ps`` snapshot and now is
    dropped rather than reported as a phantom.
    """
    worktree_prefix = str(workdir / ".sdd" / "worktrees")
    heartbeat_prefix = str(workdir / ".sdd" / "runtime" / "heartbeats")
    self_pid = os.getpid()
    seen = set(known_pids)
    rows: list[dict[str, Any]] = []
    for pid, command in list_command_lines():
        if pid in seen or pid == self_pid:
            continue
        role = _classify_live_process(pid, command, workdir, worktree_prefix, heartbeat_prefix)
        if role is None:
            continue
        # Race guard: the pid was in the ps snapshot but may have exited since.
        if not is_process_alive(pid):
            continue
        seen.add(pid)
        rows.append(
            {
                "session": f"{role}:{pid}",
                "role": role,
                "command": "-",
                "model": "-",
                "worker_pid": pid,
                "child_pid": None,
                "runtime": "-",
                "source": "scan",
            }
        )
    return rows


@click.command("ps")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON instead of table.")
@click.option("--pid-dir", default=".sdd/runtime/pids", help="PID metadata directory.")
def ps_cmd(as_json: bool, pid_dir: str) -> None:
    """Show running Bernstein agent processes."""
    from rich.table import Table

    pid_path = Path(pid_dir)
    agents, stale_files = _collect_pid_agents(pid_path)

    for f in stale_files:
        f.unlink(missing_ok=True)

    runtime_dir = pid_path.parent
    remote_agents = _load_remote_agents_from_snapshot(runtime_dir)
    seen_sessions = {str(agent["session"]) for agent in agents}
    for remote in remote_agents:
        if str(remote["session"]) not in seen_sessions:
            agents.append(remote)

    _decorate_agent_rows(agents)

    # Live process-table cross-check: surface repo-owned processes that outlived
    # their PID files (e.g. after ``bernstein stop --force``) so ``ps`` never
    # goes blind while the orchestrator or an agent is still running (#2874).
    known_pids: set[int] = set()
    for agent in agents:
        for key in ("worker_pid", "child_pid"):
            value = agent.get(key)
            if isinstance(value, int) and value > 0:
                known_pids.add(value)
    agents.extend(_scan_live_agent_rows(_ps_scan_workdir(pid_path), known_pids))

    # Read the on-disk store as well as this process's supervisor: the
    # orchestrator that parks a session runs elsewhere, so an in-process
    # read alone is empty by construction (#3453).
    from bernstein.core.agents.spawn_supervisor import get_supervisor
    from bernstein.core.orchestration.supervisor_aggregator import observed_parked_sessions

    parked_state = observed_parked_sessions(
        _ps_scan_workdir(pid_path),
        in_process=get_supervisor().parked_sessions(),
    )
    parked = sorted(parked_state.session_ids)

    if as_json or is_json():
        # Shape is load-bearing and stays exactly as it was: a bare list
        # unless something is parked, an object when something is. Making
        # it unconditionally an object would break every existing reader
        # of `ps --json-output` (tests/unit/test_status_cmd_openclaw_bridge
        # asserts payload[0]), so the availability flag rides along inside
        # the object form rather than forcing one.
        if parked:
            payload: dict[str, Any] = {
                "agents": agents,
                "parked": parked,
                "parked_available": parked_state.available,
            }
            print_json(payload)
        else:
            print_json(agents)
        return

    if not agents and not parked:
        console.print("[dim]No running agents.[/dim]")
        _print_parked_unavailable(parked_state.available)
        return

    if not agents:
        _print_parked(parked)
        _print_parked_unavailable(parked_state.available)
        return

    table = Table(title="Bernstein Agents", show_lines=False, header_style="bold cyan")
    table.add_column("Session", style="dim", min_width=18)
    table.add_column("Role", min_width=10)
    table.add_column("CLI", min_width=8)
    table.add_column("Model", min_width=16)
    table.add_column("Worker", min_width=22)
    table.add_column("Skills", min_width=18)
    table.add_column("Worker PID", justify="right")
    table.add_column("Agent PID", justify="right")
    table.add_column("Runtime", justify="right")

    for a in agents:
        table.add_row(
            a["session"],
            f"[bold]{a['role']}[/bold]",
            a["command"],
            a["model"],
            str(a.get("worker_badge", "")),
            ", ".join(cast("list[str]", a.get("skill_badges", []))),
            str(a["worker_pid"]),
            str(a["child_pid"] or "-"),
            a["runtime"],
        )

    console.print(table)
    console.print(f"\n[dim]{len(agents)} agent(s) running[/dim]")
    _print_parked(parked)


def _print_parked(parked: list[str]) -> None:
    """Render parked sessions and the resume hint, when any exist."""
    if not parked:
        return
    console.print(f"\n[bold yellow]{len(parked)} parked session(s):[/bold yellow]")
    for session_id in parked:
        console.print(f"  [yellow]parked[/yellow]  [cyan]{session_id}[/cyan]")
    console.print("[dim]Resume with: bernstein agents resume <id>[/dim]")


def _print_parked_unavailable(available: bool) -> None:
    """Say so when nothing can vouch for the parked state.

    "No parked sessions" and "no supervisor ever wrote here" are
    different claims, and rendering them identically is what let this
    surface reassure for its whole life (#3453).
    """
    if available:
        return
    console.print("[dim]parked state unavailable (no supervisor has written to this workspace)[/dim]")


# ---------------------------------------------------------------------------
# doctor - self-diagnostic helpers
# ---------------------------------------------------------------------------

_CheckFn = Any  # Callable[[str, bool, str, str, str], None]


@doctor_producer("INS-011")
def _doctor_check_storage(_check: _CheckFn) -> None:
    """Check storage backend connectivity (memory/postgres/redis)."""
    storage_backend = os.environ.get("BERNSTEIN_STORAGE_BACKEND", "memory")
    if storage_backend == "memory":
        _check(_STORAGE_BACKEND_LABEL, True, "memory (default, no external dependencies)", "")
        return
    if storage_backend == "postgres":
        _doctor_check_postgres(_check)
        return
    if storage_backend == "redis":
        _doctor_check_redis(_check)
        return
    _check(
        _STORAGE_BACKEND_LABEL,
        False,
        f"unknown backend: {storage_backend}",
        "Set BERNSTEIN_STORAGE_BACKEND to memory, postgres, or redis",
    )


@doctor_producer("INS-011")
def _doctor_check_postgres(_check: _CheckFn) -> None:
    """Check postgres backend connectivity."""
    db_url = os.environ.get("BERNSTEIN_DATABASE_URL")
    if not db_url:
        _check(
            _STORAGE_BACKEND_LABEL,
            False,
            "postgres: BERNSTEIN_DATABASE_URL not set",
            "export BERNSTEIN_DATABASE_URL=postgresql://user:pass@localhost/bernstein",
        )
        return
    try:
        import asyncpg  # type: ignore[import-untyped]

        async def _check_pg() -> bool:
            conn = await asyncpg.connect(db_url)  # type: ignore[reportUnknownVariableType,reportUnknownMemberType]
            await conn.close()  # type: ignore[reportUnknownMemberType]
            return True

        import asyncio

        asyncio.run(_check_pg())
        _check(_STORAGE_BACKEND_LABEL, True, f"postgres - connected ({db_url[:40]}...)", "")
    except ImportError:
        _check(
            _STORAGE_BACKEND_LABEL,
            False,
            "postgres: asyncpg not installed",
            "pip install bernstein[postgres]",
        )
    except Exception as exc:
        _check(
            _STORAGE_BACKEND_LABEL,
            False,
            f"postgres - connection failed: {exc}",
            "Check BERNSTEIN_DATABASE_URL and ensure PostgreSQL is running",
        )


@doctor_producer("INS-011")
def _doctor_check_redis(_check: _CheckFn) -> None:
    """Check redis backend connectivity."""
    db_url = os.environ.get("BERNSTEIN_DATABASE_URL")
    redis_url = os.environ.get("BERNSTEIN_REDIS_URL")
    storage_ok = True
    if not db_url:
        _check(
            "Storage backend (postgres)",
            False,
            "redis mode: BERNSTEIN_DATABASE_URL not set",
            "export BERNSTEIN_DATABASE_URL=postgresql://user:pass@localhost/bernstein",
        )
        storage_ok = False
    if not redis_url:
        _check(
            "Storage backend (redis)",
            False,
            "redis mode: BERNSTEIN_REDIS_URL not set",
            "export BERNSTEIN_REDIS_URL=redis://localhost:6379",
        )
        storage_ok = False
    if storage_ok:
        _check(_STORAGE_BACKEND_LABEL, True, "redis mode (pg + redis locking)", "")


def _try_parse_secrets_config(config_path: Path) -> Any | None:
    """Try to parse secrets config from a YAML file. Returns SecretsConfig or None."""
    if not config_path.exists():
        return None
    try:
        import yaml as _yaml

        from bernstein.core.secrets import SecretsConfig

        raw_data = _yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw_data, dict) or "secrets" not in raw_data:
            return None
        s = raw_data["secrets"]
        if not isinstance(s, dict) or "provider" not in s or "path" not in s:
            return None
        return SecretsConfig(
            provider=s["provider"],
            path=s["path"],
            ttl=s.get("ttl", 300),
            field_map=s.get("field_map", {}),
        )
    except Exception:
        return None


@doctor_producer("INS-012")
def _doctor_check_secrets(workdir: Path, _check: _CheckFn) -> None:
    """Check secrets manager configuration and connectivity."""
    from bernstein.core.secrets import check_provider_connectivity

    secrets_cfg = None
    for config_path in (workdir / ".sdd" / "config.yaml", workdir / "bernstein.yaml"):
        secrets_cfg = _try_parse_secrets_config(config_path)
        if secrets_cfg is not None:
            break

    if secrets_cfg is None:
        _check("Secrets manager", True, "not configured (using env vars)", "")
        return

    sm_ok, sm_detail = check_provider_connectivity(secrets_cfg)
    _check(
        f"Secrets: {secrets_cfg.provider}",
        sm_ok,
        sm_detail,
        f"Check {secrets_cfg.provider} connectivity and credentials" if not sm_ok else "",
    )


def _fix_port_in_use(fixed: list[str], manual_needed: list[str]) -> None:
    """Try to fix port-in-use issue."""
    try:
        from bernstein.cli.stop_cmd import soft_stop

        soft_stop(timeout=10)
        fixed.append("Killed stale server on port 8052")
    except Exception:
        manual_needed.append("Run 'bernstein stop' to free port 8052")


def _fix_sdd_missing(workdir: Path, fixed: list[str], manual_needed: list[str]) -> None:
    """Try to create missing .sdd workspace."""
    try:
        from bernstein.core.server_launch import ensure_sdd

        ensure_sdd(workdir)
        fixed.append("Created .sdd workspace")
    except Exception:
        manual_needed.append("Run 'bernstein init' to create .sdd workspace")


def _fix_stale_pids(stale_pid_paths: list[Path], fixed: list[str]) -> None:
    """Clean up stale PID files."""
    count = sum(1 for p in stale_pid_paths if _try_unlink(p))
    if count > 0:
        fixed.append(f"Cleaned {count} stale PID file(s)")


def _try_unlink(path: Path) -> bool:
    """Try to unlink a file, return True on success."""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


_MANUAL_FIXES: dict[str, str] = {
    "codex_login": "Run 'codex login' to authenticate Codex CLI",
    "gemini_auth": "Run 'gemini' to authenticate Gemini CLI (prompts on first run)",
}


def _doctor_auto_fix(
    checks: list[dict[str, Any]],
    stale_pid_paths: list[Path],
    workdir: Path,
    fixed: list[str],
    manual_needed: list[str],
) -> None:
    """Attempt to auto-fix issues detected by doctor checks."""
    failed = [c for c in checks if not c["ok"] and c.get("fix_id")]
    for c in failed:
        fix_id = c["fix_id"]
        if fix_id == "port_in_use":
            _fix_port_in_use(fixed, manual_needed)
        elif fix_id == "sdd_missing":
            _fix_sdd_missing(workdir, fixed, manual_needed)
        elif fix_id == "stale_pids":
            _fix_stale_pids(stale_pid_paths, fixed)
        elif fix_id in _MANUAL_FIXES:
            manual_needed.append(_MANUAL_FIXES[fix_id])


# ---------------------------------------------------------------------------
# doctor - self-diagnostic
# ---------------------------------------------------------------------------


def _add_check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str, fix: str = "", fix_id: str = "") -> None:
    """Append a diagnostic check result."""
    checks.append({"name": name, "ok": ok, "detail": detail, "fix": fix, "fix_id": fix_id})


def _append_leaked_lane_check(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Preserve evidence errors and structured leak findings in normal doctor."""
    from bernstein.cli.commands.doctor_cmd import check_leaked_lanes

    result = check_leaked_lanes(workdir)
    _add_check(
        checks,
        result["name"],
        result["status"] != "FAIL",
        ("WARNING: " if result["status"] == "WARN" else "") + result["detail"],
        result["fix"],
    )
    checks[-1]["leaked_lanes"] = result["findings"]


@doctor_producer("INS-018")
def _doctor_check_eval_gate_power(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Advisory: flag statistical eval gate decisions taken below the minimum n (#2520).

    Non-blocking. A verdict receipt records whether the minimum n per arm was
    met; any stored receipt decided below that floor is surfaced so an operator
    knows a promotion may have stood on too few tasks to survive a re-run.
    """
    from bernstein.cli.commands.doctor_cmd import check_eval_gate_min_n_advisory

    advisory = check_eval_gate_min_n_advisory(workdir)
    detail = advisory["detail"]
    fix = advisory.get("fix", "")
    # Advisory only: never fail the run, but keep the underpowered note visible.
    _add_check(checks, advisory["name"], True, detail, fix)


@doctor_producer("INS-020")
def _doctor_check_audit_anchoring(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Surface whether the audit history is anchored outside this machine (#5036).

    A never-anchored install is a WARN row that still passes the run - anchoring
    is optional and an air-gapped install cannot do it at all. A contradicted or
    unreadable anchor fails: something signed outside this machine disagrees
    with the local history, which no local decision can settle.
    """
    from bernstein.cli.commands.doctor_cmd import check_audit_anchoring

    row = check_audit_anchoring(workdir)
    status = row["status"]
    detail = f"WARNING: {row['detail']}" if status == "WARN" else row["detail"]
    _add_check(checks, row["name"], status != "FAIL", detail, row["fix"])


@doctor_producer("INS-019")
def _doctor_check_otel_export(checks: list[dict[str, Any]]) -> None:
    """Surface the live OTLP export advisory (#2526, Phase 4).

    Advisory only: with ``BERNSTEIN_OTEL_ENDPOINT`` set but the optional
    ``opentelemetry-exporter-otlp-proto-grpc`` extra missing, every
    journal-anchored span is silently dropped on the wire path. This warns the
    operator without failing the doctor run (the ci-tools/last-green pattern:
    WARN rows stay ``ok`` and prefix the detail).
    """
    from bernstein.cli.commands.doctor_cmd import check_otel_export_advisory

    row = check_otel_export_advisory()
    warn = row["status"] == "WARN"
    _add_check(
        checks,
        row["name"],
        True,
        f"WARNING: {row['detail']}" if warn else row["detail"],
        row["fix"],
    )


@doctor_producer("INS-001")
def _doctor_check_python(checks: list[dict[str, Any]]) -> None:
    """Check Python version."""
    major, minor = sys.version_info.major, sys.version_info.minor
    py_ok = (major, minor) >= (3, 12)
    _add_check(
        checks,
        "Python version",
        py_ok,
        f"Python {major}.{minor} (need 3.12+)",
        "Install Python 3.12 or newer" if not py_ok else "",
    )


@doctor_producer("INS-002")
def _doctor_check_adapters(checks: list[dict[str, Any]], *, env: Mapping[str, str] | None = None) -> None:
    """Check CLI adapters in PATH."""
    import shutil

    has_path = env is not None and "PATH" in env
    path_val = env["PATH"] if env is not None and has_path else None
    for adapter_name in ("claude", "codex", "gemini"):
        if has_path:
            found = shutil.which(adapter_name, path=path_val) is not None
        else:
            found = shutil.which(adapter_name) is not None
        _add_check(
            checks,
            f"Adapter: {adapter_name}",
            found,
            "found in PATH" if found else "not in PATH",
            f"Install {adapter_name} CLI - see docs" if not found else "",
        )


@doctor_producer("INS-003")
def _doctor_check_last_green(checks: list[dict[str, Any]], *, env: Mapping[str, str] | None = None) -> None:
    """Surface adapter last-green advisories from the canary projection.

    Rows come from the packaged last-green projection regenerated by the
    nightly adapter conformance canary (see
    docs/adapters/conformance-canary.md). Advisory only: an installed
    version ahead of last-green is surfaced as a WARNING detail (the
    ci-tools pattern) and never fails the doctor run.
    """
    from bernstein.cli.commands.doctor_cmd import check_canary_last_green

    for row in check_canary_last_green(env=env):
        warn = row["status"] == "WARN"
        _add_check(
            checks,
            row["name"],
            True,
            f"WARNING: {row['detail']}" if warn else row["detail"],
            row["fix"],
        )


@doctor_producer("INS-004")
def _doctor_check_version_posture(
    checks: list[dict[str, Any]],
    workdir: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Seal the adapter version posture into a chain-anchored receipt (#2515).

    The advisory rows above are advisory-only console text. This turns the
    version posture into a signed, content-addressed receipt mirrored into the
    HMAC audit chain, so "only floor-satisfying binaries were spawnable in this
    environment during window X" is provable offline from a contiguous chain
    slice. The row surfaced here is a projection of that sealed receipt (its
    content hash and a compact verdict tally); it never fails the doctor run.
    """
    from bernstein.cli.commands.doctor_cmd import emit_version_posture_receipt

    try:
        sealed = emit_version_posture_receipt(workdir, env=env, anchor=False)
    except Exception:  # posture is advisory: never break the doctor run
        return None
    entries = sealed["entries"]
    if not entries:
        return None  # no tracked adapter installed: nothing to attest
    below = sum(1 for e in entries if e["verdict"] == "below_floor")
    unknown = sum(1 for e in entries if e["verdict"] == "unknown_version")
    anchored = "chain-anchored" if sealed["anchored"] else "unanchored (read-only)"
    detail = (
        f"{len(entries)} tracked adapter(s), {below} below floor, {unknown} unknown; "
        f"receipt sha256:{sealed['receipt_sha256'][:12]} ({anchored})"
    )
    _add_check(
        checks,
        "Adapter version posture",
        below == 0,
        detail,
        "Upgrade below-floor adapters; the receipt records the posture regardless" if below else "",
    )
    return {"entries": entries, "anchored": sealed["anchored"]}


@doctor_producer("INS-005")
def _doctor_check_auth(checks: list[dict[str, Any]], *, env: Mapping[str, str] | None = None) -> None:
    """Check adapter authentication."""
    from bernstein.core.preflight import (
        _claude_has_oauth_session,  # type: ignore[reportPrivateUsage]
        _codex_has_auth,  # type: ignore[reportPrivateUsage]
        gemini_has_auth,  # type: ignore[reportPrivateUsage]
    )

    source_env = env if env is not None else os.environ

    # Claude
    claude_has_key = bool(source_env.get("ANTHROPIC_API_KEY"))
    claude_authed = claude_has_key
    claude_detail = "ANTHROPIC_API_KEY set" if claude_has_key else "ANTHROPIC_API_KEY not set"
    if not claude_has_key:
        if _claude_has_oauth_session(env=env):
            claude_detail = "OAuth active"
            claude_authed = True
        else:
            claude_detail = _NOT_AUTHENTICATED_MSG
    _add_check(
        checks,
        "Auth: claude",
        claude_authed,
        claude_detail,
        "export ANTHROPIC_API_KEY=key or: claude auth login" if not claude_authed else "",
    )

    # Codex
    codex_authed, codex_method = _codex_has_auth(env=env)
    _add_check(
        checks,
        "Auth: codex",
        codex_authed,
        codex_method if codex_authed else _NOT_AUTHENTICATED_MSG,
        "export OPENAI_API_KEY=key or: codex login" if not codex_authed else "",
        fix_id="codex_login" if not codex_authed else "",
    )

    # Gemini
    gemini_authed, gemini_method = gemini_has_auth(env=env)
    _add_check(
        checks,
        "Auth: gemini",
        gemini_authed,
        gemini_method if gemini_authed else _NOT_AUTHENTICATED_MSG,
        (
            "export GEMINI_API_KEY=key (or GOOGLE_API_KEY), run 'gemini' to sign in, "
            "or: gcloud auth application-default login"
        )
        if not gemini_authed
        else "",
        fix_id="gemini_auth" if not gemini_authed else "",
    )


@doctor_producer("INS-006")
def _doctor_check_port(checks: list[dict[str, Any]], port: int = 8052) -> None:
    """Check if the task server port is available."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            result = s.connect_ex(("127.0.0.1", port))
            port_in_use = result == 0
    except Exception:
        port_in_use = False
    _add_check(
        checks,
        f"Port {port}",
        not port_in_use,
        "in use: server may already be running" if port_in_use else "available",
        "Run 'bernstein stop' to free the port" if port_in_use else "",
        fix_id="port_in_use" if port_in_use else "",
    )


@doctor_producer("INS-007")
def _doctor_check_workspace(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Check .sdd/ directory structure."""
    required_dirs = [".sdd", ".sdd/backlog", ".sdd/runtime"]
    sdd_ok = all((workdir / d).exists() for d in required_dirs)
    _add_check(
        checks,
        ".sdd workspace",
        sdd_ok,
        "present" if sdd_ok else "missing or incomplete",
        "Run 'bernstein init' to initialise" if not sdd_ok else "",
        fix_id="sdd_missing" if not sdd_ok else "",
    )


@doctor_producer("INS-008")
def _doctor_check_stale_pids(
    checks: list[dict[str, Any]], workdir: Path, *, stale_pid_paths: list[Path] | None = None
) -> None:
    """Check for stale PID files, retaining paths for the optional repair."""
    stale_pids: list[str] = []
    if stale_pid_paths is None:
        stale_pid_paths = []
    for pid_name in ("server.pid", "spawner.pid", "watchdog.pid"):
        pid_path = workdir / ".sdd" / "runtime" / pid_name
        if not pid_path.exists():
            continue
        try:
            pid_val = int(pid_path.read_text().strip())
            from bernstein.core.platform_compat import process_alive

            if not process_alive(pid_val):
                stale_pids.append(pid_name)
                stale_pid_paths.append(pid_path)
        except ValueError:
            stale_pids.append(pid_name)
            stale_pid_paths.append(pid_path)
    _add_check(
        checks,
        "Stale PID files",
        len(stale_pids) == 0,
        f"found: {', '.join(stale_pids)}" if stale_pids else "none",
        "Run 'bernstein stop' to clean up" if stale_pids else "",
        fix_id="stale_pids" if stale_pids else "",
    )


@doctor_producer("INS-009")
def _doctor_check_guardrails(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Check guardrail stats."""
    from bernstein.core.guardrails import get_guardrail_stats

    guardrail_stats = get_guardrail_stats(workdir)
    g_total = guardrail_stats["total"]
    g_blocked = guardrail_stats["blocked"]
    g_flagged = guardrail_stats["flagged"]
    g_detail = (
        f"{g_total} checked, {g_blocked} blocked, {g_flagged} flagged" if g_total > 0 else "no events recorded yet"
    )
    _add_check(checks, "Guardrails", True, g_detail)


@doctor_producer("INS-010")
def _doctor_check_ci_tools(checks: list[dict[str, Any]], workdir: Path | None = None) -> None:
    """Check CI tool dependencies (ruff, pytest, pyright) for Python repos."""
    from bernstein.core.ci_fix import check_test_dependencies, has_python_project_markers

    root = workdir if workdir is not None else Path.cwd()
    if not has_python_project_markers(root):
        _add_check(checks, "CI tools", True, "skipped (not a Python project)", "")
        return

    for dep in check_test_dependencies():
        _add_check(checks, f"CI tool: {dep['name']}", dep["ok"] == "True", dep["detail"], dep["fix"])


@doctor_producer("INS-014")
def _doctor_check_context_and_plugins(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Check context files, MCP servers, permissions, installations, and plugins."""
    from bernstein.tui.context_files_doctor import check_context_files, check_mcp_servers, check_permission_rules

    for w in check_context_files(workdir):
        _add_check(checks, w.name, w.ok, w.detail, w.fix)
    for w in check_mcp_servers(workdir):
        _add_check(checks, w.name, w.ok, w.detail, w.fix)
    for w in check_permission_rules(workdir):
        _add_check(checks, w.name, w.ok, w.detail, w.fix)

    from bernstein.cli.install_check import check_installations

    for iw in check_installations():
        _add_check(checks, iw.name, iw.ok, iw.detail, iw.fix)

    from bernstein.plugins.plugin_errors import get_plugin_errors

    plugin_errors = get_plugin_errors().get_errors()
    if plugin_errors:
        for pe in plugin_errors:
            _add_check(
                checks,
                f"Plugin: {pe.plugin_name}",
                False,
                f"[{pe.phase}] {pe.message}",
                f"Check plugin {pe.plugin_name} configuration",
            )
    else:
        _add_check(checks, "Plugin loading", True, "no errors")


@doctor_producer("INS-015")
def _doctor_check_commit_attribution(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Check git commit attribution stats."""
    import shutil
    import subprocess

    from bernstein.cli.commit_stats import collect_commit_stats

    commit_result = collect_commit_stats(repo_dir=str(workdir))
    if commit_result.error:
        if shutil.which("git") is not None:
            try:
                inside = subprocess.run(
                    ["git", "-C", str(workdir), "rev-parse", "--is-inside-work-tree"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if inside.returncode != 0:
                    _add_check(checks, _COMMIT_ATTRIBUTION_LABEL, True, "skipped (not a git repository)")
                    return
                head = subprocess.run(
                    ["git", "-C", str(workdir), "rev-parse", "--verify", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if head.returncode != 0:
                    _add_check(checks, _COMMIT_ATTRIBUTION_LABEL, True, "no commits in repository yet")
                    return
            except (OSError, subprocess.SubprocessError):
                pass
        _add_check(
            checks,
            _COMMIT_ATTRIBUTION_LABEL,
            False,
            f"git log error: {commit_result.error}",
            "Ensure this is a git repository with git installed",
        )
    elif not commit_result.roles:
        _add_check(checks, _COMMIT_ATTRIBUTION_LABEL, True, "no commits found in this repository")
    else:
        role_parts = ", ".join(
            f"{role}: {rs.commits} commits, +{rs.lines_added}/-{rs.lines_deleted}"
            for role, rs in commit_result.roles.items()
        )
        _add_check(checks, _COMMIT_ATTRIBUTION_LABEL, True, f"{commit_result.total_commits} commits: {role_parts}")


@doctor_producer("INS-017")
def _doctor_check_schedule_supervisor(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Surface schedule supervisor liveness, last fire, and next fire.

    Issue #1798. The doctor entry is informational: a missing supervisor
    is reported, but we do not fail the overall doctor exit on the basis
    of an idle schedule subsystem.
    """
    sdd_dir = workdir / ".sdd"
    if not sdd_dir.exists():
        return
    if not (sdd_dir / "runtime" / "schedules").is_dir():
        _add_check(checks, "Schedule supervisor", True, "no schedules registered")
        return
    try:
        from bernstein.core.orchestration.schedule_supervisor import ScheduleSupervisor
        from bernstein.core.planning.schedule_store import ScheduleStore

        store = ScheduleStore(sdd_dir, create=False)
        supervisor = ScheduleSupervisor(store, lambda _e: None, None, create_dirs=False)
        status = supervisor.status()
    except Exception as exc:
        _add_check(
            checks,
            "Schedule supervisor",
            False,
            f"unavailable: {exc}",
            "Check src/bernstein/core/orchestration/schedule_supervisor.py imports",
        )
        return

    if status.schedules_total == 0:
        _add_check(checks, "Schedule supervisor", True, "no schedules registered")
        return

    import time as _time

    parts = [f"{status.schedules_total} schedule(s)"]
    if status.last_fire_at:
        parts.append("last fire " + _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(status.last_fire_at)))
    else:
        parts.append("last fire (none)")
    if status.next_fire_at:
        parts.append("next fire " + _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(status.next_fire_at)))
    _add_check(checks, "Schedule supervisor", True, "; ".join(parts))


@doctor_producer("INS-016")
def _doctor_check_compliance(checks: list[dict[str, Any]], workdir: Path) -> None:
    """Check compliance mode prerequisites."""
    from bernstein.core.compliance import compliance_prerequisite_summary

    summary = compliance_prerequisite_summary(workdir)
    if summary is not None:
        name, ok, detail, fix = summary
        _add_check(checks, name, ok, detail, fix)


@doctor_producer("INS-013")
def _doctor_check_readiness(checks: list[dict[str, Any]]) -> None:
    """Project the existing Python, adapter and auth observations into readiness."""
    prerequisites = checks
    if not any(row["name"] == "Python version" for row in prerequisites):
        prerequisites = []
        _doctor_check_python(prerequisites)
        _doctor_check_adapters(prerequisites)
        _doctor_check_auth(prerequisites)
    py_ok = any(row["name"] == "Python version" and row["ok"] for row in prerequisites)
    any_adapter = any(row["name"].startswith("Adapter: ") and row["ok"] for row in prerequisites)
    any_key = any(row["name"].startswith("Auth: ") and row["ok"] for row in prerequisites)
    any_adapter_key = any_adapter and any_key
    _add_check(
        checks,
        "Ready to run",
        py_ok and any_adapter_key,
        "yes" if (py_ok and any_adapter_key) else "missing adapter or API key",
        "Install an adapter (claude/codex/gemini) and set its API key" if not any_adapter_key else "",
    )


def _doctor_print_fix_summary(auto_fix: bool, fixed: list[str], manual_needed: list[str]) -> None:
    """Print auto-fix results if applicable."""
    if not auto_fix or not (fixed or manual_needed):
        return
    console.print()
    if fixed:
        console.print("[bold green]Fixed:[/bold green]")
        for msg in fixed:
            console.print(f"  [green]\u2713[/green] {msg}")
    if manual_needed:
        console.print("[bold yellow]Manual action needed:[/bold yellow]")
        for msg in manual_needed:
            console.print(f"  [yellow]\u2192[/yellow] {msg}")


def _doctor_render_table(
    checks: list[dict[str, Any]],
    auto_fix: bool,
    fixed: list[str],
    manual_needed: list[str],
) -> None:
    """Render the doctor results as a Rich table."""
    from rich.table import Table

    table = Table(title="Bernstein Doctor", header_style="bold cyan", show_lines=False)
    table.add_column("Check", min_width=22)
    table.add_column("Status", min_width=8)
    table.add_column("Detail", min_width=35)
    table.add_column("Fix")

    for c in checks:
        status_label = "[green]PASS[/green]" if c["ok"] else "[red]FAIL[/red]"
        table.add_row(c["name"], status_label, c["detail"], f"[dim]{c['fix']}[/dim]" if c["fix"] else "")

    console.print(table)
    _doctor_print_fix_summary(auto_fix, fixed, manual_needed)

    failed_count = sum(1 for c in checks if not c["ok"])
    if failed_count:
        console.print(f"\n[red]{failed_count} issue(s) found.[/red]")
        if not auto_fix:
            console.print("[dim]Run 'bernstein doctor --fix' to attempt auto-repair.[/dim]")
        raise SystemExit(1)

    console.print("\n[green]All checks passed.[/green]")


@click.command("doctor")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output raw JSON.")
@click.option("--fix", "auto_fix", is_flag=True, default=False, help="Attempt to auto-fix issues.")
@click.option(
    "--unattended",
    is_flag=True,
    default=False,
    help="Run probes through the spawner environment (unattended parity).",
)
def doctor(as_json: bool, auto_fix: bool, unattended: bool = False) -> None:
    """Run self-diagnostics: check Python, adapters, API keys, port, and workspace.

    \b
      bernstein doctor          # print diagnostic report
      bernstein doctor --json   # machine-readable output
      bernstein doctor --fix    # attempt to auto-fix issues
      bernstein doctor --unattended # probe through spawner environment
    """
    checks: list[dict[str, Any]] = []
    fixed: list[str] = []
    manual_needed: list[str] = []
    workdir = Path.cwd()

    if unattended:
        from bernstein.core.agents.spawner import build_spawner_env

        spawner_env: Mapping[str, str] | None = build_spawner_env()
    else:
        spawner_env = None

    findings = [_doctor_check_python(checks)]
    if spawner_env is not None:
        findings.append(_doctor_check_adapters(checks, env=spawner_env))
        findings.append(_doctor_check_last_green(checks, env=spawner_env))
        findings.append(_doctor_check_version_posture(checks, workdir, env=spawner_env))
        findings.append(_doctor_check_auth(checks, env=spawner_env))
    else:
        findings.append(_doctor_check_adapters(checks))
        findings.append(_doctor_check_last_green(checks))
        findings.append(_doctor_check_version_posture(checks, workdir))
        findings.append(_doctor_check_auth(checks))
    findings.append(_doctor_check_port(checks))
    findings.append(_doctor_check_workspace(checks, workdir))
    stale_pid_paths: list[Path] = []
    findings.append(_doctor_check_stale_pids(checks, workdir, stale_pid_paths=stale_pid_paths))
    findings.append(_doctor_check_guardrails(checks, workdir))
    findings.append(_doctor_check_ci_tools(checks, workdir))

    def _check_fn(name: str, ok: bool, detail: str, fix: str = "", fix_id: str = "") -> None:
        _add_check(checks, name, ok, detail, fix, fix_id)

    findings.append(_doctor_check_storage(_check_fn))
    findings.append(_doctor_check_secrets(workdir, _check_fn))
    findings.append(_doctor_check_readiness(checks))

    findings.append(_doctor_check_context_and_plugins(checks, workdir))
    from bernstein.core.security.declaration_quarantine import quarantine_summary

    _add_check(checks, *quarantine_summary(workdir))
    findings.append(_doctor_check_commit_attribution(checks, workdir))
    findings.append(_doctor_check_compliance(checks, workdir))
    findings.append(_doctor_check_schedule_supervisor(checks, workdir))
    findings.append(_doctor_check_eval_gate_power(checks, workdir))
    findings.append(_doctor_check_otel_export(checks))
    findings.append(_doctor_check_audit_anchoring(checks, workdir))

    _append_leaked_lane_check(checks, workdir)

    if auto_fix:
        _doctor_auto_fix(checks, stale_pid_paths, workdir, fixed, manual_needed)

    from bernstein.cli.first_run_readiness import operator_installation_checks, project_handoff

    checks = operator_installation_checks(checks, env=spawner_env)
    setup = project_handoff(workdir, worker_env=spawner_env)
    if as_json or is_json():
        result_dict: dict[str, Any] = {"checks": checks, "findings": [finding.to_dict() for finding in findings]}
        result_dict["project_setup"] = {
            "version": 1,
            "ready": not setup.actions,
            "branch": setup.checkout.branch,
            "worker": setup.worker,
            "planner": setup.planner,
            "next_steps": list(setup.actions),
        }
        # Surface the execution surface so machine-readable consumers can
        # branch on it (e.g. tooling that ignores brew-adapter failures
        # inside a fresh container).
        result_dict["runtime"] = _detect_runtime_environment()
        if auto_fix:
            result_dict["fixed"] = fixed
            result_dict["manual_needed"] = manual_needed
        print_json(result_dict)
        failed_checks = [c for c in checks if not c["ok"]]
        if failed_checks:
            raise SystemExit(1)
        return

    setup.render(console)
    _doctor_render_table(checks, auto_fix, fixed, manual_needed)


def _detect_runtime_environment() -> str:
    """Return a short identifier for the execution surface.

    Recognised values:
      - ``codespace``: GitHub Codespaces (``CODESPACES=true``) or any
        remote-container surface that opts in via
        ``BERNSTEIN_REMOTE_QUICKSTART=1``.
      - ``local``: everything else.
    """
    if os.environ.get("CODESPACES", "").lower() == "true":
        return "codespace"
    if os.environ.get("BERNSTEIN_REMOTE_QUICKSTART", "") == "1":
        return "codespace"
    return "local"


# ---------------------------------------------------------------------------
# report commits - agent attribution report
# ---------------------------------------------------------------------------


@click.command("commit-stats")
@click.option("--since", default=None, help="Date range start (e.g. 2025-01-01).")
@click.option("--until", default=None, help="Date range end (e.g. 2025-12-31).")
@click.option("--repo-dir", default=".", help="Path to the git repository.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def commit_stats_cmd(since: str | None, until: str | None, repo_dir: str, as_json: bool) -> None:
    """Show commit attribution by agent role.

    \b
      bernstein report commits                    # all-time stats
      bernstein report commits --since 2025-01-01 # since a date
      bernstein report commits --json             # machine-readable output
    """
    from bernstein.cli.commit_stats import collect_commit_stats, render_commit_stats

    result = collect_commit_stats(repo_dir=repo_dir, since=since, until=until)
    if result.error:
        if as_json or is_json():
            print_json(result.to_dict())
        else:
            console.print(f"[red]Error: {result.error}[/red]")
        raise SystemExit(1)

    if as_json or is_json():
        print_json(result.to_dict())
    else:
        render_commit_stats(result)
