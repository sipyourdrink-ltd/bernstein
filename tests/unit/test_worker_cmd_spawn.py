"""Tests for WorkerLoop._spawn_agent in the worker CLI command."""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from bernstein.core.models import AgentSession, Task
from click.testing import CliRunner

from bernstein.cli.commands.worker_cmd import WorkerLoop, worker
from bernstein.core.persistence.workspace import grant_workspace_trust

if TYPE_CHECKING:
    from pathlib import Path

TASK_DICT = {
    "id": "task-42",
    "title": "Fix the flaky heartbeat",
    "description": "Heartbeat loop drops the node after eviction.",
    "role": "backend",
}

_ENV_KEYS = ("BERNSTEIN_SERVER_URL", "BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_CLUSTER_AUTH_SECRET")


@pytest.fixture(autouse=True)
def _restore_server_env():
    """Snapshot and restore the env vars _spawn_agent mutates.

    _spawn_agent exports BERNSTEIN_SERVER_URL / BERNSTEIN_AUTH_TOKEN into
    os.environ as a side effect. Without an explicit restore those values
    leak into the rest of the pytest session and change the behaviour of
    later tests that read them (e.g. auth middleware and CLI helpers).
    """
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    yield
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _make_loop(tmp_path: Path) -> WorkerLoop:
    return WorkerLoop(
        server_url="http://central:8052",
        name="test-node",
        auth_token="secret-token",
        adapter="claude",
        workdir=tmp_path,
    )


