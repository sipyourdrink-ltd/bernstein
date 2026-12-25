"""Focused tests for task lifecycle claim, completion, and ticket movement."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import collections
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
from bernstein.core.ab_test_results import ABTestStore
from bernstein.core.convergence_guard import ConvergenceGuard
from bernstein.core.models import (
    AgentHeartbeat,
    AgentSession,
    CompletionSignal,
    Complexity,
    ConvergenceGuardConfig,
    ModelConfig,
    Scope,
    TaskStatus,
)
from bernstein.core.orchestrator import TickResult
from bernstein.core.task_lifecycle import (
    _enqueue_dlq_if_workdir,
    _enqueue_paired_test_task,
    _has_llm_judge_signal,
    _move_backlog_ticket,
    _record_ab_test_outcome,
    _record_bandit_outcome,
    _verify_against_merge_preview,
    _verify_via_janitor,
    claim_and_spawn_batches,
    prepare_speculative_warm_pool,
    process_completed_tasks,
    should_auto_decompose,
)
from bernstein.core.warm_pool import WarmPool, WarmPoolConfig

from bernstein.core.agents.agent_signals import AgentSignalManager
from bernstein.core.knowledge.task_graph import TaskGraph


def _never_quarantined(title: str) -> bool:
    """Return False for all task titles in claim-path tests."""
    del title
    return False


def _no_quarantine_entry(title: str) -> None:
    """Return no quarantine metadata for claim-path tests."""
    del title
    return None


def _claim_orch(tmp_path: Path) -> Any:
    """Build a small orchestrator stub for claim_and_spawn_batches tests."""
    client = MagicMock()
    client.post.return_value = SimpleNamespace(status_code=200)
    spawner = MagicMock()
    spawner._adapter = None
    return SimpleNamespace(
        _config=SimpleNamespace(
            server_url="http://server",
            max_agents=2,
            force_parallel=False,
            max_agent_runtime_s=900,
            ab_test=False,
        ),
        _client=client,
        _spawner=spawner,
        _agents={},
        _file_ownership={},
        _spawn_failures={},
        _quarantine=SimpleNamespace(
            is_quarantined=_never_quarantined,
            get_entry=_no_quarantine_entry,
        ),
        _decomposed_task_ids=set(),
        _idle_shutdown_ts=set(),
        _workdir=tmp_path,
        _response_cache=None,
        _batch_api=None,
        _batch_sessions={},
        _fast_path_stats={},
        _preserved_worktrees={},
        _task_to_session={},
        _SPAWN_BACKOFF_BASE_S=5,
        _SPAWN_BACKOFF_MAX_S=60,
        _MAX_SPAWN_FAILURES=3,
        _lock_manager=None,
        is_shutting_down=lambda: False,
    )


def _collector_for(task_id: str, agent_id: str) -> MagicMock:
    """Build a metrics collector stub with deterministic task metrics."""
    collector = MagicMock()
    collector.task_metrics = {
        task_id: SimpleNamespace(
            cost_usd=2.5,
            tokens_prompt=12,
            tokens_completion=8,
            start_time=10.0,
            end_time=15.0,
        )
    }
    collector.agent_metrics = {agent_id: SimpleNamespace(tasks_completed=1)}
    return collector


def _process_orch(tmp_path: Path, session: AgentSession) -> Any:
    """Build a small orchestrator stub for process_completed_tasks tests."""

    def _find_session_for_task(task_id: str) -> AgentSession | None:
        return session if task_id in session.task_ids else None

    return SimpleNamespace(
        _processed_done_tasks=collections.OrderedDict(),
        _executor=MagicMock(),
        _find_session_for_task=_find_session_for_task,
        _agents={session.id: session},
        _spawner=MagicMock(),
        _record_provider_health=MagicMock(),
        _approval_gate=None,
        _post_bulletin=MagicMock(),
        _notify=MagicMock(),
        _cost_tracker=MagicMock(),
        _evolution=None,
        _response_cache=MagicMock(),
        _client=MagicMock(),
        _config=SimpleNamespace(
            server_url="http://server",
            cross_model_verify=None,
            pr_labels=[],
            budget_usd=0.0,
        ),
        _workdir=tmp_path,
        _quality_gate_config=None,
        _wal_writer=None,
        _bandit_router=None,
    )


def _session_for(task_id: str, *, exit_code: int | None = 0) -> AgentSession:
    """Create a deterministic agent session for lifecycle tests."""
    return AgentSession(
        id="A-1",
        role="backend",
        task_ids=[task_id],
        status="working",
        exit_code=exit_code,
        provider="codex",
        model_config=ModelConfig("sonnet", "high"),
    )


def test_should_auto_decompose_after_second_retry_even_when_scope_is_medium(make_task: Any) -> None:
    """should_auto_decompose forces decomposition for tasks that failed twice already."""
    task = make_task(
        id="T-retry",
        title="[RETRY 2] Stabilize planner",
        scope=Scope.MEDIUM,
    )

    assert should_auto_decompose(task, set()) is False
    assert should_auto_decompose(task, set(), force_parallel=True) is True


def test_claim_and_spawn_batches_respects_max_agent_cap(tmp_path: Path, make_task: Any) -> None:
    """claim_and_spawn_batches does nothing when the orchestrator is already at capacity."""
    orch = _claim_orch(tmp_path)
    task = make_task(id="T-cap", role="backend")
    result = TickResult()

    claim_and_spawn_batches(
        orch, [[task]], alive_count=orch._config.max_agents, assigned_task_ids=set(), done_ids=set(), result=result
    )

    orch._client.post.assert_not_called()
    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.spawned == []


def test_claim_and_spawn_batches_skips_locked_files_owned_by_live_agent(tmp_path: Path, make_task: Any) -> None:
    """claim_and_spawn_batches skips a batch when one of its files is owned by a live agent."""
    orch = _claim_orch(tmp_path)
    task = make_task(id="T-lock", owned_files=["src/auth.py"])
    orch._file_ownership["src/auth.py"] = "A-owner"
    orch._agents["A-owner"] = AgentSession(
        id="A-owner",
        role="backend",
        task_ids=["T-other"],
        status="working",
        model_config=ModelConfig("sonnet", "high"),
    )
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    orch._client.post.assert_not_called()
    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.errors == []


def test_claim_and_spawn_batches_aborts_on_claim_transport_error(tmp_path: Path, make_task: Any) -> None:
    """claim_and_spawn_batches records a claim error and never spawns when the server is unreachable."""
    orch = _claim_orch(tmp_path)
    task = make_task(id="T-net")
    orch._client.post.side_effect = httpx.TransportError("server down")
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.errors == ["claim:T-net: server down"]


def test_spawn_backoff_keyed_on_lineage_not_ephemeral_retry_id(tmp_path: Path, make_task: Any) -> None:
    """A retry inherits its lineage's spawn backoff instead of resetting it.

    Regression for #2806: the spawn-failure backoff was keyed on the current
    attempt's task ids, so every retry (a fresh id) started fail_count back at
    0 and the ``_MAX_SPAWN_FAILURES`` ceiling never accumulated against a
    repeating spawn failure. Keying on the lineage
    (``metadata["original_task_id"]``) makes a retry respect the backoff the
    original lineage already accrued.
    """
    import time as _time

    orch = _claim_orch(tmp_path)

    # The lineage root "T-orig" already failed to spawn twice and its most
    # recent failure is fresh, so the lineage is in active backoff.
    lineage_key = frozenset(["T-orig"])
    orch._spawn_failures[lineage_key] = (2, _time.time())

    # A retry of that lineage arrives with a brand-new task id but carries the
    # same original_task_id in its metadata.
    retry = make_task(id="T-retry-1", role="backend")
    retry.metadata = {"original_task_id": "T-orig"}
    result = TickResult()

    claim_and_spawn_batches(orch, [[retry]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    # The retry is skipped by the inherited backoff: no claim, no spawn. Before
    # the fix the id-keyed backoff missed the lineage entry and the retry was
    # claimed/spawned immediately.
    orch._client.post.assert_not_called()
    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.spawned == []


def test_claim_and_spawn_batches_auto_decomposes_large_task_before_claim(tmp_path: Path, make_task: Any) -> None:
    """claim_and_spawn_batches creates a planner task instead of claiming a decomposable large task."""
    orch = _claim_orch(tmp_path)
    orch._config.auto_decompose = True
    task = make_task(id="T-large", scope=Scope.LARGE)
    result = TickResult()

    with (
        patch("bernstein.core.tasks.task_lifecycle.should_auto_decompose", return_value=True),
        patch("bernstein.core.tasks.task_lifecycle.auto_decompose_task") as mock_decompose,
    ):
        claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    mock_decompose.assert_called_once()
    orch._client.post.assert_not_called()
    orch._spawner.spawn_for_tasks.assert_not_called()


def test_claim_and_spawn_batches_submits_provider_batch_without_spawning(tmp_path: Path, make_task: Any) -> None:
    """Eligible provider-batch work is submitted and skips the local spawn path.

    The capability-gated route_batch decision (#2354) only reaches the batch
    surface on a batch-capable adapter, so the orchestrator resolves ``claude``
    (a declared batch adapter).
    """
    orch = _claim_orch(tmp_path)
    orch._spawner.default_adapter_name = "claude"
    task = make_task(id="T-batch", title="Update docs", description="Refresh the API docs.")
    task.batch_eligible = True
    orch._batch_api = MagicMock()
    orch._batch_api.try_submit.return_value = SimpleNamespace(
        handled=True,
        submitted=True,
        session_id="batch-T-batch",
    )
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    orch._batch_api.try_submit.assert_called_once()
    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.spawned == ["batch-T-batch"]


class _FakeBatchSurface:
    """A faithful mock batch-capable adapter surface (#2354).

    Mirrors the ``ProviderBatchManager.try_submit`` contract: it records the
    task ids it was asked to dispatch and reports them as handled + submitted,
    so a test can prove which tasks the live path actually routed to the batch
    endpoint versus which bypassed it to interactive dispatch.
    """

    def __init__(self) -> None:
        self.submitted_task_ids: list[str] = []

    def try_submit(self, orch: Any, task: Any) -> SimpleNamespace:
        self.submitted_task_ids.append(task.id)
        return SimpleNamespace(handled=True, submitted=True, session_id=f"batch-{task.id}")

    def poll(self, orch: Any) -> None:  # pragma: no cover - parity with the real surface
        del orch


def test_live_path_routes_batch_eligible_task_through_batch_surface(tmp_path: Path, make_task: Any) -> None:
    """A batch-eligible task on a batch-capable adapter routes to the batch surface (AC3)."""
    orch = _claim_orch(tmp_path)
    orch._spawner.default_adapter_name = "claude"  # declared batch-capable
    surface = _FakeBatchSurface()
    orch._batch_api = surface
    task = make_task(id="T-eligible", title="Update docs", description="Refresh the docs.")
    task.batch_eligible = True
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert surface.submitted_task_ids == ["T-eligible"]
    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.spawned == ["batch-T-eligible"]


def test_live_path_non_eligible_task_bypasses_batch_surface(tmp_path: Path, make_task: Any) -> None:
    """A non-eligible task never routes to batch, even on a batch-capable adapter (AC3)."""
    orch = _claim_orch(tmp_path)
    orch._spawner.default_adapter_name = "claude"  # capable, but the task is not eligible
    surface = _FakeBatchSurface()
    orch._batch_api = surface
    task = make_task(id="T-realtime", title="Design the API", description="Interactive work.")
    task.batch_eligible = False  # explicit realtime -> never a batch candidate
    session = AgentSession(
        id="A-realtime", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high")
    )
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert surface.submitted_task_ids == []  # batch surface was bypassed
    orch._spawner.spawn_for_tasks.assert_called_once()


def test_live_path_eligible_on_incapable_adapter_is_refused_not_faked(tmp_path: Path, make_task: Any) -> None:
    """A batch-eligible task on an adapter with no batch surface runs interactively (AC3)."""
    orch = _claim_orch(tmp_path)
    orch._spawner.default_adapter_name = "mock"  # not a batch-capable adapter
    surface = _FakeBatchSurface()
    orch._batch_api = surface
    task = make_task(id="T-refused", title="Update docs", description="Refresh the docs.")
    task.batch_eligible = True
    session = AgentSession(
        id="A-refused", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high")
    )
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert surface.submitted_task_ids == []  # refused, not faked onto a missing surface
    orch._spawner.spawn_for_tasks.assert_called_once()


def test_claim_and_spawn_batches_sets_small_timeout_bucket(tmp_path: Path, make_task: Any) -> None:
    """Small-scope work gets the fixed 15-minute timeout bucket."""
    orch = _claim_orch(tmp_path)
    task = make_task(id="T-small", scope=Scope.SMALL)
    task.estimated_minutes = 5
    session = AgentSession(id="A-small", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high"))
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert session.timeout_s == 15 * 60


def test_claim_and_spawn_batches_sets_medium_timeout_bucket(tmp_path: Path, make_task: Any) -> None:
    """Medium-scope work gets the fixed 30-minute timeout bucket."""
    orch = _claim_orch(tmp_path)
    task = make_task(id="T-medium", scope=Scope.MEDIUM)
    task.estimated_minutes = 10
    session = AgentSession(
        id="A-medium",
        role="backend",
        task_ids=[task.id],
        model_config=ModelConfig("sonnet", "high"),
    )
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert session.timeout_s == 30 * 60


def test_claim_and_spawn_batches_sets_large_timeout_bucket(tmp_path: Path, make_task: Any) -> None:
    """Large-scope work gets the fixed 60-minute timeout bucket."""
    orch = _claim_orch(tmp_path)
    task = make_task(id="T-large-timeout", scope=Scope.LARGE)
    task.estimated_minutes = 20
    session = AgentSession(id="A-large", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high"))
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    with patch("bernstein.core.tasks.task_lifecycle.should_auto_decompose", return_value=False):
        claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert session.timeout_s == 60 * 60


def test_claim_and_spawn_batches_sets_xl_timeout_bucket_for_high_risk_batch(tmp_path: Path, make_task: Any) -> None:
    """Large/high or architect/security/manager work gets the fixed 120-minute timeout bucket."""
    orch = _claim_orch(tmp_path)
    task = make_task(
        id="T-xl",
        role="backend",
        scope=Scope.LARGE,
    )
    task.complexity = Complexity.HIGH
    task.estimated_minutes = 45
    session = AgentSession(id="A-xl", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high"))
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    with patch("bernstein.core.tasks.task_lifecycle.should_auto_decompose", return_value=False):
        claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert session.timeout_s == 120 * 60


def test_claim_and_spawn_batches_blocked_by_high_error_rate(tmp_path: Path, make_task: Any) -> None:
    """claim_and_spawn_batches skips the spawn wave when the error rate is high.

    ``alive_count`` is 1, not 0: the rate gates are backpressure, and at zero
    active agents the guard deliberately stops gating (see
    ``test_convergence_guard_idle_floor``). One is also below ``max_agents``,
    so the guard is the only gate that can block this wave.
    """
    orch = _claim_orch(tmp_path)
    # Wire a convergence guard with a low error-rate threshold
    cg = ConvergenceGuard(ConvergenceGuardConfig(max_error_rate=0.3))
    # Record failures to push error rate above the threshold
    import time

    now = time.time()
    for _ in range(8):
        cg.record_failure(now=now)
    for _ in range(2):
        cg.record_success(now=now)
    # error rate is 0.8 > 0.3 threshold
    orch._convergence_guard = cg

    task = make_task(id="T-blocked", role="backend")
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=1, assigned_task_ids=set(), done_ids=set(), result=result)

    # Spawn must not happen - convergence guard blocked it
    orch._client.post.assert_not_called()
    orch._spawner.spawn_for_tasks.assert_not_called()
    assert result.spawned == []


def test_claim_and_spawn_batches_allowed_when_converged(tmp_path: Path, make_task: Any) -> None:
    """claim_and_spawn_batches proceeds normally when convergence guard passes."""
    orch = _claim_orch(tmp_path)
    # Wire a convergence guard with all-success history
    cg = ConvergenceGuard()
    import time

    now = time.time()
    for _ in range(5):
        cg.record_success(now=now)
    orch._convergence_guard = cg
    orch._merge_queue = []

    task = make_task(id="T-ok", role="backend")
    session = AgentSession(id="A-ok", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high"))
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    # Task was claimed and spawned
    orch._client.post.assert_called()
    assert result.spawned == [session.id]


def test_claim_and_spawn_batches_applies_bandit_route_before_spawn(tmp_path: Path, make_task: Any) -> None:
    """Bandit mode writes the selected model/effort onto the task before spawning."""
    orch = _claim_orch(tmp_path)
    orch._bandit_routing_mode = "bandit"
    orch._bandit_router = MagicMock()
    orch._bandit_router.select.return_value = SimpleNamespace(
        model="sonnet",
        effort="high",
        reason="bandit: LinUCB selected 'sonnet'",
    )
    task = make_task(id="T-bandit", role="backend", complexity=Complexity.HIGH)
    session = AgentSession(
        id="A-bandit", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high")
    )
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    orch._bandit_router.select.assert_called_once_with(task)
    orch._spawner.spawn_for_tasks.assert_called_once()
    assert task.model == "sonnet"
    assert task.effort == "high"
    assert result.spawned == [session.id]


def test_claim_and_spawn_batches_records_bandit_shadow_without_overriding(tmp_path: Path, make_task: Any) -> None:
    """Shadow mode records what the bandit would pick while preserving live static routing."""
    orch = _claim_orch(tmp_path)
    orch._bandit_routing_mode = "bandit-shadow"
    orch._bandit_router = MagicMock()
    decision = SimpleNamespace(
        model="haiku",
        effort="low",
        reason="bandit: LinUCB selected 'haiku'",
    )
    orch._bandit_router.select.return_value = decision
    task = make_task(id="T-shadow", role="backend", complexity=Complexity.HIGH)
    session = AgentSession(
        id="A-shadow", role="backend", task_ids=[task.id], model_config=ModelConfig("sonnet", "high")
    )
    orch._spawner.spawn_for_tasks.return_value = session
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    orch._bandit_router.select.assert_called_once_with(task)
    orch._bandit_router.record_shadow_decision.assert_called_once_with(
        task=task,
        decision=decision,
        executed_model="sonnet",
        executed_effort="high",
    )
    assert task.model is None
    assert task.effort is None
    assert result.spawned == [session.id]


def test_prepare_speculative_warm_pool_prewarms_near_ready_tasks_without_spawning(
    tmp_path: Path, make_task: Any
) -> None:
    """Near-ready blocked tasks should prepare worktree capacity without claiming or spawning."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    warm_pool = WarmPool(config=WarmPoolConfig(max_slots=1))
    orch = _claim_orch(repo_root)
    orch._spawner._warm_pool = warm_pool
    orch._spawner.spawn_for_tasks = MagicMock()

    blocker = make_task(id="T-blocker", role="backend", status=TaskStatus.OPEN)
    dependent = make_task(id="T-dependent", role="backend", status=TaskStatus.OPEN)
    dependent.depends_on = [blocker.id]
    graph = TaskGraph([blocker, dependent])

    prepare_speculative_warm_pool(orch, graph, [blocker, dependent])

    assert warm_pool.stats()["ready"] == 1
    orch._client.post.assert_not_called()
    orch._spawner.spawn_for_tasks.assert_not_called()


def test_process_completed_tasks_moves_ticket_and_caches_verified_result(tmp_path: Path, make_task: Any) -> None:
    """process_completed_tasks closes the backlog ticket and writes a verified cache entry after a clean reap."""
    worktree = tmp_path / "agent-worktree"
    worktree.mkdir()
    open_dir = tmp_path / ".sdd" / "backlog" / "open"
    open_dir.mkdir(parents=True)
    source_ticket = open_dir / "bug-101.md"
    source_ticket.write_text("# BUG-101\n", encoding="utf-8")

    task = make_task(
        id="T-done",
        title="Close parser regression",
        description="Done.\n<!-- source: bug-101.md -->",
        status=TaskStatus.DONE,
    )
    task.result_summary = "Parser regression closed."
    session = _session_for(task.id, exit_code=0)
    orch = _process_orch(tmp_path, session)
    orch._spawner.get_worktree_path.return_value = worktree
    orch._spawner.reap_completed_agent.return_value = SimpleNamespace(success=True, conflicting_files=[])
    collector = _collector_for(task.id, session.id)

    with (
        patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector),
        patch("bernstein.core.tasks.task_lifecycle._get_git_diff_line_count_in_worktree", return_value=12),
        patch("bernstein.core.tasks.task_lifecycle.append_decision"),
    ):
        result = TickResult()
        process_completed_tasks(orch, [task], result)

    assert (tmp_path / ".sdd" / "backlog" / "closed" / "bug-101.md").exists()
    assert not source_ticket.exists()
    orch._response_cache.store.assert_called_once_with(
        orch._response_cache.task_key.return_value,
        "Parser regression closed.",
        verified=True,
        git_diff_lines=12,
        source_task_id="T-done",
    )
    assert result.verified == ["T-done"]


def test_process_completed_tasks_records_quality_gate_failure_without_closing_ticket(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """process_completed_tasks leaves the ticket open and skips cache writes when quality gates block merge."""
    worktree = tmp_path / "agent-worktree"
    worktree.mkdir()
    open_dir = tmp_path / ".sdd" / "backlog" / "open"
    open_dir.mkdir(parents=True)
    source_ticket = open_dir / "bug-102.md"
    source_ticket.write_text("# BUG-102\n", encoding="utf-8")

    task = make_task(
        id="T-gate",
        title="Harden linter path",
        description="Done.\n<!-- source: bug-102.md -->",
        status=TaskStatus.DONE,
    )
    task.result_summary = "Applied linter hardening."
    session = _session_for(task.id, exit_code=1)
    orch = _process_orch(tmp_path, session)
    orch._quality_gate_config = object()
    orch._spawner.get_worktree_path.return_value = worktree
    orch._spawner.reap_completed_agent.return_value = SimpleNamespace(success=True, conflicting_files=[])
    collector = _collector_for(task.id, session.id)
    gate_result = SimpleNamespace(
        passed=False,
        gate_results=[SimpleNamespace(gate="lint", blocked=True, passed=False)],
    )
    orch._gate_coalescer = MagicMock()
    orch._gate_coalescer.run.return_value = gate_result

    with (
        patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector),
        patch("bernstein.core.tasks.task_lifecycle.append_decision"),
    ):
        result = TickResult()
        process_completed_tasks(orch, [task], result)

    assert source_ticket.exists()
    orch._response_cache.store.assert_not_called()
    assert result.verification_failures == [("T-gate", ["quality_gate:lint"])]
    orch._record_provider_health.assert_called_once_with(session, success=False)


def test_move_backlog_ticket_requires_exact_normalized_title_match(tmp_path: Path, make_task: Any) -> None:
    """_move_backlog_ticket does not close a nearby-but-different ticket title via substring matching."""
    open_dir = tmp_path / ".sdd" / "backlog" / "open"
    open_dir.mkdir(parents=True)
    nearby_ticket = open_dir / "auth-ticket.md"
    nearby_ticket.write_text("# Add authentication flow\n", encoding="utf-8")

    task = make_task(title="Add auth")

    _move_backlog_ticket(tmp_path, task)

    assert nearby_ticket.exists()
    assert not (tmp_path / ".sdd" / "backlog" / "closed" / "auth-ticket.md").exists()


def test_enqueue_paired_test_task_is_idempotent(make_task: Any) -> None:
    """Dedicated test-agent slot should create at most one paired QA task per implementation task."""
    list_resp_1 = MagicMock()
    list_resp_1.raise_for_status.return_value = None
    list_resp_1.json.return_value = []

    list_resp_2 = MagicMock()
    list_resp_2.raise_for_status.return_value = None
    list_resp_2.json.return_value = [{"title": "[TEST:T-impl] Add tests for Implement API endpoint", "description": ""}]

    post_resp = MagicMock()
    post_resp.raise_for_status.return_value = None

    orch = SimpleNamespace(
        _config=SimpleNamespace(
            server_url="http://server",
            test_agent=SimpleNamespace(always_spawn=True, model="sonnet", trigger="on_task_complete"),
        ),
        _client=MagicMock(),
    )
    orch._client.get.side_effect = [list_resp_1, list_resp_2]
    orch._client.post.return_value = post_resp

    completed_task = make_task(
        id="T-impl",
        title="Implement API endpoint",
        description="Ship endpoint behavior.",
        role="backend",
    )

    _enqueue_paired_test_task(orch, completed_task)
    _enqueue_paired_test_task(orch, completed_task)

    assert orch._client.post.call_count == 1
    payload = orch._client.post.call_args.kwargs["json"]
    assert payload["role"] == "qa"
    assert payload["depends_on"] == ["T-impl"]
    assert payload["model"] == "sonnet"


# ---------------------------------------------------------------------------
# llm_judge dispatch (audit-034)
# ---------------------------------------------------------------------------


def test_has_llm_judge_signal_detects_judge_signal(make_task: Any) -> None:
    """_has_llm_judge_signal returns True iff any completion signal is type 'llm_judge'."""
    task_with = make_task(id="T-judge")
    task_with.completion_signals = [
        CompletionSignal(type="path_exists", value="foo.py"),
        CompletionSignal(type="llm_judge", value="Check correctness"),
    ]
    task_without = make_task(id="T-no-judge")
    task_without.completion_signals = [CompletionSignal(type="path_exists", value="foo.py")]
    task_empty = make_task(id="T-empty")

    assert _has_llm_judge_signal(task_with) is True
    assert _has_llm_judge_signal(task_without) is False
    assert _has_llm_judge_signal(task_empty) is False


def test_process_completed_tasks_dispatches_llm_judge_to_run_janitor(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """Tasks carrying llm_judge signals route through run_janitor, not verify_task.

    Regression for audit-034: verify_task returns False for llm_judge signals,
    causing silent verification failure. task_lifecycle must hand those tasks
    off to the async run_janitor pipeline (wrapped via _verify_via_janitor)
    instead.
    """
    open_dir = tmp_path / ".sdd" / "backlog" / "open"
    open_dir.mkdir(parents=True)
    ticket = open_dir / "judge-ticket.md"
    ticket.write_text("# Judge ticket\n", encoding="utf-8")

    judge_task_obj = make_task(
        id="T-judge",
        title="Refactor retrieval pipeline",
        description="Done.\n<!-- source: judge-ticket.md -->",
        status=TaskStatus.DONE,
    )
    judge_task_obj.completion_signals = [
        CompletionSignal(type="llm_judge", value="Preserved correctness of retrieval ranking."),
    ]

    sync_task_obj = make_task(
        id="T-sync",
        title="Add sentinel file",
        description="Done.",
        status=TaskStatus.DONE,
    )
    sync_task_obj.completion_signals = [CompletionSignal(type="path_exists", value="sentinel.txt")]

    session = _session_for(judge_task_obj.id, exit_code=0)
    orch = _process_orch(tmp_path, session)

    # Capture submit() calls and short-circuit verification so the test stays
    # focused on dispatch routing rather than downstream reap/merge.
    submitted: list[tuple[Any, ...]] = []

    def _submit(fn: Any, *args: Any, **kwargs: Any) -> MagicMock:
        submitted.append((fn, args, kwargs))
        fut = MagicMock()
        fut.result.return_value = (True, [])
        return fut

    orch._executor.submit.side_effect = _submit

    with patch("bernstein.core.tasks.task_lifecycle._process_single_completed_task") as mock_process:
        result = TickResult()
        process_completed_tasks(orch, [judge_task_obj, sync_task_obj], result)

    assert mock_process.call_count == 2
    assert len(submitted) == 2

    # A task whose session owns a worktree is verified against the agent
    # branch merged onto the run branch (issue #4367), so the submitted
    # callable is the preview wrapper and the real verifier is its first
    # argument. Unwrap it so this test keeps asserting dispatch routing.
    def _unwrap(fn: Any, args: tuple[Any, ...]) -> tuple[Any, Any]:
        if fn is _verify_against_merge_preview:
            return args[0], args[1]
        return fn, args[0]

    dispatched = {task_obj.id: verifier for verifier, task_obj in (_unwrap(fn, args) for fn, args, _ in submitted)}
    assert dispatched["T-judge"] is _verify_via_janitor
    # Non-judge tasks keep the sync fast path. Since #2990 that seam is
    # ``verify_task_completion``, which dispatches on the task's artifact kind
    # and resolves a code_diff task to ``verify_task`` unchanged.
    from bernstein.core.tasks.artifact_completion import verify_task_completion as _expected_sync_verify

    assert dispatched["T-sync"] is _expected_sync_verify


def test_verify_via_janitor_runs_run_janitor_for_llm_judge(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """_verify_via_janitor wraps the async run_janitor and returns (passed, failures)."""
    task = make_task(id="T-vj")
    task.completion_signals = [CompletionSignal(type="llm_judge", value="Check correctness")]

    captured: dict[str, Any] = {}

    async def _fake_run_janitor(
        tasks: list[Any],
        workdir: Path,
        *,
        server_url: str | None = None,
        judge_model: str | None = None,
        judge_provider: str | None = None,
    ) -> list[Any]:
        captured["tasks"] = tasks
        captured["workdir"] = workdir
        captured["server_url"] = server_url
        captured["judge_model"] = judge_model
        captured["judge_provider"] = judge_provider
        return [
            SimpleNamespace(
                task_id=tasks[0].id,
                passed=False,
                signal_results=[
                    ("llm_judge: Check correctness", False, "retry: needs more tests"),
                ],
            )
        ]

    with patch("bernstein.core.tasks.task_lifecycle.run_janitor", side_effect=_fake_run_janitor):
        passed, failed = _verify_via_janitor(task, tmp_path, "http://server")

    assert passed is False
    assert failed == ["llm_judge: Check correctness"]
    assert captured["tasks"][0].id == "T-vj"
    assert captured["workdir"] == tmp_path
    assert captured["server_url"] == "http://server"


# ---------------------------------------------------------------------------
# Formal verification gate - audit-030
# ---------------------------------------------------------------------------


def _formal_verification_orch(tmp_path: Path, *, enabled: bool, config: Any) -> Any:
    """Build a minimal orchestrator stub for formal-verification gate tests."""
    return SimpleNamespace(
        _config=SimpleNamespace(formal_verification_enabled=enabled),
        _workdir=tmp_path,
        _formal_verification_config=config,
        _spawner=MagicMock(),
    )


def test_formal_verification_gate_skipped_when_flag_disabled(tmp_path: Path, make_task: Any) -> None:
    """Gate returns True without invoking run_formal_verification when the flag is off."""
    from bernstein.core.task_lifecycle import _run_formal_verification_gate

    fv_config = SimpleNamespace(enabled=True, block_on_violation=True, properties=[object()])
    orch = _formal_verification_orch(tmp_path, enabled=False, config=fv_config)
    session = _session_for("T-fv-skip")
    task = make_task(id="T-fv-skip")
    result = TickResult()

    with patch("bernstein.core.quality.formal_verification.run_formal_verification") as mock_run:
        passed = _run_formal_verification_gate(orch, task, session, result)

    assert passed is True
    assert mock_run.call_count == 0
    assert result.verification_failures == []


def test_formal_verification_gate_skipped_when_config_none(tmp_path: Path, make_task: Any) -> None:
    """Gate returns True without invoking run_formal_verification when no config is set."""
    from bernstein.core.task_lifecycle import _run_formal_verification_gate

    orch = _formal_verification_orch(tmp_path, enabled=True, config=None)
    session = _session_for("T-fv-noconfig")
    task = make_task(id="T-fv-noconfig")
    result = TickResult()

    with patch("bernstein.core.quality.formal_verification.run_formal_verification") as mock_run:
        passed = _run_formal_verification_gate(orch, task, session, result)

    assert passed is True
    assert mock_run.call_count == 0


def test_formal_verification_gate_invoked_when_configured_and_passes(tmp_path: Path, make_task: Any) -> None:
    """Gate calls run_formal_verification for tasks with a config and honors a pass result."""
    from bernstein.core.formal_verification import FormalVerificationResult
    from bernstein.core.task_lifecycle import _run_formal_verification_gate

    fv_config = SimpleNamespace(enabled=True, block_on_violation=True, properties=[object()])
    orch = _formal_verification_orch(tmp_path, enabled=True, config=fv_config)
    session = _session_for("T-fv-pass")
    task = make_task(id="T-fv-pass")
    result = TickResult()

    passing_result = FormalVerificationResult(task_id="T-fv-pass", passed=True, violations=[], properties_checked=1)
    with patch(
        "bernstein.core.quality.formal_verification.run_formal_verification", return_value=passing_result
    ) as mock_run:
        passed = _run_formal_verification_gate(orch, task, session, result)

    assert passed is True
    assert mock_run.call_count == 1
    call_args = mock_run.call_args
    assert call_args.args[0] is task
    assert call_args.args[1] == tmp_path
    assert call_args.args[2] is fv_config
    assert result.verification_failures == []


def test_formal_verification_gate_blocks_on_violation(tmp_path: Path, make_task: Any) -> None:
    """Violations with block_on_violation=True register verification failures."""
    from bernstein.core.formal_verification import FormalVerificationResult, PropertyViolation
    from bernstein.core.task_lifecycle import _run_formal_verification_gate

    fv_config = SimpleNamespace(enabled=True, block_on_violation=True, properties=[object()])
    orch = _formal_verification_orch(tmp_path, enabled=True, config=fv_config)
    session = _session_for("T-fv-fail")
    task = make_task(id="T-fv-fail")
    result = TickResult()
    result.verified.append("T-fv-fail")

    violation = PropertyViolation(
        property_name="output_non_empty",
        counterexample="result_length = 0",
        checker="z3",
        detail="Invariant can be violated: result_length > 0",
    )
    failing_result = FormalVerificationResult(
        task_id="T-fv-fail", passed=False, violations=[violation], properties_checked=1
    )
    with patch("bernstein.core.quality.formal_verification.run_formal_verification", return_value=failing_result):
        passed = _run_formal_verification_gate(orch, task, session, result)

    assert passed is False
    assert "T-fv-fail" not in result.verified
    assert result.verification_failures
    failed_task_id, failed_signals = result.verification_failures[0]
    assert failed_task_id == "T-fv-fail"
    assert any("formal_verification:output_non_empty" in s for s in failed_signals)


def test_formal_verification_gate_non_blocking_violations_pass(tmp_path: Path, make_task: Any) -> None:
    """Violations with block_on_violation=False log but do not block."""
    from bernstein.core.formal_verification import FormalVerificationResult, PropertyViolation
    from bernstein.core.task_lifecycle import _run_formal_verification_gate

    fv_config = SimpleNamespace(enabled=True, block_on_violation=False, properties=[object()])
    orch = _formal_verification_orch(tmp_path, enabled=True, config=fv_config)
    session = _session_for("T-fv-warn")
    task = make_task(id="T-fv-warn")
    result = TickResult()

    violation = PropertyViolation(
        property_name="soft_invariant",
        counterexample="x=0",
        checker="z3",
        detail="soft failure",
    )
    non_blocking = FormalVerificationResult(
        task_id="T-fv-warn", passed=False, violations=[violation], properties_checked=1
    )
    with patch("bernstein.core.quality.formal_verification.run_formal_verification", return_value=non_blocking):
        passed = _run_formal_verification_gate(orch, task, session, result)

    assert passed is True
    assert result.verification_failures == []


def test_formal_verification_gate_swallows_runner_exception(tmp_path: Path, make_task: Any) -> None:
    """Unexpected exceptions in run_formal_verification must not break the tick."""
    from bernstein.core.task_lifecycle import _run_formal_verification_gate

    fv_config = SimpleNamespace(enabled=True, block_on_violation=True, properties=[object()])
    orch = _formal_verification_orch(tmp_path, enabled=True, config=fv_config)
    session = _session_for("T-fv-boom")
    task = make_task(id="T-fv-boom")
    result = TickResult()

    with patch(
        "bernstein.core.quality.formal_verification.run_formal_verification",
        side_effect=RuntimeError("solver crash"),
    ):
        passed = _run_formal_verification_gate(orch, task, session, result)

    assert passed is True
    assert result.verification_failures == []


# ---------------------------------------------------------------------------
# Normal-completion cost sourcing (D2 canary-host-99d0eac0 regression,
# 2026-07-03): task_m.cost_usd is populated by nothing on the normal
# completion path (the live-cost loop feeds CostTracker only), so tasks
# whose runner wrote a real .tokens sidecar (canary qa task 325c200e1985:
# 51,880/1,401 tokens) still recorded cost_usd 0.0 in metrics/tasks.jsonl.
# _record_completion_metrics must fall back to the sidecar.
# ---------------------------------------------------------------------------


def _write_tokens_sidecar(workdir: Path, session_id: str, input_tokens: int, output_tokens: int) -> Path:
    """Write a runner cost sidecar with one usage record (runner schema)."""
    import json as _json

    runtime_dir = workdir / ".sdd" / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    sidecar = runtime_dir / f"{session_id}.tokens"
    with sidecar.open("a", encoding="utf-8") as fh:
        fh.write(_json.dumps({"ts": 1783039683.9, "in": input_tokens, "out": output_tokens}) + "\n")
    return sidecar


def test_record_completion_metrics_sources_cost_from_tokens_sidecar(tmp_path: Path, make_task: Any) -> None:
    """A normally-completed task whose collector entry has cost_usd=0 but
    whose session wrote a real .tokens sidecar must record the sidecar's
    priced cost (and token counts), not 0.0."""
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    task = make_task(id="T-cost", title="qa task", description="d", status=TaskStatus.DONE)
    session = _session_for(task.id, exit_code=0)
    orch = _process_orch(tmp_path, session)

    # Collector entry exists (start_task ran at spawn) but nothing ever
    # populated its cost - the exact canary state.
    collector = MagicMock()
    task_m = SimpleNamespace(
        cost_usd=0.0,
        tokens_prompt=0,
        tokens_completion=0,
        tokens_used=0,
        start_time=10.0,
        end_time=15.0,
    )
    collector.task_metrics = {task.id: task_m}
    collector.agent_metrics = {session.id: SimpleNamespace(tasks_completed=1)}

    # The canary qa task's real figures.
    _write_tokens_sidecar(tmp_path, session.id, input_tokens=51_880, output_tokens=1_401)

    with patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector):
        returned_task_m, cost_usd = _record_completion_metrics(
            orch,
            task,
            session,
            janitor_passed=True,
            qg_result=None,
            completion_data=None,
            agent_just_reaped=False,
        )

    # Sidecar cost was folded in (sonnet is a priced model).
    assert cost_usd > 0.0, "cost_usd must come from the sidecar, not the never-populated collector figure"
    assert returned_task_m is task_m
    # The in-memory record was reconciled (what retrospective's fallback reads).
    assert task_m.cost_usd == cost_usd
    assert task_m.tokens_prompt == 51_880
    assert task_m.tokens_completion == 1_401
    assert task_m.tokens_used == 53_281
    # complete_task received the real figures.
    _, complete_kwargs = collector.complete_task.call_args
    assert complete_kwargs["cost_usd"] == cost_usd
    assert complete_kwargs["tokens_used"] == 53_281
    # CostTracker got the same cost.
    _, cumulative_kwargs = orch._cost_tracker.record_cumulative.call_args
    assert cumulative_kwargs["total_cost_usd"] == cost_usd
    assert cumulative_kwargs["total_input_tokens"] == 51_880


def test_record_completion_metrics_tags_alive_exit_sidecar_source(tmp_path: Path, make_task: Any) -> None:
    """item 31: an alive-exit /complete that sources cost from the sidecar must
    tag the ledger mutation with tokens_sidecar_source=alive_exit so the run
    ledger entry is distinguishable from an orphan/dead-exit recovery."""
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    task = make_task(id="T-alive", title="qa task", description="d", status=TaskStatus.DONE)
    session = _session_for(task.id, exit_code=0)
    orch = _process_orch(tmp_path, session)

    collector = MagicMock()
    task_m = SimpleNamespace(
        cost_usd=0.0,
        tokens_prompt=0,
        tokens_completion=0,
        tokens_used=0,
        start_time=10.0,
        end_time=15.0,
    )
    collector.task_metrics = {task.id: task_m}
    collector.agent_metrics = {session.id: SimpleNamespace(tasks_completed=1)}

    _write_tokens_sidecar(tmp_path, session.id, input_tokens=51_880, output_tokens=1_401)

    with patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector):
        _record_completion_metrics(
            orch,
            task,
            session,
            janitor_passed=True,
            qg_result=None,
            completion_data=None,
            agent_just_reaped=False,
        )

    _, cumulative_kwargs = orch._cost_tracker.record_cumulative.call_args
    assert cumulative_kwargs["cost_tags"] == {"tokens_sidecar_source": "alive_exit"}


def test_record_completion_metrics_keeps_collector_cost_when_it_knows_more(tmp_path: Path, make_task: Any) -> None:
    """When the collector already carries a real (higher) cost, the sidecar
    must not clobber it."""
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    task = make_task(id="T-keep", title="t", description="d", status=TaskStatus.DONE)
    session = _session_for(task.id, exit_code=0)
    orch = _process_orch(tmp_path, session)
    collector = _collector_for(task.id, session.id)  # cost_usd=2.5 pre-populated

    # A tiny sidecar that prices below the collector figure.
    _write_tokens_sidecar(tmp_path, session.id, input_tokens=10, output_tokens=5)

    with patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector):
        _, cost_usd = _record_completion_metrics(
            orch,
            task,
            session,
            janitor_passed=True,
            qg_result=None,
            completion_data=None,
            agent_just_reaped=False,
        )

    assert cost_usd == 2.5


