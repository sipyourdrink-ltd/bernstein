"""Regression tests for worker-side terminal-state reporting (#2808).

Before this fix, ``WorkerLoop._complete_task`` / ``_fail_task`` had zero call
sites: a worker reaped a finished agent's PID (freeing the slot) but never told
the server, so a remotely executed task stayed CLAIMED forever regardless of
whether the in-agent completion curl fired. ``_reap_finished`` now records a
terminal outcome per reaped agent (success/failure from the exit code) and
``_report_finished`` drains those to ``/complete`` / ``/fail``.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.cli.commands import worker_cmd
from bernstein.cli.commands.worker_cmd import WorkerLoop

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _make_loop(tmp_path: Path) -> WorkerLoop:
    return WorkerLoop(
        server_url="http://central:8052",
        name="test-node",
        auth_token="secret-token",
        adapter="claude",
        workdir=tmp_path,
    )


class TestReapEnqueuesTerminalOutcome:
    def test_clean_exit_enqueues_completion(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-1": 111}
        loop._task_sessions["task-1"] = "sess-1"
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (pid, 0))
        monkeypatch.setattr(worker_cmd.os, "waitstatus_to_exitcode", lambda status: 0)
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/sess-1", "abc123"))

        assert loop._reap_finished() is True
        assert loop._active_tasks == {}
        assert loop._pending_reports == [("task-1", True, "agent exited with code 0", ("agent/sess-1", "abc123"))]

    def test_clean_exit_push_failure_becomes_task_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When push fails, the task is failed, not completed (#6538)."""
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-1b": 112}
        loop._task_sessions["task-1b"] = "sess-1b"
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (pid, 0))
        monkeypatch.setattr(worker_cmd.os, "waitstatus_to_exitcode", lambda status: 0)
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: None)

        assert loop._reap_finished() is True
        tid, ok, detail, delivery = loop._pending_reports[0]
        assert tid == "task-1b"
        assert ok is False
        assert "delivery failed" in detail
        assert delivery is None

    def test_nonzero_exit_enqueues_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-2": 222}
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (pid, 3 << 8))
        monkeypatch.setattr(worker_cmd.os, "waitstatus_to_exitcode", lambda status: 3)

        assert loop._reap_finished() is True
        assert loop._pending_reports == [("task-2", False, "agent exited with code 3", None)]

    def test_signal_kill_enqueues_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-3": 333}
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (pid, 9))
        monkeypatch.setattr(worker_cmd.os, "waitstatus_to_exitcode", lambda status: -9)

        assert loop._reap_finished() is True
        assert loop._pending_reports == [("task-3", False, "agent exited with code -9", None)]

    def test_still_running_agent_is_not_reaped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-4": 444}
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (0, 0))
        monkeypatch.setattr(
            "bernstein.core.platform_compat.process_alive",
            lambda pid: True,
        )

        assert loop._reap_finished() is False
        assert loop._active_tasks == {"task-4": 444}
        assert loop._pending_reports == []

    def test_already_reaped_child_without_a_handle_enqueues_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-5": 555}
        loop._task_sessions["task-5"] = "sess-5"

        def _raise(pid: int, flags: int) -> tuple[int, int]:
            raise ChildProcessError

        monkeypatch.setattr(worker_cmd.os, "waitpid", _raise)
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/sess-5", "def456"))

        assert loop._reap_finished() is True
        assert loop._pending_reports == [("task-5", False, "agent exit status unavailable", None)]


