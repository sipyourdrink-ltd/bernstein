"""Detached task server exits when its orchestrator stays gone."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from bernstein.core.orchestration import bootstrap
from bernstein.core.server import orphan_watchdog, server_supervisor
from bernstein.core.server.orphan_watchdog import (
    ENV_FLAG,
    orphan_watchdog_loop,
    owner_gone,
    watchdog_enabled,
)


def test_live_pid_is_not_gone(tmp_path: Path) -> None:
    pid_file = tmp_path / "spawner.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    assert not owner_gone(pid_file)


def test_unrepresentable_pid_is_inconclusive(tmp_path: Path) -> None:
    with patch.object(orphan_watchdog, "classify_pidfile_liveness", side_effect=OverflowError):
        assert not owner_gone(tmp_path / "spawner.pid")


def test_watchdog_enabled_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_FLAG, raising=False)
    assert watchdog_enabled() is False
    monkeypatch.setenv(ENV_FLAG, "1")
    assert watchdog_enabled() is True


def test_loop_fires_after_consecutive_misses(tmp_path: Path) -> None:
    with patch.object(orphan_watchdog, "owner_gone", side_effect=[True] * 3) as probe:
        shutdown = Mock()
        asyncio.run(
            orphan_watchdog_loop(tmp_path / "spawner.pid", startup_grace_s=0, interval_s=0, on_orphaned=shutdown)
        )
    assert probe.call_count == 3
    shutdown.assert_called_once_with()


def test_loop_resets_misses_when_owner_returns(tmp_path: Path) -> None:
    pid_file = tmp_path / "spawner.pid"
    # dead, dead, alive (reset), dead, dead, dead -> fires on the 6th check.
    with patch.object(orphan_watchdog, "owner_gone", side_effect=[True, True, False, True, True, True]) as probe:
        asyncio.run(
            orphan_watchdog_loop(
                pid_file,
                startup_grace_s=0,
                interval_s=0,
                misses_before_exit=3,
                on_orphaned=lambda: None,
            )
        )
    assert probe.call_count == 6


def test_shutdown_uses_uvicorn_signal_handler() -> None:
    """On Windows os.kill would terminate the process without flushing the store."""
    with patch("os.kill") as kill, patch("signal.raise_signal") as request_exit:
        orphan_watchdog._terminate_self()
    kill.assert_not_called()
    request_exit.assert_called_once_with(signal.SIGTERM)


@pytest.mark.parametrize("content", [None, "", "not-a-pid", "0", "-5"])
@pytest.mark.asyncio
async def test_inconclusive_pidfile_during_slow_bootstrap(tmp_path: Path, content: str | None) -> None:
    pidfile = tmp_path / "spawner.pid"
    if content is not None:
        pidfile.write_text(content, encoding="utf-8")
    shutdown = Mock()
    # The first four polls have no reliable owner. Only then does bootstrap
    # write the pid of a process we know has exited.
    sleeps = 0

    async def advance(_delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 5:
            pidfile.write_text("1234", encoding="utf-8")
        assert sleeps <= 7

    with (
        patch("asyncio.sleep", advance),
        patch("bernstein.core.orchestration.process_utils.is_process_alive", return_value=False),
    ):
        await orphan_watchdog_loop(pidfile, on_orphaned=shutdown)
    assert sleeps == 7
    shutdown.assert_called_once_with()


@pytest.mark.parametrize("cluster", [True, False])
@pytest.mark.parametrize("deliberate", [True, False])
def test_server_recovery_after_orchestrator_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deliberate: bool, cluster: bool
) -> None:
    monkeypatch.setenv("BERNSTEIN_CLUSTER_ENABLED", "1" if cluster else "0")
    runtime = tmp_path / ".sdd" / "runtime"
    runtime.mkdir(parents=True)
    if deliberate:
        (runtime / "spawner-deliberate-stop").write_text("no-adapter-configured", encoding="utf-8")

    # Five failed restarts fit inside the server's startup grace. Once it
    # exits it must stay down until a new spawner appears on the last poll.
    class EndOfPolls(Exception):
        pass

    polls = iter([5, 10, 15, 20, 25, 30, 180, 185, 190])
    now = 0

    def tick(_delay: float) -> None:
        nonlocal now
        now = next(polls, 0)
        if not now:
            raise EndOfPolls

    clock = SimpleNamespace(sleep=tick, monotonic=lambda: now)

    def classify(path: Path, **_kwargs: object) -> tuple[str, int]:
        if path.name == "server.pid":
            return (bootstrap.LIVENESS_ALIVE if now < 180 else bootstrap.LIVENESS_GONE), 101
        return (bootstrap.LIVENESS_ALIVE if now == 190 else bootstrap.LIVENESS_GONE), 102

    with (
        patch.object(bootstrap, "time", clock),
        patch.object(bootstrap, "classify_pidfile_liveness", classify),
        patch.object(bootstrap, "_read_pid", return_value=101),
        patch.object(bootstrap, "_is_alive", return_value=True),
        patch.object(bootstrap, "_start_spawner", return_value=102) as spawner,
        patch.object(bootstrap, "_start_server", return_value=101) as server,
        patch.object(bootstrap, "_wait_for_server"),
        pytest.raises(EndOfPolls),
    ):
        bootstrap.run_watchdog(tmp_path, 8052)
    assert spawner.call_count == (0 if deliberate else 5)
    assert server.call_count == (3 if cluster else 1)


def test_recovery_inherits_cluster_mode_from_seed(tmp_path: Path) -> None:
    (tmp_path / ".sdd" / "runtime").mkdir(parents=True)
    with patch("subprocess.Popen") as launch:
        launch.return_value.pid = 4242
        launch.return_value.wait.side_effect = subprocess.TimeoutExpired("watchdog", 1)
        bootstrap._start_watchdog(tmp_path, 8052, cluster_enabled=True)
    assert launch.call_args.kwargs["env"]["BERNSTEIN_CLUSTER_ENABLED"] == "1"


def test_thread_supervisor_respects_orphan_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BERNSTEIN_CLUSTER_ENABLED", raising=False)
    runtime = tmp_path / ".sdd" / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "spawner.pid").write_text("102", encoding="utf-8")
    state = server_supervisor._SupervisorState(tmp_path, 8052, "127.0.0.1", False, None, False)
    state.current_pid = 101
    with (
        patch.object(server_supervisor, "_is_alive", return_value=False),
        patch("bernstein.core.orchestration.process_utils.is_process_alive", return_value=False),
        patch.object(server_supervisor.time, "sleep"),
        patch.object(server_supervisor, "_launch_server", return_value=101) as server,
    ):
        server_supervisor._supervisor_loop(state)
    assert state.stopped
    server.assert_not_called()
