"""Host ``python -m`` starts must not import modules from the project root."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

import pytest

import bernstein
from bernstein.adapters.base import build_worker_cmd
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.cli import run_bootstrap
from bernstein.cli.commands import self_update_cmd, voice_cmd, watch_cmd
from bernstein.core.fleet import bulk
from bernstein.core.orchestration import bootstrap
from bernstein.core.run_service import supervisor as run_supervisor
from bernstein.core.server import server_launch, server_supervisor
from bernstein.core.skills.conformance import SubprocessTransport
from bernstein.core.substrate.host_registry import bernstein_server_entry

if TYPE_CHECKING:
    from collections.abc import Callable

_PROC = MagicMock(pid=4321, returncode=0, stdout="", stderr="")
_PROC.wait.side_effect = subprocess.TimeoutExpired("watchdog", 1)


def _popen_argv(target: str, launch: Callable[[], object]) -> list[str]:
    with patch(target, return_value=_PROC) as popen:
        launch()
    return list(popen.call_args.args[0])


def _server_supervisor(root: Path) -> list[str]:
    state = server_supervisor._SupervisorState(
        workdir=root, port=8052, bind_host="127.0.0.1", cluster_enabled=False, auth_token=None, evolve_mode=False
    )
    (root / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    with (
        patch("bernstein.core.server.server_supervisor.write_supervisor_state"),
        patch("bernstein.core.server.server_supervisor.rotate_log_file"),
    ):
        return _popen_argv(
            "bernstein.core.server.server_supervisor.subprocess.Popen",
            lambda: server_supervisor._launch_server(state),
        )


def _server(root: Path) -> list[str]:
    (root / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    return _popen_argv(
        "bernstein.core.server.server_launch.subprocess.Popen",
        lambda: server_launch._start_server(root, 8052),
    )


def _spawner(root: Path) -> list[str]:
    (root / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    return _popen_argv(
        "bernstein.core.server.server_launch.subprocess.Popen",
        lambda: server_launch._start_spawner(root, 8052),
    )


def _watchdog(root: Path) -> list[str]:
    (root / ".sdd" / "runtime").mkdir(parents=True, exist_ok=True)
    with patch("bernstein.core.orchestration.bootstrap.time.sleep"):
        return _popen_argv(
            "bernstein.core.orchestration.bootstrap.subprocess.Popen",
            lambda: bootstrap._start_watchdog(root, 8052),
        )


def _run_service(root: Path) -> list[str]:
    return _popen_argv(
        "bernstein.core.run_service.supervisor.subprocess.Popen",
        lambda: run_supervisor.spawn_detached(root, "run-1"),
    )


def _restart(root: Path) -> list[str]:
    seen: list[str] = []
    with (
        patch.dict("os.environ", {"PYTEST_CURRENT_TEST": ""}),
        patch("bernstein.cli.run_bootstrap.os.execv", side_effect=lambda _exe, argv: seen.extend(argv)),
        patch.object(run_bootstrap.sys, "platform", "linux"),
    ):
        run_bootstrap.exec_restart()
    return seen


def _watch(root: Path) -> list[str]:
    return _popen_argv(
        "bernstein.cli.commands.watch_cmd.subprocess.Popen",
        lambda: watch_cmd._trigger_rerun([{"id": "t1"}]),
    )


def _self_update(root: Path) -> list[str]:
    with patch("bernstein.cli.commands.self_update_cmd.subprocess.run", return_value=_PROC) as run:
        self_update_cmd._pip(["--version"])
    return list(run.call_args.args[0])


def _fleet(root: Path) -> list[str]:
    with patch.dict("os.environ", {"BERNSTEIN_BIN": ""}):
        return bulk._bernstein_command()


def _conformance(root: Path) -> list[str]:
    return list(SubprocessTransport()._argv0)


def _voice(root: Path) -> list[str]:
    return voice_cmd._base_command().split()


def _worker(root: Path) -> list[str]:
    return build_worker_cmd(["true"], role="qa", session_id="qa-1", pid_dir=root, workdir=root, log_path=root / "log")


def _stream_wrapper(root: Path) -> list[str]:
    with patch("bernstein.adapters.claude.subprocess.Popen") as popen:
        ClaudeCodeAdapter()._launch_process(["claude"], "pass", root, root / "agent.log")
    return list(popen.call_args.args[0])


def _mcp_discovery(root: Path) -> list[str]:
    bootstrap._register_mcp_discovery(root)
    entry = json.loads((root / ".claude" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["bernstein"]
    return [entry["command"], *entry["args"]]


def _mcp_host_entry(root: Path) -> list[str]:
    entry = bernstein_server_entry()
    return [str(entry["command"]), *cast("list[str]", entry["args"])]


_SITES: list[Callable[[Path], list[str]]] = [
    _worker,
    _stream_wrapper,
    _mcp_discovery,
    _mcp_host_entry,
    _server_supervisor,
    _server,
    _spawner,
    _watchdog,
    _run_service,
    _restart,
    _watch,
    _self_update,
    _fleet,
    _conformance,
    _voice,
]


@pytest.mark.parametrize("site", _SITES, ids=lambda s: s.__name__.lstrip("_"))
def test_launch_does_not_import_from_the_project_root(
    site: Callable[[Path], list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    argv = site(tmp_path)
    flags = argv[1 : next(i for i, arg in enumerate(argv) if arg in ("-m", "-c"))]
    marker = tmp_path / "imported"
    (tmp_path / "planted_probe.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")

    subprocess.run(
        [sys.executable, *flags, "-m", "planted_probe"], cwd=tmp_path, capture_output=True, timeout=30, check=False
    )

    assert not marker.exists()


@pytest.mark.parametrize("site", [_server_supervisor, _server], ids=["server_supervisor", "server"])
def test_uvicorn_does_not_put_the_project_root_on_the_path(
    site: Callable[[Path], list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uvicorn adds ``--app-dir`` (by default the working directory) to ``sys.path`` itself."""
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    root = tmp_path / "project"
    root.mkdir()
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    marker = tmp_path / "imported"
    (root / "planted_later.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    (probe_dir / "probe_app.py").write_text(
        "try:\n    import planted_later\nexcept ImportError:\n    pass\nraise SystemExit(0)\n", encoding="utf-8"
    )
    argv = site(root)
    argv[argv.index("bernstein.core.server:app")] = "probe_app:app"
    src = str(Path(bernstein.__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", f"{probe_dir}{os.pathsep}{src}")

    result = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=60, check=False)

    assert result.returncode == 0, result.stderr
    assert not marker.exists()


# Starts that are meant to import from the directory they run in, or never run in a project.
_ALLOWED = {
    "core/agents/spawner_core.py": "reachability probe inside a sandbox session",
    "core/orchestration/gpt_researcher.py": "no caller; starts whatever `python` is on PATH",
    "core/quality/behavior_probe.py": "a probe of the project's own code",
    "core/quality/quality_gates.py": "a test command for the project's own code",
    "core/compliance/pack.py": "text for a reader, not a start",
    "eval/bench/gate_evasion_suite.py": "runs the tests of a benchmark checkout",
    "eval/scenario_runner.py": "an import check of the project's own code",
}


def _unsafe_starts(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            items = [e.value if isinstance(e, ast.Constant) else ast.unparse(e) for e in node.elts]
            for i, item in enumerate(items):
                if item not in ("-m", "-c") or "-P" in items[:i]:
                    continue
                interpreter = i > 0 and re.search(r"executable|python", str(items[i - 1]))
                module = i + 1 < len(items) and str(items[i + 1]).startswith("bernstein")
                if interpreter or module:
                    lines.append(node.lineno)
        elif isinstance(node, ast.JoinedStr) and re.search(r"(executable\}|python3?) -[mc] ", ast.unparse(node)):
            lines.append(node.lineno)
    return lines


def test_no_host_module_start_without_safe_path() -> None:
    """Covers the sites that are awkward to drive (daemon fork, ``ticket --run``) and new ones."""
    package = Path(bernstein.__file__).resolve().parent
    unsafe: dict[str, list[int]] = {}
    for path in package.rglob("*.py"):
        rel = path.relative_to(package).as_posix()
        if rel not in _ALLOWED and (lines := _unsafe_starts(ast.parse(path.read_text(encoding="utf-8")))):
            unsafe[rel] = lines

    assert unsafe == {}
