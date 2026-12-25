"""Tests for log-growth idle detection wiring (audit-006).

The log-growth heuristic in ``bernstein.core.idle_detection`` had a fully
implemented ``integrate_idle_detection`` function with zero callers in
``src/`` or ``tests/``. This module covers:

1. ``integrate_idle_detection`` behaviour in isolation (baseline, shutdown,
   dead-session skip, active-session skip).
2. A regression guard that ``Orchestrator._tick_internal`` actually wires
   the heuristic in - so future refactors can't silently delete the call
   again.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.agent_log_aggregator import AgentLogAggregator, AgentLogSummary
from bernstein.core.idle_detection import integrate_idle_detection

from bernstein.core.agents import agent_recycling
from bernstein.core.agents.agent_signals import AgentSignalManager

if TYPE_CHECKING:
    from collections.abc import Callable


def _make_orch(tmp_path: Path, sessions: dict[str, MagicMock]) -> MagicMock:
    """Build a mock orchestrator with the attributes ``integrate_idle_detection`` touches."""
    orch = MagicMock()
    orch._workdir = tmp_path
    orch._agents = sessions
    orch._config = MagicMock(idle_timeout_seconds=180)
    orch._signal_mgr = MagicMock()
    orch._spawner.get_worktree_path.return_value = None
    # Remove auto-created attributes so integrate_idle_detection creates them
    # (it uses hasattr as a guard).
    for attr in (
        "_last_known_log_lines",
        "_log_quiet_since",
        "_idle_git_states",
        "_idle_shutdown_ts",
        "_log_quiet_requests",
    ):
        if hasattr(orch, attr):
            delattr(orch, attr)
    return orch


def _make_session(sid: str, status: str = "working") -> MagicMock:
    sess = MagicMock()
    sess.id = sid
    sess.status = status
    sess.task_ids = [f"task-{sid}"]
    return sess


def _make_summary(sid: str, total_lines: int) -> AgentLogSummary:
    return AgentLogSummary(
        session_id=sid,
        total_lines=total_lines,
        events=[],
        error_count=0,
        warning_count=0,
        files_modified=[],
        tests_run=False,
        tests_passed=False,
        test_summary="",
        rate_limit_hits=0,
        compile_errors=0,
        tool_failures=0,
        first_meaningful_action_line=1,
        last_activity_line=total_lines,
        dominant_failure_category=None,
    )


class TestIntegrateIdleDetection:
    """Behavioural tests for ``integrate_idle_detection``."""

    def test_establishes_baseline_on_first_tick(self, tmp_path: Path) -> None:
        """First tick records line counts without signalling shutdown."""
        sess = _make_session("sess-1")
        orch = _make_orch(tmp_path, {"sess-1": sess})

        aggregator = MagicMock(spec=AgentLogAggregator)
        aggregator.parse_log.return_value = _make_summary("sess-1", 42)

        with (
            patch(
                "bernstein.core.agent_log_aggregator.AgentLogAggregator",
                return_value=aggregator,
            ),
            patch(
                "bernstein.core.agents.idle_detection._check_git_changes",
                return_value=False,
            ),
        ):
            tracking = integrate_idle_detection(orch)

        assert tracking == {"sess-1": 42}
        assert orch._last_known_log_lines == {"sess-1": 42}
        orch._signal_mgr.write_shutdown.assert_not_called()

    @pytest.mark.parametrize("timeout", [180, 600])
    def test_signals_shutdown_after_elapsed_quiet_time(self, tmp_path: Path, timeout: int) -> None:
        """Equal line counts on consecutive ticks do not prove a full idle interval."""
        sess = _make_session("sess-2")
        orch = _make_orch(tmp_path, {sess.id: sess})
        orch._config.idle_timeout_seconds = timeout
        log = tmp_path / ".sdd" / "runtime" / f"{sess.id}.log"
        log.parent.mkdir(parents=True)
        log.write_text("Waiting for a long operation\n", encoding="utf-8")

        with (
            patch("bernstein.core.agents.idle_detection.time") as clock,
            patch("bernstein.core.agents.idle_detection._check_git_changes", return_value=False),
        ):
            for elapsed in (0, 18, timeout - 1):
                clock.monotonic.return_value = elapsed
                clock.time.return_value = 10_000 + elapsed
                integrate_idle_detection(orch)
                orch._signal_mgr.write_shutdown.assert_not_called()

            clock.monotonic.return_value = timeout
            clock.time.return_value = 10_000 + timeout
            integrate_idle_detection(orch)
            orch._signal_mgr.write_shutdown.assert_called_once_with(
                sess.id, reason=f"log_unchanged_{timeout}s_no_git_changes", task_title=f"task-{sess.id}"
            )

            clock.monotonic.return_value = timeout + 18
            clock.time.return_value = 10_000 + timeout + 18
            integrate_idle_detection(orch)
            orch._signal_mgr.write_shutdown.assert_called_once()
            assert orch._idle_shutdown_ts[sess.id] == 10_000 + timeout

    @pytest.mark.parametrize("activity", ["log", "git"])
    def test_progress_restarts_quiet_interval(self, tmp_path: Path, activity: str) -> None:
        sess = _make_session("working")
        orch = _make_orch(tmp_path, {sess.id: sess})
        with (
            patch("bernstein.core.agents.idle_detection.time") as clock,
            patch("bernstein.core.agents.agent_log_aggregator.AgentLogAggregator") as factory,
            patch("bernstein.core.agents.idle_detection._check_git_changes") as changed,
        ):
            for elapsed in (0, 170, 180, 349, 350):
                clock.monotonic.return_value = elapsed
                clock.time.return_value = 10_000 + elapsed
                changed.return_value = elapsed == 170 and activity == "git"
                lines = 2 if activity == "log" and elapsed >= 170 else 1
                factory.return_value.parse_log.return_value = _make_summary(sess.id, lines)
                integrate_idle_detection(orch)
                if elapsed < 350:
                    orch._signal_mgr.write_shutdown.assert_not_called()
            orch._signal_mgr.write_shutdown.assert_called_once()

    def test_empty_log_does_not_age_into_shutdown(self, tmp_path: Path) -> None:
        sess = _make_session("empty")
        orch = _make_orch(tmp_path, {sess.id: sess})
        with (
            patch("bernstein.core.agents.idle_detection.time") as clock,
            patch("bernstein.core.agents.agent_log_aggregator.AgentLogAggregator") as factory,
            patch("bernstein.core.agents.idle_detection._check_git_changes", return_value=False),
        ):
            for elapsed, lines in ((0, 0), (600, 0), (610, 1), (611, 1)):
                clock.monotonic.return_value = elapsed
                factory.return_value.parse_log.return_value = _make_summary(sess.id, lines)
                integrate_idle_detection(orch)
            orch._signal_mgr.write_shutdown.assert_not_called()

    def test_failed_shutdown_is_retried_without_starting_grace(self, tmp_path: Path) -> None:
        sess = _make_session("retry")
        orch = _make_orch(tmp_path, {sess.id: sess})
        orch._signal_mgr.write_shutdown.side_effect = [OSError("failed write"), None]
        with (
            patch("bernstein.core.agents.idle_detection.time") as clock,
            patch("bernstein.core.agents.agent_log_aggregator.AgentLogAggregator") as factory,
            patch("bernstein.core.agents.idle_detection._check_git_changes", return_value=False),
        ):
            factory.return_value.parse_log.return_value = _make_summary(sess.id, 1)
            for elapsed in (0, 180, 198):
                clock.monotonic.return_value = elapsed
                clock.time.return_value = 10_000 + elapsed
                integrate_idle_detection(orch)
                if elapsed == 180:
                    assert sess.id not in orch._idle_shutdown_ts
            assert orch._signal_mgr.write_shutdown.call_count == 2
            assert orch._idle_shutdown_ts[sess.id] == 10_198

    def test_skips_dead_sessions(self, tmp_path: Path) -> None:
        """Dead agents are not considered for idle shutdown."""
        sess = _make_session("sess-dead", status="dead")
        orch = _make_orch(tmp_path, {"sess-dead": sess})

        aggregator = MagicMock(spec=AgentLogAggregator)
        aggregator.parse_log.return_value = _make_summary("sess-dead", 10)

        with (
            patch(
                "bernstein.core.agent_log_aggregator.AgentLogAggregator",
                return_value=aggregator,
            ),
            patch(
                "bernstein.core.agents.idle_detection._check_git_changes",
                return_value=False,
            ),
        ):
            integrate_idle_detection(orch)

        aggregator.parse_log.assert_not_called()
        orch._signal_mgr.write_shutdown.assert_not_called()

    def test_leaves_active_agents_alone(self, tmp_path: Path) -> None:
        """Growing log means agent is active - no shutdown signal."""
        sess = _make_session("sess-active")
        orch = _make_orch(tmp_path, {"sess-active": sess})
        orch._last_known_log_lines = {"sess-active": 50}

        aggregator = MagicMock(spec=AgentLogAggregator)
        aggregator.parse_log.return_value = _make_summary("sess-active", 200)

        with (
            patch(
                "bernstein.core.agent_log_aggregator.AgentLogAggregator",
                return_value=aggregator,
            ),
            patch(
                "bernstein.core.agents.idle_detection._check_git_changes",
                return_value=False,
            ),
        ):
            integrate_idle_detection(orch)

        orch._signal_mgr.write_shutdown.assert_not_called()
        assert orch._last_known_log_lines["sess-active"] == 200


def _git(cwd: Path, *args: str) -> None:
    # Old dates, so that no commit looks recent.
    env = os.environ | {"GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
    )


class TestAgentCheckout:
    """The git signal comes from the checkout the agent works in."""

    @pytest.fixture()
    def main(self, tmp_path: Path) -> Path:
        """A clean main checkout that ignores ``.sdd/``."""
        main = tmp_path / "main"
        main.mkdir()
        _git(main, "init", "-q")
        (main / "tracked.txt").write_text("one\n", encoding="utf-8")
        _git(main, "add", "tracked.txt")
        _git(main, "commit", "-q", "-m", "start")
        (main / ".git" / "info").mkdir(exist_ok=True)
        (main / ".git" / "info" / "exclude").write_text(".sdd/\n", encoding="utf-8")
        return main

    @pytest.fixture()
    def worktree(self, main: Path) -> Path:
        path = main / ".sdd" / "worktrees" / "agent-1"
        _git(main, "worktree", "add", "-q", "-b", "agent/agent-1", str(path))
        return path

    @staticmethod
    def _shutdown_requested(main: Path, worktree: Path | None, actions: dict[int, Callable[[], object]]) -> bool:
        """Sample a silent agent at 0, 170 and 180 s, running each action before its sample."""
        sess = _make_session("agent-1")
        orch = _make_orch(main, {sess.id: sess})
        orch._spawner.get_worktree_path.return_value = worktree
        log = main / ".sdd" / "runtime" / f"{sess.id}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("Waiting for a long operation\n", encoding="utf-8")
        with patch("bernstein.core.agents.idle_detection.time") as clock:
            for elapsed in (0, 170, 180):
                clock.monotonic.return_value = elapsed
                clock.time.return_value = 10_000 + elapsed
                if elapsed in actions:
                    actions[elapsed]()
                integrate_idle_detection(orch)
        return orch._signal_mgr.write_shutdown.called

    def test_main_checkout_does_not_keep_a_worktree_agent_fresh(self, main: Path, worktree: Path) -> None:
        (main / "tracked.txt").write_text("operator edit\n", encoding="utf-8")
        edit = {170: lambda: (main / "new.txt").write_text("more\n", encoding="utf-8")}
        assert self._shutdown_requested(main, worktree, edit)

    def test_commit_in_the_worktree_is_activity(self, main: Path, worktree: Path) -> None:
        commit = {170: lambda: _git(worktree, "commit", "-q", "--allow-empty", "-m", "work")}
        assert not self._shutdown_requested(main, worktree, commit)

    def test_leftover_edits_do_not_keep_an_agent_fresh(self, main: Path, worktree: Path) -> None:
        (worktree / "tracked.txt").write_text("half done\n", encoding="utf-8")
        assert self._shutdown_requested(main, worktree, {})

    def test_second_edit_to_a_changed_file_is_activity(self, main: Path, worktree: Path) -> None:
        target = worktree / "tracked.txt"
        target.write_text("half done\n", encoding="utf-8")
        edit = {170: lambda: target.write_text("half done, and more\n", encoding="utf-8")}
        assert not self._shutdown_requested(main, worktree, edit)

    def test_agent_without_a_worktree_uses_the_main_checkout(self, main: Path) -> None:
        edit = {170: lambda: (main / "new.txt").write_text("more\n", encoding="utf-8")}
        assert not self._shutdown_requested(main, None, edit)

    def test_bernstein_state_is_not_activity(self, main: Path) -> None:
        (main / ".git" / "info" / "exclude").write_text("", encoding="utf-8")
        state = main / ".sdd" / "state.json"
        write = {170: lambda: state.write_text("{}", encoding="utf-8")}
        assert self._shutdown_requested(main, None, write)

    @pytest.mark.parametrize("leftover", [False, True])
    def test_removed_worktree_does_not_fall_back_to_main(self, main: Path, worktree: Path, leftover: bool) -> None:
        shutil.rmtree(worktree)
        if leftover:
            worktree.mkdir()
        edit = {170: lambda: (main / "new.txt").write_text("more\n", encoding="utf-8")}
        assert self._shutdown_requested(main, worktree, edit)


class _QuietAgent:
    """One agent whose log went quiet, with real signal files."""

    def __init__(self, tmp_path: Path) -> None:
        self.session = _make_session("agent-1")
        self.orch = _make_orch(tmp_path, {self.session.id: self.session})
        self.orch._signal_mgr = AgentSignalManager(tmp_path)
        self.signal = tmp_path / ".sdd" / "runtime" / "signals" / self.session.id / "SHUTDOWN"
        self.log = tmp_path / ".sdd" / "runtime" / f"{self.session.id}.log"
        self.log.parent.mkdir(parents=True)
        self.log.write_text("Waiting for a long operation\n", encoding="utf-8")

    def work(self) -> None:
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write("Operation finished, next step\n")

    def sample(self, elapsed: int) -> None:
        with (
            patch("bernstein.core.agents.idle_detection.time") as clock,
            patch("bernstein.core.agents.idle_detection._check_git_changes", return_value=False),
        ):
            clock.monotonic.return_value = elapsed
            clock.time.return_value = 10_000 + elapsed
            integrate_idle_detection(self.orch)

    def recycle(self, elapsed: int) -> None:
        """Run the recycler for a reason of its own."""
        with (
            patch("bernstein.core.agents.idle_detection._check_git_changes", return_value=False),
            patch.object(agent_recycling, "_propagate_abort_to_children"),
            patch.object(agent_recycling, "_dispose_dead_worktree"),
            patch.object(agent_recycling, "get_collector"),
            patch("bernstein.core.agents.agent_lifecycle._preserve_runner_logs", return_value=None),
        ):
            agent_recycling._recycle_or_kill(self.orch, self.session, 10_000 + elapsed, "role_drained_rebalance")


class TestShutdownRequestAfterResume:
    """A quiet-log shutdown request does not outlive the quiet."""

    @pytest.fixture()
    def agent(self, tmp_path: Path) -> _QuietAgent:
        """An agent asked to shut down at 180 s."""
        agent = _QuietAgent(tmp_path)
        agent.sample(0)
        agent.sample(180)
        assert agent.signal.exists()
        assert agent.orch._idle_shutdown_ts == {agent.session.id: 10_180}
        return agent

    def test_request_is_withdrawn(self, agent: _QuietAgent) -> None:
        agent.work()
        agent.sample(198)
        assert not agent.signal.exists()
        assert agent.orch._idle_shutdown_ts == {}

        agent.recycle(400)
        agent.orch._spawner.kill.assert_not_called()
        assert "role_drained_rebalance" in agent.signal.read_text(encoding="utf-8")
        assert agent.orch._idle_shutdown_ts == {agent.session.id: 10_400}

    def test_second_quiet_interval_is_reported_again(self, agent: _QuietAgent) -> None:
        agent.work()
        agent.sample(198)
        agent.sample(378)
        assert agent.signal.exists()
        assert agent.orch._idle_shutdown_ts == {agent.session.id: 10_378}

    def test_recycler_sees_work_since_the_last_sample(self, agent: _QuietAgent) -> None:
        agent.work()
        agent.recycle(211)
        agent.orch._spawner.kill.assert_not_called()
        assert agent.orch._idle_shutdown_ts == {agent.session.id: 10_211}

        # The new request is the recycler's own, so more output does not extend it.
        agent.work()
        agent.sample(216)
        agent.recycle(241)
        agent.orch._spawner.kill.assert_called_once()

    def test_agent_that_stays_quiet_gets_no_second_grace(self, agent: _QuietAgent) -> None:
        agent.recycle(211)
        agent.orch._spawner.kill.assert_called_once()

    def test_later_signal_from_another_caller_stays(self, agent: _QuietAgent) -> None:
        agent.orch._signal_mgr.write_shutdown(agent.session.id, reason="User requested stop", task_title="t")
        agent.work()
        agent.sample(198)
        assert "User requested stop" in agent.signal.read_text(encoding="utf-8")

    def test_replaced_signal_is_not_lost(self, tmp_path: Path) -> None:
        agent = _QuietAgent(tmp_path)
        agent.orch._signal_mgr.write_shutdown(agent.session.id, reason="User requested stop", task_title="t")
        agent.sample(0)
        agent.sample(180)
        agent.work()
        agent.sample(198)
        assert agent.signal.exists()
        assert agent.orch._idle_shutdown_ts == {}


class TestOrchestratorTickWiringAudit006:
    """Regression guard: the orchestrator tick must call the heuristic.

    Before audit-006, the log-growth idle detector was defined but never
    invoked, so agents stuck in a dead MCP call were only reaped at
    ``max_agent_runtime_s`` (30-90 min). This test is independent of full
    orchestrator construction (which requires a live task server) by doing
    source inspection.
    """

    def test_orchestrator_tick_calls_integrate_idle_detection(self) -> None:
        """``orchestrator._tick_internal`` must reference ``integrate_idle_detection``."""
        import inspect

        from bernstein.core.orchestration import orchestrator as orch_mod

        src = inspect.getsource(orch_mod.Orchestrator._tick_internal)
        assert "integrate_idle_detection" in src, (
            "integrate_idle_detection must be wired into the tick loop (audit-006)"
        )