def test_record_completion_metrics_recovers_sidecar_cost_when_session_reaped(tmp_path: Path, make_task: Any) -> None:
    """Bug 14 (D2 minimax attempt-e938bd33): the agent died on MaxTurnsExceeded
    and was reaped BEFORE the completion sweep processed its /complete'd task,
    so _find_session_for_task returned None and the metrics row recorded $0
    despite a .tokens sidecar carrying 54,003/1,026 real tokens. With
    session=None but task.assigned_agent set, the sidecar must still be read
    (model recovered from the collector's AgentMetrics) and the real cost
    recorded."""
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    task = make_task(id="T-dead", title="backend task", description="d", status=TaskStatus.DONE)
    task.assigned_agent = "backend-ae800d98"
    # Orch stub: session object irrelevant - we pass session=None directly.
    orch = _process_orch(tmp_path, _session_for(task.id, exit_code=1))

    collector = MagicMock()
    task_m = SimpleNamespace(
        cost_usd=0.0,
        tokens_prompt=0,
        tokens_completion=0,
        tokens_used=0,
        start_time=10.0,
        end_time=15.0,
    )
    collector.task_metrics = {task.id: task_m}
    # AgentMetrics recorded at spawn carries the model used for pricing.
    collector.agent_metrics = {"backend-ae800d98": SimpleNamespace(tasks_completed=0, model="sonnet")}

    # The real figures from the failing run's sidecar.
    _write_tokens_sidecar(tmp_path, "backend-ae800d98", input_tokens=54_003, output_tokens=1_026)

    with patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector):
        returned_task_m, cost_usd = _record_completion_metrics(
            orch,
            task,
            None,  # session already reaped - the exact bug-14 state
            janitor_passed=True,
            qg_result=None,
            completion_data=None,
            agent_just_reaped=False,
        )

    assert cost_usd > 0.0, "MaxTurns-reaped session's sidecar cost must not be zeroed"
    assert returned_task_m is task_m
    assert task_m.tokens_prompt == 54_003
    assert task_m.tokens_completion == 1_026
    assert task_m.cost_usd == cost_usd
    _, complete_kwargs = collector.complete_task.call_args
    assert complete_kwargs["cost_usd"] == cost_usd
    assert complete_kwargs["tokens_used"] == 55_029


