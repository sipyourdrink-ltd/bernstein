"""Tests for the bounded merge-gate repair task (#4463).

A merge-gate failure (lint/tests) in the reap-and-merge path used to just
fail the task -- the exact gate output that explains *why* was thrown away,
leaving a human to re-read logs. These tests pin four behaviours:

* a quality-gate failure seeds exactly one repair task whose goal embeds the
  tail of the real gate output plus fix instructions, and preserves the
  failing worktree so the repair resumes on the same branch.
* a task that already carries a repair attempt does not get a second one
  (single-attempt semantics) -- the caller's existing reopen/fail path runs
  unchanged.
* a passing quality gate schedules nothing (pass-through).
* the switch -- config field or the ``BERNSTEIN_GATE_REPAIR`` env override --
  disables scheduling even on a first failure.

Plus a check that ``_reap_and_cleanup_session`` skips ``cleanup_worktree``
when a repair was scheduled, mirroring the existing merge-failure-preserves-
worktree behaviour from issue #2792.

The repair is also the only thing that continues the failed task: it is linked
to it like a retry, so the retry pass does not start a second agent on the same
work, its success releases the tasks waiting for the original, and periodic
cleanup leaves its worktree alone until an agent takes it over.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from starlette.testclient import TestClient

from bernstein.core.defaults import ORCHESTRATOR
from bernstein.core.orchestration.orchestrator import TickResult
from bernstein.core.quality.quality_gates import QualityGateCheckResult, QualityGatesResult
from bernstein.core.server.server_app import create_app
from bernstein.core.tasks import task_lifecycle
from bernstein.core.tasks.models import AgentSession, CompletionSignal, Task, TaskStatus
from bernstein.core.tasks.task_lifecycle import (
    _build_gate_repair_goal,
    _gate_repair_enabled,
    _maybe_schedule_gate_repair,
    _reap_and_cleanup_session,
    maybe_retry_task,
    note_queued_retries,
)


class _FakeResponse:
    def __init__(self, body: dict[str, Any] | None = None) -> None:
        self._body = body or {}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._body


class _FakeClient:
    """Records POSTs; POST .../tasks returns a fresh incrementing id."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self._next_id = 1

    def post(self, url: str, json: dict[str, Any] | None = None, **_kwargs: Any) -> _FakeResponse:
        body = json or {}
        self.posts.append((url, body))
        if url.endswith("/tasks"):
            new_id = f"repair-{self._next_id}"
            self._next_id += 1
            return _FakeResponse({"id": new_id, **body})
        return _FakeResponse({})


def _make_task(task_id: str = "task123") -> Task:
    return Task(
        id=task_id,
        title="Implement hello subcommand",
        description="Add a hello subcommand to cli.py",
        role="backend",
        status=TaskStatus.DONE,
    )


def _make_orch(client: _FakeClient, *, gate_repair_enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        _config=SimpleNamespace(server_url="http://127.0.0.1:8052", gate_repair_enabled=gate_repair_enabled),
        _client=client,
        _preserved_worktrees={},
    )


def _failing_qg_result(task_id: str = "task123") -> QualityGatesResult:
    long_output = "\n".join(f"line {n}: ruff violation" for n in range(1, 61))
    return QualityGatesResult(
        task_id=task_id,
        passed=False,
        gate_results=[
            QualityGateCheckResult(gate="lint", passed=False, blocked=True, detail=long_output, status="fail"),
            QualityGateCheckResult(gate="tests", passed=True, blocked=False, detail="ok", status="pass"),
        ],
    )


def _passing_qg_result(task_id: str = "task123") -> QualityGatesResult:
    return QualityGatesResult(
        task_id=task_id,
        passed=True,
        gate_results=[QualityGateCheckResult(gate="lint", passed=True, blocked=False, detail="", status="pass")],
    )


# ---------------------------------------------------------------------------
# _build_gate_repair_goal
# ---------------------------------------------------------------------------


