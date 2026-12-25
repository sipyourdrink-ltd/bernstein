"""Tests for orphaned-task recovery in agent_lifecycle."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, MagicMock, patch

from bernstein.core.agent_reaping import _has_git_commits_on_branch, handle_orphaned_task
from bernstein.core.cascade import CascadeDecision, CascadeExhausted
from bernstein.core.models import AgentSession, Complexity, ModelConfig, Scope, Task, TaskStatus, TaskType

from bernstein.core.agents.agent_lifecycle import _probe_fast_exit


def _make_task(task_id: str = "T-1") -> Task:
    return Task(
        id=task_id,
        title="Implement feature",
        description="Write the code",
        role="backend",
        status=TaskStatus.OPEN,
        scope=Scope.MEDIUM,
        complexity=Complexity.MEDIUM,
        task_type=TaskType.STANDARD,
    )


def _ok_response() -> MagicMock:
    response = MagicMock()
    response.raise_for_status.return_value = None
    return response


def _make_orch(tmp_path, cascade_result) -> SimpleNamespace:  # type: ignore[no-untyped-def]
    tracker = MagicMock()
    tracker.detect_failure_type.return_value = "rate_limit"
    tracker.throttle_summary.return_value = {"claude": {"until": 999}}
    tracker.is_throttled.side_effect = lambda provider: provider == "claude"

    orch = SimpleNamespace()
    orch._config = SimpleNamespace(server_url="http://server")
    orch._client = MagicMock()
    orch._client.patch.return_value = _ok_response()
    orch._client.post.return_value = _ok_response()
    orch._workdir = tmp_path
    orch._rate_limit_tracker = tracker
    orch._router = None
    orch._cascade_manager = MagicMock()
    orch._cascade_manager.find_fallback.return_value = cascade_result
    orch._retried_task_ids = set()
    orch._record_provider_health = MagicMock()
    orch._evolution = None
    orch._wal_writer = None
    orch._spawner = SimpleNamespace(settle_sandbox_work=MagicMock(return_value=""))
    return orch


def test_handle_orphaned_task_force_claims_rate_limited_task_with_fallback(tmp_path) -> None:  # type: ignore[no-untyped-def]
    task = _make_task()
    session = AgentSession(
        id="sess-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
    )
    orch = _make_orch(
        tmp_path,
        CascadeDecision(
            original_provider="claude",
            fallback_provider="codex",
            fallback_model="gpt-5.4-mini",
            reason="rate limit",
            capability_met=True,
            budget_ok=True,
        ),
    )

    with patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as retry_or_fail_task:
        handle_orphaned_task(orch, task.id, session, {"open": [task], "claimed": [], "in_progress": [], "done": []})

    orch._client.patch.assert_called_once_with(
        "http://server/tasks/T-1",
        json={"model": "gpt-5.4-mini"},
    )
    orch._client.post.assert_called_once_with("http://server/tasks/T-1/force-claim")
    retry_or_fail_task.assert_not_called()
    orch._record_provider_health.assert_called_once_with(session, success=False)


def test_handle_orphaned_task_force_claims_rate_limited_task_without_fallback(tmp_path) -> None:  # type: ignore[no-untyped-def]
    task = _make_task()
    session = AgentSession(
        id="sess-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
    )
    orch = _make_orch(
        tmp_path,
        CascadeExhausted(excluded_providers=frozenset({"claude"}), reason="all alternates throttled"),
    )

    with patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as retry_or_fail_task:
        handle_orphaned_task(orch, task.id, session, {"open": [task], "claimed": [], "in_progress": [], "done": []})

    orch._client.patch.assert_not_called()
    orch._client.post.assert_called_once_with("http://server/tasks/T-1/force-claim")
    retry_or_fail_task.assert_not_called()


def _make_orch_no_ratelimit(tmp_path: Path) -> SimpleNamespace:  # type: ignore[no-untyped-def]
    """Create a minimal orch mock without rate-limit tracking.

    This lets the code fall through to the no-completion-signals branch.
    """
    orch = SimpleNamespace()
    orch._config = SimpleNamespace(
        server_url="http://server",
        recovery="restart",
        max_crash_retries=3,
        max_task_retries=3,
    )
    orch._client = MagicMock()
    orch._client.post.return_value = _ok_response()
    orch._workdir = tmp_path
    orch._rate_limit_tracker = None
    orch._crash_counts = {}
    orch._retried_task_ids = set()  # type: ignore[var-annotated]
    orch._record_provider_health = MagicMock()
    orch._evolution = None
    orch._wal_writer = None
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = None
    return orch


def _posted_retry_metadata(mock_client: MagicMock) -> dict[str, Any]:
    """Pull the ``metadata`` dict out of the POST that created the retry task."""
    for call in mock_client.post.call_args_list:
        if call.args and call.args[0].endswith("/tasks"):
            return call.kwargs["json"]["metadata"]
    raise AssertionError("no retry task was posted")


# ---------------------------------------------------------------------------
# Git commit detection
# ---------------------------------------------------------------------------


def test_has_git_commits_on_branch_returns_true_when_commits_exist(tmp_path: Path) -> None:
    """_has_git_commits_on_branch returns True when a commit postdates since_ts."""
    with patch("bernstein.core.agents.agent_lifecycle.subprocess") as mock_subprocess:
        mock_result = MagicMock()
        mock_result.stdout = "1700000200\n1700000100\n"
        mock_subprocess.run.return_value = mock_result
        mock_subprocess.TimeoutExpired = TimeoutError
        mock_subprocess.SubprocessError = Exception

        assert _has_git_commits_on_branch(tmp_path, 1700000000.0) is True
        mock_subprocess.run.assert_called_once_with(
            ["git", "log", "--format=%ct", "main..HEAD"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            env=ANY,
        )


def test_has_git_commits_on_branch_returns_false_when_all_commits_predate_since_ts(tmp_path: Path) -> None:
    """_has_git_commits_on_branch returns False when every commit predates since_ts.

    Regression for #4466: a branch already ahead of main before the agent's
    own start point must not read as "this agent made commits".
    """
    with patch("bernstein.core.agents.agent_lifecycle.subprocess") as mock_subprocess:
        mock_result = MagicMock()
        mock_result.stdout = "1699999900\n1699999800\n"
        mock_subprocess.run.return_value = mock_result
        mock_subprocess.TimeoutExpired = TimeoutError
        mock_subprocess.SubprocessError = Exception

        assert _has_git_commits_on_branch(tmp_path, 1700000000.0) is False


def test_has_git_commits_on_branch_returns_false_when_no_commits(tmp_path: Path) -> None:
    """_has_git_commits_on_branch returns False when stdout is empty."""
    with patch("bernstein.core.agents.agent_lifecycle.subprocess") as mock_subprocess:
        mock_result = MagicMock()
        mock_result.stdout = ""
        mock_subprocess.run.return_value = mock_result
        mock_subprocess.TimeoutExpired = TimeoutError
        mock_subprocess.SubprocessError = Exception

        assert _has_git_commits_on_branch(tmp_path, 1700000000.0) is False


def test_has_git_commits_on_branch_returns_false_on_error(tmp_path: Path) -> None:
    """_has_git_commits_on_branch returns False when git command fails."""
    with patch("bernstein.core.agents.agent_lifecycle.subprocess") as mock_subprocess:
        mock_subprocess.run.side_effect = OSError("git not found")
        mock_subprocess.TimeoutExpired = TimeoutError
        mock_subprocess.SubprocessError = Exception

        assert _has_git_commits_on_branch(tmp_path, 1700000000.0) is False


# ---------------------------------------------------------------------------
# Orphaned task: git commits trigger completion
# ---------------------------------------------------------------------------


def test_orphaned_task_completes_on_git_commits(tmp_path: Path) -> None:
    """Task is auto-completed when agent made git commits on its branch."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-git",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=1,  # Non-zero exit, but has commits
    )
    orch = _make_orch_no_ratelimit(tmp_path)
    orch._spawner.get_worktree_path.return_value = tmp_path / "worktree"

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=True),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_called_once_with(
        orch._client,
        "http://server",
        task.id,
        f"Auto-completed: agent {session.id} made git commits on branch (no signals to verify)",
    )
    mock_retry.assert_not_called()


