"""Pre-flight checks: validate CLI, API key, port availability before bootstrap.

These checks run before any system state is modified, ensuring we fail fast
with actionable error messages if prerequisites are missing.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from rich.console import Console

if TYPE_CHECKING:
    from collections.abc import Mapping

from bernstein.core.defaults import QWEN_INSTALL_HINT

logger = logging.getLogger(__name__)

console = Console()


# Use ASCII-safe symbols on Windows with legacy encoding
def _safe_symbol(unicode_char: str, ascii_fallback: str) -> str:
    """Return unicode_char if encodable, else ascii_fallback."""
    if sys.platform == "win32":
        try:
            unicode_char.encode(sys.stdout.encoding or "utf-8")
        except (UnicodeEncodeError, LookupError):
            return ascii_fallback
    return unicode_char


_CHECK = _safe_symbol("✓", "+")
_ARROW = _safe_symbol("↳", "->")

#: What an operator is told when no adapter resolves. Every flag it names has to
#: be a flag of the ``bernstein`` command, because that is what the reader typed
#: and what they will check against ``bernstein --help``. The orchestrator
#: subprocess's own ``--adapter`` argparse flag is not reachable from there;
#: naming it sent readers looking for an option that does not exist (#3526).
#: ``tests/unit/test_adapter_fatal_message.py`` resolves each flag here against
#: the registered CLI, so the text cannot drift back.
#:
#: Defined here rather than in ``orchestrator`` so the pre-flight check can print
#: it without importing the orchestrator module. The orchestrator re-exports it.
NO_ADAPTER_CONFIGURED = (
    "FATAL: no adapter configured. Bernstein does not default to Claude - "
    "pass --cli (e.g. --cli codex), set BERNSTEIN_ADAPTER, or set 'cli' in bernstein.yaml. "
    "Run 'bernstein integrations list --installed' to see which adapters resolve here."
)

# Binary install hints for each supported CLI adapter.
_CLI_INSTALL_HINT: dict[str, str] = {
    "claude": "https://claude.ai/code",
    "codex": "npm install -g @openai/codex",
    "gemini": "npm install -g @google/gemini-cli",
    "qwen": QWEN_INSTALL_HINT,
}

# Primary API key env var(s) per adapter.
_CLI_API_KEY_ENV: dict[str, str] = {
    "claude": "ANTHROPIC_API_KEY",
    "codex": "OPENAI_API_KEY",
    "gemini": "GOOGLE_API_KEY",
}

# Qwen supports multiple providers; any one of these is sufficient.
_QWEN_API_KEY_VARS: tuple[str, ...] = (
    "OPENROUTER_API_KEY_PAID",
    "OPENROUTER_API_KEY_FREE",
    "OPENAI_API_KEY",
    "TOGETHERAI_USER_KEY",
    "OXen_API_KEY",
    "G4F_API_KEY",
)


def _resolve_cli_binary(cli: str) -> str:
    """Resolve an adapter registry name (e.g. ``q_dev``, ``cursor``) to its CLI binary."""
    from bernstein.adapters.report import _binary_for_adapter

    binary = _binary_for_adapter(cli)
    if binary == cli:
        return {"charm": "crush", "copilot": "gh", "cursor": "cursor-agent", "iac": "terraform"}.get(cli, binary)
    return binary


def _check_binary(cli: str, *, env: Mapping[str, str] | None = None) -> None:
    """Exit with an actionable message if the CLI binary is not in PATH.

    Args:
        cli: Adapter name (e.g. "claude", "codex", "gemini", "qwen", "q_dev").
        env: Optional environment mapping containing PATH to resolve binary from.

    Raises:
        SystemExit: If the binary is not found.
    """
    from bernstein.cli.errors import BernsteinError

    binary = _resolve_cli_binary(cli)
    if not binary:
        return
    path_val = env.get("PATH") if env is not None else None
    if shutil.which(binary, path=path_val) is None:
        _abort_if_unknown_adapter(cli)
        hint = _CLI_INSTALL_HINT.get(cli, f"See documentation for {binary!r}")
        BernsteinError(
            what=f"{binary!r} not found in PATH",
            why=f"The {cli} CLI adapter is required but not installed",
            fix=f"Install: {hint}",
        ).print()
        raise SystemExit(1)


def _abort_if_unknown_adapter(cli: str) -> None:
    """Exit when *cli* names no adapter, with the name that was probably meant.

    There is nothing to install for a misspelt ``role_model_policy.<role>.cli``.
    """
    from bernstein.adapters.registry import (
        adapter_name_for_provider,
        closest_adapter_name,
        removed_adapter_message,
        selectable_adapter_names,
    )
    from bernstein.cli.errors import BernsteinError

    if cli in selectable_adapter_names() or adapter_name_for_provider(cli, "") is not None:
        return
    closest = closest_adapter_name(cli)
    BernsteinError(
        what=f"Unknown adapter {cli!r}",
        why="No CLI adapter has this name or alias",
        fix=removed_adapter_message(cli)
        or (f"Did you mean {closest!r}? " if closest else "") + "Run 'bernstein adapters list' to see every adapter",
    ).print()
    raise SystemExit(1)


def _claude_has_oauth_session(*, env: Mapping[str, str] | None = None) -> bool:
    """Check the sign-in state visible to a spawned Claude Code worker."""
    from bernstein.core.agents.spawner_env import build_spawner_env

    worker_env = build_spawner_env("claude", base_env=env)
    binary = shutil.which("claude", path=worker_env.get("PATH", ""))
    if binary is None:
        return False
    try:
        result = subprocess.run(
            [binary, "auth", "status", "--json"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=5,
            env=worker_env,
        )
        if result.returncode != 0:
            return False
        status = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return isinstance(status, dict) and status.get("loggedIn") is True


def _gemini_has_gcloud_auth() -> bool:
    """Check if Gemini CLI can authenticate via gcloud Application Default Credentials.

    Runs ``gcloud auth list`` and looks for an active account.

    Returns:
        True if an active gcloud account is detected.
    """
    with suppress(subprocess.TimeoutExpired, OSError):
        result = subprocess.run(
            ["gcloud", "auth", "list", "--format=value(account,status)"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return False
        # Output lines like "user@example.com ACTIVE"
        for line in result.stdout.strip().splitlines():
            if "ACTIVE" in line.upper():
                return True
    return False


def gemini_has_auth(env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Check all supported Gemini authentication methods.

    Checks (in order):
    1. ``GEMINI_API_KEY`` env var
    2. ``GOOGLE_API_KEY`` env var
    3. ``GOOGLE_APPLICATION_CREDENTIALS`` env var
    4. ``gcloud auth`` (Application Default Credentials)
    5. ``~/.config/gemini/`` config directory

    Returns:
        Tuple of (authenticated, method_description).
    """
    source_env = env if env is not None else os.environ
    if source_env.get("GEMINI_API_KEY"):
        return True, "GEMINI_API_KEY"
    if source_env.get("GOOGLE_API_KEY"):
        return True, "GOOGLE_API_KEY"
    if source_env.get("GOOGLE_APPLICATION_CREDENTIALS"):
        creds_path = source_env["GOOGLE_APPLICATION_CREDENTIALS"]
        if Path(creds_path).exists():
            return True, "GOOGLE_APPLICATION_CREDENTIALS"
    if _gemini_has_gcloud_auth():
        return True, "gcloud auth"
    # Gemini CLI native auth: ~/.gemini/google_accounts.json
    _accounts_file = Path.home() / ".gemini" / "google_accounts.json"
    if _accounts_file.exists():
        with suppress(Exception):
            import json as _json

            _data = _json.loads(_accounts_file.read_text())
            _active = _data.get("active", "")
            if _active:
                return True, f"Google OAuth ({_active})"
    config_dir = Path.home() / ".config" / "gemini"
    if config_dir.exists() and any(config_dir.iterdir()):
        return True, "config"
    return False, ""