def test_record_completion_metrics_no_session_no_assigned_agent_stays_zero(tmp_path: Path, make_task: Any) -> None:
    """Without a session AND without task.assigned_agent there is no sidecar
    key to read - the function must not crash and must record the collector
    figures unchanged."""
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    task = make_task(id="T-nokey", title="t", description="d", status=TaskStatus.DONE)
    task.assigned_agent = None
    orch = _process_orch(tmp_path, _session_for(task.id, exit_code=1))
    collector = _collector_for(task.id, "A-1")  # cost_usd=2.5 pre-populated

    with patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector):
        _, cost_usd = _record_completion_metrics(
            orch,
            task,
            None,
            janitor_passed=False,
            qg_result=None,
            completion_data=None,
            agent_just_reaped=False,
        )

    assert cost_usd == 2.5


def test_record_evolution_completion_passes_reconciled_tokens(tmp_path: Path, make_task: Any) -> None:
    """The evolution tasks.jsonl writer receives the reconciled token counts
    from task_m alongside cost_usd."""
    from bernstein.core.tasks.task_lifecycle import _record_evolution_completion

    task = make_task(id="T-evo", title="t", description="d", status=TaskStatus.DONE)
    session = _session_for(task.id, exit_code=0)
    orch = _process_orch(tmp_path, session)
    orch._evolution = MagicMock()
    orch._latest_tasks_by_id = {}

    task_m = SimpleNamespace(
        cost_usd=0.0123,
        tokens_prompt=51_880,
        tokens_completion=1_401,
        tokens_used=53_281,
        start_time=10.0,
        end_time=15.0,
    )

    _record_evolution_completion(orch, task, session, task_m, cost_usd=0.0123, janitor_passed=True)

    _, kwargs = orch._evolution.record_task_completion.call_args
    assert kwargs["cost_usd"] == 0.0123
    assert kwargs["tokens_prompt"] == 51_880
    assert kwargs["tokens_completion"] == 1_401