# ---------------------------------------------------------------------------
# Orphaned task: git-commit indicator is scoped to the agent's own session
# (#4466) -- exercised against a real git repo rather than a mocked
# _has_git_commits_on_branch, so the scoping fix is proven end to end.
# ---------------------------------------------------------------------------


def _init_worktree_repo(worktree: Path) -> None:
    """A minimal real git repo: ``main`` with one commit, ready to branch from."""
    worktree.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["commit", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(["git", *args], cwd=str(worktree), capture_output=True, check=True)


def test_orphaned_task_fails_when_branch_commits_predate_agent_spawn(tmp_path: Path) -> None:
    """Regression #4466: a branch already ahead of main when the agent spawns
    must not read as "this agent made commits". An orphaned agent on a
    resumed/reviewed-PR branch with zero commits of its own fails honestly
    instead of auto-completing on the branch's pre-existing history.
    """
    worktree = tmp_path / "worktree"
    _init_worktree_repo(worktree)
    subprocess.run(["git", "checkout", "-b", "agent/pre-existing"], cwd=str(worktree), capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "pre-existing work"],
        cwd=str(worktree),
        capture_output=True,
        check=True,
    )

    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-preloaded",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=1,
        spawn_ts=time.time(),  # agent "starts" after the branch's pre-existing commit
    )
    orch = _make_orch_no_ratelimit(tmp_path)
    orch._spawner.get_worktree_path.return_value = worktree

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_not_called()
    mock_retry.assert_called_once()
    assert "no completion signals and no files modified" in mock_retry.call_args.args[1]


def test_orphaned_task_completes_on_git_commits_made_after_spawn(tmp_path: Path) -> None:
    """Fresh-branch behavior is unchanged: a commit the agent actually made
    after it spawned still auto-completes the orphaned task.
    """
    worktree = tmp_path / "worktree"
    _init_worktree_repo(worktree)

    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-fresh",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=1,
        spawn_ts=time.time() - 5,  # agent "starts" before the commit below
    )
    orch = _make_orch_no_ratelimit(tmp_path)
    orch._spawner.get_worktree_path.return_value = worktree

    subprocess.run(["git", "checkout", "-b", "agent/A-1"], cwd=str(worktree), capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "agent work"], cwd=str(worktree), capture_output=True, check=True
    )

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_called_once_with(
        orch._client,
        "http://server",
        task.id,
        f"Auto-completed: agent {session.id} made git commits on branch (no signals to verify)",
    )
    mock_retry.assert_not_called()


# ---------------------------------------------------------------------------
# Orphaned task: clean exit (exit code 0) triggers completion
# ---------------------------------------------------------------------------


def test_orphaned_task_completes_on_long_lived_clean_exit(tmp_path: Path) -> None:
    """A long-lived agent that exits cleanly with an empty diff is a genuine
    "no changes needed" completion and is auto-completed.

    The distinction from a suspicious fast exit is runtime: an agent that ran
    well past the fast-exit threshold before exiting 0 had time to do real
    work and decide nothing was needed.
    """
    import time as _time

    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-clean",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=0,  # Clean exit
        spawn_ts=_time.time() - 300.0,  # long-lived -> not a suspicious fast exit
    )
    orch = _make_orch_no_ratelimit(tmp_path)

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_called_once_with(
        orch._client,
        "http://server",
        task.id,
        f"Auto-completed (no changes needed): agent {session.id} "
        f"exited cleanly with empty diff (exit code 0, no signals to verify)",
    )
    mock_retry.assert_not_called()


def test_orphaned_task_fails_on_suspicious_fast_clean_exit(tmp_path: Path) -> None:
    """A short-lived clean exit with an empty diff must NOT be marked done.

    Regression for #2810 / #2806: a fast clean exit (below the fast-exit
    threshold) with no files, no commits, and no completion signals is a
    defect signal, not a real completion. It must route to fail/unverified
    so the run surfaces UNHEALTHY instead of self-declaring healthy with a
    deliverable that exists in no ref.
    """
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-fast",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=0,  # Clean exit, but fresh spawn_ts -> suspicious fast exit
    )
    orch = _make_orch_no_ratelimit(tmp_path)

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_not_called()
    mock_retry.assert_called_once()


def test_zero_token_clean_exit_retries_without_charging_the_budget(tmp_path: Path) -> None:
    """#4275: the agent never reached the model, so it never attempted the task.

    The classification already existed (#4296) but the retry call was identical
    either way, so three transport faults in a few seconds emptied the retry
    budget and quarantined a task that was never tried.
    """
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-zero-token",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=0,
    )
    session.tokens_used = 0
    orch = _make_orch_no_ratelimit(tmp_path)

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task"),
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_retry.assert_called_once()
    assert mock_retry.call_args.kwargs["transport_failure"] is True
    reason = mock_retry.call_args.args[1]
    assert "transport" in reason.lower()
    assert "0 tokens" in reason


def test_fast_clean_exit_that_spent_tokens_still_charges_the_budget(tmp_path: Path) -> None:
    """The control: an agent that did reach the model and produced nothing is a
    real attempt and must keep costing a retry."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-spent-tokens",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=0,
    )
    session.tokens_used = 8192
    orch = _make_orch_no_ratelimit(tmp_path)

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task"),
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_retry.assert_called_once()
    assert mock_retry.call_args.kwargs["transport_failure"] is False
    assert "no verified deliverable" in mock_retry.call_args.args[1]


# ---------------------------------------------------------------------------
# Orphaned task: non-zero exit + no commits + no files = retry/fail
# ---------------------------------------------------------------------------


def test_orphaned_task_fails_when_no_signals_no_files_no_commits_nonzero_exit(tmp_path: Path) -> None:
    """Task is retried/failed when agent produced no output and exited non-zero."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-fail",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=1,  # Non-zero exit
    )
    orch = _make_orch_no_ratelimit(tmp_path)

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_not_called()
    mock_retry.assert_called_once()


# ---------------------------------------------------------------------------
# Orphaned task: files modified still takes priority over git/exit checks
# ---------------------------------------------------------------------------


