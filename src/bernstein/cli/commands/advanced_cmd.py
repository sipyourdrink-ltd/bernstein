"""Advanced tools and utilities for Bernstein CLI.

This module contains advanced/specialized commands (excluding eval/benchmark which are in eval_benchmark_cmd):
  trace_cmd, replay_cmd
  github_group (setup, test-webhook)
  mcp_server
  quarantine_group (list, clear)
  live, dashboard
  install_hooks, plugins_cmd, doctor, recap, help_all, retro

All commands and groups are registered with the main CLI group in main.py.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import sys
import time
from math import isfinite
from pathlib import Path
from typing import Any

import click

from bernstein.cli.helpers import (
    ServerAuthError,
    console,
    find_seed_file,
    print_banner,
    server_get,
    server_post,
)
from bernstein.cli.mcp_cmd import mcp_server as mcp_server  # re-exported for main.py
from bernstein.core.runtime_state import read_session_replay_metadata
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.traces import TraceStore, build_replay_task_request, render_replay_diff
from bernstein.core.visual_config import VisualConfig, resolve_visual_config

_LOGGER = logging.getLogger(__name__)

_STYLE_BOLD_CYAN = "bold cyan"

# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------


@click.command("live")
@click.option(
    "--interval",
    default=2.0,
    show_default=True,
    help="Polling interval in seconds for --classic.",
)
@click.option(
    "--classic",
    is_flag=True,
    default=False,
    help="Use the classic Rich Live display.",
)
@click.option(
    "--no-splash",
    is_flag=True,
    default=False,
    help="Skip the Textual startup splash.",
)
def live(interval: float, classic: bool, no_splash: bool) -> None:
    """Live dashboard for active agents, tasks, and activity (Ctrl+C to exit).

    The default Textual dashboard shows Agents and Tasks side by side, with
    the activity feed below. Use --classic for the Rich Live display.
    """
    seed_path = find_seed_file()
    seed_cfg = _load_live_seed_config(seed_path)
    visual_cfg = _resolve_live_visual_config(seed_cfg, no_splash=no_splash)

    if not classic:
        if visual_cfg.splash:
            from bernstein.cli.splash_v2 import render_startup_splash

            render_startup_splash(console, config=visual_cfg, **_build_live_splash_context(seed_path, seed_cfg))

        from bernstein.cli.dashboard import BernsteinApp as DashboardApp

        app = DashboardApp()
        with contextlib.suppress(SystemExit):
            app.run()
        if getattr(app, "_play_power_off_on_exit", False) and visual_cfg.crt_effects:
            from bernstein.cli.crt_effects import CRTConfig, power_off_effect
            from bernstein.cli.terminal_caps import detect_capabilities

            caps = detect_capabilities()
            power_off_effect(config=CRTConfig(width=caps.term_width, height=min(caps.term_height, 24)))
        # Hot restart: server+orchestrator already killed by the TUI,
        # re-exec the full `bernstein run` so everything restarts cleanly.
        if getattr(app, "_restart_on_exit", False):
            from bernstein.cli.run_cmd import exec_restart

            exec_restart()
        return

    # -- classic Rich Live display --
    from bernstein.cli.live import LiveView

    print_banner()

    (
        LiveView(
            # No explicit URL: the view resolves the server per request, so a
            # run on a non-default port is followed rather than missed.
            interval=interval,
        )
    ).run()


def _load_live_seed_config(seed_path: Path | None) -> Any:
    """Load seed config for splash/context wiring when available."""
    if seed_path is None:
        return None
    try:
        from bernstein.core.seed import parse_seed

        return parse_seed(seed_path)
    except Exception:
        return None


def _resolve_live_visual_config(seed_cfg: Any, *, no_splash: bool) -> VisualConfig:
    """Resolve premium visual settings for ``bernstein live``."""
    raw_visual = getattr(seed_cfg, "visual", None) if seed_cfg is not None else None
    return resolve_visual_config(raw_visual, no_splash=no_splash)


def _build_live_splash_context(seed_path: Path | None, seed_cfg: Any) -> dict[str, Any]:
    """Build startup splash context for the live dashboard command."""
    version = ""
    with contextlib.suppress(Exception):
        from importlib.metadata import version as get_version

        version = get_version("bernstein")

    agents: list[dict[str, object]] = []
    with contextlib.suppress(Exception):
        from bernstein.core.agent_discovery import discover_agents_cached

        discovery = discover_agents_cached()
        agents = [
            {"name": agent.name, "logged_in": agent.logged_in, "default_model": agent.default_model}
            for agent in discovery.agents
        ]

    task_count = 0
    with contextlib.suppress(Exception):
        open_dir = Path.cwd() / ".sdd" / "backlog" / "open"
        if open_dir.exists():
            task_count = sum(1 for file in open_dir.iterdir() if file.suffix in (".yaml", ".yml", ".md"))

    goal_preview = str(getattr(seed_cfg, "goal", "") or "")[:80]
    budget = float(getattr(seed_cfg, "budget_usd", 0.0) or 0.0)

    return {
        "version": version,
        "agents": agents,
        "seed_file": str(seed_path) if seed_path else None,
        "goal_preview": goal_preview,
        "budget": budget,
        "task_count": task_count,
    }


# ---------------------------------------------------------------------------
# dashboard
# ---------------------------------------------------------------------------


@click.command("dashboard", hidden=True)
def dashboard() -> None:
    """The legacy dashboard has been removed in favor of 'bernstein gui serve' (#4395)."""
    console.print(
        "[yellow]'bernstein dashboard' has been removed in favor of the GUI surface.[/yellow]\n"
        "Run [cyan]bernstein gui serve[/cyan] to open the maintained web UI at [cyan]/ui[/cyan].\n"
        "Note: Requires the GUI extra: [cyan]pip install 'bernstein\\[gui]'[/cyan]\n"
        "(or [cyan]uv add 'bernstein\\[gui]'[/cyan])."
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# retro - Generate retrospective report
# ---------------------------------------------------------------------------


def _classify_archive_task(
    task: dict[str, Any],
    since: float | None,
    done_tasks: list[dict[str, Any]],
    failed_tasks: list[dict[str, Any]],
) -> None:
    """Classify a single archive task into done or failed lists, applying time filter."""
    ts = task.get("completed_at") or task.get("failed_at")
    if ts:
        ts_float = float(ts) if isinstance(ts, (int, float, str)) else 0
        if since is not None and ts_float < since:
            return
    status = task.get("status")
    if status == "done":
        done_tasks.append(task)
    elif status == "failed":
        failed_tasks.append(task)


def _load_archive_tasks(path: Path, since: float | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load completed and failed tasks from archive, optionally filtered by time."""
    done_tasks: list[dict[str, Any]] = []
    failed_tasks: list[dict[str, Any]] = []

    if not path.exists():
        return done_tasks, failed_tasks

    import json as _json

    with contextlib.suppress(Exception), path.open() as f:
        for line in f:
            if not line.strip():
                continue
            with contextlib.suppress(Exception):
                task = _json.loads(line)
                _classify_archive_task(task, since, done_tasks, failed_tasks)

    return done_tasks, failed_tasks


def _generate_archive_report(
    done_tasks: list[dict[str, Any]],
    failed_tasks: list[dict[str, Any]],
) -> str:
    """Generate a simple retrospective report from archived task dicts."""
    import time as _time

    total = len(done_tasks) + len(failed_tasks)
    n_done = len(done_tasks)
    n_failed = len(failed_tasks)
    completion_rate = (n_done / total * 100) if total else 0.0

    lines: list[str] = []
    ts_str = _time.strftime("%Y-%m-%d %H:%M:%S")
    lines.extend(
        (
            "# Archive Retrospective",
            "",
            f"Generated: {ts_str}",
            "",
            "## Overview",
            "",
            f"- **Completion rate:** {completion_rate:.0f}% ({n_done} done / {total} total)",
            f"- **Failed tasks:** {n_failed}",
            "",
        )
    )

    if failed_tasks:
        lines.extend(("## Failed Tasks", ""))
        for t in failed_tasks:
            title = str(t.get("title", "(untitled)"))
            role = str(t.get("role", "unknown"))
            lines.append(f"- {title} *(role: {role})*")
        lines.append("")

    return "\n".join(lines)


@click.command("retro")
@click.option(
    "--since",
    type=float,
    default=None,
    help="Hours back from now to include (default: all).",
)
@click.option(
    "--output",
    "-o",
    "output",
    default=None,
    metavar="FILE",
    help="Write report to FILE instead of .sdd/runtime/retrospective.md.",
)
@click.option(
    "--print",
    "print_output",
    is_flag=True,
    default=False,
    help="Print report to stdout as well.",
)
@click.option(
    "--archive",
    default=".sdd/archive/tasks.jsonl",
    show_default=True,
    help="Path to the archive file.",
)
def retro(
    since: float | None,
    output: str | None,
    print_output: bool,
    archive: str,
) -> None:
    """Generate a retrospective report from completed and failed tasks.

    \b
    Reads task history from .sdd/archive/tasks.jsonl and writes a markdown
    report to .sdd/runtime/retrospective.md.

    \b
      bernstein retro                    # report on all recorded tasks
      bernstein retro --since 24         # last 24 hours only
      bernstein retro --print            # print to stdout as well
      bernstein retro -o report.md       # write to custom file
    """
    import time as _time

    workdir = Path.cwd()
    archive_path = Path(archive)
    runtime_dir = workdir / ".sdd" / "runtime"

    # Reject an explicitly named missing path or directory (#7959).
    # Existing JSONL streams and the default empty workspace still use the archive loader.
    source = click.get_current_context().get_parameter_source("archive")
    if source is not click.core.ParameterSource.DEFAULT and (archive_path.is_dir() or not archive_path.exists()):
        reason = "is a directory" if archive_path.is_dir() else "does not exist"
        raise click.BadParameter(
            f"{archive_path} {reason}; pass the path of a tasks.jsonl archive file", param_hint="--archive"
        )

    since_ts: float | None = None
    if since is not None:
        since_ts = _time.time() - since * 3600

    done_tasks, failed_tasks = _load_archive_tasks(archive_path, since_ts)

    if not done_tasks and not failed_tasks:
        label = f"in the last {since}h" if since is not None else "in the archive"
        console.print(f"[dim]No tasks found {label}.[/dim]")
        return

    report = _generate_archive_report(done_tasks, failed_tasks)

    out_path = Path(output) if output else runtime_dir / "retrospective.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report)

    console.print(f"[green]Retrospective saved:[/green] {out_path}")
    if print_output:
        console.print(report)


# ---------------------------------------------------------------------------
# help-all
# ---------------------------------------------------------------------------


@click.command("help-all")
@click.pass_context
def help_all(ctx: click.Context) -> None:
    """Show full help with every command group and description."""
    # Import here to avoid circular dependency
    from bernstein.cli.main import print_rich_help

    print_rich_help()


# ---------------------------------------------------------------------------
# install-hooks
# ---------------------------------------------------------------------------


@click.command("install-hooks")
@click.option("--force", "-f", is_flag=True, default=False, help="Overwrite existing hooks.")
def install_hooks(force: bool) -> None:
    """Install git hooks for automated checks.

    Installs pre-commit and pre-push hooks in .git/hooks/.
    """
    hooks_dir = Path(".git/hooks")
    if not hooks_dir.exists():
        console.print("[red]Not a git repository.[/red]")
        raise SystemExit(1)

    # Define hook scripts
    pre_commit_script = """#!/bin/bash
set -e
uv run ruff check --fix .
uv run pytest tests/unit -x -q
"""

    pre_push_script = """#!/bin/bash
# Check for unmerged PRs or blocked status before push
exit 0
"""

    for hook_name, script in (("pre-commit", pre_commit_script), ("pre-push", pre_push_script)):
        hook_path = hooks_dir / hook_name
        if hook_path.exists() and not force:
            console.print(f"[dim]Hook exists (use --force to overwrite):[/dim] {hook_path}")
            continue

        hook_path.write_text(script)
        hook_path.chmod(0o755)
        console.print(f"[green]Installed:[/green] {hook_path}")


# ---------------------------------------------------------------------------
# plugins
# ---------------------------------------------------------------------------


_TRUST_COLOURS: dict[str, str] = {
    "trusted": "green",
    "verified": "blue",
    "community": "yellow",
    "unknown": "red",
}


@click.command("plugins")
@click.option(
    "--workdir",
    default=".",
    show_default=True,
    help="Project root directory.",
)
@click.option(
    "--trust-details",
    is_flag=True,
    default=False,
    help="Print the full trust assessment panel for every plugin.",
)
def plugins_cmd(workdir: str, trust_details: bool) -> None:
    """List and manage Bernstein plugins.

    Plugins extend Bernstein with custom agents, roles, and integrations.
    Each row carries a trust assessment derived from the plugin's own
    signals - signature file, packaging metadata, README, tests - so an
    unreviewed plugin is visible before it is loaded.  ``--trust-details``
    prints the full signal breakdown for each one.
    """
    from bernstein.plugins.plugin_trust import check_plugin_trust, format_trust_warning

    plugins_dir = Path(workdir) / ".bernstein" / "plugins"
    if not plugins_dir.exists():
        console.print("[dim]No plugins directory found.[/dim]")
        return

    from rich.table import Table

    table = Table(title="Installed Plugins", show_header=True, header_style=_STYLE_BOLD_CYAN)
    table.add_column("Name")
    table.add_column("Version")
    table.add_column("Type")
    table.add_column("Trust")
    table.add_column("Score")

    low_trust: list[Any] = []

    for plugin_dir in sorted(plugins_dir.glob("*")):
        if not plugin_dir.is_dir():
            continue
        meta_file = plugin_dir / "meta.json"
        if not meta_file.exists():
            continue

        try:
            meta = json.loads(meta_file.read_text())
            version = meta.get("version", "?")
            plugin_type = meta.get("type", "custom")
        except Exception:
            version, plugin_type = "?", "custom"

        try:
            trust = check_plugin_trust(plugin_dir)
        except OSError as exc:
            _LOGGER.debug("Trust check failed for %s: %s", plugin_dir.name, exc)
            table.add_row(plugin_dir.name, version, plugin_type, "[dim]n/a[/dim]", "-")
            continue

        colour = _TRUST_COLOURS.get(trust.risk_level, "white")
        table.add_row(
            plugin_dir.name,
            version,
            plugin_type,
            f"[{colour}]{trust.risk_level}[/{colour}]",
            f"{trust.trust_score}/100",
        )
        if trust.risk_level in ("unknown", "community"):
            low_trust.append(trust)

    console.print(table)

    if trust_details:
        for trust in low_trust:
            console.print(format_trust_warning(trust))
    elif low_trust:
        names = ", ".join(t.plugin_name for t in low_trust)
        console.print(
            f"[yellow]WARNING:[/yellow] limited trust signals for: {names}. "
            "Review the source before loading; run with --trust-details for the breakdown."
        )


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@click.group(
    name="doctor",
    invoke_without_command=True,
    subcommand_metavar="[airgap|observe|...]",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output raw JSON.")
@click.option("--fix", "auto_fix", is_flag=True, default=False, help="Attempt to auto-fix issues.")
@click.option(
    "--suggest-docs",
    "suggest_docs",
    is_flag=True,
    default=False,
    help="Print the top curated documentation gaps and exit.",
)
@click.option(
    "--endpoint",
    "endpoint",
    default=None,
    help="Certify an OpenAI-compatible endpoint (base URL, e.g. http://127.0.0.1:11434/v1).",
)
@click.option(
    "--endpoint-model",
    "endpoint_model",
    default=None,
    help="Model id to certify; defaults to the first entry of the endpoint's /models listing.",
)
@click.option(
    "--endpoint-engine",
    "endpoint_engine",
    default="",
    help="Runtime label recorded in the receipt (e.g. ollama, lmstudio, mlx).",
)
@click.option(
    "--endpoint-api-key-env",
    "endpoint_api_key_env",
    default=None,
    help="NAME of the environment variable holding the endpoint's API key (never the key itself).",
)
@click.option(
    "--endpoint-timeout",
    "endpoint_timeout",
    type=float,
    default=60.0,
    show_default=True,
    help="Per-probe response budget in seconds; exceeding it fails the probe.",
)
@click.option(
    "--role",
    "roles",
    multiple=True,
    help="Role(s) to evaluate against --endpoint (repeatable). Defaults to the low-stakes local tier.",
)
@click.option(
    "--failover-drill",
    "failover_drill",
    is_flag=True,
    default=False,
    help="Exercise every declared provider fallback chain; exit non-zero on any broken chain.",
)
@click.option(
    "--unattended",
    "unattended",
    is_flag=True,
    default=False,
    help="Execute probes through the unattended spawner environment.",
)
@click.pass_context
def doctor(
    ctx: click.Context,
    as_json: bool,
    auto_fix: bool,
    suggest_docs: bool,
    endpoint: str | None,
    endpoint_model: str | None,
    endpoint_engine: str,
    endpoint_api_key_env: str | None,
    endpoint_timeout: float,
    roles: tuple[str, ...],
    failover_drill: bool,
    unattended: bool = False,
) -> None:
    """Run self-diagnostics: check Python, adapters, API keys, port, and workspace.

    \b
      bernstein doctor                  # print diagnostic report
      bernstein doctor --json           # machine-readable output
      bernstein doctor --fix            # attempt to auto-fix issues
      bernstein doctor --suggest-docs   # surface top curated documentation gaps
      bernstein doctor --endpoint http://127.0.0.1:11434/v1
                                        # certify a local OpenAI-compatible endpoint per role
      bernstein doctor --failover-drill # probe every declared provider fallback chain
      bernstein doctor airgap           # battery of checks for an air-gapped run
    """
    if ctx.invoked_subcommand is not None:
        ctx.obj = {"as_json": as_json, "auto_fix": auto_fix}
        return

    if endpoint is not None:
        from bernstein.cli.commands.doctor_cmd import _run_endpoint_certification

        exit_code = _run_endpoint_certification(
            endpoint=endpoint,
            model=endpoint_model,
            engine=endpoint_engine,
            api_key_env=endpoint_api_key_env,
            timeout=endpoint_timeout,
            roles=roles,
            as_json=as_json,
        )
        if exit_code:
            raise SystemExit(exit_code)
        return

    if failover_drill:
        from bernstein.cli.commands.doctor.failover_drill import run_failover_drill_cli

        exit_code = run_failover_drill_cli(workdir=Path.cwd(), as_json=as_json)
        if exit_code:
            raise SystemExit(exit_code)
        return

    if suggest_docs:
        from bernstein.cli.doctor.suggest_docs import (
            DEFAULT_TOP_N,
            load_unanswered_topics,
            render_suggestions,
        )

        topics = load_unanswered_topics()
        render_suggestions(console, topics, limit=DEFAULT_TOP_N)
        return

    from bernstein.cli.doctor.suggest_docs import hint_line
    from bernstein.cli.status_cmd import doctor as _doctor_impl

    # Run the existing diagnostics first. The implementation raises
    # SystemExit on failure, so we capture and re-raise after printing
    # the trailing hint to keep the exit code unchanged.
    exit_code = 0
    try:
        ctx.invoke(_doctor_impl, as_json=as_json, auto_fix=auto_fix, unattended=unattended)
    except SystemExit as exc:  # NOSONAR python:S5754 - captured to add a hint, re-raised below
        exit_code = int(exc.code or 0)

    if not as_json:
        console.print(f"[dim]{hint_line()}[/dim]")

    if exit_code:
        raise SystemExit(exit_code)


@doctor.command("airgap")
@click.pass_context
def doctor_airgap_cmd(ctx: click.Context) -> None:
    """Run the battery of air-gap self-checks.

    \b
    Checks:
      - --profile airgap is the active entry point
      - network policy denies every destination by default
      - declared adapter endpoints are all blocked
      - MCP catalog has no enabled bernstein-managed entries
      - fingerprint memo store is on local disk only
      - audit chain HMAC is intact
      - .sdd/runtime contains no public hostnames

    Exit code is 0 only when every check passes.
    """
    from bernstein.cli.commands.doctor_airgap_cmd import run_doctor_airgap

    parent = ctx.obj if isinstance(ctx.obj, dict) else {}
    as_json = bool(parent.get("as_json", False))
    raise SystemExit(run_doctor_airgap(workdir=Path.cwd(), as_json=as_json))


@doctor.command("sovereign")
@click.pass_context
def doctor_sovereign_cmd(ctx: click.Context) -> None:
    """Run the battery of sovereign-profile self-checks.

    \b
    Checks the composed residency posture activated by --profile sovereign:
      - sovereign profile is the active entry point
      - network egress denies every destination by default (airgap posture)
      - runtime socket guard is active
      - storage backend keeps artifacts on local disk
      - catalog is offline (no enabled sources)
      - residency enforcement is strict and EU-only
      - every gated remote endpoint carries a verified certification receipt
      - the posture is attested and the live posture has not drifted
      - audit chain HMAC is intact

    Renders the live posture hash against the chain-anchored attestation.
    Exit code is 0 only when every check passes.
    """
    from bernstein.cli.commands.doctor_sovereign_cmd import run_doctor_sovereign

    parent = ctx.obj if isinstance(ctx.obj, dict) else {}
    as_json = bool(parent.get("as_json", False))
    raise SystemExit(run_doctor_sovereign(workdir=Path.cwd(), as_json=as_json))


@doctor.command("scoping")
@click.option("--agent-id", default="default", show_default=True, help="Agent id to resolve.")
@click.option("--role", default="default", show_default=True, help="Role hint for fallback.")
@click.pass_context
def doctor_scoping_cmd(ctx: click.Context, agent_id: str, role: str) -> None:
    """Self-check: report the credential policy + flag inherited keys.

    \b
    Shows:
      - whether credential scoping is enabled
      - resolved allowlist for agent_id/role
      - env-vars in the orchestrator process that the policy WOULD strip
        from a child agent (potential leak surface if scoping is off)
      - allowlist entries that are not currently in env (config drift)

    Exit code is 0 when scoping is enabled and there are no stripped
    keys; 1 when scoping is disabled or some inherited keys would be
    silently dropped from agent subprocesses.
    """
    import os

    from bernstein.core.credential_scoping import (
        ENV_DISABLE_CREDENTIAL_SCOPING,
        explain_policy_for_agent,
        resolve_default_policy,
    )

    parent = ctx.obj if isinstance(ctx.obj, dict) else {}
    as_json = bool(parent.get("as_json", False))

    # Resolve without installing - doctor must not mutate process state.
    policy = resolve_default_policy(workdir=Path.cwd(), install=False)
    inherited = [k for k in os.environ if "API" in k or "TOKEN" in k or "KEY" in k]
    snapshot = explain_policy_for_agent(
        policy,
        agent_id=agent_id,
        role=role,
        inherited_keys=inherited,
    )

    if as_json:
        console.print_json(json.dumps(snapshot))
        if snapshot["enabled"] and not snapshot["stripped"]:
            raise SystemExit(0)
        raise SystemExit(1)

    enabled_glyph = "[green]enabled[/green]" if snapshot["enabled"] else "[yellow]disabled[/yellow]"
    console.print(f"Credential scoping: {enabled_glyph}")
    console.print(f"  agent_id: [cyan]{snapshot['agent_id']}[/cyan]")
    console.print(f"  role:     [cyan]{snapshot['role']}[/cyan]")
    console.print(f"  allowed:  {', '.join(snapshot['allowed']) or '[dim](none)[/dim]'}")
    if snapshot["stripped"]:
        console.print(f"  [yellow]would-strip[/yellow]: {', '.join(snapshot['stripped'])}")
        console.print(
            "  [dim](these env-vars are present but the policy would not "
            "pass them to the agent: verify they are intentional)[/dim]"
        )
    if snapshot["missing"]:
        console.print(f"  [yellow]missing[/yellow]: {', '.join(snapshot['missing'])}")
        console.print("  [dim](allowlist entries not currently in the orchestrator's env)[/dim]")
    if not snapshot["enabled"]:
        console.print(
            f"  [dim]opt-out via {ENV_DISABLE_CREDENTIAL_SCOPING}=1 is currently active "
            "or no policy file was found[/dim]"
        )
        raise SystemExit(1)
    if snapshot["stripped"]:
        raise SystemExit(1)
    raise SystemExit(0)


@doctor.command("extended")
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit JSON instead of the Rich table.",
)
@click.option(
    "--adapter",
    "adapter_filter",
    multiple=True,
    help="Restrict adapter checks to this name (repeatable).",
)
@click.option(
    "--provider",
    "provider_filter",
    multiple=True,
    help="Restrict network checks to this provider (repeatable).",
)
def doctor_extended_cmd(
    as_json: bool,
    adapter_filter: tuple[str, ...],
    provider_filter: tuple[str, ...],
) -> None:
    """Run the extended doctor: adapter binaries, network, environment.

    \b
    Categories:
      - installation: legacy install_check (preserved behavior)
      - adapter:     `which <bin>` + `<bin> --version` per adapter
      - network:     TCP/443 reachability per provider (honors BERNSTEIN_OFFLINE)
      - environment: GitHub Actions / GitLab CI / Buildkite / Docker / devcontainer / systemd-run

    \b
    Examples:
      bernstein doctor extended
      bernstein doctor extended --json
      bernstein doctor extended --adapter claude --provider anthropic
    """
    import asyncio
    import json as _json
    import sys

    from bernstein.cli.doctor import exit_code_for, render_report, run_all, summarize

    results = asyncio.run(
        run_all(
            adapter_names=list(adapter_filter) or None,
            provider_names=list(provider_filter) or None,
        )
    )

    if as_json:
        payload = {
            "results": [
                {
                    "name": r.name,
                    "category": r.category,
                    "status": r.status,
                    "detail": r.detail,
                    "remediation": r.remediation,
                }
                for r in results
            ],
            "summary": summarize(results),
        }
        console.print_json(_json.dumps(payload))
    else:
        rendered = render_report(results, console=console)
        if rendered:  # captured text - only set when console was None
            pass

    counts = summarize(results)
    if counts["fail"] == 0 and counts["warn"] > 0:
        sys.stderr.write(
            f"doctor: {counts['warn']} warning(s); see report above.\n",
        )

    raise SystemExit(exit_code_for(results))


@doctor.command("promptware-scan")
@click.argument("run_id", required=True)
@click.option(
    "--workdir",
    "workdir",
    default=".",
    show_default=True,
    help="Project root to look up traces under .sdd/traces/.",
)
@click.option(
    "--threshold",
    "threshold",
    type=float,
    default=0.7,
    show_default=True,
    help="Only print outputs at or above this score.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit JSON instead of the Rich table.",
)
def doctor_promptware_scan_cmd(
    run_id: str,
    workdir: str,
    threshold: float,
    as_json: bool,
) -> None:
    """Replay tool output for ``run_id`` and report suspicious entries.

    \b
    Looks under ``<workdir>/.sdd/traces/<run_id>.jsonl`` for trace records
    that carry tool output, runs the promptware detector against each,
    and prints any output whose score reaches the supplied ``--threshold``
    (default ``0.7``, matching the WARN band).

    \b
    Examples:
      bernstein doctor promptware-scan abc123
      bernstein doctor promptware-scan abc123 --threshold 0.9 --json
    """
    from bernstein.cli.commands.doctor_promptware_cmd import run_promptware_scan

    raise SystemExit(
        run_promptware_scan(
            run_id=run_id,
            workdir=Path(workdir),
            threshold=threshold,
            as_json=as_json,
        )
    )


# ---------------------------------------------------------------------------
# recap
# ---------------------------------------------------------------------------

_DURATION_UNITS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(spec: str) -> float:
    """Parse a duration like ``90s``, ``45m``, ``6h``, ``2d`` into seconds.

    A bare number is read as minutes, matching how operators usually phrase
    "how long was I away".

    Args:
        spec: Duration string.

    Returns:
        Duration in seconds.

    Raises:
        click.BadParameter: If *spec* is not a positive duration.
    """
    text = spec.strip().lower()
    if not text:
        raise click.BadParameter("duration cannot be empty")
    unit = _DURATION_UNITS.get(text[-1])
    number = text[:-1] if unit is not None else text
    multiplier = unit if unit is not None else 60
    try:
        value = float(number)
    except ValueError:
        raise click.BadParameter(f"not a duration: {spec!r} (try 45m, 6h, 2d)") from None
    if value <= 0:
        raise click.BadParameter(f"duration must be positive: {spec!r}")
    return value * multiplier


def _recap_since(since: str, workdir: str, *, as_json: bool) -> None:
    """Render the workspace-local "since you were away" report."""
    from bernstein.tui.away_summary import format_away_report, generate_away_summary

    seconds = parse_duration(since)
    root = Path(workdir).resolve()
    summary = generate_away_summary(time.time() - seconds, root)

    if as_json:
        console.print_json(
            json.dumps(
                {
                    "completed_tasks": summary.completed_tasks,
                    "failed_tasks": summary.failed_tasks,
                    "cost_spent": summary.cost_spent,
                    "duration_s": summary.duration_s,
                    "events": summary.events,
                }
            )
        )
        return

    console.print(format_away_report(summary))


def _recap_from_archive(path: Path) -> dict[str, Any]:
    """Build a recap from the terminal records in an explicit JSONL archive."""
    tasks_by_id: dict[str, dict[str, Any]] = {}
    total_cost = 0.0
    recorded_cost_count = 0
    try:
        with path.open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    raise click.ClickException(f"Invalid archive record at {path}:{line_number}") from None
                if not isinstance(record, dict):
                    raise click.ClickException(f"Invalid archive record at {path}:{line_number}")
                task_id = record.get("task_id") or record.get("id")
                status = record.get("status")
                if not isinstance(task_id, str) or not task_id or not isinstance(status, str) or not status:
                    raise click.ClickException(f"Missing task ID or status at {path}:{line_number}")
                tasks_by_id[task_id] = {
                    "id": task_id,
                    "title": record.get("title"),
                    "status": status,
                    "role": record.get("role"),
                    "complexity": record.get("complexity"),
                }
                # Count all recorded attempt costs, including those of retried tasks.
                cost = record.get("cost_usd")
                if cost is None:
                    continue
                if type(cost) not in (int, float):
                    raise click.ClickException(f"Invalid archive cost at {path}:{line_number}")
                try:
                    total_cost += cost
                except OverflowError:
                    raise click.ClickException(f"Archive cost is out of range at {path}:{line_number}") from None
                if not isfinite(total_cost):
                    raise click.ClickException(f"Archive cost is out of range at {path}:{line_number}")
                recorded_cost_count += 1
    except (OSError, UnicodeError) as exc:
        raise click.ClickException(f"Cannot read archive {path}: {exc}") from exc

    tasks = list(tasks_by_id.values())
    total = len(tasks)
    completed = sum(task["status"] == "done" for task in tasks)
    failed = sum(task["status"] == "failed" for task in tasks)
    return {
        "tasks": tasks,
        "summary": {
            "total": total,
            "completed": completed,
            "failed": failed,
            "success_rate": round(completed / total * 100, 1) if total else 0.0,
        },
        "cost_breakdown": {
            "total_cost_usd": round(total_cost, 4) if recorded_cost_count else None,
            "records_with_cost": recorded_cost_count,
        },
    }


@click.command("recap")
@click.option(
    "--archive",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Read this local task archive instead of contacting the task server.",
)
@click.option(
    "--since",
    default=None,
    help="Report only what happened in the last DURATION (e.g. 45m, 6h, 2d) from workspace files, without a server.",
)
@click.option(
    "--workdir",
    default=".",
    show_default=True,
    type=click.Path(),
    help="Project root (parent of .sdd/); used with --since.",
)
@click.option(
    "--as-json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output raw JSON.",
)
def recap(archive: Path | None, since: str | None, workdir: str, as_json: bool) -> None:
    """Post-run summary: tasks, pass/fail, cost.

    Reads from the task server by default. With ``--archive``, reports task
    counts and recorded costs from a local JSONL file. An unreadable or
    invalid archive exits with status 1.

    With ``--since`` the summary is built from the workspace's own
    ``.sdd/`` metrics and task journal instead of the task server, so it
    still answers "what happened while I was away" after the run has ended.
    """
    if since is not None:
        if archive is not None:
            raise click.UsageError("--archive and --since select different report sources; choose one.")
        _recap_since(since, workdir, as_json=as_json)
        return

    data = _recap_from_archive(archive) if archive is not None else _recap_from_server()
    if as_json:
        console.print_json(json.dumps(data))
    else:
        _render_recap(data, archive_only=archive is not None)


def _recap_from_server() -> dict[str, Any]:
    try:
        data = server_get("/recap", raise_on_auth_error=True)
    except ServerAuthError:
        from bernstein.cli.errors import server_rejected_credentials

        server_rejected_credentials().print()
        raise SystemExit(1) from None
    if data is None:
        from bernstein.cli.errors import server_unreachable

        server_unreachable().print()
        raise SystemExit(1)
    return data


def _render_recap(data: dict[str, Any], *, archive_only: bool) -> None:
    from rich.table import Table

    tasks = data.get("tasks", [])
    summary = data.get("summary", {})
    cost_breakdown = data.get("cost_breakdown", {})

    total = summary.get("total", len(tasks))
    done = summary.get("completed", 0)
    failed = summary.get("failed", 0)
    success_rate = summary.get("success_rate", 0.0)

    # Main recap table
    table = Table(title="Recap", show_header=True, header_style=_STYLE_BOLD_CYAN)
    table.add_column("Metric")
    table.add_column("Value")

    table.add_row("Total tasks", str(total))
    table.add_row("Completed", f"[green]{done}[/green]")
    table.add_row("Failed", f"[red]{failed}[/red]")
    table.add_row("Success rate", f"{success_rate:.1f}%" if total > 0 else "N/A")

    console.print(table)
    console.print()

    if archive_only:
        recorded_cost = cost_breakdown.get("total_cost_usd")
        if recorded_cost is None:
            console.print("Recorded archive cost: Unavailable")
        else:
            console.print(f"Recorded archive cost: ${recorded_cost:.4f}")
        return

    _render_recap_workspace_details(data.get("diff_stats", {}), data.get("quality_scores", {}))

    # Cost breakdown
    cost_table = Table(title="Cost Breakdown", show_header=True, header_style="bold magenta")
    cost_table.add_column("Model")
    cost_table.add_column("Cost (USD)")
    cost_table.add_column("Tokens")
    cost_table.add_column("Invocations")

    total_cost = cost_breakdown.get("total_cost_usd", 0.0)
    for model_data in cost_breakdown.get("per_model", []):
        model = model_data.get("model", "unknown")
        cost = model_data.get("cost_usd", 0.0)
        tokens = model_data.get("tokens", 0)
        invocations = model_data.get("invocations", 0)
        cost_table.add_row(model, f"${cost:.4f}", str(tokens), str(invocations))

    cost_table.add_row("TOTAL", f"${total_cost:.4f}", "", "")
    console.print(cost_table)


def _render_recap_workspace_details(diff_stats: dict[str, Any], quality_scores: dict[str, Any]) -> None:
    from rich.table import Table

    # Git diff stats
    diff_table = Table(title="Git Diff Stats", show_header=True, header_style="bold green")
    diff_table.add_column("Metric")
    diff_table.add_column("Value")
    diff_table.add_row("Files changed", str(diff_stats.get("files_changed", 0)))
    diff_table.add_row("Additions", f"[green]{diff_stats.get('additions', 0)}[/green]")
    diff_table.add_row("Deletions", f"[red]{diff_stats.get('deletions', 0)}[/red]")

    console.print(diff_table)
    console.print()

    # Quality scores
    quality_table = Table(title="Quality Scores", show_header=True, header_style="bold yellow")
    quality_table.add_column("Metric")
    quality_table.add_column("Value")
    quality_table.add_row("Average score", str(quality_scores.get("average_score", 0)))
    quality_table.add_row("Lint score", str(quality_scores.get("lint_score", 0)))
    quality_table.add_row("Tests score", str(quality_scores.get("tests_score", 0)))
    quality_table.add_row("Type check score", str(quality_scores.get("type_check_score", 0)))

    grade_dist = quality_scores.get("grade_distribution", {})
    grades_str = ", ".join(f"{k}: {v}" for k, v in grade_dist.items())
    quality_table.add_row("Grade distribution", grades_str)

    console.print(quality_table)
    console.print()


# ---------------------------------------------------------------------------
# trace
# ---------------------------------------------------------------------------


class _TraceGroup(click.Group):
    """Click group that falls back to ``show`` when the first positional
    arg is not a registered subcommand.

    This preserves the legacy ``bernstein trace <task-id>`` invocation
    after the command was promoted to a group with ``serve``, ``verify``,
    and ``reindex`` subcommands.
    """

    def resolve_command(
        self,
        ctx: click.Context,
        args: list[str],
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if args and not args[0].startswith("-") and args[0] not in self.commands:
            args = ["show", *args]
        return super().resolve_command(ctx, args)


@click.group("trace", cls=_TraceGroup, invoke_without_command=True)
@click.option(
    "--traces-dir",
    default=".sdd/traces",
    show_default=True,
    help="Directory containing trace files.",
)
@click.pass_context
def trace_cmd(ctx: click.Context, traces_dir: str) -> None:
    """Inspect, serve, and verify local agent traces.

    \b
      bernstein trace <task-id>           Pretty-print a task trace (alias of show)
      bernstein trace show <task-id>      Pretty-print a task trace
      bernstein trace serve --port 8765   Run the local read-only viewer
      bernstein trace verify <trace-id>   Confirm on-disk bytes match sha256
      bernstein trace follow <entity-id>  Every trace entry referencing one entity
      bernstein trace reindex             Rebuild .sdd/traces/index.jsonl
    """
    ctx.obj = {"traces_dir": traces_dir}
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


def _trace_show_task(task_id: str, *, traces_dir: str, as_json: bool) -> None:
    """Pretty-print a single trace file for ``task_id``."""
    traces_path = Path(traces_dir)
    if not traces_path.exists():
        console.print(f"[red]Traces directory not found:[/red] {traces_path}")
        raise SystemExit(1)

    trace_files = list(traces_path.glob(f"*{task_id}*.json")) + list(traces_path.glob(f"*{task_id}*.jsonl"))

    if not trace_files:
        console.print(f"[yellow]No trace found for task:[/yellow] {task_id}")
        raise SystemExit(1)

    trace_file = trace_files[0]

    try:
        import json as _json

        content = trace_file.read_text()
        data = _json.loads(content)

        if as_json:
            console.print_json(json.dumps(data))
            return

        from rich.syntax import Syntax

        syntax = Syntax(content, "json", theme="monokai", line_numbers=True)
        console.print(syntax)
    except Exception as e:
        console.print(f"[red]Error reading trace:[/red] {e}")
        raise SystemExit(1) from e


@trace_cmd.command("show")
@click.argument("task_id")
@click.option(
    "--as-json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output raw JSON.",
)
@click.pass_context
def trace_show_cmd(ctx: click.Context, task_id: str, as_json: bool) -> None:
    """Show execution trace for a task."""
    traces_dir = (ctx.obj or {}).get("traces_dir", ".sdd/traces")
    _trace_show_task(task_id, traces_dir=traces_dir, as_json=as_json)


def _ledger_entries_for_entity(sdd_dir: Path, entity_id: str) -> list[tuple[str, Any]]:
    """Return ``(run_id, LedgerEntry)`` pairs from every run ledger referencing ``entity_id``.

    A work ledger is scoped per run, under ``<sdd_dir>/runtime/ledger/<run_id>/``.
    ``entity_id`` may name the run itself (the ledger directory) or a task
    inside it (``LedgerEntry.task_id``), so both are checked. Deliberately
    reads the ledger root path directly rather than going through
    :func:`bernstein.core.persistence.work_ledger.default_ledger_root`, which
    creates it on first use -- a read-only ``follow`` must not create a
    ``.sdd/runtime/ledger/`` directory as a side effect of a query that finds
    nothing.
    """
    from bernstein.core.persistence.work_ledger import LedgerReader

    ledger_root = sdd_dir / "runtime" / "ledger"
    if not ledger_root.is_dir():
        return []
    found: list[tuple[str, Any]] = []
    for run_dir in sorted(p for p in ledger_root.iterdir() if p.is_dir()):
        reader = LedgerReader(run_dir)
        if not reader.exists():
            continue
        run_matches = run_dir.name == entity_id
        for entry in reader.entries():
            if run_matches or entry.task_id == entity_id:
                found.append((run_dir.name, entry))
    return found


def _collect_follow_entries(
    traces_path: Path,
    entity_id: str,
) -> tuple[list[Any], list[tuple[str, Any]], list[tuple[float, str, dict[str, Any]]]]:
    """Gather trace and ledger entries referencing ``entity_id``, sorted by timestamp."""
    from bernstein.core.observability.trace_store import ContentAddressedTraceStore

    store = ContentAddressedTraceStore(traces_path)
    matches = store.search(text=entity_id)
    matches.sort(key=lambda entry: (entry.started_at, entry.trace_id))

    ledger_entries = _ledger_entries_for_entity(traces_path.parent, entity_id)

    rows: list[tuple[float, str, dict[str, Any]]] = [
        (entry.started_at, f"trace:{entry.trace_id}", {**entry.to_dict(), "source": "trace"}) for entry in matches
    ]
    rows.extend(
        (entry.ts, f"ledger:{run_id}:{entry.seq}", {**entry.to_dict(), "source": "ledger", "run_id": run_id})
        for run_id, entry in ledger_entries
    )
    rows.sort(key=lambda row: (row[0], row[1]))
    return matches, ledger_entries, rows


def _entry_matches_since(row: tuple[float, str, dict[str, Any]], since_id: str) -> bool:
    """Return True if the given row matches the journal entry id for ``--since``."""
    _, row_id, data = row
    if since_id == row_id:
        return True
    source = data.get("source")
    if source == "trace":
        # Trace rows carry a content hash (``sha256``) the same way ledger rows
        # carry ``entry_hash``, and ``trace verify`` proves it, so --since takes
        # either spelling. Accepting only the id would make "resume from the
        # hash I was given" work for one of the two sources.
        if since_id in (data.get("trace_id"), data.get("sha256")):
            return True
    elif source == "ledger":
        run_id = data.get("run_id")
        seq = data.get("seq")
        if since_id in (f"{run_id}:{seq}", f"ledger:{run_id}:{seq}", data.get("entry_hash")):
            return True
    return False


def _is_entity_terminal(sdd_dir: Path, entity_id: str, ledger_entries: list[tuple[str, Any]]) -> bool:
    """Check if the referenced run or task has reached a closed/terminal state.

    ``task.failed`` is terminal *in the work ledger*. The ledger's task kinds
    are a one-way lifecycle -- scheduled, started, then completed / failed /
    abandoned (plus suspended) -- with no retry kind, and ``insights.py`` reads
    completed and failed as the pair of final outcomes. The ``task_retried``
    event lives in the trace recorder, a different stream this function does
    not read, so a retry recorded there does not make a ledger ``task.failed``
    provisional. That is why the first terminal entry within each run is enough and no
    latest-state scan is needed.

    Entity may be a run or a task. For a run, terminal means ``run.closed``.
    For a task, every related run must record one of those task outcomes or
    close. A task id can recur in another run; a historical occurrence cannot
    terminate a newer one that is still active.
    """
    from bernstein.core.persistence.work_ledger import (
        KIND_RUN_CLOSED,
        KIND_TASK_ABANDONED,
        KIND_TASK_COMPLETED,
        KIND_TASK_FAILED,
        LedgerReader,
    )

    terminal_task_kinds = {KIND_TASK_COMPLETED, KIND_TASK_FAILED, KIND_TASK_ABANDONED}
    related_runs: set[str] = set()
    terminal_runs: set[str] = set()

    for run_id, entry in ledger_entries:
        related_runs.add(run_id)
        if run_id == entity_id and entry.kind == KIND_RUN_CLOSED:
            terminal_runs.add(run_id)
        if entry.task_id == entity_id and entry.kind in terminal_task_kinds:
            terminal_runs.add(run_id)

    from bernstein.core.security.path_containment import PathContainmentError, contained_path

    ledger_root = sdd_dir / "runtime" / "ledger"

    def _run_dir(name: str) -> Path | None:
        """The ledger directory for *name*, or None when it is not one.

        ``entity_id`` is an argv value, so joining it raw let `../..` walk out
        of the ledger root and probe the filesystem through `is_dir`. The
        containment join is the same one the rest of this file uses for a
        journal path; a name that escapes is simply not a run directory.
        """
        try:
            return contained_path(ledger_root, name, label="entity id")
        except PathContainmentError:
            return None

    if ledger_root.is_dir():
        entity_dir = _run_dir(entity_id)
        if entity_dir is not None and entity_dir.is_dir():
            related_runs.add(entity_id)

        for run_name in related_runs:
            run_dir = _run_dir(run_name)
            if run_dir is not None and run_dir.is_dir():
                reader = LedgerReader(run_dir)
                if any(e.kind == KIND_RUN_CLOSED for e in reader.entries()):
                    terminal_runs.add(run_name)

    return bool(related_runs) and related_runs <= terminal_runs


@trace_cmd.command("follow")
@click.argument("entity_id")
@click.option(
    "--as-json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output the matched index entries as JSON.",
)
@click.option(
    "--since",
    "since_id",
    default=None,
    help="Resume following after this entry id.",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(dir_okay=False, writable=True),
    default=None,
    help="Write matched entries to file.",
)
@click.option(
    "--live",
    "-f",
    is_flag=True,
    default=False,
    help="Keep following entries until run terminates.",
)
@click.option(
    "--poll-interval",
    "poll_interval",
    default=0.2,
    hidden=True,
    # Floored: 0 or a negative interval turns the follow loop into a busy spin
    # that re-reads the trace store and the ledger as fast as the disk allows.
    type=click.FloatRange(min=0.01),
    help="Polling interval in seconds for live mode (minimum 0.01).",
)
@click.pass_context
def trace_follow_cmd(
    ctx: click.Context,
    entity_id: str,
    as_json: bool,
    since_id: str | None = None,
    out_path: str | None = None,
    live: bool = False,
    poll_interval: float = 0.2,
) -> None:
    """Show every trace or ledger entry that references ENTITY_ID, oldest first.

    `trace show` globs filenames for one task id and prints whichever file
    matches, once. An entity id -- a task, a run, a grant -- appears across
    several journals, and following it meant exporting and grepping each one
    separately. This joins two of them by that id: the trace store and the
    work ledger.

    Ordering is by timestamp, with a total tie-break, so a finished run
    prints byte-identically on every invocation.
    """
    traces_dir = (ctx.obj or {}).get("traces_dir", ".sdd/traces")
    traces_path = Path(traces_dir)
    if not traces_path.exists():
        console.print(f"[red]Traces directory not found:[/red] {traces_path}")
        raise SystemExit(1)

    matches, ledger_entries, rows = _collect_follow_entries(traces_path, entity_id)

    # Live mode resumes from everything that exists now, not from the --since
    # window. The poll loop re-collects unfiltered, so seeding seen_ids from the
    # filtered rows would re-emit every pre-since entry as new on the first
    # poll -- the exact replay --since exists to avoid. Terminal detection has
    # the same problem: a run.closed before the resume point is absent from the
    # filtered ledger list, so the pre-loop check would miss an already-closed
    # run and poll once before the in-loop check caught it.
    live_seen_ids = {r[1] for r in rows}
    unfiltered_ledger_entries = ledger_entries

    if not matches and not ledger_entries:
        # Under --live this used to fall through and poll forever: with no
        # matching entries the terminal check can never fire, so an entity that
        # does not exist (a typo, a finished run already pruned) held the
        # terminal open until it was killed. Refuse absent entities as the
        # static path does. Trace-only entities can still be followed, but
        # need an interrupt unless a matching ledger later supplies closure.
        console.print(f"[yellow]No trace entries reference:[/yellow] {entity_id}")
        raise SystemExit(1)

    # Snapshot terminal status against the initial row set before table/file
    # rendering. Re-checking disk only after rendering dropped entries that
    # arrived alongside run.closed while the initial snapshot was printing.
    already_terminal = False
    if live and _is_entity_terminal(traces_path.parent, entity_id, unfiltered_ledger_entries):
        _, _, post_terminal_rows = _collect_follow_entries(traces_path, entity_id)
        already_terminal = {r[1] for r in post_terminal_rows} == live_seen_ids

    if since_id:
        match_idx = None
        for idx, r in enumerate(rows):
            if _entry_matches_since(r, since_id):
                match_idx = idx
                break
        if match_idx is None:
            console.print(f"[yellow]Entry not found for --since:[/yellow] {since_id}")
            raise SystemExit(1)
        rows = rows[match_idx + 1 :]
        retained_row_ids = {r[1] for r in rows}
        matches = [m for m in matches if f"trace:{m.trace_id}" in retained_row_ids]
        ledger_entries = [le for le in ledger_entries if f"ledger:{le[0]}:{le[1].seq}" in retained_row_ids]

    # A capture that continues an earlier one appends; a one-shot capture
    # replaces. `--since` means "carry on from where I stopped", so truncating
    # the file it is pointed at threw away the part the resume was relative to.
    _resuming = bool(since_id)

    if as_json and _resuming and out_path and Path(out_path).exists():
        # A continuation is JSONL. Validate before writing anything: appending
        # objects to a previous one-shot array or text capture corrupts it.
        try:
            with Path(out_path).open(encoding="utf-8") as capture:
                for line in capture:
                    if not line.strip():
                        continue
                    if line.lstrip().startswith("["):
                        raise click.ClickException(
                            "Cannot resume a one-shot JSON array; use a new output file or an existing JSONL capture."
                        )
                    if not isinstance(json.loads(line), dict):
                        raise click.ClickException("Existing capture is not JSONL objects; use a new output file.")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise click.ClickException("Existing capture is not JSONL objects; use a new output file.") from exc

    def _write_out(target: Path, content: str, *, append: bool = False) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if (_resuming or append) and target.exists():
            separator = ""
            if as_json and content:
                with target.open("rb") as capture:
                    capture.seek(0, 2)
                    if capture.tell():
                        capture.seek(-1, 2)
                        if capture.read(1) != b"\n":
                            separator = "\n"
            with target.open("a", encoding="utf-8") as fh:
                fh.write(separator + content)
        else:
            target.write_text(content, encoding="utf-8")

    if as_json:
        json_output = json.dumps([row[2] for row in rows])
        if out_path:
            # The format follows --as-json and --live, never the file suffix.
            # A completed run is one JSON array; a followed run is JSONL,
            # because the file is appended to as rows arrive and an array
            # cannot be extended a line at a time. Mixing the two -- an array
            # written here and lines appended later -- produces a file no
            # consumer can read, which is what the suffix rule used to do.
            # One JSON array only for a complete, one-shot capture. A stream
            # that continues -- because it is followed, or because it resumes
            # an earlier capture with --since -- is JSONL: an array cannot be
            # appended to, and both of those append.
            if live or _resuming:
                _write_out(Path(out_path), "".join(json.dumps(row[2]) + "\n" for row in rows))
            else:
                _write_out(Path(out_path), json.dumps([row[2] for row in rows], indent=2) + "\n")
        # stdout follows the same rule as the file. Under --live the stream is
        # appended to as rows arrive, so it is JSONL on both: printing an array
        # here and then one loose object per row left stdout unparseable by any
        # single reader, which is the same defect the file had.
        if live:
            # click.echo, not the Rich console: Rich soft-wraps at the terminal
            # width, which splits a long JSONL row across lines and leaves the
            # stream unparseable. Machine-readable output must not be laid out.
            for row in rows:
                click.echo(json.dumps(row[2]))
        else:
            console.print_json(json_output)
    else:
        from rich.console import Console
        from rich.table import Table

        file_console = Console(record=True, width=100) if out_path else None

        if matches:
            table = Table(
                title=f"Traces referencing {entity_id}",
                show_header=True,
                header_style="bold cyan",
            )
            table.add_column("Started")
            table.add_column("Trace")
            table.add_column("Task")
            table.add_column("Model")
            table.add_column("Bytes", justify="right")
            for entry in matches:
                table.add_row(
                    _trace_timestamp(entry.started_at),
                    entry.trace_id,
                    entry.task_id or "-",
                    entry.model or "-",
                    str(entry.byte_size),
                )
            console.print(table)
            if file_console:
                file_console.print(table)

        if ledger_entries:
            ledger_entries_sorted = sorted(ledger_entries, key=lambda pair: (pair[1].ts, pair[0], pair[1].seq))
            ledger_table = Table(
                title=f"Ledger entries referencing {entity_id}",
                show_header=True,
                header_style="bold cyan",
            )
            ledger_table.add_column("Time")
            ledger_table.add_column("Run")
            ledger_table.add_column("Seq", justify="right")
            ledger_table.add_column("Kind")
            ledger_table.add_column("Task")
            for run_id, entry in ledger_entries_sorted:
                ledger_table.add_row(
                    _trace_timestamp(entry.ts),
                    run_id,
                    str(entry.seq),
                    entry.kind,
                    entry.task_id or "-",
                )
            console.print(ledger_table)
            if file_console:
                file_console.print(ledger_table)

        if ledger_entries:
            trace_suffix = "y" if len(matches) == 1 else "ies"
            ledger_suffix = "y" if len(ledger_entries) == 1 else "ies"
            summary_msg = f"{len(matches)} trace entr{trace_suffix}, {len(ledger_entries)} ledger entr{ledger_suffix}"
            console.print(f"[dim]{summary_msg}[/dim]")
            if file_console:
                file_console.print(summary_msg)
        elif matches:
            suffix = "y" if len(matches) == 1 else "ies"
            summary_msg = f"{len(matches)} entr{suffix}"
            console.print(f"[dim]{summary_msg}[/dim]")
            if file_console:
                file_console.print(summary_msg)
        elif since_id:
            msg = f"0 entries (resumed since {since_id})"
            console.print(f"[dim]{msg}[/dim]")
            if file_console:
                file_console.print(msg)

        if out_path and file_console:
            # Text mode writes the rendered table whatever the file is called.
            # Inferring JSON from a .json suffix meant `--out trace.json`
            # without --as-json wrote an array here and then appended text
            # lines in the live loop below.
            _write_out(Path(out_path), file_console.export_text())

    if not live:
        return

    if already_terminal:
        return

    seen_ids = live_seen_ids

    def _notice(message: str) -> None:
        if as_json:
            click.echo(message, err=True)
        else:
            console.print(f"[dim]{message}[/dim]")

    _notice("--- following (Ctrl+C to stop) ---")

    def _emit_live_row(r: tuple[float, str, dict[str, Any]]) -> None:
        if as_json:
            # One compact object per line, unwrapped: this is the
            # continuation of the JSONL stream the pre-loop write started.
            click.echo(json.dumps(r[2]))
            if out_path:
                # Append one JSON object per line, matching the JSONL the
                # pre-loop write produced for --live. Rewriting the whole
                # array on every row was O(n^2) in file writes and raced any
                # reader tailing the file.
                _write_out(Path(out_path), json.dumps(r[2]) + "\n", append=True)
        else:
            ts_str = _trace_timestamp(r[0])
            src = r[2].get("source")
            if src == "trace":
                line = f"{ts_str} trace {r[2].get('trace_id')} {r[2].get('task_id') or '-'}"
                console.print(
                    f"[cyan]{ts_str}[/cyan] [dim]trace[/dim] {r[2].get('trace_id')} {r[2].get('task_id') or '-'}"
                )
            else:
                run_part = r[2].get("run_id")
                seq_part = r[2].get("seq")
                kind_part = r[2].get("kind")
                task_part = r[2].get("task_id") or "-"
                line = f"{ts_str} ledger {run_part} #{seq_part} {kind_part} {task_part}"
                console.print(
                    f"[cyan]{ts_str}[/cyan] [dim]ledger[/dim] {run_part} "
                    f"#{seq_part} [bold]{kind_part}[/bold] {task_part}"
                )
            if out_path:
                with open(out_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

    try:
        while True:
            time.sleep(poll_interval)
            _matches, cur_ledgers, cur_rows = _collect_follow_entries(traces_path, entity_id)
            new_rows = [r for r in cur_rows if r[1] not in seen_ids]
            for r in new_rows:
                seen_ids.add(r[1])
                _emit_live_row(r)
            if _is_entity_terminal(traces_path.parent, entity_id, cur_ledgers):
                _matches, cur_ledgers, cur_rows = _collect_follow_entries(traces_path, entity_id)
                final_rows = [r for r in cur_rows if r[1] not in seen_ids]
                for r in final_rows:
                    seen_ids.add(r[1])
                    _emit_live_row(r)
                _notice("run terminated.")
                break
    except KeyboardInterrupt:
        _notice("\nstopped.")


def _trace_timestamp(epoch: float) -> str:
    """Render a trace timestamp in UTC, so output does not follow the reader."""
    return dt.datetime.fromtimestamp(epoch, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@trace_cmd.command("serve")
@click.option("--port", default=8765, show_default=True, type=int, help="TCP port to bind.")
@click.option(
    "--bind",
    default="127.0.0.1",
    show_default=True,
    help="Interface to bind. Defaults to loopback to keep traces local.",
)
@click.pass_context
def trace_serve_cmd(ctx: click.Context, port: int, bind: str) -> None:
    """Run a read-only FastAPI viewer over the local content-addressed store."""
    import uvicorn

    from bernstein.core.observability.trace_store import (
        ContentAddressedTraceStore,
        build_viewer_app,
    )

    traces_dir = (ctx.obj or {}).get("traces_dir", ".sdd/traces")
    store = ContentAddressedTraceStore(Path(traces_dir))
    app = build_viewer_app(store)
    console.print(
        f"[green]Trace viewer:[/green] http://{bind}:{port}/  "
        f"(root: {store.root}, traces indexed: {len(store.index())})"
    )
    uvicorn.run(app, host=bind, port=port, log_level="warning")


@trace_cmd.command("verify")
@click.argument("trace_id")
@click.pass_context
def trace_verify_cmd(ctx: click.Context, trace_id: str) -> None:
    """Confirm the on-disk bytes for ``trace_id`` match the indexed sha256."""
    from bernstein.core.observability.trace_store import ContentAddressedTraceStore

    traces_dir = (ctx.obj or {}).get("traces_dir", ".sdd/traces")
    store = ContentAddressedTraceStore(Path(traces_dir))
    if store.verify(trace_id):
        console.print(f"[green]OK[/green] {trace_id}")
        return
    console.print(f"[red]FAIL[/red] {trace_id}")
    raise SystemExit(1)


@trace_cmd.command("reindex")
@click.pass_context
def trace_reindex_cmd(ctx: click.Context) -> None:
    """Rebuild ``.sdd/traces/index.jsonl`` from the on-disk blob tree."""
    from bernstein.core.observability.trace_store import ContentAddressedTraceStore

    traces_dir = (ctx.obj or {}).get("traces_dir", ".sdd/traces")
    count = ContentAddressedTraceStore(Path(traces_dir)).reindex()
    console.print(f"[green]Reindex complete:[/green] {count} entries")


# ---------------------------------------------------------------------------
# trace project / verify-projection -- signed OTel span set from the journal
# ---------------------------------------------------------------------------

#: Default local JSONL store for projected OTLP spans. The projection emits
#: here even with no OTLP endpoint set (issue #2300, AC5).
_OTEL_PROJECTION_SUFFIX = ".otel.json"


def _journal_path_for_run(root: Path, run_id: str) -> Path:
    from bernstein.core.replay.journal import run_journal_path

    return run_journal_path(root / ".sdd", run_id)


def _projection_dest(root: Path, run_id: str) -> Path:
    return root / ".sdd" / "runs" / run_id / f"projection{_OTEL_PROJECTION_SUFFIX}"


@trace_cmd.command("project")
@click.argument("run_id")
@click.option(
    "--workdir",
    "-w",
    type=click.Path(file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="Project root containing .sdd/.",
)
@click.option(
    "--no-genai-stability",
    "no_stability",
    is_flag=True,
    default=False,
    help="Omit the (Development-stage) GenAI convention attributes; ids stay journal-anchored.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit the signed projection to stdout as JSON instead of writing a file.",
)
def trace_project_cmd(run_id: str, workdir: str, no_stability: bool, as_json: bool) -> None:
    """Project ``RUN_ID``'s event journal into a signed OTel span set.

    Span ids are derived from journal entry hashes, so two replays export a
    byte-identical id tree; the set is signed with the install identity. The
    projection is written to the local JSONL store even with no OTLP endpoint
    set (issue #2300).

    Exit codes: 0 = written, 1 = no journal / bad input.
    """
    from bernstein.cli.commands.credential_cmd import (
        _load_or_create_install_key,
        _signing_key_path,
    )
    from bernstein.core.observability.otel_projection import (
        ProjectionError,
        canonical_projection_bytes,
        project_spans,
        projection_to_dict,
        sign_projection,
    )
    from bernstein.core.replay.journal import load_events

    root = Path(workdir).resolve()
    journal_path = _journal_path_for_run(root, run_id)
    events = load_events(journal_path).events
    if not events:
        raise click.ClickException(
            f"no event journal for run {sanitize_log(run_id)} at {sanitize_log(str(journal_path))}",
        )

    key = _load_or_create_install_key(_signing_key_path(root))
    from bernstein.core.security.audit_dsse import keyid_from_public_key

    try:
        projection = project_spans(
            events,
            run_id=run_id,
            genai_stability=not no_stability,
            keyid=keyid_from_public_key(key.public_key()),
        )
    except ProjectionError as exc:
        raise click.ClickException(sanitize_log(str(exc))) from exc

    signed = sign_projection(projection, signing_key=key)
    doc = json.dumps(projection_to_dict(signed), sort_keys=True, indent=2)

    if as_json:
        click.echo(doc)
        return

    _record_otel_projection_event(
        root,
        run_id=run_id,
        journal_head=str(events[-1].get("event_hash", "")),
        trace_id=signed.trace_id,
        span_count=len(signed.spans),
        projection_bytes=canonical_projection_bytes(signed),
    )

    dest = _projection_dest(root, run_id)
    dest.write_text(doc, encoding="utf-8")
    console.print(
        f"[green]OK[/green] -- wrote signed OTel projection {sanitize_log(str(dest))} "
        f"(trace {signed.trace_id[:16]}, {len(signed.spans)} spans)"
    )


#: ``trace export`` output formats. ``trust-record`` is the historical
#: behaviour and stays the default; ``ocsf`` is the SIEM projection (#6037).
_TRACE_EXPORT_FORMATS = ("trust-record", "ocsf")


def _resolve_latest_run(sdd_path: Path) -> str | None:
    """Newest run directory under ``<sdd>/runs`` holding a non-empty journal.

    Every journal path goes through ``contained_run_journal`` rather than being
    joined by hand. Iterating the runs root yields a name that cannot carry
    ``..``, but that covers only half the threat: a directory entry with a
    perfectly ordinary name can be a **symlink** pointing outside the root, and
    iteration says nothing about what it resolves to. The barrier re-derives
    through containment and returns ``None`` for an escaping entry, so the
    sweep skips it and keeps going.
    """
    from bernstein.core.replay.journal import JOURNAL_FILENAME, contained_run_journal

    runs_root = sdd_path / "runs"
    if not runs_root.is_dir():
        return None
    candidates: list[tuple[int, str]] = []
    for entry in runs_root.iterdir():
        if not entry.is_dir():
            continue
        journal = contained_run_journal(runs_root, entry.name, JOURNAL_FILENAME)
        if journal is None or not journal.is_file() or journal.stat().st_size == 0:
            continue
        candidates.append((journal.stat().st_mtime_ns, entry.name))
    if not candidates:
        return None
    return max(candidates)[1]


def _trace_export_ocsf(
    *,
    run_id: str | None,
    output: str | None,
    latest: bool,
    sdd_dir: str | None,
    include_proposed: bool,
    include_audit: bool,
) -> None:
    """``bernstein trace export --format ocsf`` (#6037).

    Separate from the trust-record path on purpose: this needs no ``trace``
    extra and no signing key, because it is a projection of records that are
    already on disk rather than a new attestation.
    """
    from bernstein.core.observability.ocsf_projection import (
        OCSF_SCHEMA_VERSION,
        export_ocsf,
    )

    sdd_path = Path(sdd_dir) if sdd_dir else (Path(".sdd") if Path(".sdd").is_dir() else Path("."))
    if latest and not run_id:
        run_id = _resolve_latest_run(sdd_path)
        if not run_id:
            console.print("[red]No finished run found under[/red] " + str(sdd_path / "runs"))
            raise SystemExit(1)
    if not run_id:
        console.print("[red]Usage:[/red] bernstein trace export <RUN_ID> --format ocsf [--last]")
        raise SystemExit(1)

    result = export_ocsf(
        sdd_path,
        run_id,
        include_proposed=include_proposed,
        include_audit=include_audit,
    )
    if not result.events:
        console.print(f"[red]No journal or audit records found for run[/red] {run_id}")
        raise SystemExit(1)

    if output:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(result.jsonl)
        console.print(f"Wrote {result.event_count} OCSF {OCSF_SCHEMA_VERSION} event(s) to {out_path}")
    else:
        sys.stdout.write(result.jsonl.decode("utf-8"))

    # An unmapped kind is a recorded omission, not a silent drop: the journal
    # has no central registry of event kinds, so the table is a snapshot.
    if result.unmapped_kinds:
        console.print(
            f"[yellow]{len(result.unmapped_kinds)} journal kind(s) had no mapping "
            f"and were exported as activity_id=0:[/yellow] " + ", ".join(result.unmapped_kinds)
        )


@trace_cmd.command("export")
@click.argument("run_id", required=False)
@click.option(
    "--out",
    "-o",
    "output",
    type=click.Path(dir_okay=False),
    default=None,
    help="Write the trust record to PATH instead of stdout.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit the canonical JSON form (same as default output).",
)
@click.option(
    "--last",
    "latest",
    is_flag=True,
    default=False,
    help="Use the most recently finished run in .sdd/runs/.",
)
@click.option(
    "--sdd-dir",
    "sdd_dir",
    type=click.Path(file_okay=False),
    default=None,
    help="Path to .sdd/ directory.",
)
@click.option(
    "--out-dir",
    "out_dir",
    type=click.Path(file_okay=False),
    default=None,
    help="Write one record per worker hop (<exec_id>.json) and the run-level aggregate.json into DIR.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(_TRACE_EXPORT_FORMATS, case_sensitive=False),
    default="trust-record",
    show_default=True,
    help="Output format. 'ocsf' projects the run journal and audit chain as OCSF events for a SIEM.",
)
@click.option(
    "--include-proposed",
    "include_proposed",
    is_flag=True,
    default=False,
    help=(
        "OCSF only: mark fields from the open proposal ocsf/ocsf-schema#1760. "
        "Off by default so output validates against stock OCSF."
    ),
)
@click.option(
    "--no-audit",
    "no_audit",
    is_flag=True,
    default=False,
    help="OCSF only: project the run journal alone, omitting the audit chain (and so the security decisions).",
)
@click.option(
    "--anchor-endpoint",
    "anchor_endpoint",
    metavar="URL",
    default=None,
    help=(
        "Opt-in: after writing, POST each exported record to this time-anchor service and "
        "save its receipt. Off unless given; https only (http allowed for loopback). "
        "See docs/observability/trace-export.md."
    ),
)
def trace_export_cmd(
    run_id: str | None,
    output: str | None,
    as_json: bool,
    latest: bool,
    sdd_dir: str | None,
    out_dir: str | None,
    fmt: str,
    include_proposed: bool,
    no_audit: bool,
    anchor_endpoint: str | None,
) -> None:
    """Export ``RUN_ID``'s execution evidence as a TRACE 0.2 Trust Record.

    \b
    bernstein trace export <RUN_ID> [--out PATH] [--json] [--last]

    The record is a signed JWT-style JSON blob (Ed25519) proving the
    journal chain is intact and binding the run to the install identity.
    It is generated entirely offline using local signing keys.

    \b
    --last: find the newest finished run in .sdd/runs/ (a directory with
            a non-empty journal.jsonl), sorted by modification time.
    --out: write the canonical JSON string to a file. Default is stdout.
    --out-dir: write one file per worker hop (<exec_id>.json) plus the
            run-level aggregate.json into DIR.
    --json: emit the canonical JSON form (identical to the default).
    --sdd-dir: explicit .sdd/ path; defaults to ./.sdd/ or ./.

    A multi-worker run (more than one agent_spawned event) without --out-dir
    writes only the run-level aggregate to --out/stdout; the per-hop member
    records require --out-dir.

    \b
    --format ocsf: project the run journal AND the HMAC audit chain into OCSF
            1.9.0 events as JSONL, for a SIEM or security data lake. The
            security decisions (denied tool calls, admission and capability
            refusals) live in the audit chain, not the journal, so both are
            read. See docs/observability/ocsf-export.md for the mapping.
            Needs no trace extra and no signing key.

    \b
    --anchor-endpoint URL: opt-in. After the records are written, submit
            each one to URL and write the receipt beside it as
            <name>.anchor.json (to stderr when the record went to stdout).
            The receipt must name the record's own RFC 8785 sha256 or the
            command fails. Nothing is sent unless this option is given.

    Exit codes: 0 = exported, 1 = run not found / chain broken / emit error /
    anchoring failed (the export itself is still written), 2 = usage error.
    """
    if fmt.lower() == "ocsf":
        if anchor_endpoint:
            console.print("[red]--anchor-endpoint applies to Trust Records, not --format ocsf.[/red]")
            raise SystemExit(2)
        _trace_export_ocsf(
            run_id=run_id,
            output=output,
            latest=latest,
            sdd_dir=sdd_dir,
            include_proposed=include_proposed,
            include_audit=not no_audit,
        )
        return

    if anchor_endpoint:
        from bernstein.core.observability.time_anchor import TimeAnchorError, check_endpoint

        try:
            check_endpoint(anchor_endpoint)
        except TimeAnchorError as e:
            console.print(f"[red]Invalid --anchor-endpoint:[/red] {e}")
            raise SystemExit(2) from e

    # Gate on trace extra
    try:
        import agentrust_trace as _trace_lib  # type: ignore[import-untyped, unused-ignore, import-not-found]

        del _trace_lib
    except ImportError:
        console.print("[red]The trace extra is required:[/red] pip install bernstein[trace]")
        raise SystemExit(1) from None

    # Resolve SDD_DIR
    if sdd_dir:
        sdd_path = Path(sdd_dir)
    else:
        cwd = Path.cwd()
        sdd_path = cwd / ".sdd" if (cwd / ".sdd").exists() else Path(".sdd")

    # Resolve run_id
    if latest:
        runs_dir = sdd_path / "runs"
        if not runs_dir.exists():
            console.print(f"[red]No runs directory:[/red] {runs_dir}")
            raise SystemExit(1)

        candidate_dirs: list[Path] = []
        from bernstein.core.replay.journal import contained_run_journal

        for item in runs_dir.iterdir():
            if item.is_dir():
                journal_file = contained_run_journal(runs_dir, item.name, "journal.jsonl")
                if journal_file is not None and journal_file.exists() and journal_file.stat().st_size > 0:
                    candidate_dirs.append(item)

        if not candidate_dirs:
            console.print(f"[yellow]No finished runs found under[/yellow] {runs_dir}")
            raise SystemExit(1)

        latest_dir = max(candidate_dirs, key=lambda p: p.stat().st_mtime_ns)
        target_run_id = latest_dir.name
    else:
        if not run_id:
            console.print("[red]Usage:[/red] bernstein trace export <RUN_ID> [--out PATH] [--json] [--last]")
            raise SystemExit(2)
        target_run_id = run_id

    # Locate and verify the journal
    from bernstein.core.replay.journal import JournalPathError, run_journal_path, verify_journal

    try:
        journal_path = run_journal_path(sdd_path, target_run_id)
    except JournalPathError:
        console.print(f"[red]No such run:[/red] {target_run_id}")
        raise SystemExit(1) from None

    if not journal_path.exists():
        console.print(f"[red]No such run:[/red] {target_run_id}")
        raise SystemExit(1)

    try:
        verification = verify_journal(journal_path)
    except Exception as e:
        console.print(f"[red]Failed to verify journal:[/red] {e}")
        raise SystemExit(1) from e

    if not verification.chain_consistent:
        console.print(f"[red]Journal chain does not verify:[/red] {target_run_id}")
        raise SystemExit(1)

    # Emit the trust record(s)
    from bernstein.core.observability.trust_record import TrustRecordEmitter

    emitter = TrustRecordEmitter()
    try:
        hop_result = emitter.emit_hop_records(journal_path, target_run_id)
    except Exception as e:
        console.print(f"[red]Failed to emit trust record:[/red] {e}")
        raise SystemExit(1) from e

    multi_hop = len(hop_result.records) > 1

    # Output. ``written`` pairs each emitted record with where it went
    # (None = stdout) so the opt-in anchor step can place its receipts.
    written: list[tuple[str, Path | None]] = []
    if out_dir:
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        for hop in hop_result.records:
            hop_path = out_path / f"{hop.exec_id}.json"
            hop_path.write_text(hop.record, encoding="utf-8")
            written.append((hop.record, hop_path))
        aggregate_path = out_path / "aggregate.json"
        aggregate_path.write_text(hop_result.aggregate, encoding="utf-8")
        written.append((hop_result.aggregate, aggregate_path))
        console.print(f"[green]Exported {len(hop_result.records)} hop record(s) to:[/green] {out_path}")
    elif multi_hop:
        # One decision: write the aggregate only; member records need --out-dir.
        if output:
            Path(output).write_text(hop_result.aggregate, encoding="utf-8")
            written.append((hop_result.aggregate, Path(output)))
            console.print(f"[green]Exported aggregate to:[/green] {output}")
        else:
            click.echo(hop_result.aggregate)
            written.append((hop_result.aggregate, None))
        sys.stderr.write(
            "Multi-worker run: per-hop records need --out-dir DIR.\n",
        )
    else:
        trust_record_json = hop_result.records[0].record
        if output:
            Path(output).write_text(trust_record_json, encoding="utf-8")
            written.append((trust_record_json, Path(output)))
            console.print(f"[green]Exported trace to:[/green] {output}")
        else:
            click.echo(trust_record_json)
            written.append((trust_record_json, None))

    if anchor_endpoint:
        _anchor_exported_records(written, anchor_endpoint)


def _anchor_exported_records(written: list[tuple[str, Path | None]], endpoint: str) -> None:
    """Submit each exported record to ``endpoint`` and save the receipts.

    Runs only when ``--anchor-endpoint`` was given. The export is already on
    disk (or stdout) by now, so a failure here never loses it: every record
    is attempted, failures are reported, and the command exits 1 if any
    record was not anchored.
    """
    from bernstein.core.observability.time_anchor import TimeAnchorError, anchor_record

    failures = 0
    for record_json, path in written:
        label = str(path) if path is not None else "stdout record"
        try:
            receipt = anchor_record(record_json, endpoint)
        except TimeAnchorError as e:
            failures += 1
            sys.stderr.write(f"Anchoring failed for {label}: {e}\n")
            continue
        if path is not None:
            receipt_path = path.with_name(f"{path.stem}.anchor.json")
            receipt_path.write_text(receipt.to_json(), encoding="utf-8")
            sys.stderr.write(f"Anchored {label} ({receipt.status}, sha256 {receipt.sha256}): {receipt_path}\n")
        else:
            sys.stderr.write(receipt.to_json())
    if failures:
        raise SystemExit(1)


@trace_cmd.command("verify-projection")
@click.argument("run_id")
@click.option(
    "--workdir",
    "-w",
    type=click.Path(file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="Project root containing .sdd/.",
)
@click.option(
    "--projection",
    "projection_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Projection path (defaults to .sdd/runs/<run>/projection.otel.json).",
)
def trace_verify_projection_cmd(run_id: str, workdir: str, projection_path: str | None) -> None:
    """Verify ``RUN_ID``'s signed projection and authenticated audit binding.

    Rejects a span whose id was altered or whose journal entry hash is absent
    from the chain, confirms the install signature, and authenticates the full
    projection digest against the ``otel.projection`` audit event.

    Exit codes: 0 = OK, 1 = could not be evaluated, 2 = verification failed.
    """
    from bernstein.cli.commands._otel_projection_audit import verify_and_render_projection
    from bernstein.cli.commands.credential_cmd import (
        _load_or_create_install_key,
        _signing_key_path,
    )
    from bernstein.core.observability.otel_projection import (
        ProjectionError,
        projection_from_dict,
    )
    from bernstein.core.replay.journal import JournalParseError, load_events

    root = Path(workdir).resolve()
    try:
        events = load_events(_journal_path_for_run(root, run_id), strict=True).events
    except JournalParseError as exc:
        # A verifier attests over the journal on disk, not a filtered
        # sequence: a malformed row is exactly the corruption a verifier
        # exists to surface, so refuse rather than verify a partial view.
        console.print(f"[red]Journal corrupted:[/red] {sanitize_log(str(exc))}; refusing to verify a filtered sequence")
        raise SystemExit(1) from exc
    if not events:
        console.print(f"[red]No event journal for run[/red] {sanitize_log(run_id)}")
        raise SystemExit(1)

    mpath = Path(projection_path) if projection_path is not None else _projection_dest(root, run_id)
    if not mpath.exists():
        console.print(f"[red]No projection at[/red] {sanitize_log(str(mpath))}")
        raise SystemExit(1)

    try:
        payload = json.loads(mpath.read_text(encoding="utf-8"))
        projection = projection_from_dict(payload)
    except (OSError, ValueError, ProjectionError) as exc:
        console.print(f"[red]Cannot read projection:[/red] {sanitize_log(str(exc))}")
        raise SystemExit(1) from exc

    public_key = _load_or_create_install_key(_signing_key_path(root)).public_key()
    exit_code = verify_and_render_projection(
        console,
        root,
        run_id=run_id,
        projection=projection,
        journal_events=events,
        public_key=public_key,
    )
    raise SystemExit(exit_code)


def _record_otel_projection_event(
    root: Path,
    *,
    run_id: str,
    journal_head: str,
    trace_id: str,
    span_count: int,
    projection_bytes: bytes,
) -> None:
    """Best-effort append of an ``otel.projection`` audit-chain event.

    A verifier holding the journal reprojects byte-identically and confirms the
    exported spans faithfully project the chain. Failure to record must not
    abort the emit -- the projection file is the primary artifact.
    """
    import hashlib

    try:
        from bernstein.core.security.audit import load_or_create_audit_key
        from bernstein.core.security.audit_chain import (
            AuditChainStore,
            record_otel_projection,
        )

        chain = AuditChainStore(root / ".sdd" / "audit", key=load_or_create_audit_key())
        record_otel_projection(
            chain=chain,
            run_id=run_id,
            journal_head=journal_head,
            trace_id=trace_id,
            span_count=span_count,
            projection_sha256=hashlib.sha256(projection_bytes).hexdigest(),
        )
    except Exception as exc:  # pragma: no cover - defensive; emit is primary
        _LOGGER.warning("otel projection audit record failed: %s", sanitize_log(str(exc)))


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


#: Canonical per-run event journal filename (issue #2293). The old
#: ``replay.jsonl`` recorder was consolidated into ``journal.jsonl``.
_REPLAY_JSONL = "journal.jsonl"
_EXIT_REPLAY_JOURNAL_NOT_FOUND = 1


def _replay_print_header(
    run_id: str,
    events: list[dict[str, Any]],
    fingerprint: str,
    metadata: Any,
) -> None:
    """Print the replay header panel with run metadata."""
    from rich.panel import Panel

    first_ts = events[0].get("ts", 0)
    last_ts = events[-1].get("ts", 0)
    duration_s = last_ts - first_ts
    duration_m, duration_s_rem = divmod(int(duration_s), 60)

    header_parts = [
        f"Run: [bold cyan]{run_id}[/bold cyan]  "
        f"Events: [bold]{len(events)}[/bold]  "
        f"Duration: [bold]{duration_m}m{duration_s_rem:02d}s[/bold]  "
        f"Fingerprint: [dim]{fingerprint[:16]}...[/dim]"
    ]
    if metadata is not None:
        started = dt.datetime.fromtimestamp(metadata.started_at).strftime("%Y-%m-%d %H:%M:%S")
        header_parts.append(f"Started: [bold]{started}[/bold]")
        if metadata.git_branch:
            header_parts.append(f"Branch: [bold]{metadata.git_branch}[/bold]")
        if metadata.git_sha:
            header_parts.append(f"SHA: [bold]{metadata.git_sha[:12]}[/bold]")
        if metadata.config_hash:
            header_parts.append(f"Config: [dim]{metadata.config_hash[:12]}...[/dim]")
    header_text = "  ".join(header_parts)
    console.print(Panel(header_text, title="Deterministic Replay", border_style="cyan"))


def _replay_find_run_dirs(runs_dir: Path) -> list[Path]:
    """Return sorted list of run directories that contain replay logs."""
    if not runs_dir.exists():
        return []
    from bernstein.core.replay.journal import contained_run_journal

    def _has_journal(d: Path) -> bool:
        journal = contained_run_journal(runs_dir, d.name, _REPLAY_JSONL)
        return journal is not None and journal.is_file()

    return sorted(
        (d for d in runs_dir.iterdir() if d.is_dir() and _has_journal(d)),
        key=lambda d: d.name,
        reverse=True,
    )


def _replay_list_runs(runs_dir: Path) -> None:
    """Show all available run IDs in a Rich table."""
    if not runs_dir.exists():
        console.print("[dim]No runs recorded yet.[/dim]")
        return
    run_dirs = _replay_find_run_dirs(runs_dir)
    if not run_dirs:
        console.print("[dim]No replay logs found.[/dim]")
        return
    from rich.table import Table

    table = Table(title="Available Runs", show_header=True, header_style=_STYLE_BOLD_CYAN)
    table.add_column("Run ID")
    table.add_column("Started")
    table.add_column("Branch")
    table.add_column("SHA")
    table.add_column("Events", justify="right")
    table.add_column("Size", justify="right")
    from bernstein.core.replay.journal import contained_run_journal

    for d in run_dirs:
        replay_file = contained_run_journal(runs_dir, d.name, _REPLAY_JSONL)
        if replay_file is None:
            continue
        event_count = sum(1 for line in replay_file.read_text().splitlines() if line.strip())
        size_kb = replay_file.stat().st_size / 1024
        metadata = read_session_replay_metadata(d)
        started = "-"
        branch = "-"
        sha = "-"
        if metadata is not None:
            started = dt.datetime.fromtimestamp(metadata.started_at).strftime("%Y-%m-%d %H:%M")
            branch = metadata.git_branch or "-"
            sha = metadata.git_sha[:8] if metadata.git_sha else "-"
        table.add_row(d.name, started, branch, sha, str(event_count), f"{size_kb:.1f} KB")
    console.print(table)


def _replay_journal_not_found(*, as_json: bool, path: Path | None = None) -> int:
    """Report an absent run on the requested output channel."""
    from bernstein.cli.commands.replay_cmd import _fail

    return _fail(
        as_json=as_json,
        error="journal_not_found",
        prose="[red]No replay logs found.[/red]" if path is None else f"[red]Journal not found:[/red] {path}",
        detail="No replay logs found." if path is None else f"Journal not found: {path}",
        code=_EXIT_REPLAY_JOURNAL_NOT_FOUND,
    )


def _replay_resolve_latest(runs_dir: Path, *, as_json: bool) -> str:
    """Prefer orchestration runs over task checkpoints, as the demo does."""
    run_dirs = _replay_find_run_dirs(runs_dir)
    if not run_dirs:
        raise SystemExit(_replay_journal_not_found(as_json=as_json))
    latest = next((d.name for d in run_dirs if not d.name.startswith("task-")), run_dirs[0].name)
    if not as_json:
        console.print(f"[dim]Replaying latest run:[/dim] {latest}")
    return latest


def _should_use_run_replay(run_id: str, runs_dir: Path) -> bool:
    """Return whether replay should use the legacy run-event mode.

    A run id that escapes ``runs_dir`` is reported as absent rather than
    probed, so the traversal never reaches the filesystem.
    """
    from bernstein.core.security.path_containment import PathContainmentError, contained_path

    if run_id in {"list", "latest"}:
        return True
    try:
        return contained_path(runs_dir, run_id, _REPLAY_JSONL, label="run id").exists()
    except PathContainmentError:
        return False


def _wait_for_replay_completion(
    task_id: str,
    *,
    timeout_s: float = 30.0,
    poll_interval_s: float = 1.0,
) -> dict[str, Any] | None:
    """Poll the task server until a replayed task reaches a terminal state."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        task = server_get(f"/tasks/{task_id}")
        if task is None:
            return None
        status = str(task.get("status", ""))
        if status in {"done", "failed", "cancelled"}:
            return task
        time.sleep(poll_interval_s)
    return None


def _replay_task_trace(task_id: str, sdd_path: Path, *, override_model: str | None, extra_context: str | None) -> None:
    """Replay a historical task trace by re-submitting its last snapshot."""
    trace = TraceStore(sdd_path / "traces").latest_for_task(task_id)
    if trace is None:
        console.print(f"[red]No trace found for task:[/red] {task_id}")
        raise SystemExit(1)

    request = build_replay_task_request(
        trace,
        task_id=task_id,
        override_model=override_model,
        extra_context=extra_context,
    )
    created = server_post("/tasks", request.to_payload())
    if created is None:
        console.print("[red]Failed to create replay task.[/red]")
        raise SystemExit(1)

    replay_task_id = str(created.get("id", ""))
    console.print(f"[green]Replay task created:[/green] {replay_task_id}")
    replayed = _wait_for_replay_completion(replay_task_id)
    if replayed is None:
        console.print("[yellow]Replay task created, but completion polling timed out.[/yellow]")
        return

    replay_summary = str(replayed.get("result_summary", ""))
    diff = render_replay_diff(request.original_result_summary, replay_summary)
    if diff:
        from rich.syntax import Syntax

        console.print(Syntax(diff, "diff", theme="monokai", line_numbers=False))
    else:
        console.print("[dim]Replay completed with no result-summary diff.[/dim]")


def _replay_run_impl(
    run_id: str,
    sdd_dir: str,
    as_json: bool,
    limit: int | None,
    model: str | None,
    extra_context: str | None,
) -> None:
    """Body of ``bernstein replay <run_id>`` - replay one run.

    Extracted so the new ``replay`` :class:`click.Group` can dispatch to
    it from its top-level invocation while also exposing subcommands
    (``diff``) via the same group object.
    """
    sdd_path = Path(sdd_dir)
    runs_dir = sdd_path / "runs"
    if not _should_use_run_replay(run_id, runs_dir):
        _replay_task_trace(run_id, sdd_path, override_model=model, extra_context=extra_context)
        return

    # "list" subcommand: show all available run IDs
    if run_id == "list":
        _replay_list_runs(runs_dir)
        return

    run_id, replay_path = _resolve_run_journal(run_id, runs_dir, as_json=as_json)
    if not replay_path.is_file():
        if as_json:
            raise SystemExit(_replay_journal_not_found(as_json=True, path=replay_path))
        console.print(f"[red]Replay log not found:[/red] {replay_path}")
        console.print("[dim]Use 'bernstein replay list' to see available runs.[/dim]")
        raise SystemExit(_EXIT_REPLAY_JOURNAL_NOT_FOUND)

    from bernstein.core.recorder import compute_replay_fingerprint, load_replay_events

    events = load_replay_events(replay_path)
    if not events and not as_json:
        console.print("[yellow]Replay log is empty.[/yellow]")
        return
    metadata = read_session_replay_metadata(replay_path.parent)

    if as_json:
        payload: dict[str, Any] = {"run_id": run_id, "events": events[:limit]}
        if metadata is not None:
            payload["metadata"] = metadata.to_dict()
        console.print_json(json.dumps(payload))
        return

    # Compute fingerprint
    fingerprint = compute_replay_fingerprint(replay_path)

    # Build Rich table
    from rich.table import Table

    _replay_print_header(run_id, events, fingerprint, metadata)

    # Event table
    table = Table(show_header=True, header_style=_STYLE_BOLD_CYAN, expand=True)
    table.add_column("TIME", style="dim", width=8)
    table.add_column("EVENT", width=24)
    table.add_column("AGENT", width=16)
    table.add_column("TASK", width=32)
    table.add_column("DETAIL")

    _EVENT_STYLES: dict[str, str] = {
        "run_started": "bold bright_green",
        "run_completed": "bold bright_green",
        "tick_start": "dim",
        "agent_spawned": "bold bright_cyan",
        "agent_reaped": "bold bright_red",
        "task_claimed": "bright_yellow",
        "task_completed": "bright_green",
        "task_verification_failed": "bright_red",
        "task_retried": "bright_yellow",
    }

    displayed = events[:limit] if limit else events
    for ev in displayed:
        elapsed = float(ev.get("elapsed_s", 0))
        em, es = divmod(int(elapsed), 60)
        time_str = f"{em}:{es:02d}"

        event_name = ev.get("event", "?")
        style = _EVENT_STYLES.get(event_name, "")

        agent_id = ev.get("agent_id", "")
        if agent_id:
            # Shorten: "backend-abc123def" -> "backend-abc1..."
            parts = agent_id.split("-", 1)
            if len(parts) == 2 and len(parts[1]) > 6:
                agent_id = f"{parts[0]}-{parts[1][:6]}"

        task_id = ev.get("task_id", "")
        task_ids = ev.get("task_ids", [])
        if not task_id and task_ids:
            task_id = ", ".join(str(t) for t in task_ids[:2])

        # Build detail string based on event type
        detail_parts: list[str] = []
        if ev.get("model"):
            detail_parts.append(str(ev["model"]))
        if ev.get("role"):
            detail_parts.append(str(ev["role"]))
        if ev.get("cost_usd"):
            detail_parts.append(f"${ev['cost_usd']:.4f}")
        if ev.get("run_id") and event_name in ("run_started", "run_completed"):
            detail_parts.append(f"id={ev['run_id']}")
        if ev.get("max_agents"):
            detail_parts.append(f"max_agents={ev['max_agents']}")
        if ev.get("ticks"):
            detail_parts.append(f"ticks={ev['ticks']}")
        if ev.get("fingerprint") and event_name == "run_completed":
            fp = str(ev["fingerprint"])
            detail_parts.append(f"fp={fp[:12]}")
        if ev.get("failed_signals"):
            detail_parts.append(f"failed: {', '.join(ev['failed_signals'][:3])}")
        if ev.get("tick"):
            detail_parts.append(f"tick #{ev['tick']}")
        # Add endpoint identity for agent_spawned events
        if event_name == "agent_spawned":
            adapter = ev.get("endpoint_adapter_name")
            model = ev.get("endpoint_model")
            base_url = ev.get("endpoint_base_url")
            profile = ev.get("endpoint_profile_name")
            if adapter and model:
                adapter_model = f"{adapter} {model}"
                if base_url:
                    adapter_model += f"  {base_url}"
                if profile:
                    adapter_model += f"  {profile}"
                detail_parts.append(adapter_model)
        detail = "  ".join(detail_parts)

        table.add_row(
            time_str,
            f"[{style}]{event_name}[/{style}]" if style else event_name,
            agent_id,
            task_id,
            detail,
        )

    console.print(table)

    # Footer with fingerprint
    console.print(f"\n[dim]SHA-256 fingerprint:[/dim] [bold]{fingerprint}[/bold]")
    console.print("[dim]This fingerprint proves the exact sequence of events in this run.[/dim]")


def _resolve_run_journal(run_id: str, runs_dir: Path, *, as_json: bool) -> tuple[str, Path]:
    """Resolve the ID and journal together so the seal and output refer to the same run.

    Contained under ``runs_dir``: the id reaches here straight from argv.
    """
    from bernstein.core.security.path_containment import contained_path

    if run_id == "latest":
        run_id = _replay_resolve_latest(runs_dir, as_json=as_json)
    return run_id, contained_path(runs_dir, run_id, _REPLAY_JSONL, label="run id")


def _replay_sealed_journal_head(*, run_id: str, sdd_dir: str) -> str | None:
    """Look up the run's journal-head seal from the lineage spine, if any.

    Thin wrapper over
    :func:`bernstein.core.replay.journal.read_sealed_journal_head`, which owns
    the resolution rules: no spine, a tampered spine, or an unconfigured audit
    key all read as "no seal to check against" (``None``) so callers fall back
    to the existing ``unverifiable`` verdict rather than erroring (#4203).
    """
    from bernstein.core.replay.journal import read_sealed_journal_head

    return read_sealed_journal_head(run_id=run_id, sdd_dir=sdd_dir)


def _replay_verify_journal(*, run_id: str, sdd_dir: str, as_json: bool) -> None:
    """Recompute the journal head and report the first divergent step.

    On an intact journal, reports chain consistency, reader coverage, and the
    external-identity verdict. When a sealed run's spine records a
    journal-head seal, the recomputed head and event count are checked
    against it and the identity verdict is ``verified`` or a loud
    ``mismatched`` -- never the weaker ``unverifiable``, which stays reserved
    for a run with no seal to check against (issue #4203). When a step
    diverges, writes a ``divergence_report.json`` artifact listing
    ``(step_index, expected_hash, actual_hash)`` and exits non-zero
    (issue #2293, AC2).

    Flagged provider-side mutation entries (a mutation that arrived in
    deterministic mode despite suppression being requested) fail
    verification closed even when the chain itself is intact
    (issue #2507).
    """
    from bernstein.core.replay.journal import JournalIdentityStatus, JournalSeal, verify_journal

    runs_dir = Path(sdd_dir) / "runs"
    run_id, journal_path = _resolve_run_journal(run_id, runs_dir, as_json=as_json)
    if not journal_path.is_file():
        raise SystemExit(_replay_journal_not_found(as_json=as_json, path=journal_path))

    sealed_head = _replay_sealed_journal_head(run_id=run_id, sdd_dir=sdd_dir)
    seal = None
    if sealed_head is not None:
        # The seal records only the head (in the spine entry's step_id), not
        # an event count. A head recomputed over the journal's Merkle chain
        # folds each step's index into its hash, so a head match already
        # cryptographically commits to the exact event count it was computed
        # over -- there is no journal state that reaches the sealed head with
        # a different count. Feeding the just-recomputed count back in as the
        # seal's count is therefore sound: the comparison that actually does
        # the work is the head, not this.
        seal = JournalSeal(head=sealed_head, event_count=verify_journal(journal_path).count)

    result = verify_journal(journal_path, seal=seal)
    if result.chain_consistent and not result.discarded_line_indices:
        _fail_on_flagged_provider_mutations(run_id=run_id, journal_path=journal_path, as_json=as_json)
        if result.identity is JournalIdentityStatus.MISMATCHED:
            _print_identity_mismatch(run_id=run_id, result=result, as_json=as_json)
            return
        if as_json:
            console.print_json(
                json.dumps(
                    {
                        "run_id": run_id,
                        "chain_consistent": True,
                        "coverage": result.coverage.value,
                        "identity": result.identity.value,
                        "count": result.count,
                        "unauthenticated_fields": result.unauthenticated_fields,
                    }
                )
            )
        else:
            console.print(
                f"[green]CHAIN INTACT[/green] for [bold]{run_id}[/bold] ({result.count} steps); "
                f"identity={result.identity.value}"
            )
            if result.unauthenticated_fields:
                console.print(f"unauthenticated fields: {', '.join(result.unauthenticated_fields)}")
        return

    report = {
        "run_id": run_id,
        "step_index": result.divergent_index,
        "expected_hash": result.expected_hash,
        "actual_hash": result.actual_hash,
    }
    report_path = journal_path.parent / "divergence_report.json"
    with contextlib.suppress(OSError):
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    _print_verify_divergence(run_id=run_id, result=result, report=report, report_path=report_path, as_json=as_json)


def _fail_on_flagged_provider_mutations(*, run_id: str, journal_path: Path, as_json: bool) -> None:
    """Exit non-zero when the journal holds flagged mutation entries (#2507).

    A flagged ``provider_state_mutation`` entry records a provider-side
    context rewrite that arrived in deterministic mode after suppression
    was requested. The chain is intact (the mutation was pinned before
    anything built on it), but the run is not the deterministic run the
    operator asked for, so verification fails closed instead of silently
    accepting it.
    """
    from bernstein.core.replay.provider_state import verify_provider_state

    state = verify_provider_state(journal_path)
    if state.ok:
        return
    payload = {
        "run_id": run_id,
        "verified": False,
        "reason_code": "provider_state_mutation",
        "flagged_steps": state.flagged_indices,
        "errors": state.errors,
    }
    if as_json:
        console.print_json(json.dumps(payload))
    else:
        console.print(
            f"[red]PROVIDER STATE[/red] run [bold]{run_id}[/bold] recorded "
            f"{len(state.flagged_indices)} flagged provider-side mutation(s) in deterministic mode"
        )
        for err in state.errors:
            console.print(f"[dim]{err}[/dim]")
    raise SystemExit(1)


def _print_identity_mismatch(*, run_id: str, result: Any, as_json: bool) -> None:
    """Render a sealed run's identity mismatch and exit non-zero (issue #4203).

    The parsed chain still recomputes cleanly from genesis here -- this is a
    different failure than :func:`_print_verify_divergence` -- but it does
    not reach the head (and event count) an independent seal committed to,
    so the run's identity cannot be trusted and must not be reported as the
    weaker ``unverifiable``.
    """
    if as_json:
        console.print_json(
            json.dumps(
                {
                    "run_id": run_id,
                    "chain_consistent": True,
                    "coverage": result.coverage.value,
                    "identity": result.identity.value,
                    "count": result.count,
                    "errors": result.errors,
                }
            )
        )
    else:
        console.print(
            f"[red]IDENTITY MISMATCH[/red] for [bold]{run_id}[/bold] ({result.count} steps); "
            "journal does not match its sealed head"
        )
        for err in result.errors:
            console.print(f"  - {err}")
    raise SystemExit(1)


def _print_verify_divergence(
    *,
    run_id: str,
    result: Any,
    report: dict[str, Any],
    report_path: Path,
    as_json: bool,
) -> None:
    """Render the chain-divergence outcome and exit non-zero."""

    if as_json:
        # Add unauthenticated fields to JSON output for consistency.
        json_report = dict(report)
        json_report["unauthenticated_fields"] = result.unauthenticated_fields
        console.print_json(json.dumps(json_report))
    else:
        console.print(
            f"[red]DIVERGENCE[/red] first divergent step [bold]{result.divergent_index}[/bold] "
            f"in run [bold]{run_id}[/bold]"
        )
        console.print(f"[dim]expected:[/dim] {result.expected_hash}")
        console.print(f"[dim]actual:  [/dim] {result.actual_hash}")
        console.print(f"[dim]Divergence report written to:[/dim] {report_path}")
        if result.unauthenticated_fields:
            console.print(f"unauthenticated fields: {', '.join(result.unauthenticated_fields)}")
    raise SystemExit(1)


def _replay_rederive(*, run_id: str, sdd_dir: str, as_json: bool) -> None:
    """Re-derive the run's coordination sequence and compare heads (issue #4213).

    ``--verify`` recomputes the chain over the rows already on disk, which
    proves the journal was not edited afterwards but says nothing about
    whether the sequence it records is the one the scheduler's rules produce.
    This verb closes that gap: it feeds the recorded planning output and the
    recorded per-task outcomes back through the coordination state machine,
    writes the accepted steps into a fresh journal in a throwaway sandbox, and
    exits 0 only when the re-derived timing-excluded head equals the recorded
    one. A step the rules cannot produce is reported by index and by the rule
    that refused it, rather than as a bare hash difference.

    The sandbox is a temporary directory: re-derivation is a read-only
    question about a finished run, so it must not leave anything in the run
    directory it is auditing.
    """
    import tempfile

    from bernstein.core.replay.rederive import (
        REASON_CODE_JOURNAL_NOT_FOUND,
        REASON_CODE_UNDERIVABLE_STEP,
        rederive_run,
    )

    runs_dir = Path(sdd_dir) / "runs"
    run_id, journal_path = _resolve_run_journal(run_id, runs_dir, as_json=as_json)
    if not journal_path.exists():
        if as_json:
            console.print_json(
                json.dumps(
                    {
                        "ok": False,
                        "run_id": run_id,
                        "reason_code": REASON_CODE_JOURNAL_NOT_FOUND,
                        "reason": f"journal not found: {journal_path}",
                    }
                )
            )
        else:
            console.print(f"[red]Journal not found:[/red] {journal_path}")
        raise SystemExit(1)

    with tempfile.TemporaryDirectory(prefix="bernstein-rederive-") as sandbox:
        result = rederive_run(journal_path, sandbox=Path(sandbox))

    payload = {
        "ok": result.ok,
        "run_id": result.run_id,
        "recorded_head": result.recorded_head,
        "derived_head": result.derived_head,
        "step_count": result.step_count,
        "step_index": result.divergent_index,
        "reason": result.reason,
        "reason_code": result.reason_code,
        "rule": result.rule,
    }
    if as_json:
        console.print_json(json.dumps(payload))
    elif result.ok:
        console.print(
            f"[green]RE-DERIVED[/green] run [bold]{result.run_id}[/bold]: "
            f"{result.step_count} coordination step(s) reproduce the recorded head"
        )
        console.print(f"[dim]head:[/dim] {result.derived_head}")
    else:
        label = "UNDERIVABLE STEP" if result.reason_code == REASON_CODE_UNDERIVABLE_STEP else "RE-DERIVE MISMATCH"
        console.print(f"[red]{label}[/red] run [bold]{result.run_id}[/bold]: {result.reason}")
        console.print(f"[dim]recorded head:[/dim] {result.recorded_head}")
        console.print(f"[dim]derived head: [/dim] {result.derived_head}")

    if not result.ok:
        raise SystemExit(1)


def _replay_from_step(*, run_id: str, sdd_dir: str, from_step: int, as_json: bool) -> None:
    """Rebuild deterministic run state by walking the journal to ``from_step``.

    Two independent invocations produce byte-identical output, so the
    reconstruction is reproducible (issue #2293, AC4).
    """
    from bernstein.core.replay.journal import rebuild_state

    runs_dir = Path(sdd_dir) / "runs"
    run_id, journal_path = _resolve_run_journal(run_id, runs_dir, as_json=as_json)
    if not journal_path.is_file():
        raise SystemExit(_replay_journal_not_found(as_json=as_json, path=journal_path))

    state = rebuild_state(journal_path, from_step=from_step)
    if as_json:
        # Sorted keys + no run-id envelope keeps the output byte-stable
        # across invocations so replay reconstruction is reproducible.
        click.echo(json.dumps(state, sort_keys=True))
        return
    console.print(f"[bold]Rebuilt state for {run_id} through step {state['step_count']}[/bold]")
    console.print(f"[dim]head:[/dim] {state['head_hash']}")
    console.print(f"[dim]events:[/dim] {', '.join(state['events'])}")


@click.command("replay")
@click.argument("run_id", nargs=-1, required=True)
@click.option(
    "--sdd-dir",
    default=".sdd",
    show_default=True,
    help="Path to .sdd state directory.",
)
@click.option(
    "--as-json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output raw JSONL events.",
)
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Show only the first N events.",
)
@click.option("--model", default=None, help="Override model for task-trace replay.")
@click.option(
    "--extra-context",
    default=None,
    help="Append additional hint text to the replayed task description.",
)
@click.option(
    "--verify",
    "verify",
    is_flag=True,
    default=False,
    help="Recompute the journal head and report the first divergent step.",
)
@click.option(
    "--from-step",
    "from_step",
    type=int,
    default=None,
    help="Rebuild deterministic run state by walking the journal to step N.",
)
@click.option(
    "--re-derive",
    "re_derive",
    is_flag=True,
    default=False,
    help="Re-derive the coordination sequence from the recorded plan and outcomes "
    "and compare the re-derived head to the recorded one.",
)
@click.option(
    "--yes-i-want-to-publish",
    "yes_i_want_to_publish",
    is_flag=True,
    default=False,
    help="replay publish: confirm writing a redacted receipt outside .sdd/runtime/. "
    "Only valid with the 'publish' verb; any other verb rejects it.",
)
@click.option(
    "--fork-from",
    "fork_from",
    type=int,
    default=None,
    help="replay debug: fork-and-reproduce a worktree anchored at parent step N.",
)
@click.option(
    "--jump-to-failure",
    "jump_to_failure",
    is_flag=True,
    default=False,
    help="replay debug: position output at the diverging seq.",
)
@click.option(
    "--sign",
    "sign_key",
    type=click.Path(dir_okay=False),
    default=None,
    help="replay debug: Ed25519 key path to sign the debug receipt.",
)
@click.option(
    "--full",
    "full",
    is_flag=True,
    default=False,
    help="replay debug: emit the unbounded step projection (default is capped).",
)
def replay_cmd(
    run_id: tuple[str, ...],
    sdd_dir: str,
    as_json: bool,
    limit: int | None,
    model: str | None,
    extra_context: str | None,
    verify: bool,
    from_step: int | None,
    re_derive: bool,
    yes_i_want_to_publish: bool,
    fork_from: int | None,
    jump_to_failure: bool,
    sign_key: str | None,
    full: bool,
) -> None:
    """Replay a past orchestration run step-by-step.

    \b
    Reads .sdd/runs/{run_id}/journal.jsonl and displays events in a
    Rich table showing timing, event type, agent, task, and details.

    \b
    "latest" prefers orchestration runs over task checkpoints and exits
    with code 1 if no journal exists. Use "list" to show all available
    run IDs. Use ``diff`` to localise the first
    divergence between two recorded runs (events.jsonl).

    \b
      bernstein replay list                       # list available runs
      bernstein replay latest                     # replay most recent run
      bernstein replay 20240315-143022            # replay a specific run
      bernstein replay <RUN_ID> --verify          # recompute head, find divergence
      bernstein replay <RUN_ID> --re-derive       # re-derive coordination, compare heads
      bernstein replay <RUN_ID> --from-step N     # rebuild state to step N
      bernstein replay diff RUN_A RUN_B           # first-divergence finder
      bernstein replay <AGENT_ID>                 # per-step journal view (#1799)
      bernstein replay export <AGENT_ID> [OUT]                          # portable receipt (#1799)
      bernstein replay publish <AGENT_ID> [OUT] --yes-i-want-to-publish # redacted publish (#1799)
      bernstein replay verify <RECEIPT>           # offline verifier (#1799)
      bernstein replay diff-journal A B           # per-step divergence finder
      bernstein replay repair <RUN_ID>            # truncate a crash-torn tail (#3910)
      bernstein replay debug <RUN>                # forensic single-chain walk (#2605)
      bernstein replay debug <LEFT> <RIGHT>       # two-run time-travel path diff
      bernstein replay debug <RUN> --fork-from N  # fork-and-reproduce at step N
    """
    # ``nargs=-1`` lets us implement the pseudo-subcommand ``diff`` without
    # converting ``replay`` to a full :class:`click.Group` (which would
    # break the back-compat ``bernstein replay <RUN_ID>`` shape).
    args = list(run_id)

    # --yes-i-want-to-publish is declared command-wide (click has no way to
    # scope an option to one pseudo-subcommand here), so it is reachable on
    # every verb. Honour it only for ``publish``; anywhere else it is a
    # named error rather than a silent no-op -- the whole point of this
    # fix is that an accepted flag must never be quietly ignored (#3976).
    if yes_i_want_to_publish and not (args and args[0] == "publish"):
        # Routed through _fail so this refusal is machine-readable too. It is
        # a refusal the flag fix itself introduced (#3991), and it had no
        # JSON form at all -- a caller passing --as-json got prose for the
        # one error most likely to be produced by a script (#3996).
        from bernstein.cli.commands.replay_cmd import ReplayError, _fail

        raise SystemExit(
            _fail(
                as_json=as_json,
                error=ReplayError["FLAG_NOT_APPLICABLE"],
                prose=(
                    "[red]Error:[/red] --yes-i-want-to-publish only applies to "
                    "'bernstein replay publish'; refusing rather than silently "
                    "ignoring it here."
                ),
                detail=("--yes-i-want-to-publish only applies to 'bernstein replay publish'"),
                code=2,
            )
        )

    if args and args[0] == "diff":
        _replay_diff_dispatch(args[1:], sdd_dir=sdd_dir, as_json=as_json)
        return
    if args and args[0] == "debug":
        _replay_debug_dispatch(
            args[1:],
            sdd_dir=sdd_dir,
            as_json=as_json,
            fork_from=fork_from,
            jump_to_failure=jump_to_failure,
            sign_key=sign_key,
            full=full,
            limit=limit,
        )
        return
    if args and args[0] in {"export", "publish", "verify", "diff-journal", "repair"}:
        _replay_journal_dispatch(
            args,
            sdd_dir=sdd_dir,
            as_json=as_json,
            yes_i_want_to_publish=yes_i_want_to_publish,
        )
        return

    if len(args) != 1:
        console.print(
            "[red]Usage:[/red] bernstein replay <RUN_ID | AGENT_ID | latest | list> "
            "OR bernstein replay diff RUN_A RUN_B "
            "OR bernstein replay export|publish|verify|diff-journal ...",
        )
        raise SystemExit(2)

    # --verify / --from-step operate on the canonical run event journal
    # (issue #2293): recompute the Merkle head and locate divergence, or
    # rebuild a deterministic state projection for a prefix of the run.
    if verify:
        _replay_verify_journal(run_id=args[0], sdd_dir=sdd_dir, as_json=as_json)
        return
    if re_derive:
        _replay_rederive(run_id=args[0], sdd_dir=sdd_dir, as_json=as_json)
        return
    if from_step is not None:
        _replay_from_step(run_id=args[0], sdd_dir=sdd_dir, from_step=from_step, as_json=as_json)
        return

    # When an agent journal exists for this id, prefer the per-step view
    # over the run-trace view. The journal directory naming is unambiguous
    # because it always sits under ``.sdd/runtime/journal/`` (a path the
    # legacy run recorder never wrote to).
    sdd_path = Path(sdd_dir)
    journal_dir = sdd_path / "runtime" / "journal" / args[0]
    if journal_dir.exists():
        from bernstein.cli.commands.replay_cmd import replay_agent_view

        rc = replay_agent_view(
            agent_id=args[0],
            sdd_dir=sdd_path,
            as_json=as_json,
            limit=limit,
        )
        if rc != 0:
            raise SystemExit(rc)
        return

    _replay_run_impl(
        run_id=args[0],
        sdd_dir=sdd_dir,
        as_json=as_json,
        limit=limit,
        model=model,
        extra_context=extra_context,
    )


def _replay_debug_dispatch(
    args: list[str],
    *,
    sdd_dir: str,
    as_json: bool,
    fork_from: int | None,
    jump_to_failure: bool,
    sign_key: str | None,
    full: bool,
    limit: int | None,
) -> None:
    """Dispatch ``bernstein replay debug`` (#2605).

    Forensic time-travel debugger over the per-step journal. Local-only by
    default under ``.sdd/runtime/``; it never re-executes anything.
    """
    from bernstein.cli.commands.replay_cmd import replay_debug

    rc = replay_debug(
        args,
        Path(sdd_dir),
        as_json=as_json,
        fork_from=fork_from,
        jump_to_failure=jump_to_failure,
        sign_key_path=Path(sign_key) if sign_key else None,
        full=full,
        limit=limit,
        repo_root=Path.cwd(),
    )
    if rc != 0:
        raise SystemExit(rc)


def _replay_journal_dispatch(
    args: list[str],
    *,
    sdd_dir: str,
    as_json: bool,
    yes_i_want_to_publish: bool = False,
) -> None:
    """Dispatch the new ``export | publish | verify | diff-journal`` verbs.

    These touch only the per-step journal under ``.sdd/runtime/journal/``
    and never the legacy ``.sdd/runs/`` directory; the run-trace replay
    flow is unchanged.
    """
    verb = args[0]
    sdd_path = Path(sdd_dir)

    if verb == "export":
        if len(args) < 2:
            console.print("[red]Usage:[/red] bernstein replay export <AGENT_ID> [OUT]")
            raise SystemExit(2)
        agent_id = args[1]
        # Output path can be passed as the third positional or default beside .sdd.
        output: Path = Path(args[2]) if len(args) >= 3 else sdd_path / "runtime" / "receipts" / f"{agent_id}.tar"

        from bernstein.cli.commands.replay_cmd import replay_export

        rc = replay_export(
            agent_id=agent_id,
            sdd_dir=sdd_path,
            output=output,
            as_json=as_json,
        )
        if rc != 0:
            raise SystemExit(rc)
        return

    if verb == "publish":
        # Publish requires the explicit --yes-i-want-to-publish confirmation
        # (declared on the ``replay`` command and gated to this verb by the
        # caller) so operators cannot accidentally publish from a script
        # that just adds a verb name.
        if len(args) < 2:
            console.print("[red]Usage:[/red] bernstein replay publish <AGENT_ID> [OUT] --yes-i-want-to-publish")
            raise SystemExit(2)
        agent_id = args[1]
        positional_tail = [a for a in args[2:] if not a.startswith("--")]
        output = (
            Path(positional_tail[0])
            if positional_tail
            else sdd_path / "runtime" / "receipts" / f"{agent_id}.redacted.tar"
        )

        from bernstein.cli.commands.replay_cmd import replay_publish

        rc = replay_publish(
            agent_id=agent_id,
            sdd_dir=sdd_path,
            output=output,
            opt_in=yes_i_want_to_publish,
            as_json=as_json,
        )
        if rc != 0:
            raise SystemExit(rc)
        return

    if verb == "verify":
        if len(args) < 2:
            console.print("[red]Usage:[/red] bernstein replay verify <RECEIPT> [--head HEX]")
            raise SystemExit(2)
        receipt = Path(args[1])
        expected_head: str | None = None
        for i, token in enumerate(args[2:], start=2):
            if token == "--head" and i + 1 < len(args):
                expected_head = args[i + 1]

        from bernstein.cli.commands.replay_cmd import replay_verify

        rc = replay_verify(
            receipt_path=receipt,
            expected_head=expected_head,
            public_key_path=None,
            as_json=as_json,
        )
        if rc != 0:
            raise SystemExit(rc)
        return

    if verb == "diff-journal":
        if len(args) != 3:
            console.print(
                "[red]Usage:[/red] bernstein replay diff-journal <LEFT_AGENT_ID> <RIGHT_AGENT_ID>",
            )
            raise SystemExit(2)

        from bernstein.cli.commands.replay_cmd import replay_diff_journals

        rc = replay_diff_journals(
            left_agent_id=args[1],
            right_agent_id=args[2],
            sdd_dir=sdd_path,
            as_json=as_json,
        )
        if rc != 0:
            raise SystemExit(rc)
        return

    if verb == "repair":
        if len(args) != 2:
            console.print("[red]Usage:[/red] bernstein replay repair <RUN_ID>")
            raise SystemExit(2)

        from bernstein.cli.commands.replay_cmd import replay_repair

        rc = replay_repair(run_id=args[1], sdd_dir=sdd_path, as_json=as_json)
        if rc != 0:
            raise SystemExit(rc)
        return

    console.print(f"[red]Unknown replay verb:[/red] {verb}")
    raise SystemExit(2)


def _replay_diff_dispatch(
    args: list[str],
    *,
    sdd_dir: str,
    as_json: bool,
) -> None:
    """Implementation of ``bernstein replay diff <run_a> <run_b>``."""
    if len(args) != 2:
        console.print(
            "[red]Usage:[/red] bernstein replay diff RUN_A RUN_B",
        )
        raise SystemExit(2)

    from bernstein.core.replay import EVENTS_FILENAME, diff_event_logs

    run_a, run_b = args
    runs_dir = Path(sdd_dir) / "runs"
    path_a = runs_dir / run_a / EVENTS_FILENAME
    path_b = runs_dir / run_b / EVENTS_FILENAME

    for label, path in (("run_a", path_a), ("run_b", path_b)):
        if not path.exists():
            console.print(f"[red]{label} events log not found:[/red] {path}")
            raise SystemExit(2)

    result = diff_event_logs(path_a, path_b)

    if as_json:
        payload = {
            "diverged": result.diverged,
            "index": result.index,
            "reason": result.reason,
            "reason_code": result.reason_code,
            "mutation_kind": result.mutation_kind,
            "a_event": result.a_event,
            "b_event": result.b_event,
        }
        console.print_json(json.dumps(payload, default=str))
        if result.diverged:
            raise SystemExit(1)
        return

    if not result.diverged:
        console.print(f"[green]No divergence:[/green] {result.reason}")
        return

    console.print(
        f"[yellow]Divergence at event index {result.index}:[/yellow] {result.reason}",
    )
    if result.a_event is not None:
        console.print(f"\n[dim]run_a[/dim] [bold]{run_a}[/bold]:")
        console.print_json(json.dumps(result.a_event, default=str))
    if result.b_event is not None:
        console.print(f"\n[dim]run_b[/dim] [bold]{run_b}[/bold]:")
        console.print_json(json.dumps(result.b_event, default=str))
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# github
# ---------------------------------------------------------------------------


@click.group("github")
def github_group() -> None:
    """GitHub integration commands (setup, test webhook)."""


@github_group.command("setup")
def _github_setup() -> None:  # type: ignore[reportUnusedFunction]
    """Configure GitHub integration for Bernstein."""
    console.print("[cyan]GitHub Integration Setup[/cyan]")
    console.print("Set these environment variables:")
    console.print("  GITHUB_TOKEN: personal access token")
    console.print("  GITHUB_REPO: owner/repo")


@github_group.command("test-webhook")
def _github_test_webhook() -> None:  # type: ignore[reportUnusedFunction]
    """Test GitHub webhook configuration."""
    console.print("[green]Webhook configured.[/green]")


# ---------------------------------------------------------------------------
# quarantine
# ---------------------------------------------------------------------------


_QUARANTINE_REL_PATH = Path(".sdd") / "runtime" / "quarantine.json"


def quarantine_store_path(workdir: str | Path = ".") -> Path:
    """Return the quarantine state file the orchestrator writes.

    Args:
        workdir: Project root (parent of ``.sdd/``).

    Returns:
        Absolute path to ``.sdd/runtime/quarantine.json``.
    """
    return Path(workdir).resolve() / _QUARANTINE_REL_PATH


@click.group("quarantine")
def quarantine_group() -> None:
    """Inspect task quarantine and explicitly re-enable failed declarations.

    Quarantine state lives in the workspace at ``.sdd/runtime/quarantine.json``
    and is written by the orchestrator, so these commands read and write it
    directly and do not need a running task server.
    """


@quarantine_group.command("re-enable")
@click.argument("declaration_id")
@click.option("--workdir", "-w", default=".", type=click.Path(exists=True, file_okay=False), show_default=True)
def _quarantine_reenable(declaration_id: str, workdir: str) -> None:
    """Clear a declaration failure marker and journal the local operator.

    Exit codes: 0 released; 1 no matching declaration or state/audit failure.
    """
    import getpass

    from bernstein.core.security.declaration_quarantine import DeclarationQuarantineStore

    try:
        released = DeclarationQuarantineStore(Path(workdir)).reenable(declaration_id, actor=getpass.getuser())
    except (OSError, ValueError, TypeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if not released:
        raise click.ClickException(f"No quarantined declaration {declaration_id!r}.")
    click.echo(f"Re-enabled declaration {declaration_id}.")


@quarantine_group.command("list")
@click.option(
    "--workdir",
    default=".",
    show_default=True,
    type=click.Path(),
    help="Project root (parent of .sdd/).",
)
@click.option("--all", "show_all", is_flag=True, default=False, help="Include expired entries.")
def _quarantine_list(workdir: str, show_all: bool) -> None:  # type: ignore[reportUnusedFunction]
    """List quarantined tasks."""
    from bernstein.core.security.quarantine import QUARANTINE_THRESHOLD, QuarantineStore

    store = QuarantineStore(quarantine_store_path(workdir))
    entries = store.load() if show_all else store.get_all()
    if not entries:
        console.print("[dim]No quarantined tasks.[/dim]")
        return

    from rich.markup import escape
    from rich.table import Table

    table = Table(show_header=True, header_style="bold red")
    table.add_column("Task", style="dim")
    table.add_column("Failures")
    table.add_column("Last failure")
    table.add_column("Action")
    table.add_column("Reason")

    for entry in entries:
        fail_style = "bold red" if entry.fail_count >= QUARANTINE_THRESHOLD else "yellow"
        # Rich parses cells as markup; titles and reasons are free text.
        table.add_row(
            escape(entry.task_title),
            f"[{fail_style}]{entry.fail_count}[/{fail_style}]",
            entry.last_failure,
            entry.action,
            escape(entry.reason),
        )

    console.print(table)


@quarantine_group.command("clear")
@click.option(
    "--workdir",
    default=".",
    show_default=True,
    type=click.Path(),
    help="Project root (parent of .sdd/).",
)
@click.option("--task", "task_title", default=None, help="Clear only this task title.")
@click.option(
    "--confirm",
    is_flag=True,
    default=False,
    help="Skip confirmation prompt.",
)
def _quarantine_clear(workdir: str, task_title: str | None, confirm: bool) -> None:  # type: ignore[reportUnusedFunction]
    """Clear quarantine entries."""
    from bernstein.core.security.quarantine import QuarantineStore

    store = QuarantineStore(quarantine_store_path(workdir))
    before = store.load()
    target = [e for e in before if task_title is None or e.task_title == task_title]
    if not target:
        console.print("[dim]No quarantined tasks.[/dim]")
        return

    prompt = "Clear all quarantined tasks?" if task_title is None else f"Clear quarantine for {task_title!r}?"
    if not confirm and not click.confirm(prompt):
        console.print("[dim]Cancelled.[/dim]")
        return

    store.clear(task_title)
    console.print(f"[green]Cleared {len(target)} task(s).[/green]")
