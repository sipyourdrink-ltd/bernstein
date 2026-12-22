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

import httpx
import pytest
from starlette.testclient import TestClient

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.cli.commands import worker_cmd
from bernstein.cli.commands.worker_cmd import WorkerLoop, _Report
from bernstein.core.git.worktree import WorktreeManager, WorktreeSetupConfig
from bernstein.core.persistence.workspace import grant_workspace_trust
from bernstein.core.server import create_app

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


def _make_loop(tmp_path: Path) -> WorkerLoop:
    return WorkerLoop(
        server_url="http://central:8052",
        name="test-node",
        auth_token="secret-token",
        adapter="claude",
        workdir=tmp_path,
    )


def _accepting_client() -> mock.MagicMock:
    client = mock.MagicMock()
    client.post.return_value.status_code = 200
    return client


def _fake_waitpid(monkeypatch: pytest.MonkeyPatch, answer: tuple[int, int]) -> None:
    """Answer for the fake agent only; other children (git) are waited for as usual."""
    real = os.waitpid

    def waitpid(pid: int, flags: int) -> tuple[int, int]:
        return answer if pid == 4321 else real(pid, flags)

    monkeypatch.setattr(worker_cmd.os, "waitpid", waitpid)


def _finish(loop: WorkerLoop, monkeypatch: pytest.MonkeyPatch, task_id: str, *, ok: bool = True) -> None:
    """Let the agent of *task_id* exit, cleanly with its branch pushed or with an error."""
    _fake_waitpid(monkeypatch, (4321, 0 if ok else 3 << 8))
    monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/s", "a" * 40))
    loop._active_tasks[task_id] = 4321
    loop._reap_finished()


class TestReportDelivery:
    """A terminal report stays queued until the server takes it."""

    @pytest.mark.parametrize(
        "first",
        [httpx.ConnectError("down"), 500, 503, 401, 403, 429],
        ids=["unreachable", "500", "503", "401", "403", "429"],
    )
    @pytest.mark.parametrize("outcome", ["complete", "fail"])
    def test_a_report_the_server_did_not_take_is_sent_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: int | Exception, outcome: str
    ) -> None:
        loop = _make_loop(tmp_path)
        _finish(loop, monkeypatch, "t-1", ok=outcome == "complete")
        answers: list[int | Exception] = [first, 200]
        posted: list[str] = []

        def central(request: httpx.Request) -> httpx.Response:
            posted.append(request.url.path)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return httpx.Response(answer)

        with httpx.Client(transport=httpx.MockTransport(central)) as client:
            loop._report_finished(client)
            assert len(loop._pending_reports) == 1
            loop._report_finished(client)
            loop._report_finished(client)

        assert posted == [f"/tasks/t-1/{outcome}"] * 2
        assert loop._pending_reports == []

    @pytest.mark.parametrize("status", [200, 404, 409, 422])
    def test_a_definitive_answer_ends_the_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
    ) -> None:
        loop = _make_loop(tmp_path)
        _finish(loop, monkeypatch, "t-1")

        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as client:
            loop._report_finished(client)

        assert loop._pending_reports == []

    def test_nothing_is_sent_after_the_shutdown_deadline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        _finish(loop, monkeypatch, "t-1")
        client = _accepting_client()

        loop._report_finished(client, deadline=0.0)

        client.post.assert_not_called()
        assert len(loop._pending_reports) == 1