def test_orphaned_task_files_modified_takes_priority(tmp_path: Path) -> None:
    """Files-modified check takes priority over git commits and exit code."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-files",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=0,
    )
    orch = _make_orch_no_ratelimit(tmp_path)
    orch._spawner.get_worktree_path.return_value = tmp_path / "worktree"

    with (
        patch(
            "bernstein.core.agents.agent_lifecycle.collect_completion_data",
            return_value={"files_modified": ["src/foo.py"]},
        ),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=True),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    # Should complete with "files modified" message, not git-commits message
    mock_complete.assert_called_once()
    call_args = mock_complete.call_args
    assert "modified 1 files" in call_args[0][3]
    mock_retry.assert_not_called()


# ---------------------------------------------------------------------------
# Defect 8 (D2 claude leg, attempt4-meridian-fixed FAIL-NOTE): dead-agent
# misjudgment on double-forked runners. A tracked launcher PID can exit in
# ~3s while the real worker keeps running untracked; the death judgment must
# not fire while a fresher liveness signal (heartbeat file / runner log /
# worktree git activity) says otherwise.
# ---------------------------------------------------------------------------


def test_orphaned_task_not_judged_dead_when_heartbeat_fresh_despite_dead_pid(tmp_path: Path, caplog) -> None:  # type: ignore[no-untyped-def]
    """Regression for defect 8: fresh heartbeat file must block the death verdict.

    Ground truth: manager-48832613 was declared dead ("PID 77, 3s runtime ...
    died without output") after ~109s of real work because the tracked
    launcher PID had already exited (double-fork). A fresh heartbeat file
    is exactly the signal that must override a dead-looking/wrong pid.
    """
    import logging

    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-doubleforked",
        role="manager",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        pid=77,  # tracked launcher pid -- already exited (double-fork)
        exit_code=1,
        spawn_ts=1000.0,
    )
    orch = _make_orch_no_ratelimit(tmp_path)

    heartbeat_dir = tmp_path / ".sdd" / "runtime" / "heartbeats"
    heartbeat_dir.mkdir(parents=True)
    (heartbeat_dir / f"{session.id}.json").write_text("{}")  # freshly written -- mtime is "now"

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
        caplog.at_level(logging.INFO, logger="bernstein.core.agents.agent_lifecycle"),
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    # The agent must NOT be judged dead: no fail/retry and no auto-complete
    # (the task is simply deferred to the next tick).
    mock_retry.assert_not_called()
    mock_complete.assert_not_called()
    assert any("Deferring death judgment" in r.message for r in caplog.records)


def test_orphaned_task_judged_dead_when_all_signals_stale(tmp_path: Path) -> None:
    """Case (b): genuinely dead agent (stale/missing heartbeat, dead pid, no output) IS judged dead."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-genuinely-dead",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        pid=99999999,
        exit_code=1,
        spawn_ts=1000.0,
    )
    orch = _make_orch_no_ratelimit(tmp_path)
    # No heartbeat/log/git files created at all -- every signal is "missing".

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    mock_complete.assert_not_called()
    mock_retry.assert_called_once()


def test_liveness_judgment_log_line_contains_all_inputs(tmp_path: Path, caplog) -> None:
    """The liveness_judgment log line must carry every input plus the verdict and why.

    A future misjudgment must be diagnosable from this log line alone, per
    house logging rules -- never a truncated payload.
    """
    import logging

    from bernstein.core.agents.agent_lifecycle import _probe_liveness_signals

    orch = SimpleNamespace(_workdir=tmp_path)
    session = AgentSession(
        id="sess-log-check",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-1"],
        pid=123,
        spawn_ts=1000.0,
    )

    with (
        patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False),
        caplog.at_level(logging.INFO, logger="bernstein.core.agents.agent_lifecycle"),
    ):
        result = _probe_liveness_signals(orch, session, now=1500.0)

    assert result["has_fresh_signal"] is False
    records = [r for r in caplog.records if "liveness_judgment" in r.message]
    assert len(records) == 1
    msg = records[0].message
    for expected in (
        "session=sess-log-check",
        "pid=123",
        "pid_alive=False",
        "heartbeat_age_s=",
        "log_age_s=",
        "git_age_s=",
        "grace_s=",
        "verdict=",
        "reason=",
    ):
        assert expected in msg, f"missing {expected!r} in log line: {msg}"


# ---------------------------------------------------------------------------
# _probe_fast_exit: structured diagnostics for a suspiciously fast agent death
# ---------------------------------------------------------------------------


def test_probe_fast_exit_returns_structured_dict_for_fast_death(tmp_path: Path) -> None:
    """A synthetic failing/fast process must yield a structured dict with
    exit code, log tail, and manifest path - not a bare boolean."""
    session = AgentSession(
        id="sess-fast-death",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-1"],
        exit_code=0,
    )
    # Simulate an agent that has been "alive" for only 2 seconds.
    session.spawn_ts = __import__("time").time() - 2.0

    # Log file the process wrote before dying.
    runtime_dir = tmp_path / ".sdd" / "runtime"
    runtime_dir.mkdir(parents=True)
    log_path = runtime_dir / f"{session.id}.log"
    log_lines = [f"line {i}" for i in range(100)]
    log_path.write_text("\n".join(log_lines) + "\n")

    # Preserved runner manifest (written by _preserve_runner_logs before
    # this probe would ever run in production).
    preserved_dir = runtime_dir / "agent_logs" / session.id
    preserved_dir.mkdir(parents=True)
    manifest_path = preserved_dir / f"{session.id}.manifest.json"
    manifest_path.write_text("{}")

    orch = SimpleNamespace()
    orch._workdir = tmp_path
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = None

    result = _probe_fast_exit(orch, session, "T-1")

    assert isinstance(result, dict)
    assert result["suspicious"] is True
    assert result["exit_code"] == 0
    assert result["manifest_path"] == str(manifest_path)
    assert result["log_path"] == str(log_path)
    # Log tail must contain real content, not be swallowed/truncated to nothing.
    assert result["log_tail"], "log_tail must not be empty when a log file exists"
    assert result["log_tail"][-1] == "line 99"
    assert len(result["log_tail"]) <= 60
    assert result["session_id"] == "sess-fast-death"
    assert result["task_id"] == "T-1"


def test_probe_fast_exit_not_suspicious_for_long_lived_agent(tmp_path: Path) -> None:
    """An agent that ran well past the fast-exit threshold is not flagged."""
    session = AgentSession(
        id="sess-normal",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-1"],
        exit_code=0,
    )
    session.spawn_ts = __import__("time").time() - 600.0  # ran for 10 minutes

    orch = SimpleNamespace()
    orch._workdir = tmp_path
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = None

    result = _probe_fast_exit(orch, session, "T-1")

    assert result["suspicious"] is False
    assert result["exit_code"] == 0
    assert result["log_tail"] == []
    assert result["manifest_path"] is None


def _fast_exit_session(session_id: str, tokens_used: int) -> AgentSession:
    """A clean, fast exit differing only in whether any tokens were spent."""
    session = AgentSession(
        id=session_id,
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-1"],
        exit_code=0,
    )
    session.spawn_ts = __import__("time").time() - 2.0
    session.tokens_used = tokens_used
    return session


def test_probe_fast_exit_flags_zero_token_exit_as_no_session_activity(tmp_path: Path) -> None:
    """Zero tokens means the agent never reached the model - a transport fault.

    An agent that spent nothing produced nothing because it never exchanged
    anything, which is a different fault from one that ran, spent tokens and
    still produced no deliverable. Both used to be reported identically.
    """
    orch = SimpleNamespace()
    orch._workdir = tmp_path
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = None

    result = _probe_fast_exit(orch, _fast_exit_session("sess-zero", 0), "T-1")

    assert result["suspicious"] is True
    assert result["tokens_used"] == 0
    assert result["no_session_activity"] is True


