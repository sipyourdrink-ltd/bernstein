"""A task whose agent changed nothing is not recorded as done (#8472).

The tests go through the code a run goes through once an agent stops:
``process_completed_tasks`` when the agent posted ``/complete``, and
``_handle_orphan_no_signals`` when it only exited 0. ``run_janitor`` has an
empty-diff guard of its own, but neither path calls it for a task without
completion signals. The worktrees are real git worktrees.
"""

from __future__ import annotations

import collections
import io
import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from bernstein.core.models import AgentSession, ModelConfig, Task, TaskStatus, TaskType
from bernstein.core.orchestrator import TickResult
from bernstein.core.task_lifecycle import process_completed_tasks
from rich.console import Console

from bernstein.cli.status import render_status, render_status_plain
from bernstein.core.agents import agent_lifecycle
from bernstein.core.agents.spawner_merge import merge_and_cleanup_worktree
from bernstein.core.routes.status_dashboard import _status_task_items
from bernstein.core.tasks import task_lifecycle, unchanged_work
from bernstein.core.tasks.artifacts import ArtifactKind, ArtifactSpec, parse_artifact_spec
from bernstein.core.tasks.unchanged_work import changed_nothing

SESSION_ID = "A-1"
NO_CHANGES = "without changing anything"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(cwd: Path, name: str, text: str = "work\n") -> None:
    (cwd / name).write_text(text, encoding="utf-8")
    _git(cwd, "add", "--", name)
    _git(cwd, "commit", "-m", f"feat: {name}")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """The main checkout of a repository with one commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".sdd/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed")
    return repo


def _add_worktree(checkout: Path) -> Path:
    path = checkout / ".sdd" / "worktrees" / SESSION_ID
    _git(checkout, "worktree", "add", "-b", f"agent/{SESSION_ID}", str(path))
    return path


@pytest.fixture
def worktree(checkout: Path) -> Path:
    """The worktree an agent was given, nothing done in it yet."""
    return _add_worktree(checkout)


class _Spawner:
    """The part of ``AgentSpawner`` that ends a session: merge the branch, drop the worktree."""

    role_model_policy: dict[str, Any] = {}
    default_adapter_name = "claude"
    default_model = None

    def __init__(self, checkout: Path, worktree: Path | None) -> None:
        self.checkout = checkout
        self.paths = {SESSION_ID: worktree} if worktree is not None else {}
        self.merged: list[str] = []
        self.before_merge: Callable[[], None] = lambda: None
        self.during_merge: Callable[[], None] = lambda: None

    def get_worktree_path(self, session_id: str) -> Path | None:
        return self.paths.get(session_id)

    def check_alive(self, session: AgentSession) -> bool:
        """The agent has exited, so its finished tasks do not wait for one another."""
        return False

    def review_protected_change(self, session: AgentSession, **_: Any) -> None:
        """Nothing protected is touched; the agent may still be at work meanwhile."""
        self.before_merge()

    def reap_completed_agent(
        self, session: AgentSession, *, skip_merge: bool = False, defer_cleanup: bool = False
    ) -> Any:
        return merge_and_cleanup_worktree(
            session,
            skip_merge,
            defer_cleanup=defer_cleanup,
            worktree_paths=self.paths,
            worktree_roots={},
            worktree_managers={self.checkout.resolve(): SimpleNamespace(cleanup=self.cleanup_worktree)},
            merge_locks={},
            warm_pool_entries={},
            warm_pool=None,
            workdir=self.checkout,
            merge_worktree_branch_fn=self._merge,
        )

    def _merge(self, session_id: str, *_: Any, **__: Any) -> Any:
        self.during_merge()
        _git(self.checkout, "merge", "--no-ff", "--no-edit", f"agent/{session_id}")
        self.merged.append(session_id)
        return SimpleNamespace(
            success=True, conflicting_files=[], merge_commit=_git(self.checkout, "rev-parse", "HEAD")
        )

    def cleanup_worktree(self, session_id: str) -> None:
        self.paths.pop(session_id, None)
        path = self.checkout / ".sdd" / "worktrees" / session_id
        if (path / ".git").is_file():
            _git(self.checkout, "worktree", "remove", "--force", str(path))


class _TaskServer:
    """Answers the task-server calls of both paths and keeps what was posted."""

    def __init__(self, *tasks: Task) -> None:
        self.tasks = {task.id: task for task in tasks}
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            task = self.tasks.get(path.removeprefix("/tasks/"))
            return httpx.Response(200, json=self._raw(task) if task else [])
        self.posts.append((path, json.loads(request.content or b"{}")))
        return httpx.Response(201 if path == "/tasks" else 200, json={"id": "T-retry"})

    @staticmethod
    def _raw(task: Task) -> dict[str, Any]:
        return {
            "id": task.id,
            "title": task.title,
            "description": task.description,
            "role": task.role,
            "status": task.status.value,
            "task_type": task.task_type.value,
            "retry_count": task.retry_count,
            "max_retries": task.max_retries,
        }

    def posted(self, path: str) -> list[dict[str, Any]]:
        return [body for posted_path, body in self.posts if posted_path == path]


def _session(*task_ids: str, exit_code: int | None = 0, role: str = "backend") -> AgentSession:
    """An agent that ran for ten minutes and talked to its model."""
    return AgentSession(
        id=SESSION_ID,
        role=role,
        task_ids=list(task_ids),
        status="working",
        exit_code=exit_code,
        provider="claude",
        model_config=ModelConfig("sonnet", "high"),
        spawn_ts=time.time() - 600.0,
        tokens_used=2048,
    )


def _orch(checkout: Path, session: AgentSession, worktree: Path | None, server: _TaskServer) -> Any:
    owners = dict.fromkeys(session.task_ids, session.id)
    agents = {session.id: session}
    return SimpleNamespace(
        _processed_done_tasks=collections.OrderedDict(),
        _retried_task_ids=set(),
        _executor=MagicMock(),
        _agents=agents,
        _task_to_session=owners,
        _find_session_for_task=lambda task_id: agents.get(owners.get(task_id, "")),
        _batch_sessions={},
        _spawner=_Spawner(checkout, worktree),
        _record_provider_health=MagicMock(),
        _approval_gate=None,
        _post_bulletin=MagicMock(),
        _notify=MagicMock(),
        _cost_tracker=MagicMock(),
        _evolution=None,
        _response_cache=None,
        _client=server.client,
        _config=SimpleNamespace(
            server_url="http://server",
            max_task_retries=2,
            cross_model_verify=None,
            pr_labels=[],
            budget_usd=0.0,
        ),
        _workdir=checkout,
        _quality_gate_config=None,
        _wal_writer=None,
        _bandit_router=None,
        _recorder=None,
        _preserved_worktrees={},
    )


@pytest.fixture(autouse=True)
def _no_global_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = MagicMock()
    collector.task_metrics = {}
    collector.agent_metrics = {}
    monkeypatch.setattr(task_lifecycle, "get_collector", lambda *_, **__: collector)
    monkeypatch.setenv("BERNSTEIN_ALLOW_MERGE_TO_DEFAULT_BRANCH", "1")


def _process(orch: Any, *tasks: Task) -> TickResult:
    result = TickResult()
    process_completed_tasks(orch, list(tasks), result)
    return result


# --- the agent posted /complete -------------------------------------------


def test_an_untouched_worktree_is_not_verified(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.DONE)
    server = _TaskServer(task)
    orch = _orch(checkout, _session("T-1"), worktree, server)

    result = _process(orch, task)

    assert result.verified == []
    assert result.verification_failures == [("T-1", ["attribution:empty_diff"])]
    assert orch._spawner.merged == []


def test_the_retry_is_told_that_nothing_changed(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.DONE)
    server = _TaskServer(task)

    _process(_orch(checkout, _session("T-1"), worktree, server), task)

    [retry] = server.posted("/tasks")
    assert retry["retry_count"] == 1
    assert NO_CHANGES in json.dumps(retry["meta_messages"])
    [failure] = server.posted("/tasks/T-1/fail")
    assert NO_CHANGES in failure["reason"]
    assert server.posted("/tasks/T-1/reopen") == []


def test_the_last_attempt_fails_with_the_reason(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.DONE)
    task.retry_count = 2
    server = _TaskServer(task)

    _process(_orch(checkout, _session("T-1"), worktree, server), task)

    assert server.posted("/tasks") == []
    [failure] = server.posted("/tasks/T-1/fail")
    assert failure["reason"].startswith("Max retries exceeded")
    assert NO_CHANGES in failure["reason"]


@pytest.mark.parametrize("kind", ["committed", "edited", "untracked"])
def test_a_changed_worktree_is_verified(checkout: Path, worktree: Path, make_task: Any, kind: str) -> None:
    if kind == "committed":
        _commit(worktree, "feature.py")
    else:
        (worktree / ("README.md" if kind == "edited" else "feature.py")).write_text("work\n", encoding="utf-8")
    task = make_task(id="T-1", status=TaskStatus.DONE)

    result = _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task)

    assert result.verified == ["T-1"]
    assert result.verification_failures == []


def test_a_commit_undone_by_the_next_one_is_no_change(checkout: Path, worktree: Path, make_task: Any) -> None:
    _commit(worktree, "README.md", "other\n")
    _commit(worktree, "README.md", "seed\n")
    task = make_task(id="T-1", status=TaskStatus.DONE)

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == []


def test_files_written_by_the_orchestrator_are_no_change(checkout: Path, worktree: Path, make_task: Any) -> None:
    (worktree / ".claude").mkdir()
    (worktree / ".claude" / "settings.local.json").write_text("{}\n", encoding="utf-8")
    task = make_task(id="T-1", status=TaskStatus.DONE)

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == []


def test_work_merged_into_main_meanwhile_is_not_the_agents(checkout: Path, worktree: Path, make_task: Any) -> None:
    _commit(checkout, "other_task.py")
    task = make_task(id="T-1", status=TaskStatus.DONE)

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == []


def test_two_tasks_of_one_agent_share_its_change(checkout: Path, worktree: Path, make_task: Any) -> None:
    """Processing the first task merges the worktree away; the second is judged on what was there before."""
    _commit(worktree, "both.py")
    tasks = [make_task(id=task_id, status=TaskStatus.DONE) for task_id in ("T-1", "T-2")]

    result = _process(_orch(checkout, _session("T-1", "T-2"), worktree, _TaskServer(*tasks)), *tasks)

    assert result.verified == ["T-1", "T-2"]


@pytest.mark.parametrize("when", ["before_merge", "during_merge", None])
def test_the_second_task_is_judged_on_what_was_merged(
    checkout: Path, worktree: Path, make_task: Any, when: str | None
) -> None:
    """The first task needs no diff. The agent may commit the second one before the merge that follows it.

    ``during_merge`` is an agent that outlived its reap: the reading taken before
    the merge is already past.
    """
    first = make_task(id="T-1", task_type=TaskType.RESEARCH, status=TaskStatus.DONE)
    second = make_task(id="T-2", status=TaskStatus.DONE)
    server = _TaskServer(first, second)
    orch = _orch(checkout, _session("T-1", "T-2"), worktree, server)
    if when:
        setattr(orch._spawner, when, lambda: _commit(worktree, "second.py"))

    assert _process(orch, first).verified == ["T-1"]
    assert orch._spawner.merged == [SESSION_ID]
    assert not worktree.exists()
    orch._spawner.before_merge = lambda: None

    result = _process(orch, second)

    assert (checkout / "second.py").exists() is bool(when)
    assert result.verified == (["T-2"] if when else [])
    assert bool(server.posted("/tasks/T-2/fail")) is not bool(when)


@pytest.mark.parametrize("merged", [False, True])
def test_an_earlier_no_change_answer_is_read_again(
    checkout: Path, worktree: Path, make_task: Any, merged: bool
) -> None:
    """A commit made since counts; one that is merged already leaves nothing git can tell."""
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer())
    task = make_task(id="T-1", status=TaskStatus.DONE)
    assert changed_nothing(orch, task, session)

    _commit(worktree, "late.py")
    if merged:
        _git(checkout, "merge", "--no-ff", "--no-edit", f"agent/{SESSION_ID}")

    assert not changed_nothing(orch, task, session)
    assert session.worktree_changed is (None if merged else True)


def test_a_retried_artifact_task_keeps_its_contract(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.DONE)
    task.artifact_spec = ArtifactSpec(kind=ArtifactKind.REPORT, output_path="reports/findings.md")
    server = _TaskServer(task)
    orch = _orch(checkout, _session("T-1"), worktree, server)

    task_lifecycle.retry_or_fail_task(
        "T-1",
        "agent died",
        client=orch._client,
        server_url="http://server",
        max_task_retries=2,
        retried_task_ids=set(),
        tasks_snapshot={"done": [task]},
    )

    [retry] = server.posted("/tasks")
    assert retry["artifact_spec"] == task.artifact_spec.to_dict()
    assert parse_artifact_spec(retry["artifact_spec"]) == task.artifact_spec


# --- tasks that may end without a diff ------------------------------------


@pytest.mark.parametrize("role", ["manager", "architect", "reviewer", "security", "qa"])
def test_planning_and_review_still_pass(checkout: Path, worktree: Path, make_task: Any, role: str) -> None:
    task = make_task(id="T-1", role=role, status=TaskStatus.DONE)

    result = _process(_orch(checkout, _session("T-1", role=role), worktree, _TaskServer(task)), task)

    assert result.verified == ["T-1"]


@pytest.mark.parametrize("task_type", [TaskType.RESEARCH, TaskType.UPGRADE_PROPOSAL])
def test_types_without_a_diff_still_pass(checkout: Path, worktree: Path, make_task: Any, task_type: TaskType) -> None:
    task = make_task(id="T-1", task_type=task_type, status=TaskStatus.DONE)

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == ["T-1"]


@pytest.mark.parametrize("role", ["manager", "reviewer"])
def test_a_role_that_never_writes_may_name_files(checkout: Path, worktree: Path, make_task: Any, role: str) -> None:
    task = make_task(id="T-1", role=role, owned_files=["README.md"], status=TaskStatus.DONE)

    result = _process(_orch(checkout, _session("T-1", role=role), worktree, _TaskServer(task)), task)

    assert result.verified == ["T-1"]


def test_a_task_that_was_split_still_passes(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.DONE)
    subtask = make_task(id="T-2")
    subtask.parent_task_id = "T-1"
    orch = _orch(checkout, _session("T-1"), worktree, _TaskServer(task))
    orch._latest_tasks_by_id = {"T-1": task, "T-2": subtask}

    assert _process(orch, task).verified == ["T-1"]


def test_a_migration_chunk_may_need_nothing(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", owned_files=["README.md"], status=TaskStatus.DONE)
    task.metadata = {"swarm_plan_id": "plan", "swarm_chunk_hash": "chunk"}

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == ["T-1"]


@pytest.mark.parametrize("asked", [{"owned_files": ["tests/test_x.py"]}, {"task_type": TaskType.FIX}])
def test_a_review_role_asked_for_a_change_must_make_one(
    checkout: Path, worktree: Path, make_task: Any, asked: dict[str, Any]
) -> None:
    task = make_task(id="T-1", role="qa", status=TaskStatus.DONE, **asked)

    result = _process(_orch(checkout, _session("T-1", role="qa"), worktree, _TaskServer(task)), task)

    assert result.verified == []


# --- git cannot tell ------------------------------------------------------


@pytest.mark.parametrize("where", ["no worktree", "main checkout", "plain directory", "directory in the checkout"])
def test_a_task_passes_when_git_cannot_tell(checkout: Path, tmp_path: Path, make_task: Any, where: str) -> None:
    plain = {
        "plain directory": tmp_path / "plain",
        "directory in the checkout": checkout / ".sdd" / "worktrees" / SESSION_ID,
    }
    path = checkout if where == "main checkout" else plain.get(where)
    if where in plain:
        plain[where].mkdir(parents=True)
    task = make_task(id="T-1", status=TaskStatus.DONE)
    orch = _orch(checkout, _session("T-1"), path, _TaskServer(task))
    orch._spawner.reap_completed_agent = MagicMock(return_value=None)

    assert _process(orch, task).verified == ["T-1"]


def test_work_that_is_already_merged_is_not_taken_for_none(checkout: Path, worktree: Path, make_task: Any) -> None:
    """After a merge the branch has nothing main does not, for example when the orchestrator was restarted."""
    _commit(worktree, "feature.py")
    _git(checkout, "merge", "--no-ff", "--no-edit", f"agent/{SESSION_ID}")
    task = make_task(id="T-1", status=TaskStatus.DONE)

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == ["T-1"]


def test_without_a_reflog_a_merge_cannot_be_ruled_out(checkout: Path, make_task: Any) -> None:
    _git(checkout, "config", "core.logAllRefUpdates", "false")
    worktree = _add_worktree(checkout)
    task = make_task(id="T-1", status=TaskStatus.DONE)

    assert _process(_orch(checkout, _session("T-1"), worktree, _TaskServer(task)), task).verified == ["T-1"]


def test_a_remote_agent_is_not_judged_by_its_local_worktree(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.DONE)
    session = _session("T-1")
    session.runtime_backend = "openclaw"

    assert _process(_orch(checkout, session, worktree, _TaskServer(task)), task).verified == ["T-1"]


# --- the worktree is merged before the task is processed ------------------


@pytest.mark.parametrize("changed", [False, True])
def test_the_verdict_outlives_an_early_merge(checkout: Path, worktree: Path, make_task: Any, changed: bool) -> None:
    """An agent that exits right after /complete is reaped, and its worktree removed, earlier in the same tick."""
    if changed:
        _commit(worktree, "feature.py")
    task = make_task(id="T-1", status=TaskStatus.DONE)
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer(task))

    agent_lifecycle._save_partial_work(orch._spawner, session, reason="dead_agent")
    orch._spawner.cleanup_worktree(session.id)
    orch._task_to_session.clear()
    session.status = "dead"

    assert _process(orch, task).verified == (["T-1"] if changed else [])


def _adapter_leftover(worktree: Path) -> None:
    """What aider leaves at start-up: the status filter hides it, ``git add -A`` commits it."""
    (worktree / ".gitignore").write_text(".sdd/\n.aider*\n", encoding="utf-8")


def test_the_orchestrators_own_commit_is_not_the_agents_change(checkout: Path, worktree: Path, make_task: Any) -> None:
    """A dead agent's worktree is committed as ``[WIP]`` and merged before its task is judged."""
    _adapter_leftover(worktree)
    task = make_task(id="T-1", status=TaskStatus.DONE)
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer(task))

    session.status = "dead"
    agent_lifecycle._dispose_dead_worktree(orch, session, reason="dead_agent")

    assert orch._spawner.merged == [SESSION_ID]
    assert "[WIP]" in _git(checkout, "log", "--format=%s")
    assert _process(orch, task).verified == []


