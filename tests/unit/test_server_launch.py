"""Focused tests for server_launch.py."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.seed import SeedConfig
from bernstein.core.server_launch import (
    _clean_stale_runtime,
    _inject_manager_task,
    _start_server,
    _wait_for_server,
    ensure_sdd,
)

from bernstein.core.server.orphan_watchdog import ENV_FLAG
from bernstein.core.server.server_supervisor import _launch_server, _SupervisorState


def test_ensure_sdd_creates_workspace_and_session_gitignore(tmp_path: Path) -> None:
    """ensure_sdd creates the standard workspace structure and ensures session.json is ignored."""
    created = ensure_sdd(tmp_path)

    assert created is True
    assert (tmp_path / ".sdd" / "runtime" / ".gitignore").read_text(encoding="utf-8").find("session.json") >= 0
    assert (tmp_path / ".sdd" / "config.yaml").exists()


def test_clean_stale_runtime_removes_dead_pids_tasks_and_index_locks(tmp_path: Path) -> None:
    """_clean_stale_runtime removes stale pid files, task logs, and SQLite lock sidecars."""
    runtime = tmp_path / ".sdd" / "runtime"
    index_dir = tmp_path / ".sdd" / "index"
    runtime.mkdir(parents=True)
    index_dir.mkdir(parents=True)
    (runtime / "server.pid").write_text("999", encoding="utf-8")
    (runtime / "tasks.jsonl").write_text("{}", encoding="utf-8")
    (index_dir / "code.db-wal").write_text("", encoding="utf-8")
    (index_dir / "code.db-shm").write_text("", encoding="utf-8")

    with patch("bernstein.core.server.server_launch._is_alive", return_value=False):
        _clean_stale_runtime(tmp_path)

    assert not (runtime / "server.pid").exists()
    assert not (runtime / "tasks.jsonl").exists()
    assert not (index_dir / "code.db-wal").exists()
    assert not (index_dir / "code.db-shm").exists()


def test_wait_for_server_polls_until_health_endpoint_succeeds() -> None:
    """_wait_for_server retries through connection errors until a 200 /health response arrives."""
    healthy = SimpleNamespace(status_code=200)

    with (
        patch("bernstein.core.server.server_launch.httpx.get", side_effect=[httpx.ConnectError("down"), healthy]),
        patch("bernstein.core.server.server_launch.time.sleep"),
        patch("bernstein.core.server.server_launch.time.monotonic", side_effect=[0.0, 1.0, 2.0]),
    ):
        assert _wait_for_server(8052) is True


def test_inject_manager_task_posts_seed_payload_with_auth_header(tmp_path: Path) -> None:
    """_inject_manager_task posts the initial manager task and includes bearer auth when configured."""
    seed = SeedConfig(goal="Ship planner")
    response = MagicMock()
    response.status_code = 201
    response.json.return_value = {"id": "mgr-1"}

    with (
        patch(
            "bernstein.core.server.server_launch.seed_to_initial_task",
            return_value=SimpleNamespace(description="Plan it"),
        ),
        patch("bernstein.core.server.server_launch.httpx.post", return_value=response) as mock_post,
    ):
        task_id = _inject_manager_task(seed, tmp_path, 8052, auth_token="secret")

    assert task_id == "mgr-1"
    assert mock_post.call_args.kwargs["headers"] == {"Authorization": "Bearer secret"}
    assert mock_post.call_args.kwargs["json"]["title"] == "Plan and decompose goal into tasks"


def test_start_server_rejects_existing_live_pid(tmp_path: Path) -> None:
    """_start_server raises RuntimeError when the pid file points to an already-live server."""
    (tmp_path / ".sdd" / "runtime").mkdir(parents=True)

    with (
        patch("bernstein.core.server.server_launch._read_pid", return_value=1234),
        patch("bernstein.core.server.server_launch._is_alive", return_value=True),
        pytest.raises(RuntimeError),
    ):
        _start_server(tmp_path, 8052)


def test_start_server_refuses_multi_worker_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """audit-025: _start_server exits before Popen when BERNSTEIN_WORKERS>1.

    The guard must fire in the parent process so operators see the error
    on the bernstein CLI instead of watching the child subprocess crash
    silently.
    """
    monkeypatch.setenv("BERNSTEIN_WORKERS", "3")
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)

    with (
        patch("subprocess.Popen") as mock_popen,
        pytest.raises(SystemExit) as exc,
    ):
        _start_server(tmp_path, 8052)

    # Popen must not have been invoked - we bailed out before spawning.
    mock_popen.assert_not_called()
    assert "workers=3" in str(exc.value)


@pytest.mark.parametrize("supervised", [True, False])
@pytest.mark.parametrize("cluster,ambient", [(False, False), (True, False), (False, True)])
def test_start_server_opts_into_orphan_watchdog_unless_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supervised: bool, cluster: bool, ambient: bool
) -> None:
    """Cluster servers must stay up even if they inherit a local launcher's flag."""
    (tmp_path / ".sdd" / "runtime").mkdir(parents=True)
    monkeypatch.setenv("BERNSTEIN_CLUSTER_ENABLED", "yes" if ambient else "0")
    monkeypatch.setenv(ENV_FLAG, "1" if cluster or ambient else "0")
    with patch("subprocess.Popen") as mock_popen:
        mock_popen.return_value.pid = 4242
        if supervised:
            _launch_server(_SupervisorState(tmp_path, 8052, "127.0.0.1", cluster, None, False))
        else:
            _start_server(tmp_path, 8052, cluster_enabled=cluster)
    env = mock_popen.call_args.kwargs["env"]
    assert env.get(ENV_FLAG) == (None if cluster or ambient else "1")