# ---------------------------------------------------------------------------
# Bug 1b (2026-07-02, fix/claim-conflict-churn): claim-then-never-spawn
# deadlock. Root cause: in a multi-task batch, if an EARLIER task claimed
# successfully but a LATER task in the same batch failed to claim, the whole
# batch used to abort via `continue`, leaving the already-claimed task
# server-side claimed with no agent ever spawned for it -- rescued only by
# the 15-minute stale-claim reaper. Evidence:
# work/bernstein/proofs/d2/claude/attempt4-meridian-fixed/FAIL-NOTE.md
# (duplicate-titled task pair, one twin claimed while its sibling's claim
# was rejected, claimed twin blocked the dependency graph for 15 minutes
# with agents=0 spawned=0).
# ---------------------------------------------------------------------------


def test_claim_and_spawn_batches_spawns_claimed_subset_on_partial_claim_failure(tmp_path: Path, make_task: Any) -> None:
    """A batch where task A claims successfully but task B's claim is
    rejected (409, and B turns out to be claimed by a foreign session on
    re-fetch) must still spawn an agent for A -- not leave A claimed with no
    worker."""
    orch = _claim_orch(tmp_path)
    task_a = make_task(id="T-a", role="backend")
    task_b = make_task(id="T-b", role="backend")
    session = AgentSession(
        id="A-partial", role="backend", task_ids=[task_a.id], model_config=ModelConfig("sonnet", "high")
    )
    orch._spawner.spawn_for_tasks.return_value = session

    def _post_side_effect(url: str, **kwargs: Any) -> SimpleNamespace:
        if url.endswith("/T-a/claim"):
            return SimpleNamespace(status_code=200)
        if url.endswith("/T-b/claim"):
            return SimpleNamespace(status_code=409, text="task T-b is not open")
        raise AssertionError(f"unexpected POST {url}")

    def _get_side_effect(url: str, **kwargs: Any) -> SimpleNamespace:
        assert url.endswith("/tasks/T-b")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "id": "T-b",
                "title": task_b.title,
                "description": task_b.description,
                "role": "backend",
                "version": 2,
                "status": "claimed",
                "claimed_by_session": "some-other-session",
            },
            raise_for_status=lambda: None,
        )

    orch._client.post.side_effect = _post_side_effect
    orch._client.get.side_effect = _get_side_effect
    result = TickResult()

    claim_and_spawn_batches(
        orch, [[task_a, task_b]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result
    )

    # The agent was spawned for the claimed subset (task A only).
    orch._spawner.spawn_for_tasks.assert_called_once()
    spawned_batch = orch._spawner.spawn_for_tasks.call_args[0][0]
    assert [t.id for t in spawned_batch] == ["T-a"]
    # Task B's claim failure is recorded, but does not block A.
    assert any("T-b" in e for e in result.errors)


# ---------------------------------------------------------------------------
# Response-profile ledger coupling
# ---------------------------------------------------------------------------


def test_record_cost_tags_response_profile_from_session(tmp_path: Path, make_task: Any) -> None:
    """A task spawned with a terse response profile produces a cost ledger
    entry carrying response_profile and the rendered-addendum hash."""
    from bernstein.core.tasks.task_lifecycle import _record_cost_and_convergence

    task = make_task(id="T-style", title="qa task", description="d", status=TaskStatus.DONE)
    session = _session_for(task.id, exit_code=0)
    session.response_profile = "terse"
    session.profile_content_sha256 = "f" * 64
    orch = _process_orch(tmp_path, session)
    task_m = SimpleNamespace(tokens_prompt=100, tokens_completion=50)

    _record_cost_and_convergence(orch, task, session, task_m, cost_usd=1.0, janitor_passed=True)

    _, cumulative_kwargs = orch._cost_tracker.record_cumulative.call_args
    tags = cumulative_kwargs["cost_tags"]
    assert tags["response_profile"] == "terse"
    assert tags["profile_content_sha256"] == "f" * 64


def test_record_cost_tags_response_profile_from_task_metadata_when_session_lost(tmp_path: Path, make_task: Any) -> None:
    """When the session is already gone (dead-exit recovery), the profile
    stamped on task metadata at spawn still reaches the ledger entry."""
    from bernstein.core.tasks.task_lifecycle import _record_cost_and_convergence

    task = make_task(id="T-style-meta", title="t", description="d", status=TaskStatus.DONE)
    task.metadata["response_profile"] = "verbose"
    task.metadata["profile_content_sha256"] = "a" * 64
    session = _session_for("other-task", exit_code=0)
    orch = _process_orch(tmp_path, session)
    task_m = SimpleNamespace(tokens_prompt=1, tokens_completion=1)

    _record_cost_and_convergence(orch, task, None, task_m, cost_usd=0.5, janitor_passed=True)

    _, cumulative_kwargs = orch._cost_tracker.record_cumulative.call_args
    tags = cumulative_kwargs["cost_tags"]
    assert tags["response_profile"] == "verbose"
    assert tags["profile_content_sha256"] == "a" * 64


def test_record_cost_tags_absent_for_pre_change_sessions(tmp_path: Path, make_task: Any) -> None:
    """Sessions and tasks with no profile stamped (pre-change state) keep the
    ledger mutation byte-identical: cost_tags stays None."""
    from bernstein.core.tasks.task_lifecycle import _record_cost_and_convergence

    task = make_task(id="T-legacy", title="t", description="d", status=TaskStatus.DONE)
    session = _session_for(task.id, exit_code=0)
    orch = _process_orch(tmp_path, session)
    task_m = SimpleNamespace(tokens_prompt=1, tokens_completion=1)

    _record_cost_and_convergence(orch, task, session, task_m, cost_usd=0.5, janitor_passed=True)

    _, cumulative_kwargs = orch._cost_tracker.record_cumulative.call_args
    assert cumulative_kwargs["cost_tags"] is None


# ---------------------------------------------------------------------------
# Evidence auto-seal on completion (issue #2362, AC1)
# ---------------------------------------------------------------------------


def _seal_wiring_orch(tmp_path: Path, session: AgentSession) -> Any:
    """Process-completion orch stub with a clean-merge spawner for seal tests."""
    orch = _process_orch(tmp_path, session)
    worktree = tmp_path / "agent-worktree"
    worktree.mkdir(exist_ok=True)
    orch._spawner.get_worktree_path.return_value = worktree
    orch._spawner.reap_completed_agent.return_value = SimpleNamespace(success=True, conflicting_files=[])
    return orch


def test_completion_seals_evidence_for_task_with_declared_producers(tmp_path: Path, make_task: Any) -> None:
    """A completing task that declares producers has the evidence gate invoked
    with the durable workdir before its worktree is reclaimed."""
    task = make_task(id="T-ev", title="ship it", description="Done.", status=TaskStatus.DONE)
    task.result_summary = "shipped"
    task.evidence_producers = [{"name": "tests", "kind": "test", "command": ["true"], "required": True}]
    session = _session_for(task.id, exit_code=0)
    orch = _seal_wiring_orch(tmp_path, session)
    collector = _collector_for(task.id, session.id)

    with (
        patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector),
        patch("bernstein.core.tasks.task_lifecycle._get_git_diff_line_count_in_worktree", return_value=7),
        patch("bernstein.core.tasks.task_lifecycle.append_decision"),
        patch("bernstein.core.tasks.task_lifecycle.seal_evidence_on_completion") as seal,
    ):
        process_completed_tasks(orch, [task], TickResult())

    seal.assert_called_once_with(tmp_path, task)
    orch._spawner.cleanup_worktree.assert_called_once_with(session.id)


