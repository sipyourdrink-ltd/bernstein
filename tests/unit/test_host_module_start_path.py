"""Host ``python -m`` starts must not import modules from the project root."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

import bernstein
from bernstein.cli import run_bootstrap
from bernstein.cli.commands import self_update_cmd, voice_cmd, watch_cmd
from bernstein.core.fleet import bulk
from bernstein.core.orchestration import bootstrap
from bernstein.core.run_service import supervisor as run_supervisor
from bernstein.core.server import server_launch, server_supervisor
from bernstein.core.skills.conformance import SubprocessTransport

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


_SITES: list[Callable[[Path], list[str]]] = [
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
def test_launch_does_not_import_from_the_project_root(site: Callable[[Path], list[str]], tmp_path: Path) -> None:
    argv = site(tmp_path)
    flags = argv[1 : argv.index("-m")]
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


def test_no_host_module_start_without_safe_path() -> None:
    """Covers the sites that are awkward to drive (daemon fork, ``ticket --run``) and new ones.

    Adapters start modules inside the agent's own worktree with the agent's rights.
    """
    package = Path(bernstein.__file__).resolve().parent
    unsafe: dict[str, int] = {}
    for path in package.rglob("*.py"):
        rel = path.relative_to(package)
        if rel.parts[0] == "adapters":
            continue
        hits = re.findall(r'sys\.executable,\s*"-m"', path.read_text(encoding="utf-8"))
        if hits:
            unsafe[str(rel)] = len(hits)

    assert unsafe == {}