class TestAttemptBinding:
    """A late report applies only to the claim it came from (real task server)."""

    @pytest.fixture
    def central(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
        monkeypatch.setenv("BERNSTEIN_AUTH_DISABLED", "1")
        app = create_app(jsonl_path=tmp_path / "server" / "tasks.jsonl")
        with TestClient(app) as client:
            yield client

    def _claim(self, loop: WorkerLoop, central: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
        created = central.post("/tasks", json={"title": "t", "description": "d", "role": "backend"})
        assert created.status_code == 201, created.text
        loop._roles = ["backend"]
        monkeypatch.setattr(loop, "_sync_task_base", lambda task: None)
        monkeypatch.setattr(loop, "_check_claim_repository", lambda task: None)
        monkeypatch.setattr(loop, "_spawn_agent", lambda task: 4321)
        monkeypatch.setattr(loop, "_max_agents", 1)
        monkeypatch.setattr("bernstein.core.platform_compat.process_alive", lambda pid: True)
        _fake_waitpid(monkeypatch, (0, 0))
        loop._claim_available_tasks(central)
        return str(created.json()["id"])

    def _loop(self, tmp_path: Path) -> WorkerLoop:
        return WorkerLoop(server_url="http://testserver", name="n", adapter="claude", workdir=tmp_path)

    @pytest.mark.parametrize("ok", [True, False], ids=["complete", "fail"])
    @pytest.mark.parametrize("reclaimed", [True, False], ids=["reclaimed", "back-in-pool"])
    def test_a_late_report_leaves_the_newer_attempt_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, central: TestClient, ok: bool, reclaimed: bool
    ) -> None:
        loop = self._loop(tmp_path)
        task_id = self._claim(loop, central, monkeypatch)
        _finish(loop, monkeypatch, task_id, ok=ok)
        assert central.post(f"/tasks/{task_id}/release", json={}).status_code == 200
        if reclaimed:
            assert central.post(f"/tasks/{task_id}/claim").status_code == 200
        before = central.get(f"/tasks/{task_id}").json()

        loop._report_finished(central)

        after = central.get(f"/tasks/{task_id}").json()
        assert (after["status"], after["version"]) == (before["status"], before["version"])
        assert loop._pending_reports == []

    @pytest.mark.parametrize("ok", [True, False], ids=["complete", "fail"])
    def test_an_edit_to_the_claimed_task_does_not_end_the_attempt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, central: TestClient, ok: bool
    ) -> None:
        """``version`` moves on a priority change; the claim is still the same one."""
        loop = self._loop(tmp_path)
        task_id = self._claim(loop, central, monkeypatch)
        _finish(loop, monkeypatch, task_id, ok=ok)
        # The pushed branch is made up: the server has nothing to fetch.
        monkeypatch.setattr("bernstein.core.routes.task_crud._fetch_remote_agent_branch", lambda *args: None)
        claimed = central.get(f"/tasks/{task_id}").json()["version"]
        assert central.post(f"/tasks/{task_id}/prioritize").status_code == 200
        assert central.get(f"/tasks/{task_id}").json()["version"] > claimed

        loop._report_finished(central)

        assert central.get(f"/tasks/{task_id}").json()["status"] == ("done" if ok else "failed")

    def test_a_stale_structured_report_is_refused_too(self, central: TestClient) -> None:
        created = central.post("/tasks", json={"title": "t", "description": "d", "role": "backend"})
        task_id = created.json()["id"]
        central.post(f"/tasks/{task_id}/claim")

        for payload in ({"status": "nonsense"}, None):
            body = {"result_summary": "x", "expected_claimed_at": 1.0}
            if payload is not None:
                body["payload"] = payload
            assert central.post(f"/tasks/{task_id}/complete", json=body).status_code == 409
        assert central.get(f"/tasks/{task_id}").json()["status"] == "claimed"


