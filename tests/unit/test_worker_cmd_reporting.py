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

import subprocess
from typing import TYPE_CHECKING
from unittest import mock

import httpx
import pytest

from bernstein.cli.commands import worker_cmd
from bernstein.cli.commands.worker_cmd import WorkerLoop
from bernstein.core.git.worktree import WorktreeManager, WorktreeSetupConfig

if TYPE_CHECKING:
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

    def test_already_reaped_child_enqueues_completion(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-5": 555}
        loop._task_sessions["task-5"] = "sess-5"

        def _raise(pid: int, flags: int) -> tuple[int, int]:
            raise ChildProcessError

        monkeypatch.setattr(worker_cmd.os, "waitpid", _raise)
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/sess-5", "def456"))

        assert loop._reap_finished() is True
        assert loop._pending_reports == [
            ("task-5", True, "worker reaped agent process (exit status unavailable)", ("agent/sess-5", "def456"))
        ]

    @pytest.mark.parametrize(("code", "ok"), [(0, True), (3, False), (-9, False)])
    def test_child_reaped_by_another_thread_reports_its_real_exit_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, ok: bool
    ) -> None:
        """The adapter's watcher may reap first; its Popen still holds the code."""
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-6": 666}
        loop._task_procs["task-6"] = mock.MagicMock(returncode=code, poll=lambda: code)
        monkeypatch.setattr(worker_cmd.os, "waitpid", mock.MagicMock(side_effect=ChildProcessError))
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/sess-6", "f00"))

        assert loop._reap_finished() is True
        assert loop._pending_reports == [
            ("task-6", ok, f"agent exited with code {code}", ("agent/sess-6", "f00") if ok else None)
        ]
        assert loop._task_procs == {}

    def test_child_being_reaped_right_now_waits_for_the_next_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-7": 777}
        loop._task_procs["task-7"] = mock.MagicMock(returncode=None, poll=lambda: None)
        monkeypatch.setattr(worker_cmd.os, "waitpid", mock.MagicMock(side_effect=ChildProcessError))

        assert loop._reap_finished() is False
        assert loop._active_tasks == {"task-7": 777}
        assert loop._pending_reports == []


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class TestPushAgentWork:
    """Delivery needs commits on the agent branch, not just a clean exit."""

    @pytest.fixture
    def loop(self, tmp_path: Path) -> WorkerLoop:
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "worker@example.invalid")
        _git(repo, "config", "user.name", "worker")
        _git(repo, "config", "commit.gpgsign", "false")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
        _git(repo, "remote", "add", "origin", str(origin))
        _git(repo, "branch", "agent/sess-8")
        loop = _make_loop(repo)
        loop._task_sessions["task-8"] = "sess-8"
        return loop

    def test_branch_without_new_commits_is_not_delivered(self, loop: WorkerLoop) -> None:
        assert loop._push_agent_work("task-8") is None
        assert _git(loop._workdir, "ls-remote", "origin") == ""
        assert loop._nothing_to_deliver == {"task-8"}

    def test_branch_with_a_commit_is_pushed(self, loop: WorkerLoop) -> None:
        repo = loop._workdir
        tree = _git(repo, "rev-parse", "HEAD^{tree}")
        sha = _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "agent work")
        _git(repo, "branch", "-f", "agent/sess-8", sha)

        assert loop._push_agent_work("task-8") == ("agent/sess-8", sha)
        assert _git(repo, "ls-remote", "origin", "refs/heads/agent/sess-8").startswith(sha)

    def test_a_shared_directory_link_is_not_work(self, loop: WorkerLoop) -> None:
        """The auto-commit must not turn the worktree's own `.venv` link into a delivery."""
        repo = loop._workdir
        (repo / ".gitignore").write_text(".sdd/\n.venv/\n", encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-q", "-m", "ignore")
        (repo / ".venv").mkdir()
        WorktreeManager(repo, setup_config=WorktreeSetupConfig(symlink_dirs=(".venv",))).create("sess-idle")
        loop._task_sessions["task-idle"] = "sess-idle"

        assert loop._push_agent_work("task-idle") is None
        assert loop._nothing_to_deliver == {"task-idle"}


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

    @pytest.mark.parametrize("status", ["done", "closed", "pending_approval"])
    def test_missing_commits_do_not_overwrite_the_agents_own_completion(self, tmp_path: Path, status: str) -> None:
        """A review task ends without commits; its agent already completed it."""
        loop = _make_loop(tmp_path)
        loop._nothing_to_deliver = {"t-review"}
        loop._pending_reports = [("t-review", False, "no new commits", None)]
        client = mock.MagicMock()
        client.get.return_value.json.return_value = {"status": status}

        loop._report_finished(client)

        assert client.get.call_args.args[0] == "http://central:8052/tasks/t-review"
        client.post.assert_not_called()
        assert loop._nothing_to_deliver == set()

    def test_missing_commits_fail_a_task_nobody_completed(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._nothing_to_deliver = {"t-idle"}
        loop._pending_reports = [("t-idle", False, "no new commits", None)]
        client = mock.MagicMock()
        client.get.return_value.json.return_value = {"status": "claimed"}

        loop._report_finished(client)

        (call,) = client.post.call_args_list
        assert call.args[0] == "http://central:8052/tasks/t-idle/fail"

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.ConnectError("down"),
            httpx.Response(503),
            httpx.Response(200, text="<html>"),
            httpx.Response(200, json=[]),
        ],
        ids=["unreachable", "5xx", "not-json", "no-status"],
    )
    def test_an_unknown_task_state_is_asked_again_not_failed(
        self, tmp_path: Path, answer: httpx.Response | Exception
    ) -> None:
        """The agent may have completed the task; a /fail would overwrite its result."""
        loop = _make_loop(tmp_path)
        report = ("t-review", False, "no new commits", None)
        loop._nothing_to_deliver = {"t-review"}
        loop._pending_reports = [report]
        posted: list[str] = []
        state: list[httpx.Response | Exception] = [answer]

        def central(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                posted.append(request.url.path)
                return httpx.Response(200)
            if isinstance(state[0], Exception):
                raise state[0]
            return state[0]

        with httpx.Client(transport=httpx.MockTransport(central)) as client:
            loop._report_finished(client)
            assert (posted, loop._pending_reports) == ([], [report])

            state[0] = httpx.Response(200, json={"status": "done"})
            loop._report_finished(client)

        assert (posted, loop._pending_reports, loop._nothing_to_deliver) == ([], [], set())

    def test_a_deleted_task_is_not_asked_about_forever(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._nothing_to_deliver = {"t-gone"}
        loop._pending_reports = [("t-gone", False, "no new commits", None)]

        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as client:
            loop._report_finished(client)

        assert loop._pending_reports == []

    def test_unpushed_commits_fail_the_task_without_asking_the_server(self, tmp_path: Path) -> None:
        """Commits that never left the node are lost work, whoever reported the task done."""
        loop = _make_loop(tmp_path)
        loop._pending_reports = [("t-lost", False, "agent branch not pushed", None)]
        client = mock.MagicMock()

        loop._report_finished(client)

        client.get.assert_not_called()
        (call,) = client.post.call_args_list
        assert call.args[0] == "http://central:8052/tasks/t-lost/fail"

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