class TestSpawnAgent:
    """Tests for WorkerLoop._spawn_agent."""

    def test_spawn_returns_pid_and_uses_roles_templates_dir(self, tmp_path: Path, monkeypatch) -> None:
        """_spawn_agent resolves the adapter, builds a Task, and returns the session PID."""
        monkeypatch.delenv("BERNSTEIN_SERVER_URL", raising=False)
        monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
        loop = _make_loop(tmp_path)
        fake_adapter = mock.MagicMock(name="adapter")
        session = AgentSession(id="backend-abc", role="backend", pid=4242)

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=fake_adapter) as get_adapter,
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
        ):
            spawner_cls.return_value.spawn_for_tasks.return_value = session
            pid = loop._spawn_agent(TASK_DICT)

        assert pid == 4242
        get_adapter.assert_called_once_with("claude")
        # AgentSpawner must be constructed with the real contract:
        # an adapter instance and the templates/roles directory.
        kwargs = spawner_cls.call_args.kwargs
        assert kwargs["adapter"] is fake_adapter
        assert kwargs["templates_dir"].name == "roles"
        assert kwargs["workdir"] == tmp_path
        # spawn_for_tasks receives a single Task built from the claimed dict.
        (tasks,) = spawner_cls.return_value.spawn_for_tasks.call_args.args
        assert len(tasks) == 1
        assert isinstance(tasks[0], Task)
        assert tasks[0].id == "task-42"
        assert tasks[0].role == "backend"

    def test_spawn_exports_server_env_for_agents(self, tmp_path: Path, monkeypatch) -> None:
        """Spawned agents inherit server URL and auth token via env vars."""
        monkeypatch.delenv("BERNSTEIN_SERVER_URL", raising=False)
        monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
        loop = _make_loop(tmp_path)
        session = AgentSession(id="backend-abc", role="backend", pid=4242)

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=mock.MagicMock()),
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
        ):
            spawner_cls.return_value.spawn_for_tasks.return_value = session
            loop._spawn_agent(TASK_DICT)

        assert os.environ["BERNSTEIN_SERVER_URL"] == "http://central:8052"
        assert os.environ["BERNSTEIN_AUTH_TOKEN"] == "secret-token"

    def test_withheld_token_never_reaches_the_agent(self, tmp_path: Path, monkeypatch) -> None:
        """With --withhold-agent-token only the worker can report the task."""
        monkeypatch.setenv("BERNSTEIN_AUTH_TOKEN", "secret-token")
        monkeypatch.setenv("BERNSTEIN_CLUSTER_AUTH_SECRET", "cluster-secret")
        loop = WorkerLoop(
            server_url="http://central:8052",
            name="test-node",
            auth_token="secret-token",
            adapter="claude",
            workdir=tmp_path,
            withhold_agent_token=True,
        )

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=mock.MagicMock()),
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
        ):
            spawner_cls.return_value.spawn_for_tasks.return_value = AgentSession(id="s", role="backend", pid=4242)
            loop._spawn_agent(TASK_DICT)

        assert os.environ["BERNSTEIN_SERVER_URL"] == "http://central:8052"
        assert "BERNSTEIN_AUTH_TOKEN" not in os.environ
        assert "BERNSTEIN_CLUSTER_AUTH_SECRET" not in os.environ
        assert loop._headers()["Authorization"] == "Bearer secret-token"

    def test_withhold_flag_reads_its_environment_variable(self, monkeypatch) -> None:
        monkeypatch.setenv("BERNSTEIN_WORKER_WITHHOLD_AGENT_TOKEN", "1")
        with mock.patch("bernstein.cli.commands.worker_cmd.WorkerLoop") as loop_cls:
            result = CliRunner().invoke(worker, ["--server", "http://central:8052", "--adapter", "claude"])

        assert result.exit_code == 0, result.output
        assert loop_cls.call_args.kwargs["withhold_agent_token"] is True

    def test_spawn_honours_worktree_setup_and_tracks_the_process(self, tmp_path: Path) -> None:
        """Worker spawns apply bernstein.yaml worktree_setup, as orchestrator spawns do."""
        (tmp_path / "bernstein.yaml").write_text("goal: x\nworktree_setup:\n  symlink_dirs: [.venv]\n")
        loop = _make_loop(tmp_path)
        proc = mock.MagicMock(spec=subprocess.Popen)

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=mock.MagicMock()),
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
        ):
            spawner_cls.return_value.spawn_for_tasks.return_value = AgentSession(id="s", role="backend", pid=4242)
            spawner_cls.return_value._procs = {"s": proc}
            assert loop._spawn_agent(TASK_DICT) == 4242

        assert tuple(spawner_cls.call_args.kwargs["worktree_setup_config"].symlink_dirs) == (".venv",)
        assert loop._task_procs == {"task-42": proc}

    @pytest.mark.parametrize(
        ("trust", "runs"),
        [("none", False), ("granted", True), ("committed", False)],
    )
    def test_setup_command_runs_only_in_a_trusted_workspace(
        self, tmp_path: Path, caplog, trust: str, runs: bool
    ) -> None:
        """bernstein.yaml arrives with the repository; links and copies still apply."""
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        (tmp_path / "bernstein.yaml").write_text(
            "worktree_setup:\n  symlink_dirs: [.venv]\n  copy_files: [local.env]\n  setup_command: make setup\n",
            encoding="utf-8",
        )
        if trust != "none":
            grant_workspace_trust(tmp_path)
        if trust == "committed":
            record = ".sdd/runtime/workspace_trust.json"
            subprocess.run(["git", "-C", str(tmp_path), "add", "-f", record], check=True)
        loop = _make_loop(tmp_path)

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=mock.MagicMock()),
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
            caplog.at_level("WARNING", logger="bernstein.cli.commands.worker_cmd"),
        ):
            spawner_cls.return_value.spawn_for_tasks.return_value = AgentSession(id="s", role="backend", pid=4242)
            assert loop._spawn_agent(TASK_DICT) == 4242

        config = spawner_cls.call_args.kwargs["worktree_setup_config"]
        assert config.setup_command == ("make setup" if runs else None)
        assert tuple(config.symlink_dirs) == (".venv",)
        assert tuple(config.copy_files) == ("local.env",)
        warned = [r.getMessage() for r in caplog.records if "bernstein trust" in r.getMessage()]
        assert len(warned) == (0 if runs else 1)

    def test_spawn_failure_returns_none_and_warns(self, tmp_path: Path, caplog) -> None:
        """A spawn error is logged as a warning and returns None instead of raising."""
        loop = _make_loop(tmp_path)

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=mock.MagicMock()),
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
            caplog.at_level("WARNING", logger="bernstein.cli.commands.worker_cmd"),
        ):
            spawner_cls.return_value.spawn_for_tasks.side_effect = RuntimeError("boom")
            pid = loop._spawn_agent(TASK_DICT)

        assert pid is None
        assert any("Failed to spawn agent for task task-42" in rec.getMessage() for rec in caplog.records)

    def test_spawn_returns_none_when_session_has_no_pid(self, tmp_path: Path) -> None:
        """A session without a PID yields None so the slot is not consumed."""
        loop = _make_loop(tmp_path)
        session = AgentSession(id="backend-abc", role="backend", pid=None)

        with (
            mock.patch("bernstein.adapters.registry.get_adapter", return_value=mock.MagicMock()),
            mock.patch("bernstein.core.agents.spawner.AgentSpawner", autospec=True) as spawner_cls,
        ):
            spawner_cls.return_value.spawn_for_tasks.return_value = session
            pid = loop._spawn_agent(TASK_DICT)

        assert pid is None