class TestDeliveryBaseline:
    """Delivery is judged against the worktree as the agent found it (real spawner)."""

    def _spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: Callable[[Path], None]
    ) -> tuple[WorkerLoop, str]:
        for name in ("BERNSTEIN_SERVER_URL", "BERNSTEIN_AUTH_TOKEN"):
            monkeypatch.setenv(name, "")
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "worker@example.invalid")
        _git(repo, "config", "user.name", "worker")
        _git(repo, "config", "commit.gpgsign", "false")
        (repo / "setup.py").write_text(
            "open('lock.txt', 'w').write('resolved')\nopen('generated.txt', 'w').write('g')\n", encoding="utf-8"
        )
        (repo / "lock.txt").write_text("pinned", encoding="utf-8")
        (repo / ".gitignore").write_text(".sdd/\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        _git(repo, "remote", "add", "origin", str(origin))
        (repo / "bernstein.yaml").write_text(
            f"worktree_setup:\n  setup_command: '\"{sys.executable}\" setup.py'\n", encoding="utf-8"
        )
        grant_workspace_trust(repo)

        def run_agent(**kwargs: object) -> SpawnResult:
            workdir = kwargs["workdir"]
            assert isinstance(workdir, type(repo))
            agent(workdir)
            return SpawnResult(pid=4321, log_path=tmp_path / "agent.log")

        adapter = mock.MagicMock(spec=CLIAdapter)
        adapter.name.return_value = "claude"
        adapter.spawn.side_effect = run_agent
        loop = _make_loop(repo)
        with mock.patch("bernstein.adapters.registry.get_adapter", return_value=adapter):
            pid = loop._spawn_agent({"id": "t-b", "title": "work", "description": "d", "role": "backend"})
        assert pid == 4321
        adapter.spawn.assert_called_once()
        return loop, loop._task_sessions["t-b"]

    def test_setup_output_alone_is_not_a_delivery(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, _ = self._spawn(tmp_path, monkeypatch, lambda worktree: None)

        assert loop._push_agent_work("t-b") is None
        assert loop._nothing_to_deliver == {"t-b"}

    def test_an_agent_committing_only_setup_output_delivered_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def agent(worktree: Path) -> None:
            _git(worktree, "add", "-A")
            _git(worktree, "commit", "-q", "-m", "finish")

        loop, _ = self._spawn(tmp_path, monkeypatch, agent)

        assert loop._push_agent_work("t-b") is None

    def test_the_agents_own_change_is_delivered(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, session_id = self._spawn(
            tmp_path, monkeypatch, lambda worktree: (worktree / "fix.py").write_text("x = 1\n", encoding="utf-8")
        )

        delivery = loop._push_agent_work("t-b")

        assert delivery is not None
        assert delivery[0] == f"agent/{session_id}"

    def test_a_commit_already_on_the_run_branch_is_still_a_delivery(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def agent(worktree: Path) -> None:
            (worktree / "fix.py").write_text("x = 1\n", encoding="utf-8")
            _git(worktree, "add", "-A")
            _git(worktree, "commit", "-q", "-m", "fix")

        loop, session_id = self._spawn(tmp_path, monkeypatch, agent)
        # Another claim synced the workspace past the agent's commit.
        _git(loop._workdir, "merge", "-q", "--ff-only", f"agent/{session_id}")

        assert loop._push_agent_work("t-b") is not None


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
        assert loop._pending_reports == [
            _Report("task-1", True, "agent exited with code 0", ("agent/sess-1", "abc123"))
        ]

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
        tid, ok, detail, delivery, _claimed_at, _ask = loop._pending_reports[0]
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
        assert loop._pending_reports == [_Report("task-2", False, "agent exited with code 3", None)]

    def test_signal_kill_enqueues_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-3": 333}
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (pid, 9))
        monkeypatch.setattr(worker_cmd.os, "waitstatus_to_exitcode", lambda status: -9)

        assert loop._reap_finished() is True
        assert loop._pending_reports == [_Report("task-3", False, "agent exited with code -9", None)]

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

    def test_already_reaped_child_without_a_handle_is_not_a_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No exit status to read: nothing is pushed, and a completion the agent sent stands."""
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-5": 555}
        loop._task_sessions["task-5"] = "sess-5"
        monkeypatch.setattr(worker_cmd.os, "waitpid", mock.MagicMock(side_effect=ChildProcessError))
        push = mock.MagicMock()
        monkeypatch.setattr(loop, "_push_agent_work", push)

        assert loop._reap_finished() is True
        push.assert_not_called()
        assert loop._pending_reports == [
            _Report("task-5", False, "agent exit status unavailable", None, ask_server_first=True)
        ]

    @pytest.mark.parametrize("returncode", [-9, 3])
    def test_a_child_gone_between_waitpid_and_the_liveness_check_keeps_its_exit_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
    ) -> None:
        """``waitpid`` said running, then the adapter's watcher reaped the killed agent."""
        loop = _make_loop(tmp_path)
        loop._active_tasks = {"task-8": 888}
        loop._task_procs["task-8"] = mock.MagicMock(returncode=returncode, poll=lambda: returncode)
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda pid, flags: (0, 0))
        monkeypatch.setattr("bernstein.core.platform_compat.process_alive", lambda pid: False)
        monkeypatch.setattr(loop, "_push_agent_work", lambda tid: ("agent/sess-8", "f00"))

        assert loop._reap_finished() is True
        (report,) = loop._pending_reports
        assert (report[1], report[2], report[3]) == (False, f"agent exited with code {returncode}", None)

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
            _Report("task-6", ok, f"agent exited with code {code}", ("agent/sess-6", "f00") if ok else None)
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
        loop._baselines["sess-8"] = (_git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}"))
        return loop

    def test_branch_without_new_commits_is_not_delivered(self, loop: WorkerLoop) -> None:
        assert loop._push_agent_work("task-8") is None
        assert _git(loop._workdir, "ls-remote", "origin") == ""
        assert loop._nothing_to_deliver == {"task-8"}

    def test_branch_with_a_commit_is_pushed(self, loop: WorkerLoop) -> None:
        repo = loop._workdir
        (repo / "work.txt").write_text("done\n", encoding="utf-8")
        _git(repo, "add", "work.txt")
        tree = _git(repo, "write-tree")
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
        worktree = WorktreeManager(repo, setup_config=WorktreeSetupConfig(symlink_dirs=(".venv",))).create("sess-idle")
        loop._task_sessions["task-idle"] = "sess-idle"
        loop._record_baseline("sess-idle", worktree)

        assert loop._push_agent_work("task-idle") is None
        assert loop._nothing_to_deliver == {"task-idle"}


class TestReportFinished:
    def test_drains_queue_to_complete_and_fail(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._pending_reports = [
            _Report("t-ok", True, "done", ("agent/s1", "sha1")),
            _Report("t-bad", False, "boom", None),
        ]
        client = _accepting_client()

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
        loop._pending_reports = [_Report("t-local", True, "done locally", None)]
        client = _accepting_client()

        loop._report_finished(client)

        posted = client.post.call_args_list[0].kwargs.get("json")
        assert posted == {"result_summary": "done locally"}

    @pytest.mark.parametrize("status", ["done", "closed", "pending_approval"])
    def test_missing_commits_do_not_overwrite_the_agents_own_completion(self, tmp_path: Path, status: str) -> None:
        """A review task ends without commits; its agent already completed it."""
        loop = _make_loop(tmp_path)
        loop._pending_reports = [_Report("t-review", False, "no new commits", None, ask_server_first=True)]
        client = _accepting_client()
        client.get.return_value.json.return_value = {"status": status}

        loop._report_finished(client)

        assert client.get.call_args.args[0] == "http://central:8052/tasks/t-review"
        client.post.assert_not_called()
        assert loop._pending_reports == []

    def test_missing_commits_fail_a_task_nobody_completed(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._pending_reports = [_Report("t-idle", False, "no new commits", None, ask_server_first=True)]
        client = _accepting_client()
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
        report = _Report("t-review", False, "no new commits", None, ask_server_first=True)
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

        assert (posted, loop._pending_reports) == ([], [])

    def test_a_deleted_task_is_not_asked_about_forever(self, tmp_path: Path) -> None:
        loop = _make_loop(tmp_path)
        loop._pending_reports = [_Report("t-gone", False, "no new commits", None, ask_server_first=True)]

        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as client:
            loop._report_finished(client)

        assert loop._pending_reports == []

    def test_unpushed_commits_fail_the_task_without_asking_the_server(self, tmp_path: Path) -> None:
        """Commits that never left the node are lost work, whoever reported the task done."""
        loop = _make_loop(tmp_path)
        loop._pending_reports = [_Report("t-lost", False, "agent branch not pushed", None)]
        client = _accepting_client()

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
        client = _accepting_client()

        loop._reap_finished()
        loop._report_finished(client)

        (call,) = client.post.call_args_list
        assert call.args[0] == "http://central:8052/tasks/task-9/complete"
        assert call.kwargs["json"]["agent_branch"] == "agent/sess-9"