def test_probe_fast_exit_does_not_flag_a_fast_exit_that_spent_tokens(tmp_path: Path) -> None:
    """Same fast clean exit, but it did reach the model: not a transport fault."""
    orch = SimpleNamespace()
    orch._workdir = tmp_path
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = None

    result = _probe_fast_exit(orch, _fast_exit_session("sess-spent", 4321), "T-1")

    assert result["suspicious"] is True
    assert result["tokens_used"] == 4321
    assert result["no_session_activity"] is False


def test_probe_fast_exit_falls_back_to_worktree_manifest(tmp_path: Path) -> None:
    """When no preserved manifest exists, fall back to the (still-live) worktree copy."""
    session = AgentSession(
        id="sess-wt",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-1"],
        exit_code=0,
    )
    session.spawn_ts = __import__("time").time() - 1.0

    worktree_runtime = tmp_path / "worktree" / ".sdd" / "runtime"
    worktree_runtime.mkdir(parents=True)
    wt_manifest = worktree_runtime / f"{session.id}.manifest.json"
    wt_manifest.write_text("{}")

    orch = SimpleNamespace()
    orch._workdir = tmp_path
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = tmp_path / "worktree"

    result = _probe_fast_exit(orch, session, "T-1")

    assert result["suspicious"] is True
    assert result["manifest_path"] == str(wt_manifest)


# ---------------------------------------------------------------------------
# Cost propagation regression: orphan/auto-complete-after-death path must
# recover real runner cost instead of silently recording $0.0
# (D2 openrouter FAIL-NOTE, 2026-07-03: runner priced the manager's session
# at $0.0038789583 but .sdd/metrics/tasks.jsonl recorded cost_usd: 0.0 and
# retrospective's cost_aggregation fallback logged "K=1 skipped
# (reasons=cost_usd==0), final total_cost=$0.000000").
# ---------------------------------------------------------------------------


def _write_tokens_sidecar(tmp_path: Path, session_id: str, input_tokens: int, output_tokens: int) -> Path:
    """Write a runner cost sidecar (.sdd/runtime/<session_id>.tokens) with one usage record.

    Mirrors the schema written by bernstein.adapters.openai_agents_runner's
    _append_tokens_sidecar(): one JSON object per line, {"ts", "in", "out"}.
    """
    runtime_dir = tmp_path / ".sdd" / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    sidecar_path = runtime_dir / f"{session_id}.tokens"
    with sidecar_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": 1783037874.0, "in": input_tokens, "out": output_tokens}) + "\n")
    return sidecar_path


def test_orphaned_task_folds_in_real_runner_cost_from_sidecar(tmp_path: Path) -> None:
    """Reproduces the D2 openrouter FAIL-NOTE: an agent that made real, priced
    LLM calls dies before self-reporting completion. The orphan/auto-complete
    path picks the task up, finds a clean exit + empty diff (exactly the
    manager's outcome in the FAIL-NOTE), and must fold the runner's real cost
    (recovered from the .tokens sidecar) into both:

      1. .sdd/metrics/tasks.jsonl (via EvolutionCoordinator.record_task_completion)
      2. the observability MetricsCollector's in-memory task_metrics entry,
         which is what retrospective.py's cost_aggregation fallback reads.

    Before the fix, both of these hardcoded cost_usd=0.0 on this path.
    """
    from bernstein.core.observability import metric_collector as metric_collector_mod
    from bernstein.core.quality.retrospective import generate_retrospective
    from bernstein.evolution import EvolutionCoordinator

    task = _make_task(task_id="c504cea0632a")
    task.status = TaskStatus.CLAIMED
    task.role = "manager"
    session = AgentSession(
        id="manager-1d73fe26",
        role="manager",
        provider="openai_agents",
        model_config=ModelConfig("deepseek/deepseek-chat", "high"),
        task_ids=[task.id],
        exit_code=0,  # Clean exit, exactly like the FAIL-NOTE manager
    )

    # Real runner cost: 14136 input / 1311 output tokens on deepseek/deepseek-chat
    # (the exact figures quoted in the D2 openrouter FAIL-NOTE).
    _write_tokens_sidecar(tmp_path, session.id, input_tokens=14136, output_tokens=1311)

    # Reset the observability MetricsCollector global singleton so this test
    # doesn't leak state from/into other tests, then register the task the
    # way task_lifecycle.py's spawn path does (collector.start_task()).
    metric_collector_mod._default_collector = None
    obs_collector = metric_collector_mod.get_collector(tmp_path / ".sdd" / "metrics")
    obs_collector.start_task(task.id, role="manager", model="deepseek/deepseek-chat", provider="openai_agents")

    orch = _make_orch_no_ratelimit(tmp_path)
    orch._evolution = EvolutionCoordinator(state_dir=tmp_path / ".sdd")

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task"),
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task"),
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    # 1. .sdd/metrics/tasks.jsonl must carry the real, nonzero cost.
    tasks_jsonl = tmp_path / ".sdd" / "metrics" / "tasks.jsonl"
    assert tasks_jsonl.exists(), "tasks.jsonl was never written"
    records = [json.loads(line) for line in tasks_jsonl.read_text().splitlines() if line.strip()]
    task_records = [r for r in records if r["task_id"] == task.id]
    assert task_records, f"no tasks.jsonl record for {task.id}"
    assert task_records[-1]["cost_usd"] > 0.0, f"cost_usd was not folded in: {task_records[-1]}"
    assert task_records[-1]["tokens_prompt"] == 14136
    assert task_records[-1]["tokens_completion"] == 1311

    # 2. Retrospective's cost aggregation (which reads the observability
    #    collector's in-memory task_metrics, not tasks.jsonl) must also see
    #    the real cost, not "$0.000000" / "K=1 skipped (cost_usd==0)".
    generate_retrospective(
        done_tasks=[],
        failed_tasks=[],
        collector=obs_collector,
        runtime_dir=tmp_path / ".sdd" / "runtime",
        run_start_ts=1783037874.0,
    )
    retro_text = (tmp_path / ".sdd" / "runtime" / "retrospective.md").read_text()
    total_cost = obs_collector.get_total_cost()
    fallback_total = sum(tm.cost_usd for tm in obs_collector.task_metrics.values())
    assert total_cost > 0.0 or fallback_total > 0.0, (
        f"retrospective cost aggregation still sees $0 total (total_cost={total_cost}, "
        f"fallback_total={fallback_total}); retrospective.md:\n{retro_text}"
    )

    metric_collector_mod._default_collector = None


# ---------------------------------------------------------------------------
# Issue #5844: the ordinary crash/timeout retry path must record a
# checkpointed-retry reference before the worktree is touched, entered at
# the real production boundary (not the extracted helper in isolation).
# ---------------------------------------------------------------------------


def _make_checkpoint_worktree(tmp_path: Path) -> Path:
    tree = tmp_path / "worktree"
    tree.mkdir()
    (tree / "main.py").write_text("print('x')\n", encoding="utf-8")
    return tree