def test_failed_task_in_the_terminal_chain_is_registered_not_processed(tmp_path: Path, make_task: Any) -> None:
    """A failed task passed in with the done ones (the quiescence pass does) is only
    registered for the drain tracker. It has no completion to verify or merge, and the
    retry machinery already decided it: a janitor FAIL here used to reopen retried and
    permanently failed tasks, so superseded copies of one task ran side by side."""
    done = make_task(id="T-done", title="ship it", description="Done.", status=TaskStatus.DONE)
    failed = make_task(id="T-failed", title="ship it", description="Done.", status=TaskStatus.FAILED)
    session = _session_for(failed.id, exit_code=1)
    orch = _seal_wiring_orch(tmp_path, session)

    with (
        patch("bernstein.core.tasks.task_lifecycle._enqueue_alive_exit_janitor_pass", return_value=None) as janitor,
        patch("bernstein.core.tasks.task_lifecycle._process_single_completed_task") as chain,
    ):
        process_completed_tasks(orch, [done, failed], TickResult())

    assert list(orch._processed_done_tasks) == [done.id, failed.id]
    assert [c.args[1].id for c in janitor.call_args_list] == [done.id]
    assert [c.args[1].id for c in chain.call_args_list] == [done.id]
    orch._spawner.reap_completed_agent.assert_not_called()
    orch._client.post.assert_not_called()


