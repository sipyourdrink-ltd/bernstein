"""Agents in a CLI-started container must be able to read their signal files.

The container mounts the agent's directory at ``/workspace``, while the
orchestrator writes signals under the run's checkout. Each test takes the
runtime command the spawner builds and resolves a signal file through its
mounts.
"""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.agent_signals import AgentSignalManager
from bernstein.core.models import AgentSession, ModelConfig
from bernstein.core.spawner import AgentSpawner

from bernstein.adapters.base import CLIAdapter
from bernstein.core.agents.container import ContainerConfig, ContainerManager
from bernstein.core.sandbox import DockerSandbox

if TYPE_CHECKING:
    from collections.abc import Iterator

_PATHS = ("container", "podman", "docker")


@pytest.fixture
def commands() -> Iterator[list[list[str]]]:
    """Record every runtime command without needing a container runtime."""
    recorded: list[list[str]] = []

    def run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        recorded.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="42" if "inspect" in args else "abc123", stderr="")

    with (
        patch("bernstein.core.agents.container.shutil.which", return_value="/usr/bin/runtime"),
        patch("bernstein.core.agents.container.subprocess.run", side_effect=run),
        patch.object(ContainerManager, "_stream_logs"),
    ):
        yield recorded


def _spawn(path: str, root: Path, cwd: Path, session_id: str) -> None:
    adapter = MagicMock(spec=CLIAdapter)
    adapter.name.return_value = "claude"
    with patch("bernstein.core.agents.spawner_core.get_registry", return_value=MagicMock()):
        spawner = AgentSpawner(
            adapter=adapter,
            templates_dir=root,
            workdir=root,
            use_worktrees=False,
            sandbox=None if path == "container" else DockerSandbox(enabled=True, runtime=path),  # type: ignore[arg-type]
        )
    kwargs: dict[str, Any] = {
        "session_id": session_id,
        "prompt": "work",
        "spawn_cwd": cwd,
        "model_config": ModelConfig("sonnet", "high"),
        "mcp_config": None,
        "session": AgentSession(id=session_id, role="backend"),
        "adapter": adapter,
    }
    if path == "container":
        spawner._container_mgr = ContainerManager(ContainerConfig(), root)  # pyright: ignore[reportPrivateUsage]
        spawner._spawn_in_container(**kwargs)  # pyright: ignore[reportPrivateUsage]
    else:
        spawner._spawn_in_sandbox(**kwargs)  # pyright: ignore[reportPrivateUsage]


def _mounts(commands: list[list[str]]) -> dict[str, tuple[str, str]]:
    """Map container path to host path and mode for the agent's ``run`` command."""
    (args,) = [a for a in commands if a[1:3] == ["run", "-d"]]
    volumes = [args[i + 1].rsplit(":", 2) for i, arg in enumerate(args) if arg == "--volume"]
    return {target: (source, mode) for source, target, mode in volumes}


def _visible(mounts: dict[str, tuple[str, str]], relative: str) -> Path:
    """Return the host file behind *relative* as seen from ``/workspace``."""
    target = PurePosixPath("/workspace") / relative
    mounted = max((m for m in mounts if target.is_relative_to(m)), key=len)
    return Path(mounts[mounted][0]) / target.relative_to(mounted)


def _dirs(tmp_path: Path, session_id: str) -> tuple[Path, Path]:
    root = (tmp_path / "my project").resolve()
    worktree = root / ".sdd" / "worktrees" / session_id
    worktree.mkdir(parents=True)
    return root, worktree


@pytest.mark.parametrize("path", _PATHS)
def test_container_reads_signals_written_after_it_started(
    path: str, tmp_path: Path, commands: list[list[str]]
) -> None:
    root, worktree = _dirs(tmp_path, "s-1")

    _spawn(path, root, worktree, "s-1")
    signals = AgentSignalManager(root)
    signals.write_shutdown("s-1", reason="stalled", task_title="Task")
    signals.write_wakeup("s-1", task_title="Task", elapsed_s=90, last_activity_ago_s=70)

    mounts = _mounts(commands)
    for name in ("SHUTDOWN", "WAKEUP"):
        # The path the agent is told to read, relative to its workspace.
        seen = _visible(mounts, f".sdd/runtime/signals/s-1/{name}")
        assert f"# {name}" in seen.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", _PATHS)
def test_only_the_own_signal_directory_is_added_read_only(
    path: str, tmp_path: Path, commands: list[list[str]]
) -> None:
    root, worktree = _dirs(tmp_path, "s-1")
    AgentSignalManager(root).write_shutdown("other", reason="stalled", task_title="Task")

    _spawn(path, root, worktree, "s-1")

    from_run_checkout = {
        target: mount for target, mount in _mounts(commands).items() if not Path(mount[0]).is_relative_to(worktree)
    }
    assert from_run_checkout == {
        "/workspace/.sdd/runtime/signals/s-1": (str(root / ".sdd" / "runtime" / "signals" / "s-1"), "ro")
    }
    assert (worktree / ".sdd" / "runtime" / "signals" / "s-1").is_dir()


@pytest.mark.parametrize("path", _PATHS)
def test_linked_signal_directory_in_workspace_is_not_followed(
    path: str, tmp_path: Path, commands: list[list[str]]
) -> None:
    root, worktree = _dirs(tmp_path, "s-1")
    outside = tmp_path / "outside"
    outside.mkdir()
    (worktree / ".sdd" / "runtime").mkdir(parents=True)
    (worktree / ".sdd" / "runtime" / "signals").symlink_to(outside)

    _spawn(path, root, worktree, "s-1")

    assert list(outside.iterdir()) == []
    assert "/workspace/.sdd/runtime/signals/s-1" not in _mounts(commands)


def test_no_extra_mount_when_the_run_checkout_is_the_workspace(tmp_path: Path, commands: list[list[str]]) -> None:
    root, _ = _dirs(tmp_path, "s-1")

    _spawn("container", root, root, "s-1")

    assert set(_mounts(commands)) == {"/workspace", "/workspace/.sdd"}