def test_handle_dead_agent_writes_retry_checkpoint_before_orphan_handling(tmp_path: Path) -> None:
    from bernstein.core.agents.agent_lifecycle import _handle_dead_agent
    from bernstein.core.tasks import checkpoint_retry

    tree = _make_checkpoint_worktree(tmp_path)
    session = AgentSession(
        id="agent-crash-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("claude-3", "high"),
        task_ids=["T-crash-1"],
        exit_code=1,
    )

    orch = SimpleNamespace()
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = tree
    orch._spawner.default_adapter_name = "claude"
    orch._agent_failure_timestamps = {}
    orch._crash_counts = {}
    orch._rate_limit_tracker = None
    orch._preserved_worktrees = {}
    orch._signal_mgr = MagicMock()
    orch._workdir = tmp_path

    with (
        patch("bernstein.core.agents.agent_lifecycle.transition_agent"),
        patch("bernstein.core.agents.agent_lifecycle._capture_agent_crash"),
        patch("bernstein.core.agents.agent_lifecycle._propagate_abort_to_children"),
        patch("bernstein.core.agents.agent_lifecycle._release_file_ownership"),
        patch("bernstein.core.agents.agent_lifecycle._release_task_to_session"),
        patch("bernstein.core.agents.agent_lifecycle._preserve_runner_logs"),
        patch("bernstein.core.agents.agent_lifecycle._maybe_preserve_worktree"),
        patch("bernstein.core.agents.agent_lifecycle._handle_orphaned_task_guarded") as mock_orphan,
        patch("bernstein.core.agents.agent_lifecycle._dispose_dead_worktree") as mock_save,
    ):
        # The checkpoint must exist by the time either the orphan-handling path
        # (which reaches retry_or_fail_task) or _dispose_dead_worktree (which
        # touches the worktree with its merge or salvage commit) run.
        checkpoint_seen_by_orphan_handler = {}

        def _record_checkpoint_state(*_args, **_kwargs) -> None:
            checkpoint_seen_by_orphan_handler["ref"] = checkpoint_retry.latest_checkpoint(
                tmp_path / ".sdd", "T-crash-1"
            )

        mock_orphan.side_effect = _record_checkpoint_state
        mock_save.side_effect = lambda *a, **k: checkpoint_seen_by_orphan_handler.setdefault(
            "still_present_at_save", checkpoint_retry.latest_checkpoint(tmp_path / ".sdd", "T-crash-1") is not None
        )

        _handle_dead_agent(orch, session, {})

    ref = checkpoint_seen_by_orphan_handler.get("ref")
    assert ref is not None, "expected a checkpoint to already exist when orphan handling ran"
    # Not "agent-crash-1": Bernstein's own session label is not a native
    # adapter session id, so the writer leaves this empty (review, #5864).
    assert ref.session_id == ""
    assert ref.adapter == "claude"
    assert checkpoint_seen_by_orphan_handler.get("still_present_at_save") is True


def test_reap_wall_clock_timeout_writes_retry_checkpoint_before_orphan_handling(tmp_path: Path) -> None:
    from bernstein.core.agents.agent_lifecycle import _reap_wall_clock_timeout
    from bernstein.core.tasks import checkpoint_retry

    tree = _make_checkpoint_worktree(tmp_path)
    session = AgentSession(
        id="agent-wct-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("claude-3", "high"),
        task_ids=["T-wct-1"],
    )

    orch = SimpleNamespace()
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = tree
    orch._spawner.default_adapter_name = "claude"
    orch._signal_mgr = MagicMock()
    orch._evolution = None
    orch._preserved_worktrees = {}
    orch._workdir = tmp_path

    result = SimpleNamespace(reaped=[])

    seen: dict[str, Any] = {}

    def _record_checkpoint_state(*_args, **_kwargs) -> None:
        seen["ref"] = checkpoint_retry.latest_checkpoint(tmp_path / ".sdd", "T-wct-1")

    def _record_still_present_at_save(*_args, **_kwargs) -> None:
        # Symmetric with the crash test: the checkpoint must also still be
        # there by the time _dispose_dead_worktree runs (it touches the
        # worktree with its merge or salvage commit right after).
        seen["still_present_at_save"] = checkpoint_retry.latest_checkpoint(tmp_path / ".sdd", "T-wct-1") is not None

    with (
        patch("bernstein.core.agents.agent_lifecycle._propagate_abort_to_children"),
        patch("bernstein.core.agents.agent_lifecycle._release_file_ownership"),
        patch("bernstein.core.agents.agent_lifecycle._release_task_to_session"),
        patch("bernstein.core.agents.agent_lifecycle._preserve_runner_logs"),
        patch("bernstein.core.agents.agent_lifecycle.handle_orphaned_task", side_effect=_record_checkpoint_state),
        patch(
            "bernstein.core.agents.agent_lifecycle._dispose_dead_worktree",
            side_effect=_record_still_present_at_save,
        ),
    ):
        _reap_wall_clock_timeout(orch, session, result, {}, runtime=42.0)

    ref = seen.get("ref")
    assert ref is not None, "expected a checkpoint to already exist when orphan handling ran"
    # Not "agent-wct-1": that's Bernstein's own session label, not a native
    # id any adapter handed back, so the writer leaves this empty (review,
    # #5864).
    assert ref.session_id == ""
    assert ref.adapter == "claude"
    assert seen.get("still_present_at_save") is True


def test_reap_heartbeat_timeout_writes_retry_checkpoint_before_retry_or_fail_task(tmp_path: Path) -> None:
    from bernstein.core.agents.agent_lifecycle import _reap_heartbeat_timeout
    from bernstein.core.tasks import checkpoint_retry

    tree = _make_checkpoint_worktree(tmp_path)
    session = AgentSession(
        id="agent-hbt-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("claude-3", "high"),
        task_ids=["T-hbt-1"],
        spawn_ts=1000.0,
    )

    orch = SimpleNamespace()
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = tree
    orch._spawner.default_adapter_name = "claude"
    orch._signal_mgr = MagicMock()
    orch._evolution = None
    orch._record_provider_health = MagicMock()
    orch._wal_writer = None
    orch._client = MagicMock()
    orch._config = SimpleNamespace(server_url="http://server", max_task_retries=3)
    orch._retried_task_ids = set()
    orch._workdir = tmp_path

    result = SimpleNamespace(reaped=[])

    seen: dict[str, Any] = {}

    def _record_checkpoint_state(*_args, **_kwargs) -> None:
        seen["ref"] = checkpoint_retry.latest_checkpoint(tmp_path / ".sdd", "T-hbt-1")

    with (
        patch("bernstein.core.agents.agent_lifecycle._propagate_abort_to_children"),
        patch("bernstein.core.agents.agent_lifecycle._release_file_ownership"),
        patch("bernstein.core.agents.agent_lifecycle._release_task_to_session"),
        patch(
            "bernstein.core.agents.agent_lifecycle.retry_or_fail_task",
            side_effect=_record_checkpoint_state,
        ),
    ):
        _reap_heartbeat_timeout(orch, session, result, {}, now=1100.0, age=100.0)

    ref = seen.get("ref")
    assert ref is not None, "expected a checkpoint to already exist when retry_or_fail_task ran"
    # Not "agent-hbt-1": see the wall-clock-timeout test above.
    assert ref.session_id == ""
    assert ref.adapter == "claude"