class TestReportFinished:
    def test_drains_queue_to_complete_and_fail(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._pending_reports = [
            ("t-ok", True, "done", ("agent/s1", "sha1")),
            ("t-bad", False, "boom", None),
        ]
        client = mock.MagicMock()

        loop._report_finished(client)

        posted = {call.args[0]: call.kwargs.get("json") for call in client.post.call_args_list}
        assert posted["http://central:8052/tasks/t-ok/complete"] == {
            "result_summary": "done",
            "agent_branch": "agent/s1",
            "agent_sha": "sha1",
        }
        assert posted["http://central:8052/tasks/t-bad/fail"] == {"reason": "boom"}
        assert loop._pending_reports == []

    def test_complete_without_delivery_omits_branch_fields(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._pending_reports = [("t-local", True, "done locally", None)]
        client = mock.MagicMock()

        loop._report_finished(client)

        posted = client.post.call_args_list[0].kwargs.get("json")
        assert posted == {"result_summary": "done locally"}

    def test_noop_when_queue_empty(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        client = mock.MagicMock()
        loop._report_finished(client)
        client.post.assert_not_called()

    def test_reap_then_report_drives_completion(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """End-to-end: a reaped clean exit reaches the server's /complete route."""
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-9": 999}
        loop._task_sessions["task-9"] = "sess-9"
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (pid, 0))
        monkeypatch.setattr(worker_cmd.os, "waitstatus_to_exitcode", lambda status: 0)
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/sess-9", "aaa"))
        client = mock.MagicMock()

        loop._reap_finished()
        loop._report_finished(client)

        (call,) = client.post.call_args_list
        assert call.args[0] == "http://central:8052/tasks/task-9/complete"
        assert call.kwargs["json"]["agent_branch"] == "agent/sess-9"


def _child(code: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", f"raise SystemExit({code})"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX child reaping")
class TestAgentReapedByAnotherThread:
    """The exit status survives when something else in the process reaps the agent."""

    def _loop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proc: subprocess.Popen[bytes]) -> WorkerLoop:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"t": proc.pid}
        loop._task_procs = {"t": proc}
        monkeypatch.setattr(loop, "_push_agent_work", lambda _: ("agent/s", "a" * 40))
        return loop

    def test_reaped_before_waitpid(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        proc = _child(3)
        loop = self._loop(tmp_path, monkeypatch, proc)
        proc.wait()

        loop._reap_finished()

        assert loop._pending_reports == [("t", False, "agent exited with code 3", None)]

    def test_reaped_between_waitpid_and_the_liveness_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proc = _child(3)
        loop = self._loop(tmp_path, monkeypatch, proc)
        real = os.waitpid

        def waitpid(pid: int, flags: int) -> tuple[int, int]:
            if flags != os.WNOHANG or proc.returncode is not None:
                return real(pid, flags)
            proc.wait()  # the other thread gets there right after our "still running"
            return (0, 0)

        monkeypatch.setattr(worker_cmd.os, "waitpid", waitpid)

        loop._reap_finished()

        assert loop._pending_reports == [("t", False, "agent exited with code 3", None)]

    def test_a_status_nobody_stored_is_a_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        proc = _child(3)
        loop = self._loop(tmp_path, monkeypatch, proc)
        os.waitpid(proc.pid, 0)  # reaped behind the Popen's back

        loop._reap_finished()
        assert loop._pending_reports == []  # the reaping thread may still be storing it

        monkeypatch.setattr(worker_cmd, "_EXIT_STATUS_GRACE_S", 0.0)
        loop._reap_finished()

        assert loop._pending_reports == [("t", False, "agent exit status unavailable", None)]
        assert loop._active_tasks == {}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class TestWithheldTokenDelivery:
    """With the token withheld, a clean exit needs work of the agent's own (real spawner)."""

    def _finish(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: Callable[[Path], None], *, withhold: bool = True
    ) -> WorkerLoop:
        for name in ("BERNSTEIN_SERVER_URL", "BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_CLUSTER_AUTH_SECRET"):
            monkeypatch.setenv(name, "")
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "worker@example.invalid")
        _git(repo, "config", "user.name", "worker")
        _git(repo, "config", "commit.gpgsign", "false")
        (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        (repo / ".claude").mkdir()
        (repo / ".claude" / "settings.local.json").write_text("{}\n", encoding="utf-8")
        _git(repo, "add", "-A", "-f")
        _git(repo, "commit", "-q", "-m", "base")
        _git(repo, "remote", "add", "origin", str(origin))

        def run_agent(**kwargs: object) -> SpawnResult:
            workdir = kwargs["workdir"]
            assert isinstance(workdir, type(repo))
            agent(workdir)
            return SpawnResult(pid=4321, log_path=tmp_path / "agent.log")

        adapter = mock.MagicMock(spec=CLIAdapter)
        adapter.name.return_value = "claude"
        adapter.spawn.side_effect = run_agent
        loop = WorkerLoop(
            server_url="http://central:8052",
            auth_token="secret-token",
            adapter="claude",
            workdir=repo,
            withhold_agent_token=withhold,
        )
        with mock.patch("bernstein.adapters.registry.get_adapter", return_value=adapter):
            pid = loop._spawn_agent({"id": "t", "title": "work", "description": "d", "role": "backend"})
        assert pid == 4321
        real = os.waitpid
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda p, f: (p, 0) if p == 4321 else real(p, f))
        loop._active_tasks["t"] = pid
        loop._reap_finished()
        return loop

    @staticmethod
    def _runtime_files_only(worktree: Path) -> None:
        (worktree / ".claude" / "settings.local.json").write_text('{"hooks": {}}\n', encoding="utf-8")
        (worktree / ".aider.chat.history.md").write_text("chat\n", encoding="utf-8")
        (worktree / ".gitignore").write_text("build/\n.aider*\n", encoding="utf-8")

    @staticmethod
    def _commits_runtime_files(worktree: Path) -> None:
        TestWithheldTokenDelivery._runtime_files_only(worktree)
        _git(worktree, "add", "-A", "-f")
        _git(worktree, "commit", "-q", "-m", "finish")

    @pytest.mark.parametrize(
        "agent",
        [lambda _: None, _runtime_files_only, _commits_runtime_files],
        ids=["nothing", "runtime-files", "committed-runtime-files"],
    )
    def test_no_work_fails_the_task_and_pushes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: Callable[[Path], None]
    ) -> None:
        loop = self._finish(tmp_path, monkeypatch, agent)

        ((_, ok, detail, delivery),) = loop._pending_reports
        assert (ok, delivery) == (False, None)
        assert detail.endswith("agent branch holds no work since spawn")
        assert _git(tmp_path / "origin.git", "branch", "--list") == ""

    @pytest.mark.parametrize("name", ["fix.py", ".gitignore"])
    def test_the_agents_own_change_is_delivered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        loop = self._finish(tmp_path, monkeypatch, lambda w: (w / name).write_text("x\n", encoding="utf-8"))

        ((_, ok, _, delivery),) = loop._pending_reports
        assert ok
        assert delivery is not None