def _codex_has_login() -> bool:
    """Check if Codex CLI is logged in via ChatGPT or other CLI auth.

    Runs ``codex login status`` and looks for a positive login indicator.

    Returns:
        True if codex reports being logged in.
    """
    try:
        result = subprocess.run(
            ["codex", "login", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        combined = (result.stdout + result.stderr).lower()
        return "logged in" in combined and "not logged in" not in combined and result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _codex_has_config_toml() -> tuple[bool, str | None]:
    """Check if ~/.codex/config.toml exists with a model configured.

    Returns:
        Tuple of (has_config, model_name).
    """
    from pathlib import Path

    config_path = Path.home() / ".codex" / "config.toml"
    if not config_path.exists():
        return False, None

    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[import-not-found,no-redef]
        except ImportError:
            return False, None

    with suppress(Exception):
        with config_path.open("rb") as f:
            config = tomllib.load(f)
        model = config.get("model")
        if isinstance(model, str) and model:
            return True, model
    return False, None


def _codex_has_auth(env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Check all supported Codex authentication methods.

    Checks (in order):
    1. ``OPENAI_API_KEY`` env var
    2. ``codex login status`` (ChatGPT / CLI login)
    3. ``~/.codex/config.toml`` with model configured (proxy setup)

    Returns:
        Tuple of (authenticated, method_description).
    """
    source_env = env if env is not None else os.environ
    if source_env.get("OPENAI_API_KEY"):
        return True, "OPENAI_API_KEY"
    if _codex_has_login():
        return True, "ChatGPT login"
    has_config, model = _codex_has_config_toml()
    if has_config:
        return True, f"config.toml ({model})"
    return False, ""


def _check_api_key(cli: str, *, env: Mapping[str, str] | None = None) -> None:
    """Exit with an actionable message if the required API key is not set.

    For Claude Code: skips the check if an OAuth session is active (no API key
    needed when using `claude` CLI with built-in auth).

    Args:
        cli: Adapter name (e.g. "claude", "codex", "gemini", "qwen").
        env: Optional environment mapping.

    Raises:
        SystemExit: If the required API key env var is missing.
    """
    from bernstein.cli.errors import BernsteinError

    error = _get_api_key_error(cli, env=env)
    if error is not None:
        BernsteinError(what=error[0], why=error[1], fix=error[2]).print()
        raise SystemExit(1)


def _check_qwen_auth(env: Mapping[str, str] | None = None) -> tuple[str, str, str] | None:
    """Check Qwen API key availability."""
    source_env = env if env is not None else os.environ
    if not any(source_env.get(v) for v in _QWEN_API_KEY_VARS):
        return (
            "No API key configured for qwen",
            "Qwen requires one of: " + ", ".join(_QWEN_API_KEY_VARS),
            "export OPENROUTER_API_KEY_PAID=your-key (or any supported key var)",
        )
    return None


def _check_claude_auth(env: Mapping[str, str] | None = None) -> tuple[str, str, str] | None:
    """Check Claude authentication."""
    source_env = env if env is not None else os.environ
    if not source_env.get("ANTHROPIC_API_KEY") and not _claude_has_oauth_session(env=env):
        return (
            "No Claude authentication found",
            "Neither ANTHROPIC_API_KEY nor an active OAuth session was detected",
            "export ANTHROPIC_API_KEY=your-key, or log in via: claude auth login",
        )
    return None


def _check_gemini_auth(env: Mapping[str, str] | None = None) -> tuple[str, str, str] | None:
    """Check Gemini authentication."""
    authenticated, _method = gemini_has_auth(env=env)
    if not authenticated:
        return (
            "No Gemini authentication found",
            "None of GEMINI_API_KEY, GOOGLE_API_KEY, "
            "GOOGLE_APPLICATION_CREDENTIALS, gcloud auth, or "
            "~/.config/gemini/ were detected",
            "export GEMINI_API_KEY=your-key (or GOOGLE_API_KEY), "
            "run 'gemini' to sign in, or run: gcloud auth application-default login",
        )
    return None


def _check_codex_auth(env: Mapping[str, str] | None = None) -> tuple[str, str, str] | None:
    """Check Codex authentication."""
    authenticated, _method = _codex_has_auth(env=env)
    if not authenticated:
        return (
            "No Codex authentication found",
            "Neither OPENAI_API_KEY nor an active ChatGPT login was detected",
            "export OPENAI_API_KEY=your-key, or run: codex login",
        )
    return None


def _get_api_key_error(cli: str, *, env: Mapping[str, str] | None = None) -> tuple[str, str, str] | None:
    """Return (what, why, fix) tuple if API key check fails, or None if OK."""
    _CLI_AUTH_CHECKS: dict[str, object] = {
        "qwen": lambda: _check_qwen_auth(env=env),
        "claude": lambda: _check_claude_auth(env=env),
        "gemini": lambda: _check_gemini_auth(env=env),
        "codex": lambda: _check_codex_auth(env=env),
    }

    check_fn = _CLI_AUTH_CHECKS.get(cli)
    if check_fn is not None:
        return check_fn()  # type: ignore[operator]

    source_env = env if env is not None else os.environ
    env_var = _CLI_API_KEY_ENV.get(cli)
    if env_var and not source_env.get(env_var):
        return (
            f"{cli} adapter requires an API key",
            f"Environment variable {env_var} is not set",
            f"export {env_var}=your-api-key",
        )
    return None


def _check_port_free(port: int) -> None:
    """Ensure the port is free, killing a stale Bernstein server if needed.

    If a previous Bernstein server is still occupying the port (common after
    crashes or force-quit), this function kills it automatically instead of
    failing with an error.  Non-Bernstein processes are NOT killed.

    Args:
        port: TCP port to check.

    Raises:
        SystemExit: If the port is occupied by a non-Bernstein process.
    """
    import subprocess

    from bernstein.cli.errors import port_in_use

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with suppress(OSError):
            sock.bind(("127.0.0.1", port))
            return  # Port is free.

    # Port is occupied - try to identify and kill a stale Bernstein server.
    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        pids = [int(p) for p in result.stdout.strip().split() if p.isdigit()]
    except Exception:
        pids = []

    if not pids:
        port_in_use(port).print()
        raise SystemExit(1)

    from bernstein.core.platform_compat import kill_process

    # Only kill processes that look like Bernstein (uvicorn server).
    killed = False
    for pid in pids:
        try:
            proc_result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=5,
            )
            cmd = proc_result.stdout.strip()
            if "bernstein" in cmd or "uvicorn" in cmd:
                kill_process(pid, sig=9)
                killed = True
                logger.info("Killed stale Bernstein process %d on port %d", pid, port)
        except OSError:
            continue

    if killed:
        import time

        time.sleep(0.5)  # Brief wait for port to release.
        return

    port_in_use(port).print()
    raise SystemExit(1)


def preflight_checks(
    cli: str,
    port: int,
    *,
    unattended: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Run pre-flight checks before starting the server.

    Verifies that:
    1. The CLI binary is installed and in PATH.
    2. The required API key env var is present.
    3. The server port is not already occupied.

    Args:
        cli: Adapter name (e.g. "claude", "codex", "gemini", "qwen", "mock").
        port: TCP port the server will bind to.
        unattended: Whether to run in unattended mode (defaults to True when stdin is not a TTY).
        env: Optional environment mapping used to resolve PATH and auth.

    Raises:
        SystemExit: On any pre-flight failure, with an actionable message.
    """
    if unattended is None:
        unattended = not sys.stdin.isatty()
    if unattended and env is None:
        from bernstein.core.agents.spawner import build_spawner_env

        env = build_spawner_env(cli if cli not in ("mock", "auto") else None)

    if cli == "mock":
        console.print(f"[green]{_CHECK}[/green] Mock adapter ready (no API key needed)")
    elif cli == "auto":
        _preflight_auto_mode()
    else:
        _check_binary(cli, env=env)
        _check_api_key(cli, env=env)
    _check_port_free(port)


def check_adapter_configured(
    cli: str | None,
    workdir: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Refuse to start a run whose orchestrator is certain to exit for want of an adapter.

    The orchestrator subprocess resolves its adapter from the ``--adapter`` flag
    (which ``bootstrap`` only passes for a concrete ``cli``), then
    ``BERNSTEIN_ADAPTER``, then the ``cli`` key of the seed file. It never
    defaults to Claude. When none of the three is present it exits ``1`` on every
    launch, and the recovery watchdog then respawns it every poll while the
    foreground command reports success. Nothing about the next launch differs
    from this one, so there is nothing to retry: say so now, before the task
    server, the watchdog or any workspace state exists to be left behind.

    The check only fires when failure is certain. A seed file that exists is
    left to the orchestrator to parse, because whether its ``cli`` resolves is
    the orchestrator's decision to make.

    Args:
        cli: The ``cli`` the caller resolved; ``None``, ``""`` and ``"auto"`` mean
            no concrete adapter was chosen.
        workdir: Project root, used to locate the seed file the orchestrator
            will read.
        env: Optional environment mapping (defaults to ``os.environ``).

    Raises:
        SystemExit: With status 1 and :data:`NO_ADAPTER_CONFIGURED` printed, when
            no adapter can resolve.
    """
    environ = os.environ if env is None else env
    if cli not in (None, "", "auto"):
        return
    if environ.get("BERNSTEIN_ADAPTER", "").strip():
        return

    from bernstein.core.config.seed import resolve_seed_path

    if resolve_seed_path(workdir).exists():
        return

    console.print(NO_ADAPTER_CONFIGURED, style="bold red", markup=False, highlight=False)
    raise SystemExit(1)


def check_rules_file(workdir: Path) -> None:
    """Refuse to start a run whose ``.bernstein/rules.yaml`` has a mistake in it.

    The merge step blocks on such a file, so every agent of the run would do its
    work, bill for it, and then be held for the same reason.

    Args:
        workdir: Project root.

    Raises:
        SystemExit: With every mistake printed, when the file has any.
    """
    from rich.markup import escape

    from bernstein.cli.errors import BernsteinError, ExitCode, handle_cli_error
    from bernstein.core.security.rule_enforcer import load_rules_config

    config = load_rules_config(workdir)
    if config is None or not config.problems:
        return
    raise handle_cli_error(
        BernsteinError(
            what="Rules in .bernstein/rules.yaml cannot be enforced as written",
            why=escape("\n    ".join(["", *config.problems])),
            fix="Correct the file, then start the run again",
            exit_code=ExitCode.CONFIG,
        )
    )


def _routing_note(agent_count: int) -> str:
    """Describe how this run will pick adapters.

    An explicit ``BERNSTEIN_ADAPTER`` pin wins over auto-routing at spawn
    time, so the startup line names the pinned adapter instead of
    advertising routing that will not happen.

    Args:
        agent_count: Number of agents found by discovery.

    Returns:
        The trailing routing sentence for the startup detection line.
    """
    pinned = os.environ.get("BERNSTEIN_ADAPTER", "").strip()
    if pinned and pinned.lower() != "auto":
        return f"Adapter pinned: {pinned}."
    return "Using auto-routing." if agent_count > 1 else "Using as primary."


def _abort_no_cli_agents() -> NoReturn:
    """Print missing-CLI install guidance (with demo option) and exit."""
    console.print("[bold red]Error:[/bold red] No CLI agents found. Install at least one:")
    for name, hint in _CLI_INSTALL_HINT.items():
        console.print(f"  {name}: {hint}")
    console.print("  Or run [bold]bernstein demo[/bold] (simulated agents, no CLI install or API key required).")
    raise SystemExit(1)


def resolve_effective_cli(
    cli: str | None,
    seed_cli: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve effective CLI adapter matching orchestrator precedence.

    An explicit concrete ``--cli`` wins unless omitted or ``"auto"``; next an
    explicit concrete ``BERNSTEIN_ADAPTER`` pin overrides ``seed.cli``; finally
    a concrete ``seed.cli`` applies, falling back to ``"auto"``.
    """
    environ = os.environ if env is None else env
    explicit_cli = cli.strip() if isinstance(cli, str) else ""
    env_adapter = environ.get("BERNSTEIN_ADAPTER", "").strip()
    resolved_seed_cli = seed_cli.strip() if isinstance(seed_cli, str) else ""
    if explicit_cli and explicit_cli != "auto":
        return explicit_cli
    if env_adapter and env_adapter != "auto":
        return env_adapter
    if explicit_cli == "auto":
        return "auto"
    return resolved_seed_cli or "auto"


def ensure_cli_adapter_available(cli: str, *, env: Mapping[str, str] | None = None) -> None:
    """Fail fast before planning or startup when no local CLI binary exists for *cli*."""
    if cli == "mock":
        return
    if cli == "auto":
        from bernstein.core.agent_discovery import discover_agents_cached

        if not discover_agents_cached().agents:
            _abort_no_cli_agents()
        return
    _check_binary(cli, env=env)


def _preflight_auto_mode() -> None:
    """Run auto-discovery preflight for multi-agent mode."""
    from bernstein.core.agent_discovery import discover_agents_cached, short_model

    discovery = discover_agents_cached()
    if not discovery.agents:
        _abort_no_cli_agents()

    agent_parts: list[str] = []
    for agent in discovery.agents:
        short_models = [short_model(m) for m in agent.available_models[:2]]
        auth_note = "" if agent.logged_in else " [dim](not authenticated)[/dim]"
        agent_parts.append(f"{agent.name.capitalize()} ({'/'.join(short_models)}){auth_note}")
    console.print(f"[green]{_CHECK}[/green] Found: {', '.join(agent_parts)}. {_routing_note(len(discovery.agents))}")

    for w in discovery.warnings:
        console.print(f"  [yellow]{_ARROW}[/yellow] {w}")