def test_handle_dead_agent_real_worktree_checkpoint_survives_save_partial_work(tmp_path: Path) -> None:
    """Review (Phoenix1504e, #5864): the crash test above mocks away
    ``_maybe_preserve_worktree`` and ``_save_partial_work``, so it never
    proves the interplay between the checkpoint write and what those two
    functions do afterward. This runs both for real against a real git
    worktree.

    Answers the reviewer's two factual questions directly:

    1. ``_maybe_preserve_worktree`` neither moves nor copies anything, it
       only records a path string in ``orch._preserved_worktrees``. It is
       not run mocked here.
    2. ``_save_partial_work`` does destroy the worktree by the end of this
       test (asserted below via ``cleanup_calls``/``tree.exists()``), because
       its merge-and-cleanup step really does remove the directory in
       production. But the retry decision is made earlier in the same
       ``_handle_dead_agent`` call, inside the orphan-handling loop, before
       ``_save_partial_work`` ever runs, so the later destruction cannot
       un-stamp a decision already recorded.

    The retry task posted below carries ``retry_mode: cold`` with
    ``retry_downgrade_reason: no_session_id``, not ``no_checkpoint``: a
    checkpoint really was recorded (adapter + workspace hash), it just has
    no session id, because Bernstein's own session label is not a native
    adapter session id (second review round, Chirag6722). That distinction,
    not "warm", is what this test now pins.
    """
    from bernstein.core.agents.agent_lifecycle import _handle_dead_agent

    tree = tmp_path / "worktree"
    _init_worktree_repo(tree)
    # Uncommitted output left behind by the dying agent: present when the
    # checkpoint hash is taken and still present, unchanged, when the retry
    # decision re-hashes it a moment later, then folded into
    # _save_partial_work's real WIP commit.
    (tree / "output.txt").write_text("agent output\n", encoding="utf-8")

    task = _make_task("T-crash-e2e")
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="agent-crash-e2e",
        role="backend",
        provider="claude",
        model_config=ModelConfig("claude-3", "high"),
        task_ids=[task.id],
        exit_code=1,
        spawn_ts=time.time(),
    )

    orch = _make_orch_no_ratelimit(tmp_path)
    orch._config.recovery = "restart"
    orch._spawner.get_worktree_path.return_value = tree
    orch._spawner.default_adapter_name = "claude"
    orch._spawner.role_model_policy = None
    orch._spawner.default_model = None
    orch._agent_failure_timestamps = {}
    orch._preserved_worktrees = {}
    orch._signal_mgr = MagicMock()
    # Both the top-of-orphan-handling re-fetch and retry_or_fail_task's own
    # internal re-fetch hit GET .../tasks/<id>; answer both with the same
    # task, still CLAIMED and un-retried.
    _get_response = MagicMock()
    _get_response.raise_for_status.return_value = None
    _get_response.json.return_value = task.to_dict()
    orch._client.get.return_value = _get_response

    cleanup_calls: list[str] = []

    def _fake_reap_completed_agent(session_arg: Any, skip_merge: bool = False, **_kw: Any) -> None:
        # Real effect of merge_and_cleanup_worktree's cleanup step in
        # production: WorktreeManager.cleanup runs `git worktree remove
        # --force`, which removes the directory outright.
        cleanup_calls.append(session_arg.id)
        shutil.rmtree(tree, ignore_errors=True)

    orch._spawner.reap_completed_agent.side_effect = _fake_reap_completed_agent

    with (
        patch("bernstein.core.agents.agent_lifecycle.transition_agent"),
        patch("bernstein.core.agents.agent_lifecycle._capture_agent_crash"),
        patch("bernstein.core.agents.agent_lifecycle._propagate_abort_to_children"),
        patch("bernstein.core.agents.agent_lifecycle._release_file_ownership"),
        patch("bernstein.core.agents.agent_lifecycle._release_task_to_session"),
        patch("bernstein.core.agents.agent_lifecycle._preserve_runner_logs"),
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
    ):
        _handle_dead_agent(
            orch,
            session,
            {"claimed": [task], "open": [], "in_progress": [], "done": []},
        )

    # _save_partial_work's real merge-and-cleanup step ran and actually
    # destroyed the worktree, this is not a no-op stand-in for it.
    assert cleanup_calls == ["agent-crash-e2e"]
    assert not tree.exists()

    metadata = _posted_retry_metadata(orch._client)
    assert metadata["retry_mode"] == "cold"
    assert metadata["retry_downgrade_reason"] == "no_session_id"
    assert "retry_checkpoint_session_id" not in metadata


def test_reap_wall_clock_timeout_logs_and_continues_when_evolution_raises(tmp_path: Path, caplog) -> None:  # type: ignore[no-untyped-def]
    """Item 25: reap paths must not swallow exceptions from best-effort
    evolution/metrics recording silently. record_agent_lifetime raising
    (e.g. the item-22 TypeError) must produce a logged ERROR with a
    traceback and the session id, and the reap must still complete
    (result.reaped populated, spawner.kill called)."""
    import logging

    from bernstein.core.agents.agent_lifecycle import _reap_wall_clock_timeout

    session = AgentSession(
        id="agent-x1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("claude-3", "high"),
        task_ids=["T-1"],
    )

    orch = SimpleNamespace()
    orch._spawner = MagicMock()
    orch._spawner.get_worktree_path.return_value = "/tmp/worktree-agent-x1"
    orch._signal_mgr = MagicMock()
    orch._evolution = MagicMock()
    orch._evolution.record_agent_lifetime.side_effect = TypeError("boom: unexpected keyword")
    orch._preserved_worktrees = {}

    result = SimpleNamespace(reaped=[])

    with (
        patch("bernstein.core.agents.agent_lifecycle._propagate_abort_to_children"),
        patch("bernstein.core.agents.agent_lifecycle._release_file_ownership"),
        patch("bernstein.core.agents.agent_lifecycle._release_task_to_session"),
        patch("bernstein.core.agents.agent_lifecycle._preserve_runner_logs"),
        patch("bernstein.core.agents.agent_lifecycle.handle_orphaned_task"),
        patch("bernstein.core.agents.agent_lifecycle._save_partial_work", return_value=False),
        caplog.at_level(logging.ERROR),
    ):
        _reap_wall_clock_timeout(orch, session, result, {}, runtime=42.0)

    # Reap must still complete despite the evolution-recording exception.
    assert result.reaped == [session.id]
    orch._spawner.kill.assert_called_once()
    orch._spawner.cleanup_worktree.assert_called_once_with(session.id)

    # The failure must be loud: ERROR level, with the session id, and a
    # traceback (logger.exception attaches exc_info).
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records, "expected an ERROR log for the swallowed exception, found none"
    assert any(session.id in r.getMessage() for r in error_records), caplog.text
    assert any("record_agent_lifetime" in r.getMessage() for r in error_records), caplog.text
    assert any(r.exc_info for r in error_records), "expected logger.exception to attach a traceback"


def test_reap_heartbeat_timeout_logs_and_continues_when_evolution_raises(tmp_path: Path, caplog) -> None:  # type: ignore[no-untyped-def]
    """Same as above for the heartbeat-timeout reap path."""
    import logging

    from bernstein.core.agents.agent_lifecycle import _reap_heartbeat_timeout

    session = AgentSession(
        id="agent-x2",
        role="backend",
        provider="claude",
        model_config=ModelConfig("claude-3", "high"),
        task_ids=["T-2"],
        spawn_ts=1000.0,
    )

    orch = SimpleNamespace()
    orch._spawner = MagicMock()
    orch._signal_mgr = MagicMock()
    orch._evolution = MagicMock()
    orch._evolution.record_agent_lifetime.side_effect = TypeError("boom: unexpected keyword")
    orch._record_provider_health = MagicMock()
    orch._wal_writer = None
    orch._client = MagicMock()
    orch._config = SimpleNamespace(server_url="http://server", max_task_retries=3)
    orch._retried_task_ids = set()
    orch._workdir = tmp_path

    result = SimpleNamespace(reaped=[])

    with (
        patch("bernstein.core.agents.agent_lifecycle._propagate_abort_to_children"),
        patch("bernstein.core.agents.agent_lifecycle._release_file_ownership"),
        patch("bernstein.core.agents.agent_lifecycle._release_task_to_session"),
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task"),
        caplog.at_level(logging.ERROR),
    ):
        _reap_heartbeat_timeout(orch, session, result, {}, now=1100.0, age=100.0)

    assert result.reaped == [session.id]
    orch._spawner.kill.assert_called_once()

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records, "expected an ERROR log for the swallowed exception, found none"
    assert any(session.id in r.getMessage() for r in error_records), caplog.text
    assert any("record_agent_lifetime" in r.getMessage() for r in error_records), caplog.text
    assert any(r.exc_info for r in error_records), "expected logger.exception to attach a traceback"