def test_completion_untouched_when_task_declares_no_producers(tmp_path: Path, make_task: Any) -> None:
    """The seal is still invoked, but with an empty producer set it is a no-op
    (proven by the helper's own tests); the completion path is unchanged."""
    task = make_task(id="T-plain", title="plain", description="Done.", status=TaskStatus.DONE)
    task.result_summary = "done"
    session = _session_for(task.id, exit_code=0)
    orch = _seal_wiring_orch(tmp_path, session)
    collector = _collector_for(task.id, session.id)

    with (
        patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector),
        patch("bernstein.core.tasks.task_lifecycle._get_git_diff_line_count_in_worktree", return_value=3),
        patch("bernstein.core.tasks.task_lifecycle.append_decision"),
    ):
        result = TickResult()
        process_completed_tasks(orch, [task], result)

    # No producers declared -> no bundle sealed anywhere under the workdir.
    assert not (tmp_path / ".sdd" / "evidence").exists()
    assert result.verified == [task.id]


def test_completion_survives_evidence_gate_exception(tmp_path: Path, make_task: Any) -> None:
    """A raising evidence gate must NOT fail the completion: the task still
    completes and the worktree is still reclaimed."""
    task = make_task(id="T-raise", title="raise", description="Done.", status=TaskStatus.DONE)
    task.result_summary = "done"
    task.evidence_producers = [{"name": "tests", "kind": "test", "command": ["true"], "required": True}]
    session = _session_for(task.id, exit_code=0)
    orch = _seal_wiring_orch(tmp_path, session)
    collector = _collector_for(task.id, session.id)

    def _boom(**_kwargs: object) -> object:
        raise RuntimeError("gate blew up")

    with (
        patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector),
        patch("bernstein.core.tasks.task_lifecycle._get_git_diff_line_count_in_worktree", return_value=5),
        patch("bernstein.core.tasks.task_lifecycle.append_decision"),
        patch("bernstein.core.evidence.completion_gate.run_evidence_gate", _boom),
    ):
        result = TickResult()
        # Must not raise: the real fail-open guard swallows the gate error.
        process_completed_tasks(orch, [task], result)

    assert result.verified == [task.id]
    orch._spawner.cleanup_worktree.assert_called_once_with(session.id)