def test_goal_embeds_gate_output_tail_and_fix_instructions() -> None:
    goal = _build_gate_repair_goal(_failing_qg_result())

    assert "line 60: ruff violation" in goal
    assert "line 10: ruff violation" not in goal  # older than the ~40-line tail
    assert "do not rewrite the feature" in goal.lower()
    assert "smallest possible diffs" in goal.lower() or "small" in goal.lower()


# ---------------------------------------------------------------------------
# _gate_repair_enabled
# ---------------------------------------------------------------------------


def test_switch_defaults_to_config_value() -> None:
    orch_on = SimpleNamespace(_config=SimpleNamespace(gate_repair_enabled=True))
    orch_off = SimpleNamespace(_config=SimpleNamespace(gate_repair_enabled=False))
    assert _gate_repair_enabled(orch_on) is True
    assert _gate_repair_enabled(orch_off) is False


def test_switch_missing_config_field_defaults_true() -> None:
    orch = SimpleNamespace(_config=SimpleNamespace())
    assert _gate_repair_enabled(orch) is True


def test_env_override_wins_over_config(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = SimpleNamespace(_config=SimpleNamespace(gate_repair_enabled=True))
    monkeypatch.setenv("BERNSTEIN_GATE_REPAIR", "false")
    assert _gate_repair_enabled(orch) is False

    monkeypatch.setenv("BERNSTEIN_GATE_REPAIR", "0")
    assert _gate_repair_enabled(orch) is False

    orch_off = SimpleNamespace(_config=SimpleNamespace(gate_repair_enabled=False))
    monkeypatch.setenv("BERNSTEIN_GATE_REPAIR", "true")
    assert _gate_repair_enabled(orch_off) is True


# ---------------------------------------------------------------------------
# _maybe_schedule_gate_repair -- schedule-on-fail
# ---------------------------------------------------------------------------


def test_gate_failure_schedules_one_repair_task_with_output_tail() -> None:
    """First quality-gate failure seeds one repair task; its goal embeds the gate output tail."""
    client = _FakeClient()
    orch = _make_orch(client)
    task = _make_task()
    worktree = Path("/tmp/worktrees/agent-abc")

    new_id = _maybe_schedule_gate_repair(orch, task, _failing_qg_result(), worktree)

    assert new_id == "repair-1"
    assert len(client.posts) == 1
    url, body = client.posts[0]
    assert url.endswith("/tasks")
    assert "line 60: ruff violation" in body["description"]
    assert "line 10: ruff violation" not in body["description"]
    assert "do not rewrite the feature" in body["description"].lower()
    assert body["role"] == "backend"
    assert body["metadata"]["gate_repair_attempted"] is True
    assert body["metadata"]["gate_repair_of"] == "task123"
    assert orch._preserved_worktrees["repair-1"] == worktree


# ---------------------------------------------------------------------------
# _maybe_schedule_gate_repair -- no-loop (single-attempt semantics)
# ---------------------------------------------------------------------------


def test_already_attempted_task_does_not_schedule_a_second_repair() -> None:
    """A task whose own metadata already carries a repair attempt gets no second one."""
    client = _FakeClient()
    orch = _make_orch(client)
    task = _make_task()
    task.metadata["gate_repair_attempted"] = True

    new_id = _maybe_schedule_gate_repair(orch, task, _failing_qg_result(), Path("/tmp/wt"))

    assert new_id is None
    assert client.posts == []
    assert orch._preserved_worktrees == {}


# ---------------------------------------------------------------------------
# _maybe_schedule_gate_repair -- pass-through-on-success
# ---------------------------------------------------------------------------


def test_passing_gate_schedules_nothing() -> None:
    client = _FakeClient()
    orch = _make_orch(client)
    task = _make_task()

    new_id = _maybe_schedule_gate_repair(orch, task, _passing_qg_result(), Path("/tmp/wt"))

    assert new_id is None
    assert client.posts == []


# ---------------------------------------------------------------------------
# _maybe_schedule_gate_repair -- switch-off
# ---------------------------------------------------------------------------


def test_switch_off_via_config_skips_scheduling() -> None:
    client = _FakeClient()
    orch = _make_orch(client, gate_repair_enabled=False)
    task = _make_task()

    new_id = _maybe_schedule_gate_repair(orch, task, _failing_qg_result(), Path("/tmp/wt"))

    assert new_id is None
    assert client.posts == []


def test_switch_off_via_env_overrides_config_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_GATE_REPAIR", "false")
    client = _FakeClient()
    orch = _make_orch(client, gate_repair_enabled=True)
    task = _make_task()

    new_id = _maybe_schedule_gate_repair(orch, task, _failing_qg_result(), Path("/tmp/wt"))

    assert new_id is None
    assert client.posts == []


def test_no_worktree_skips_scheduling() -> None:
    """No worktree to resume -> nothing to repair on the same branch, so no-op."""
    client = _FakeClient()
    orch = _make_orch(client)
    task = _make_task()

    new_id = _maybe_schedule_gate_repair(orch, task, _failing_qg_result(), None)

    assert new_id is None
    assert client.posts == []


# ---------------------------------------------------------------------------
# _reap_and_cleanup_session -- preserves the worktree when a repair is scheduled
# ---------------------------------------------------------------------------


class _FakeSpawner:
    def __init__(self) -> None:
        self.cleanup_called = False

    def reap_completed_agent(
        self,
        session: AgentSession,
        *,
        skip_merge: bool = False,
        defer_cleanup: bool = False,
    ) -> None:
        return None

    def get_worktree_path(self, _session_id: str) -> Path | None:
        return None

    def cleanup_worktree(self, _session_id: str) -> None:
        self.cleanup_called = True


def _make_reap_orch(spawner: _FakeSpawner, tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        _spawner=spawner,
        _workdir=tmp_path,
        _config=SimpleNamespace(ab_test=False),
        _post_bulletin=lambda *_args, **_kwargs: None,
    )


def _make_session() -> AgentSession:
    return AgentSession(id="writer-8f6311cf", role="backend", pid=4242, task_ids=["task123"], status="working")


def test_reap_preserves_worktree_when_gate_repair_scheduled(tmp_path: Path) -> None:
    spawner = _FakeSpawner()
    orch = _make_reap_orch(spawner, tmp_path)

    _reap_and_cleanup_session(
        orch,
        _make_task(),
        _make_session(),
        None,
        False,  # janitor_passed - the quality gate blocked this completion
        True,  # skip_merge - approval gate already skipped merge on the failure
        None,
        0,
        preserve_worktree=True,
    )

    assert spawner.cleanup_called is False


def test_reap_cleans_worktree_when_no_repair_scheduled(tmp_path: Path) -> None:
    """Default behaviour (no repair scheduled) is unchanged: cleanup still runs."""
    spawner = _FakeSpawner()
    orch = _make_reap_orch(spawner, tmp_path)

    _reap_and_cleanup_session(
        orch,
        _make_task(),
        _make_session(),
        None,
        False,
        True,
        None,
        0,
    )

    assert spawner.cleanup_called is True


# ---------------------------------------------------------------------------
# The repair continues the failed task; nothing else runs beside it
# ---------------------------------------------------------------------------


def test_repair_carries_what_a_retry_of_the_task_carries() -> None:
    client = _FakeClient()
    task = _make_task()
    task.retry_count = 1
    task.max_retries = 2
    task.depends_on = ["plan-1"]
    task.completion_signals = [CompletionSignal(type="path_exists", value="cli.py")]
    task.metadata.update({"original_task_id": "root-1", "retry_of": "root-1", "swarm_plan_id": "swarm-9"})

    _maybe_schedule_gate_repair(_make_orch(client), task, _failing_qg_result(), Path("/tmp/wt"))

    body = client.posts[0][1]
    assert body["title"] == task.title, "quarantine and duplicate checks compare titles"
    assert body["description"].startswith(task.description)
    assert body["retry_count"] == 2
    assert body["max_retries"] == 2
    assert body["depends_on"] == ["plan-1"]
    assert body["completion_signals"] == [{"type": "path_exists", "value": "cli.py"}]
    assert body["metadata"]["retry_of"] == "task123"
    assert body["metadata"]["original_task_id"] == "root-1"
    assert body["metadata"]["swarm_plan_id"] == "swarm-9"


class _Board:
    """A real task server holding one task whose merge gate has just failed."""

    url = "http://127.0.0.1:8052"

    def __init__(self, tmp_path: Path) -> None:
        app = create_app(jsonl_path=tmp_path / ".sdd" / "runtime" / "tasks.jsonl", auth_token="test-token")
        self.client = TestClient(
            app,
            base_url=self.url,
            client=("127.0.0.1", 5000),
            headers={"Authorization": "Bearer test-token"},
        )
        self.quarantine = MagicMock()
        self.quarantine.is_quarantined.return_value = False

        self.original = self._post("/tasks", title="Implement X", description="Add X to the CLI", role="backend")["id"]
        self.dependent = self._post(
            "/tasks", title="Document X", description="d", role="docs", depends_on=[self.original]
        )["id"]
        self.finish(self.original)
        orch = SimpleNamespace(
            _config=SimpleNamespace(server_url=self.url, gate_repair_enabled=True),
            _client=self.client,
            _preserved_worktrees={},
        )
        repair = _maybe_schedule_gate_repair(orch, self.task(self.original), _failing_qg_result(), tmp_path)
        assert repair is not None
        self.repair = repair
        self.fail(self.original)

    def _post(self, path: str, **body: Any) -> dict[str, Any]:
        response = self.client.post(path, json=body)
        response.raise_for_status()
        return response.json()

    def tasks(self) -> list[Task]:
        return [Task.from_dict(raw) for raw in self.client.get("/tasks").json()]

    def task(self, task_id: str) -> Task:
        return next(task for task in self.tasks() if task.id == task_id)

    def finish(self, task_id: str) -> None:
        self._post(f"/tasks/{task_id}/claim")
        self._post(f"/tasks/{task_id}/complete", result_summary="done")

    def fail(self, task_id: str) -> None:
        self._post(f"/tasks/{task_id}/fail", reason="gate failed")

    def retry_pass(self) -> list[str]:
        """One retry pass of an orchestrator that has just started; returns the retried ids."""
        retried: set[str] = set()
        note_queued_retries(self.tasks(), retried)
        return [
            task.id
            for task in self.tasks()
            if task.status is TaskStatus.FAILED
            and maybe_retry_task(
                task,
                retried_task_ids=retried,
                max_task_retries=3,
                client=self.client,
                server_url=self.url,
                quarantine=self.quarantine,
            )
        ]


def test_failed_task_is_not_retried_beside_its_repair(tmp_path: Path) -> None:
    board = _Board(tmp_path)

    assert board.retry_pass() == []
    assert [t.id for t in board.tasks() if t.role == "backend" and t.status is TaskStatus.OPEN] == [board.repair]


def test_repair_success_releases_the_tasks_waiting_for_the_original(tmp_path: Path) -> None:
    board = _Board(tmp_path)
    board.finish(board.repair)

    assert board.client.post(f"/tasks/{board.dependent}/claim", json={}).status_code == 200


def test_failed_repair_spends_the_original_retry_budget(tmp_path: Path) -> None:
    """A later attempt starts on a fresh branch, so it needs the whole task, not only the gate output."""
    board = _Board(tmp_path)
    board.fail(board.repair)

    assert board.retry_pass() == [board.repair]
    last = next(t for t in board.tasks() if t.metadata.get("retry_of") == board.repair)
    assert last.retry_count == 2
    assert last.description.startswith("Add X to the CLI")
    assert last.metadata["original_task_id"] == board.original, "tasks waiting for the original follow this link"

    board.fail(last.id)

    assert board.retry_pass() == []
    assert board.quarantine.record_failure.call_args.args[0] == "Implement X"


def test_periodic_cleanup_keeps_the_worktree_a_repair_is_waiting_for(tmp_path: Path) -> None:
    from tests.unit.test_orchestrator import _build_orchestrator, _mock_transport

    orch = _build_orchestrator(tmp_path, _mock_transport({"GET /tasks": httpx.Response(200, json=[])}))
    orch._preserved_worktrees["repair-1"] = tmp_path / ".sdd" / "worktrees" / "backend-dead"
    prune = MagicMock(return_value=0)
    orch._spawner.prune_orphan_worktrees = prune  # type: ignore[method-assign]
    orch._check_server_health = lambda: True  # type: ignore[method-assign]
    orch._tick_count = ORCHESTRATOR.slow_tick_phase - 1

    orch.tick()

    assert "backend-dead" in prune.call_args.args[0]


def test_periodic_cleanup_takes_the_worktree_of_a_crashed_task_that_was_retried(tmp_path: Path) -> None:
    """The retry has a new id, so no agent will resume the worktree kept for the crashed task."""
    from tests.unit.test_orchestrator import _build_orchestrator, _mock_transport

    crashed = Task(id="T-1", title="Implement X", description="d", role="backend", status=TaskStatus.FAILED)
    repair = Task(id="repair-1", title="Implement Y", description="d", role="backend", status=TaskStatus.OPEN)
    orch = _build_orchestrator(tmp_path, _mock_transport({}))
    orch._preserved_worktrees = {crashed.id: tmp_path / "backend-crashed", repair.id: tmp_path / "backend-gate"}

    assert orch._worktree_holders({"failed": [crashed], "open": [repair]}) == {"backend-gate"}


def test_task_resuming_a_worktree_is_not_split_into_subtasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second retry is normally split; a repair already has the work on its branch."""
    from tests.unit.test_orchestrator import _build_orchestrator, _mock_transport, _task_as_dict

    repair = Task(id="repair-1", title="Implement X", description="d", role="backend", retry_count=2)
    transport = _mock_transport({"POST /tasks/repair-1/claim": httpx.Response(200, json=_task_as_dict(repair))})
    orch = _build_orchestrator(tmp_path, transport)
    orch._config.auto_decompose = orch._config.force_parallel = True
    orch._preserved_worktrees[repair.id] = tmp_path
    resume = MagicMock(return_value=AgentSession(id="backend-resume-1", role="backend", task_ids=[repair.id]))
    orch._spawner.spawn_for_resume = resume  # type: ignore[method-assign]
    split = MagicMock()
    monkeypatch.setattr(task_lifecycle, "auto_decompose_task", split)

    task_lifecycle.claim_and_spawn_batches(orch, [[repair]], 0, set(), set(), TickResult())

    split.assert_not_called()
    resume.assert_called_once()


# ---------------------------------------------------------------------------
# An unanswered intent check is nothing an agent can repair
# ---------------------------------------------------------------------------


def _intent_outage() -> QualityGateCheckResult:
    return QualityGateCheckResult(
        gate="intent_verification",
        passed=False,
        blocked=True,
        detail="Intent verdict: inconclusive - Verifier call failed: down",
        status="inconclusive",
    )


def test_intent_outage_alone_schedules_no_repair() -> None:
    client = _FakeClient()
    qg_result = QualityGatesResult(task_id="task123", passed=False, gate_results=[_intent_outage()])

    assert _maybe_schedule_gate_repair(_make_orch(client), _make_task(), qg_result, Path("/tmp/wt")) is None
    assert client.posts == []


def test_intent_outage_does_not_hide_a_real_gate_failure() -> None:
    client = _FakeClient()
    qg_result = _failing_qg_result()
    qg_result.gate_results.append(_intent_outage())

    assert _maybe_schedule_gate_repair(_make_orch(client), _make_task(), qg_result, Path("/tmp/wt")) == "repair-1"


def test_intent_mismatch_still_schedules_a_repair() -> None:
    client = _FakeClient()
    mismatch = QualityGateCheckResult(
        gate="intent_verification", passed=False, blocked=True, detail="Intent verdict: no - Wrong file", status="fail"
    )
    qg_result = QualityGatesResult(task_id="task123", passed=False, gate_results=[mismatch])

    assert _maybe_schedule_gate_repair(_make_orch(client), _make_task(), qg_result, Path("/tmp/wt")) == "repair-1"