# ---------------------------------------------------------------------------
# Log-detected fatal failures: fast-fail via retry_or_fail_task
# ---------------------------------------------------------------------------


def _make_orch_fast_fail(tmp_path, failure_type: str) -> SimpleNamespace:  # type: ignore[no-untyped-def]
    """Orch mock whose tracker classifies the dead agent's log as *failure_type*."""
    orch = _make_orch(
        tmp_path,
        CascadeExhausted(excluded_providers=frozenset({"claude"}), reason="all alternates throttled"),
    )
    orch._rate_limit_tracker.detect_failure_type.return_value = failure_type
    orch._config = SimpleNamespace(
        server_url="http://server",
        recovery="restart",
        max_crash_retries=3,
        max_task_retries=3,
    )
    return orch


def test_handle_orphaned_task_max_turns_fast_fails_without_provider_throttle(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """MaxTurnsExceeded (task-claimed-stuck fix): the task is failed/retried
    immediately instead of deferring behind the liveness grace window, and
    the provider is NOT throttled or cascade-reassigned - a turn cap is a
    per-task ceiling, not a provider-health signal."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
    )
    orch = _make_orch_fast_fail(tmp_path, "max_turns")

    with patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as retry_or_fail_task:
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    retry_or_fail_task.assert_called_once()
    assert "max_turns" in retry_or_fail_task.call_args.args[1]
    orch._rate_limit_tracker.throttle_provider.assert_not_called()
    orch._cascade_manager.find_fallback.assert_not_called()
    orch._record_provider_health.assert_called_once_with(session, success=False)


def test_handle_orphaned_task_provider_fatal_types_fast_fail_and_throttle(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """timeout/auth_error/api_error used to be detected but never acted on
    (they fell through to the generic no-signals path and its liveness
    deferral); they now fast-fail via retry_or_fail_task while keeping the
    provider throttle they always triggered."""
    for failure_type in ("timeout", "auth_error", "api_error"):
        task = _make_task(task_id=f"T-{failure_type}")
        task.status = TaskStatus.CLAIMED
        session = AgentSession(
            id=f"sess-{failure_type}",
            role="backend",
            provider="claude",
            model_config=ModelConfig("sonnet", "high"),
            task_ids=[task.id],
        )
        orch = _make_orch_fast_fail(tmp_path, failure_type)

        with patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as retry_or_fail_task:
            handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

        retry_or_fail_task.assert_called_once()
        assert failure_type in retry_or_fail_task.call_args.args[1]
        orch._rate_limit_tracker.throttle_provider.assert_called_once()
        orch._record_provider_health.assert_called_once_with(session, success=False)


def test_handle_orphaned_task_clean_exit_is_never_failed_by_a_log_pattern(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """2026-09-02: an agent that exited 0 printed "HTTP 401" in its final message,
    the scanner classified the transcript as auth_error, and the task - whose work
    had already merged - was retried twice and DLQ'd. exit_code 0 is not a death:
    the log is never consulted, and recovery is left to the orphan path."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        exit_code=0,
    )
    orch = _make_orch_fast_fail(tmp_path, "auth_error")

    with (
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as retry_or_fail_task,
        patch(
            "bernstein.core.agents.agent_lifecycle._handle_orphan_no_signals", return_value=(True, None)
        ) as no_signals,
    ):
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    retry_or_fail_task.assert_not_called()
    orch._rate_limit_tracker.detect_failure_type.assert_not_called()
    orch._rate_limit_tracker.throttle_provider.assert_not_called()
    orch._cascade_manager.find_fallback.assert_not_called()
    no_signals.assert_called_once()