def _incident_cases_dir(workdir: Path) -> Path:
    """Return the corpus directory IncidentSynthesizer writes cases into.

    The tmp workdir is not Bernstein's source tree, so the case belongs with
    the run state, never in the managed project's own source tree.
    """
    return workdir / ".sdd" / "eval" / "cases" / "incidents"


def test_dead_lettered_task_writes_an_incident_eval_case(tmp_path: Path, make_task: Any) -> None:
    """A task that exhausts its retry budget leaves an incident eval case on disk.

    Reaching the dead-letter queue is the trigger for synthesising a
    regression case from the failure. The synthesis step is fail-open, so a
    broken call into the synthesiser costs the corpus every terminal failure
    without surfacing anything louder than a debug line.
    """
    task = make_task(id="T-dlq-synth", title="Stabilize parser", role="backend")

    _enqueue_dlq_if_workdir(
        workdir=tmp_path,
        task=task,
        retry_count=3,
        reason="max_retries_exceeded",
        original_error="AssertionError: parser returned None",
    )

    written = sorted(_incident_cases_dir(tmp_path).glob("inc-*.yaml"))
    assert len(written) == 1, f"expected one incident eval case, found {[p.name for p in written]}"
    body = written[0].read_text(encoding="utf-8")
    assert "Stabilize parser" in body
    assert "max_retries_exceeded" in body
    assert not (tmp_path / "src").exists(), "the managed project's source tree must not receive the case"


