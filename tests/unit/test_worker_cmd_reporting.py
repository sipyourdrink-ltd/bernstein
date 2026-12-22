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
import threading
import time
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.cli.commands import worker_cmd
from bernstein.cli.commands.worker_cmd import WorkerLoop
from bernstein.core.git.worktree import WorktreeManager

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


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _write(root: Path, name: str, content: str = "x\n") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit(cwd: Path, name: str, content: str = "x\n") -> None:
    _write(cwd, name, content)
    _git(cwd, "add", "-f", name)
    _git(cwd, "commit", "-q", "-m", name)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace on ``main`` with one commit and a bare ``origin``."""
    for name in ("BERNSTEIN_SERVER_URL", "BERNSTEIN_AUTH_TOKEN", "BERNSTEIN_CLUSTER_AUTH_SECRET"):
        monkeypatch.setenv(name, "")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "worker")
    _git(repo, "config", "commit.gpgsign", "false")
    _write(repo, ".gitignore", "build/\n")
    _write(repo, ".claude/settings.local.json", "{}\n")
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "remote", "add", "origin", str(origin))
    return repo


def _spawn(
    repo: Path,
    agent: Callable[[Path], None] = lambda _: None,
    *,
    adapter_name: str = "claude",
    withhold: bool = True,
    proc: subprocess.Popen[bytes] | None = None,
) -> tuple[WorkerLoop, Path]:
    """Claim one task through the real spawner; *agent* runs inside the adapter's spawn."""
    worktrees: list[Path] = []
    pid = 4321 if proc is None else proc.pid

    def run_agent(**kwargs: object) -> SpawnResult:
        workdir = kwargs["workdir"]
        assert isinstance(workdir, type(repo))
        worktrees.append(workdir)
        agent(workdir)
        return SpawnResult(pid=pid, log_path=repo.parent / "agent.log", proc=proc)

    adapter = mock.MagicMock(spec=CLIAdapter)
    adapter.name.return_value = adapter_name
    adapter.spawn.side_effect = run_agent
    loop = WorkerLoop(
        server_url="http://central:8052",
        auth_token="secret-token",
        adapter=adapter_name,
        model="test-model",
        workdir=repo,
        withhold_agent_token=withhold,
    )
    with mock.patch("bernstein.adapters.registry.get_adapter", return_value=adapter):
        assert loop._spawn_agent({"id": "t", "title": "work", "description": "d", "role": "backend"}) == pid
    loop._active_tasks["t"] = pid
    return loop, worktrees[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX child reaping")
class TestAgentReapedByAnotherThread:
    """The exit status survives when something else in the process reaps the agent."""

    def _spawn_child(self, repo: Path, code: int = 3) -> tuple[WorkerLoop, subprocess.Popen[bytes]]:
        proc = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({code})"])
        loop, _ = _spawn(repo, withhold=False, proc=proc)
        return loop, proc

    def test_reaped_before_waitpid(self, repo: Path) -> None:
        loop, proc = self._spawn_child(repo)
        proc.wait()

        loop._reap_finished()

        assert loop._pending_reports == [("t", False, "agent exited with code 3", None)]

    def test_reaped_between_waitpid_and_the_liveness_probe(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, proc = self._spawn_child(repo)
        real = os.waitpid

        def waitpid(pid: int, flags: int) -> tuple[int, int]:
            if pid != proc.pid or flags != os.WNOHANG or proc.returncode is not None:
                return real(pid, flags)
            proc.wait()  # the other thread gets there right after our "still running"
            return (0, 0)

        monkeypatch.setattr(worker_cmd.os, "waitpid", waitpid)

        loop._reap_finished()

        assert loop._pending_reports == [("t", False, "agent exited with code 3", None)]

    def test_a_status_nobody_stored_is_a_failure(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, proc = self._spawn_child(repo)
        os.waitpid(proc.pid, 0)  # reaped behind the Popen's back

        loop._reap_finished()
        assert loop._pending_reports == []  # the reaping thread may still be storing it

        monkeypatch.setattr(worker_cmd, "_EXIT_STATUS_GRACE_S", 0.0)
        loop._reap_finished()

        assert loop._pending_reports == [("t", False, "agent exit status unavailable", None)]
        assert loop._active_tasks == {}

    def _run_until_stopped(self, loop: WorkerLoop, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, object]]:
        """Run the worker for one cycle; return what it sent the server, in order."""
        sent: list[tuple[str, object]] = []

        def heartbeat(*_: object) -> tuple[str, float]:
            loop._wake.signal_abort()
            return "node", time.monotonic()

        monkeypatch.setattr(worker_cmd.signal, "signal", lambda *_: None)
        monkeypatch.setattr(loop, "_workspace_setup_error", lambda: None)
        monkeypatch.setattr(loop, "_register_with_retry", lambda _: "node")
        monkeypatch.setattr(loop, "_enrol", lambda _: None)
        monkeypatch.setattr(loop, "_do_heartbeat", heartbeat)
        monkeypatch.setattr(loop, "_claim_available_tasks", lambda *_: None)
        monkeypatch.setattr(loop, "_complete_task", lambda *a: sent.append(("complete", a[1])))
        monkeypatch.setattr(loop, "_fail_task", lambda *a: sent.append(("fail", a[2])))
        monkeypatch.setattr(loop, "_unregister", lambda *_: sent.append(("unregister", None)))
        loop.run()
        return sent

    def test_stopping_waits_for_a_status_still_being_stored(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, proc = self._spawn_child(repo, code=0)
        os.waitpid(proc.pid, 0)
        monkeypatch.setattr(loop, "_push_agent_work", lambda _: ("agent/s", "a" * 40))
        store = threading.Timer(0.3, lambda: setattr(proc, "returncode", 0))
        store.start()

        sent = self._run_until_stopped(loop, monkeypatch)
        store.join()

        assert sent == [("complete", "t"), ("unregister", None)]

    def test_stopping_gives_up_on_a_status_after_the_grace(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, proc = self._spawn_child(repo)
        os.waitpid(proc.pid, 0)
        monkeypatch.setattr(worker_cmd, "_EXIT_STATUS_GRACE_S", 0.2)

        sent = self._run_until_stopped(loop, monkeypatch)

        assert sent == [("fail", "agent exit status unavailable"), ("unregister", None)]

    def test_stopping_does_not_wait_for_a_running_agent(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(worker_cmd, "_EXIT_STATUS_GRACE_S", 30.0)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            loop, _ = _spawn(repo, withhold=False, proc=proc)

            started = time.monotonic()

            sent = self._run_until_stopped(loop, monkeypatch)

            assert time.monotonic() - started < 15
            assert sent == [("unregister", None)]
            assert proc.poll() is None
        finally:
            proc.kill()
            proc.wait()


class TestWithheldTokenDelivery:
    """With the token withheld, a clean exit needs work of the agent's own (real spawner)."""

    def _exit_cleanly(self, loop: WorkerLoop, monkeypatch: pytest.MonkeyPatch) -> tuple[bool, str, object]:
        real = os.waitpid
        monkeypatch.setattr(worker_cmd.os, "waitpid", lambda p, f: (p, 0) if p == 4321 else real(p, f))
        loop._reap_finished()
        ((_, ok, detail, delivery),) = loop._pending_reports
        return ok, detail, delivery

    def _assert_not_delivered(self, repo: Path, loop: WorkerLoop, monkeypatch: pytest.MonkeyPatch) -> None:
        ok, detail, delivery = self._exit_cleanly(loop, monkeypatch)
        assert (ok, delivery) == (False, None)
        assert detail.endswith("agent branch holds no work since spawn")
        assert _git(repo.parent / "origin.git", "branch", "--list", "agent/*") == ""

    def _assert_delivered(self, loop: WorkerLoop, monkeypatch: pytest.MonkeyPatch) -> None:
        ok, detail, delivery = self._exit_cleanly(loop, monkeypatch)
        assert ok, detail
        assert delivery is not None

    @staticmethod
    def _runtime_files_only(worktree: Path) -> None:
        _write(worktree, ".claude/settings.local.json", '{"hooks": {}}\n')
        _write(worktree, ".aider.chat.history.md")
        _write(worktree, ".aider.input.history")
        _write(worktree, ".aider.llm.history")
        _write(worktree, ".aider.tags.cache.v4/cache.db")
        _write(worktree, ".gitignore", "build/\n.aider*\n")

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
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, agent: Callable[[Path], None]
    ) -> None:
        loop, _ = _spawn(repo, agent, adapter_name="aider")

        self._assert_not_delivered(repo, loop, monkeypatch)

    @pytest.mark.parametrize("name", ["fix.py", ".gitignore", ".aider.conf.yml", ".aiderignore"])
    def test_the_agents_own_change_is_delivered(self, repo: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        loop, _ = _spawn(repo, lambda w: _write(w, name), adapter_name="aider")

        self._assert_delivered(loop, monkeypatch)

    def test_an_aider_ignore_line_is_work_for_another_adapter(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loop, _ = _spawn(repo, lambda w: _write(w, ".gitignore", "build/\n.aider*\n"))

        self._assert_delivered(loop, monkeypatch)

    def test_a_commit_made_as_soon_as_the_agent_starts_is_delivered(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loop, _ = _spawn(repo, lambda w: _commit(w, "fix.py"))

        self._assert_delivered(loop, monkeypatch)

    def test_agent_control_files_are_never_work(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, worktree = _spawn(repo)
        # The agent CLI rewrites both while it runs.
        for name in (".claude/settings.local.json", ".claude/scheduled_tasks.json"):
            _commit(worktree, name, '{"rewritten": true}\n')

        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_setup_instructions_committed_unchanged_are_not_work(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loop, worktree = _spawn(repo)
        _git(worktree, "add", "-f", "CLAUDE.md")
        _git(worktree, "commit", "-q", "-m", "instructions")

        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_a_changed_tracked_claude_md_is_delivered(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _commit(repo, "CLAUDE.md", "project instructions\n")
        loop, worktree = _spawn(repo)
        # The spawner hides its own override; the task has to lift that to commit.
        _git(worktree, "update-index", "--no-skip-worktree", "CLAUDE.md")
        _commit(worktree, "CLAUDE.md", "the task's real change\n")

        self._assert_delivered(loop, monkeypatch)

    def test_a_changed_cursor_config_is_delivered(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, worktree = _spawn(repo, lambda w: _write(w, ".cursor/mcp.json", "{}\n"))
        _write(worktree, ".cursor/mcp.json", "the task's real change\n")

        self._assert_delivered(loop, monkeypatch)

    def test_a_cursor_config_written_by_setup_is_not_work(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, _ = _spawn(repo, lambda w: _write(w, ".cursor/mcp.json", "{}\n"))

        self._assert_not_delivered(repo, loop, monkeypatch)

    @pytest.mark.parametrize("changed", [False, True], ids=["as-injected", "changed"])
    def test_a_committed_injected_skill_is_work_only_once_changed(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
    ) -> None:
        loop, worktree = _spawn(repo)
        skill = sorted((worktree / ".claude" / "skills").glob("*.md"))[0]
        if changed:
            skill.write_text("the task's real change\n", encoding="utf-8")
        _git(worktree, "add", "-f", str(skill.relative_to(worktree)))
        _git(worktree, "commit", "-q", "-m", "skill")

        if changed:
            self._assert_delivered(loop, monkeypatch)
        else:
            self._assert_not_delivered(repo, loop, monkeypatch)

    @pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
    @pytest.mark.parametrize(
        ("link", "points_at"),
        [(".claude/settings.local.json", "../config/claude-settings.json"), (".claude", "config")],
        ids=["file", "parent-directory"],
    )
    def test_settings_written_through_a_symlink_are_not_work(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, link: str, points_at: str
    ) -> None:
        _git(repo, "rm", "-q", "-r", ".claude")
        _commit(repo, "config/claude-settings.json", "{}\n")
        _commit(repo, "config/settings.local.json", "{}\n")
        (repo / link).parent.mkdir(exist_ok=True)
        (repo / link).symlink_to(points_at)
        _git(repo, "add", "-f", link)
        _git(repo, "commit", "-q", "-m", "link")
        setup = ClaudeCodeAdapter()

        loop, worktree = _spawn(repo, lambda w: setup._inject_hooks_config(w, "s"))

        assert _git(worktree, "status", "--porcelain", "config") != ""
        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_merging_main_is_not_work(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, worktree = _spawn(repo)
        _commit(repo, "theirs.py")
        _git(worktree, "merge", "-q", "main")

        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_merging_main_next_to_own_work_is_delivered(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, worktree = _spawn(repo, lambda w: _commit(w, "mine.py"))
        _commit(repo, "theirs.py")
        _git(worktree, "merge", "-q", "--no-edit", "main")

        self._assert_delivered(loop, monkeypatch)

    def test_merging_the_remote_default_branch_is_not_work(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _git(repo, "push", "-q", "origin", "main")
        _git(repo, "remote", "set-head", "origin", "main")
        loop, worktree = _spawn(repo)
        # Someone else's commit reaches origin while the local main stays put.
        _git(repo, "checkout", "-q", "-b", "other")
        _commit(repo, "theirs.py")
        _git(repo, "push", "-q", "origin", "other:main")
        _git(repo, "checkout", "-q", "main")
        _git(worktree, "merge", "-q", "origin/main")

        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_a_checkout_moved_before_the_worktree_is_added_is_not_work(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        create = WorktreeManager.create

        def move_then_create(manager: WorktreeManager, session_id: str) -> Path:
            _commit(repo, "theirs.py")
            return create(manager, session_id)

        monkeypatch.setattr(WorktreeManager, "create", move_then_create)
        loop, _ = _spawn(repo)
        # The checkout moves back, so only the start commit can tell.
        _git(repo, "reset", "-q", "--hard", "HEAD~1")

        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_a_checkout_moved_back_while_the_agent_runs_is_not_work(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _commit(repo, "earlier.py")
        loop, _ = _spawn(repo)
        _git(repo, "reset", "-q", "--hard", "HEAD~1")

        self._assert_not_delivered(repo, loop, monkeypatch)

    def test_a_branch_git_cannot_compare_is_not_delivered(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        loop, worktree = _spawn(repo)
        branch = _git(worktree, "branch", "--show-current").strip()
        _write(worktree, "mine.py")
        _git(worktree, "add", "mine.py")
        tree = _git(worktree, "write-tree").strip()
        orphan = _git(worktree, "commit-tree", tree, "-m", "unrelated").strip()
        _git(worktree, "update-ref", f"refs/heads/{branch}", orphan)

        self._assert_not_delivered(repo, loop, monkeypatch)