@pytest.mark.parametrize("when", ["before_merge", "during_merge"])
def test_a_commit_after_the_orchestrators_own_still_counts(
    checkout: Path, worktree: Path, make_task: Any, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    _adapter_leftover(worktree)
    task = make_task(id="T-1", status=TaskStatus.DONE)
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer(task))

    def late(*_: Any) -> None:
        _commit(worktree, "late.py")

    if when == "before_merge":
        # The step between the ``[WIP]`` commit and the reading that precedes the merge.
        monkeypatch.setattr(agent_lifecycle, "_capture_salvage_diff", late)
    else:
        orch._spawner.during_merge = late

    agent_lifecycle._save_partial_work(orch._spawner, session, reason="dead_agent")

    assert (checkout / "late.py").exists()
    assert _process(orch, task).verified == ["T-1"]


def _git_times_out(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    real = subprocess.run

    def run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if command in cmd:
            raise subprocess.TimeoutExpired(cmd, 5)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("command", ["worktree", "diff", "status", "rev-parse", "reflog"])
def test_a_failed_reading_keeps_the_earlier_no_change(
    checkout: Path, worktree: Path, make_task: Any, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer())
    task = make_task(id="T-1", status=TaskStatus.DONE)
    assert changed_nothing(orch, task, session)

    _git_times_out(monkeypatch, command)

    assert changed_nothing(orch, task, session)


def test_work_made_before_a_failed_reading_counts_once_committed(
    checkout: Path, worktree: Path, make_task: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``[WIP]`` commit is set aside only when the reading just before it said "no change"."""
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer())
    task = make_task(id="T-1", status=TaskStatus.DONE)
    assert changed_nothing(orch, task, session)

    (worktree / "feature.py").write_text("work\n", encoding="utf-8")
    real = unchanged_work.worktree_changed
    failures = [OSError("git did not answer")]

    def flaky(path: Path) -> bool | None:
        if failures:
            raise failures.pop()
        return real(path)

    monkeypatch.setattr(unchanged_work, "worktree_changed", flaky)
    agent_lifecycle._save_partial_work(orch._spawner, session, reason="dead_agent")

    assert session.worktree_changed is True


def test_work_made_during_the_salvage_copy_counts(
    checkout: Path, worktree: Path, make_task: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy that precedes the ``[WIP]`` commit takes a while; the commit holds what was written meanwhile."""
    _adapter_leftover(worktree)
    task = make_task(id="T-1", status=TaskStatus.DONE)
    session = _session("T-1")
    orch = _orch(checkout, session, worktree, _TaskServer(task))
    real = agent_lifecycle.save_before_commit

    def slow(*args: Any) -> Any:
        saved = real(*args)
        (worktree / "late.py").write_text("work\n", encoding="utf-8")
        return saved

    monkeypatch.setattr(agent_lifecycle, "save_before_commit", slow)
    agent_lifecycle._save_partial_work(orch._spawner, session, reason="dead_agent")

    assert (checkout / "late.py").exists()
    assert _process(orch, task).verified == ["T-1"]


def test_a_reading_that_breaks_does_not_lose_the_merge(
    checkout: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(worktree, "feature.py")
    monkeypatch.setattr(unchanged_work, "worktree_changed", MagicMock(side_effect=RuntimeError("boom")))
    spawner = _Spawner(checkout, worktree)

    merged = spawner.reap_completed_agent(_session("T-1"))

    assert merged.success
    assert not worktree.exists()


# --- the agent exited 0 without /complete ---------------------------------


def _exit_0(orch: Any, task: Task, session: AgentSession) -> tuple[bool, str | None]:
    return agent_lifecycle._handle_orphan_no_signals(orch, task, task.id, session, "http://server", session.spawn_ts)


def test_a_clean_exit_without_a_change_is_not_done(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", status=TaskStatus.CLAIMED)
    server = _TaskServer(task)
    session = _session("T-1")

    assert _exit_0(_orch(checkout, session, worktree, server), task, session) == (False, "clean_exit_no_changes")

    assert server.posted("/tasks/T-1/complete") == []
    [failure] = server.posted("/tasks/T-1/fail")
    assert NO_CHANGES in failure["reason"]


def test_a_logged_edit_does_not_outweigh_git(
    checkout: Path, worktree: Path, make_task: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``files_modified`` is read from the agent's own log."""
    monkeypatch.setattr(agent_lifecycle, "collect_completion_data", lambda *_: {"files_modified": ["feature.py"]})
    task = make_task(id="T-1", status=TaskStatus.CLAIMED)
    server = _TaskServer(task)
    session = _session("T-1")

    assert _exit_0(_orch(checkout, session, worktree, server), task, session) == (False, "clean_exit_no_changes")
    assert server.posted("/tasks/T-1/complete") == []


def test_a_clean_exit_after_a_commit_is_done(checkout: Path, worktree: Path, make_task: Any) -> None:
    _commit(worktree, "feature.py")
    task = make_task(id="T-1", status=TaskStatus.CLAIMED)
    server = _TaskServer(task)
    session = _session("T-1")

    assert _exit_0(_orch(checkout, session, worktree, server), task, session) == (True, None)
    assert len(server.posted("/tasks/T-1/complete")) == 1


def test_a_clean_exit_of_a_reviewer_is_done(checkout: Path, worktree: Path, make_task: Any) -> None:
    task = make_task(id="T-1", role="reviewer", status=TaskStatus.CLAIMED)
    server = _TaskServer(task)
    session = _session("T-1", role="reviewer")

    assert _exit_0(_orch(checkout, session, worktree, server), task, session) == (True, None)
    assert len(server.posted("/tasks/T-1/complete")) == 1


# --- the reason is visible ------------------------------------------------


def test_the_run_status_shows_why_a_task_failed(make_task: Any) -> None:
    """From the task on the server to both forms of ``bernstein status``."""
    failed = make_task(id="T-1", status=TaskStatus.FAILED)
    failed.result_summary = f"Max retries exceeded: Agent A-1 finished {NO_CHANGES}\nsecond line"
    done = make_task(id="T-2", status=TaskStatus.DONE)
    done.result_summary = "all good"

    rows = _status_task_items([failed, done], time.time())
    terminal = io.StringIO()
    render_status({"tasks": rows}, console=Console(file=terminal, force_terminal=True, width=200))

    assert [row["blocked_reason"] for row in rows] == [failed.result_summary, ""]
    for shown in (render_status_plain({"tasks": rows}), terminal.getvalue()):
        assert NO_CHANGES in shown
        assert "second line" not in shown
        assert "all good" not in shown