def test_repeated_dead_letter_does_not_duplicate_the_incident_case(tmp_path: Path, make_task: Any) -> None:
    """The same terminal failure twice yields exactly one incident eval case.

    Cases are content-addressed, so a re-run of the same failure must be
    recognised as already present rather than written a second time.
    """
    task = make_task(id="T-dlq-dup", title="Stabilize parser", role="backend")
    kwargs: dict[str, Any] = {
        "retry_count": 3,
        "reason": "max_retries_exceeded",
        "original_error": "AssertionError: parser returned None",
    }

    _enqueue_dlq_if_workdir(workdir=tmp_path, task=task, **kwargs)
    _enqueue_dlq_if_workdir(workdir=tmp_path, task=task, **kwargs)

    written = sorted(_incident_cases_dir(tmp_path).glob("inc-*.yaml"))
    assert len(written) == 1, f"expected deduplication to one case, found {[p.name for p in written]}"


def test_ab_test_outcome_records_the_files_changed_the_agent_reported(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """The persisted A/B record carries the agent's own changed-file count.

    files_changed is one of the three axes an A/B comparison is decided on.
    Recording is fail-open, so reading it from the wrong place costs every
    A/B record silently rather than raising.
    """
    task = make_task(id="T-ab", title="Tune the router")
    session = _session_for(task.id, exit_code=0)

    signal_mgr = AgentSignalManager(tmp_path)
    signal_mgr.write_heartbeat(
        session.id,
        AgentHeartbeat(timestamp=time.time(), files_changed=7, status="working"),
    )

    orch = SimpleNamespace(
        _config=SimpleNamespace(ab_test=True),
        _ab_split_tracker={task.id: "sonnet"},
        _workdir=tmp_path,
        _signal_mgr=signal_mgr,
    )

    _record_ab_test_outcome(orch, task, session, janitor_passed=True)

    records = ABTestStore(tmp_path).load()
    assert len(records) == 1, "expected exactly one A/B outcome record"
    assert records[0].files_changed == 7
    assert records[0].status == "completed"


def test_ab_test_outcome_defaults_files_changed_when_no_heartbeat(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """A session that never reported a heartbeat still records an outcome."""
    task = make_task(id="T-ab-nohb", title="Tune the router")
    session = _session_for(task.id, exit_code=0)

    orch = SimpleNamespace(
        _config=SimpleNamespace(ab_test=True),
        _ab_split_tracker={task.id: "sonnet"},
        _workdir=tmp_path,
        _signal_mgr=AgentSignalManager(tmp_path),
    )

    _record_ab_test_outcome(orch, task, session, janitor_passed=False)

    records = ABTestStore(tmp_path).load()
    assert len(records) == 1, "expected exactly one A/B outcome record"
    assert records[0].files_changed == 0
    assert records[0].status == "failed"


def test_bandit_outcome_records_the_effort_the_session_actually_ran_at(
    tmp_path: Path,
    make_task: Any,
) -> None:
    """The effort bandit must see the real effort level, not a stale default.

    ``AgentSession`` has no ``effort`` attribute -- the effort level lives on
    ``session.model_config.effort``. Feeding the bandit the wrong (always
    empty) value means ``EffortBandit.update`` silently discards every
    outcome, since "" is never one of its arms, and the bandit never learns
    which effort level performs best for a task type.
    """
    task = make_task(id="T-bandit-effort", title="Tune the router")
    session = _session_for(task.id, exit_code=0)
    assert session.model_config is not None
    assert session.model_config.effort == "high"

    bandit = MagicMock()
    orch = SimpleNamespace(
        _bandit_router=bandit,
        _workdir=tmp_path,
        _config=SimpleNamespace(budget_usd=10.0),
    )

    _record_bandit_outcome(orch, task, session, janitor_passed=True)

    bandit.record_outcome.assert_called_once()
    _, kwargs = bandit.record_outcome.call_args
    assert kwargs["effort"] == "high"


def _recording_post(calls: list[str]) -> Any:
    """POST stub that records URLs and answers every call with a 200."""

    def _post(url: str, **kwargs: Any) -> SimpleNamespace:
        del kwargs
        calls.append(url)
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    return _post


def test_adapter_cooldown_releases_claim_without_spending_retry_budget(tmp_path: Path, make_task: Any) -> None:
    """An adapter backoff hands the claim back instead of failing the task.

    Failing it here created a retry on every tick of the backoff, so a few
    ticks spent the lineage's retry budget, the task failed for good and its
    dependents were blocked although no agent had ever run.
    """
    from bernstein.adapters.base import AdapterCooldownError

    orch = _claim_orch(tmp_path)
    task = make_task(id="T-cool", role="qa")
    calls: list[str] = []
    orch._client.post.side_effect = _recording_post(calls)
    orch._spawner.spawn_for_tasks.side_effect = AdapterCooldownError("Agent codex is in cooldown after recent failure")
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert [c.rsplit("/", 1)[-1] for c in calls] == ["claim", "release"]
    assert calls[-1].endswith("/tasks/T-cool/release")
    assert orch._spawn_failures == {}
    assert result.errors == []


def test_transient_spawn_failure_still_fails_and_counts(tmp_path: Path, make_task: Any) -> None:
    """Control: a transient failure of the spawn itself keeps the fail-and-count path."""
    from bernstein.adapters.base import SpawnError

    orch = _claim_orch(tmp_path)
    task = make_task(id="T-flaky", role="qa")
    calls: list[str] = []
    orch._client.post.side_effect = _recording_post(calls)
    orch._spawner.spawn_for_tasks.side_effect = SpawnError("agent process exited during startup: connection reset")
    result = TickResult()

    claim_and_spawn_batches(orch, [[task]], alive_count=0, assigned_task_ids=set(), done_ids=set(), result=result)

    assert calls[-1].endswith("/tasks/T-flaky/fail")
    assert orch._spawn_failures
    assert result.errors