def test_an_unknown_exit_status_still_reaches_the_scanner(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The guard is exit_code == 0, not "not a failure": a session reaped without
    an exit status (exit_code None) is still classified from its log."""
    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-2",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
    )
    orch = _make_orch_fast_fail(tmp_path, "auth_error")

    with patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as retry_or_fail_task:
        handle_orphaned_task(orch, task.id, session, {"claimed": [task], "open": [], "in_progress": [], "done": []})

    retry_or_fail_task.assert_called_once()
    assert "auth_error" in retry_or_fail_task.call_args.args[1]
    orch._rate_limit_tracker.throttle_provider.assert_called_once()


# ---------------------------------------------------------------------------
# Issue #4222: deferred death judgment must be re-evaluable after the
# session that deferred it is reaped, and must not defer forever on a
# liveness signal that never advances past its pid-exit snapshot.
# ---------------------------------------------------------------------------


def test_deferred_death_judgment_reevaluated_and_failed_when_signal_never_advances(tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """An instantly-crashed agent's only "fresh" signal is the traceback it
    wrote on its way down. That write never repeats, so a later
    re-evaluation must see no advancement past the pid-exit snapshot and
    fail the task -- instead of deferring forever because the session that
    made the deferral is already gone by the next tick (ground truth: 12
    identical runs where the claim was never recovered)."""
    from bernstein.core.agents.agent_lifecycle import _reevaluate_pending_death_judgments

    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-instant-crash",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        pid=4242,
        exit_code=1,  # crashed, not a clean exit
        spawn_ts=1000.0,
    )
    orch = _make_orch_no_ratelimit(tmp_path)

    log_path = tmp_path / ".sdd" / "runtime" / f"{session.id}.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("Traceback (most recent call last):\n  ...\nRuntimeError: boom\n")

    snapshot = {"claimed": [task], "open": [], "in_progress": [], "done": []}

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        # Tick 1: the crash traceback is a fresh log write, so the death
        # judgment defers rather than failing the task outright.
        handle_orphaned_task(orch, task.id, session, snapshot)
        mock_retry.assert_not_called()
        mock_complete.assert_not_called()
        assert task.id in orch._pending_liveness_judgments

        # The session that made the deferral is gone by the next tick (its
        # worktree was cleaned up and it was transitioned to "dead"), so
        # nothing else touches the log. Re-evaluate without any new write.
        _reevaluate_pending_death_judgments(orch, snapshot)

    # No signal advanced past the pid-exit snapshot -- the task must be
    # failed/retried now, and the pending judgment must be cleared so it
    # isn't checked forever.
    mock_retry.assert_called_once()
    assert task.id not in orch._pending_liveness_judgments


def test_deferred_death_judgment_stays_deferred_while_log_keeps_growing(tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """Regression guard for the double-fork/re-exec case (defect 8): a dead
    tracked pid whose log keeps growing after the tracked pid exited is a
    real live agent (untracked worker still running) and must stay
    deferred on re-evaluation, not get failed just because a judgment was
    made once before."""
    from bernstein.core.agents.agent_lifecycle import _reevaluate_pending_death_judgments

    task = _make_task()
    task.status = TaskStatus.CLAIMED
    session = AgentSession(
        id="sess-doublefork-reeval",
        role="manager",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=[task.id],
        pid=77,
        exit_code=1,
        spawn_ts=1000.0,
    )
    orch = _make_orch_no_ratelimit(tmp_path)

    log_path = tmp_path / ".sdd" / "runtime" / f"{session.id}.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("starting up\n")

    snapshot = {"claimed": [task], "open": [], "in_progress": [], "done": []}

    with (
        patch("bernstein.core.agents.agent_lifecycle.collect_completion_data", return_value={"files_modified": []}),
        patch("bernstein.core.agents.agent_lifecycle._has_git_commits_on_branch", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False),
        patch("bernstein.core.agents.agent_lifecycle.complete_task") as mock_complete,
        patch("bernstein.core.agents.agent_lifecycle.retry_or_fail_task") as mock_retry,
    ):
        handle_orphaned_task(orch, task.id, session, snapshot)
        mock_retry.assert_not_called()
        mock_complete.assert_not_called()
        assert task.id in orch._pending_liveness_judgments

        # The untracked worker (still running past the double-fork) writes
        # more output -- the log grows past the pid-exit snapshot.
        with log_path.open("a") as fh:
            fh.write("still working: step 2 of 5 complete\n" * 10)

        _reevaluate_pending_death_judgments(orch, snapshot)

        # Still growing -- must stay deferred, not get failed.
        mock_retry.assert_not_called()
        assert task.id in orch._pending_liveness_judgments

        # And once it genuinely stops advancing, the next re-evaluation
        # still catches it (the mechanism isn't a one-shot check).
        _reevaluate_pending_death_judgments(orch, snapshot)

    mock_retry.assert_called_once()
    assert task.id not in orch._pending_liveness_judgments


# ---------------------------------------------------------------------------
# Salvage merge journal recording (#5271)
# ---------------------------------------------------------------------------


def test_salvage_merge_records_journal_row(tmp_path: Path) -> None:
    """A successful salvage merge records task_merged with merge_commit and salvaged_commit."""
    from bernstein.core.agents.agent_lifecycle import _save_partial_work
    from bernstein.core.git.git_pr import MergeResult
    from bernstein.core.replay.journal import EventJournal, load_events

    wt = tmp_path / "worktree"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=wt, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=wt, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "seed"], cwd=wt, capture_output=True, check=True)
    (wt / "file.txt").write_text("partial content\n", encoding="utf-8")

    session = AgentSession(
        id="sess-salvage-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-1"],
    )

    spawner = MagicMock()
    spawner.get_worktree_path.return_value = wt
    spawner.reap_completed_agent.return_value = MergeResult(
        success=True,
        conflicting_files=[],
        merge_commit="c0ffee1234",
    )

    sdd_dir = tmp_path / ".sdd"
    sdd_dir.mkdir(parents=True)
    journal = EventJournal(run_id="run-salvage-1", sdd_dir=sdd_dir)

    committed = _save_partial_work(spawner, session, recorder=journal, reason="dead_agent")
    assert committed is True

    events = load_events(journal.path).events
    merged_events = [e for e in events if e.get("event") == "task_merged"]
    assert len(merged_events) == 1
    row = merged_events[0]
    assert row["task_id"] == "T-1"
    assert row["agent_id"] == "sess-salvage-1"
    assert row["merge_commit"] == "c0ffee1234"
    assert "salvaged_commit" in row
    assert len(row["salvaged_commit"]) == 40
    assert row["reason"] == "dead_agent"


def test_save_partial_work_records_the_salvage_row_before_returning(tmp_path: Path) -> None:
    """`_save_partial_work` has written the salvage `task_merged` row by the time it returns.

    Deliberately NOT an ordering test against `task_retried`. That ordering is
    decided in two places this test does not drive - `reap_dead_agents`
    (`orchestrator.py`) and `_record_tick_events`, which emits `task_retried`
    separately - so a test that writes `task_retried` itself would assert an
    order it constructed, and could not fail whatever production does
    (#5271 review, F2). What this function owns is that the row is durable
    before it hands control back; anything the tick records afterwards
    necessarily follows it.
    """
    from bernstein.core.agents.agent_lifecycle import _save_partial_work
    from bernstein.core.git.git_pr import MergeResult
    from bernstein.core.replay.journal import EventJournal, load_events

    wt = tmp_path / "worktree-ord"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=wt, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=wt, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "seed"], cwd=wt, capture_output=True, check=True)
    (wt / "code.py").write_text("x = 1\n", encoding="utf-8")

    session = AgentSession(
        id="sess-ord-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-99"],
    )

    spawner = MagicMock()
    spawner.get_worktree_path.return_value = wt
    spawner.reap_completed_agent.return_value = MergeResult(
        success=True,
        conflicting_files=[],
        merge_commit="deadbeef42",
    )

    sdd_dir = tmp_path / ".sdd"
    sdd_dir.mkdir(parents=True)
    journal = EventJournal(run_id="run-salvage-ord", sdd_dir=sdd_dir)

    # 1. Salvage merge occurs during reap
    _save_partial_work(spawner, session, recorder=journal, reason="orphan_no_signals")

    events = load_events(journal.path).events
    event_types = [e.get("event") for e in events]

    # The salvage row is on disk at return time, and it is the only thing
    # this call wrote - nothing else has had a chance to interleave.
    assert event_types == ["task_merged"]
    merged = events[0]
    assert merged["task_id"] == "T-99"
    assert merged["reason"] == "orphan_no_signals"
    assert merged["salvaged_commit"]


def test_failed_salvage_merge_records_nothing(tmp_path: Path) -> None:
    """A failed salvage merge does not record task_merged."""
    from bernstein.core.agents.agent_lifecycle import _save_partial_work
    from bernstein.core.git.git_pr import MergeResult
    from bernstein.core.replay.journal import EventJournal, load_events

    wt = tmp_path / "worktree-fail"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=wt, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=wt, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "seed"], cwd=wt, capture_output=True, check=True)
    (wt / "conflict.txt").write_text("conflict\n", encoding="utf-8")

    session = AgentSession(
        id="sess-fail-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-2"],
    )

    spawner = MagicMock()
    spawner.get_worktree_path.return_value = wt
    spawner.reap_completed_agent.return_value = MergeResult(
        success=False,
        conflicting_files=["conflict.txt"],
        error="Merge conflict",
    )

    sdd_dir = tmp_path / ".sdd"
    sdd_dir.mkdir(parents=True)
    journal = EventJournal(run_id="run-salvage-fail", sdd_dir=sdd_dir)

    committed = _save_partial_work(spawner, session, recorder=journal, reason="dead_agent")
    assert committed is True

    events = load_events(journal.path).events
    merged_events = [e for e in events if e.get("event") == "task_merged"]
    assert len(merged_events) == 0


def test_skip_merge_records_nothing(tmp_path: Path) -> None:
    """When no recorder is provided or merge is not successful, nothing is recorded."""
    from bernstein.core.agents.agent_lifecycle import _save_partial_work

    wt = tmp_path / "worktree-norec"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=wt, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=wt, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "seed"], cwd=wt, capture_output=True, check=True)
    (wt / "norec.txt").write_text("norec\n", encoding="utf-8")

    session = AgentSession(
        id="sess-norec-1",
        role="backend",
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        task_ids=["T-3"],
    )

    spawner = MagicMock()
    spawner.get_worktree_path.return_value = wt
    spawner.reap_completed_agent.return_value = None

    # Calling with recorder=None should not crash
    committed = _save_partial_work(spawner, session, recorder=None, reason="dead_agent")
    assert committed is True
