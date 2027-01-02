"""Tests for the Orchestrator - httpx calls and spawner are always mocked.

``_bound_process_growth`` carries this file's #6042 process-budget ratchet:
it fails the test whose teardown leaves this file's pytest subprocess over
its thread/RSS budget, so the shard can never again lose the whole file to a
silent external kill (recorded in that fixture's docstring).
"""

from __future__ import annotations

import collections
import json
import logging
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from bernstein.core.models import (
    AgentSession,
    CompletionSignal,
    Complexity,
    DispatchTier,
    OrchestratorConfig,
    Scope,
    Task,
    TaskStatus,
    TaskType,
)
from bernstein.core.orchestrator import (
    Orchestrator,
    TickResult,
    group_by_role,
)
from bernstein.core.router import (
    ModelConfig as RouterModelConfig,
)
from bernstein.core.router import (
    ProviderConfig,
    RouterState,
    Tier,
    TierAwareRouter,
)
from bernstein.core.spawner import AgentSpawner
from bernstein.core.tick_pipeline import prioritize_starving_roles

from bernstein.adapters.base import CLIAdapter, SpawnResult
from bernstein.core.communication.deadlock_receipt import emit_deadlock_receipt
from bernstein.core.communication.rendezvous import RENDEZVOUS_OPEN_KIND, encode_open_body
from bernstein.core.communication.task_mailbox import TaskMailbox
from bernstein.core.receipts.protocol import verify_receipt
from bernstein.core.security.audit import load_or_create_audit_key
from bernstein.core.security.audit_chain import AuditChainStore
from bernstein.core.security.run_closure import RunClosureOutcome, RunClosureStatus, project_run_closure

if TYPE_CHECKING:
    from bernstein.core.bulletin import BulletinBoard

# --- Helpers ---


@pytest.fixture(autouse=True)
def _join_test_owned_executors(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Join every real pool this test creates, including a failed initializer's.

    These tests call tick/helpers directly rather than running the production
    run-loop's drain. Register cleanup at construction so direct constructors
    and factory calls share ownership. Passed-in clients remain borrowed.
    """
    initialize = Orchestrator.__init__
    with ExitStack() as resources:

        def initialize_owned(self: Orchestrator, *args: Any, **kwargs: Any) -> None:
            try:
                initialize(self, *args, **kwargs)
            finally:
                executor = getattr(self, "_executor", None)
                if executor is not None:
                    resources.callback(executor.shutdown, wait=True, cancel_futures=True)

        monkeypatch.setattr(Orchestrator, "__init__", initialize_owned)
        yield


#: Process-wide budgets for this file's pytest subprocess (#6042). The file
#: peaks around 230 MB RSS and single-digit threads today; the budgets are
#: several times that headroom so ordinary variance cannot trip them, while
#: any real leak outgrows them long before the subprocess can become the
#: largest process on a memory-pressured shard runner.
_PROCESS_RSS_BUDGET_BYTES = 1536 * 1024 * 1024
_PROCESS_THREAD_BUDGET = 32


def _process_rss_bytes() -> int | None:
    """Current RSS of this process in bytes, or ``None`` when it cannot be read."""
    import psutil

    try:
        return int(psutil.Process().memory_info().rss)
    except (MemoryError, OSError, psutil.Error):
        return None


@pytest.fixture(autouse=True)
def _bound_process_growth(_join_test_owned_executors: None) -> Iterator[None]:
    """Fail the test whose teardown leaves this file's subprocess over budget (#6042).

    Recorded cause, so the failure cannot return silently:

    CI intermittently reported ``FAIL tests/unit/test_orchestrator.py``
    (about 53s) with no FAILURES section, no short test summary and no
    traceback anywhere in the job log. The file legitimately takes ~50s, so
    the death landed at end-of-run; every pytest-native error path prints
    something, and the harness's only internal SIGKILL (the 600s per-file
    timeout) reports ``TIMEOUT``, not ``FAIL`` — so the process was killed
    externally with no chance to flush, which reproduces the exact signature
    (a block-buffered pipe loses the already-printed summary on SIGKILL).
    The only such killer on a shard runner is the kernel OOM killer, and
    this file — among the shard's longest-lived processes — is its natural
    victim whenever its own footprint outgrows its neighbours.

    The in-file defect that fed this was per-test resource growth without
    deterministic teardown: every test built a real 4-worker thread pool
    whose lifetime rode on cyclic GC. #6763's ``_join_test_owned_executors``
    (on which this fixture depends, so pools are joined before measuring)
    fixed the leak; this ratchet is the pin. If a test again lets the
    subprocess outgrow its budget, the offending test fails here by name
    with a precise message, instead of the whole file dying without a
    summary and reddening unrelated pull requests.
    """
    yield
    threads = threading.active_count()
    rss_bytes = _process_rss_bytes()
    rss_over = rss_bytes is not None and rss_bytes > _PROCESS_RSS_BUDGET_BYTES
    if threads > _PROCESS_THREAD_BUDGET or rss_over:
        rss_mb = "unknown" if rss_bytes is None else f"{rss_bytes / (1024 * 1024):.0f} MB"
        raise AssertionError(
            f"process-growth budget exceeded (#6042): {threads} active threads "
            f"(budget {_PROCESS_THREAD_BUDGET}) and RSS {rss_mb} "
            f"(budget {_PROCESS_RSS_BUDGET_BYTES // (1024 * 1024)} MB) after this test. "
            "This file was once the shard's silent OOM-kill victim (no pytest summary, "
            "no traceback); unbounded growth made its subprocess the largest on the "
            "runner. Find what this test leaked and join/close it, or raise the budget "
            "in _bound_process_growth with a reason."
        )


def _make_task(
    *,
    id: str = "T-001",
    role: str = "backend",
    title: str = "Implement feature X",
    description: str = "Write the code.",
    priority: int = 2,
    scope: str = "medium",
    complexity: str = "medium",
    status: str = "open",
    task_type: TaskType = TaskType.STANDARD,
    retry_count: int = 0,
    max_retries: int = 3,
) -> Task:
    return Task(
        id=id,
        title=title,
        description=description,
        role=role,
        priority=priority,
        scope=Scope(scope),
        complexity=Complexity(complexity),
        status=TaskStatus(status),
        task_type=task_type,
        retry_count=retry_count,
        max_retries=max_retries,
    )


def _task_as_dict(task: Task) -> dict[str, object]:
    """Serialise a Task the way the server JSON would look."""
    result: dict[str, object] = {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "role": task.role,
        "priority": task.priority,
        "scope": task.scope.value,
        "complexity": task.complexity.value,
        "estimated_minutes": task.estimated_minutes,
        "status": task.status.value,
        "depends_on": task.depends_on,
        "owned_files": task.owned_files,
        "assigned_agent": task.assigned_agent,
        "result_summary": task.result_summary,
        "task_type": task.task_type.value,
        # audit-017: ship typed retry fields so the orchestrator reads the
        # single source of truth on GET /tasks/{id}.
        "retry_count": task.retry_count,
        "max_retries": task.max_retries,
    }
    return result


def _tasks_response(url: httpx.URL, tasks: list[dict]) -> httpx.Response:
    """Return tasks, filtered by ?status= query param when present.

    Used in inline mock handlers so they handle both GET /tasks and
    GET /tasks?status=X correctly.
    """
    status = url.params.get("status")
    if status is not None:
        tasks = [t for t in tasks if t.get("status") == status]
    return httpx.Response(200, json=tasks)


def _mock_adapter(pid: int = 42) -> MagicMock:
    adapter = MagicMock(spec=CLIAdapter)
    adapter.spawn.return_value = SpawnResult(pid=pid, log_path=Path("/tmp/test.log"))
    adapter.is_alive.return_value = True
    adapter.is_rate_limited.return_value = False
    adapter.kill.return_value = None
    adapter.name.return_value = "MockCLI"
    return adapter


def _aggregate_status_tasks(responses: dict[str, httpx.Response]) -> list[object]:
    """Aggregate all tasks from status-specific response entries."""
    aggregated: list[object] = []
    for resp_key, resp in responses.items():
        if resp_key.startswith("GET /tasks?status=") and resp.status_code == 200:
            aggregated.extend(resp.json())
    return aggregated


def _handle_status_filter(key: str, url: httpx.URL, responses: dict[str, httpx.Response]) -> httpx.Response | None:
    """Handle GET /tasks?status=X by filtering from bulk or returning empty."""
    if not key.startswith("GET /tasks?status="):
        return None
    if "GET /tasks" in responses:
        bulk_resp = responses["GET /tasks"]
        if bulk_resp.status_code != 200:
            return bulk_resp
        status_val = url.params.get("status", "")
        filtered = [t for t in bulk_resp.json() if t.get("status") == status_val]
        return httpx.Response(200, json=filtered)
    return httpx.Response(200, json=[])


def _handle_paginated_fetch(url: httpx.URL, responses: dict[str, httpx.Response]) -> httpx.Response | None:
    """Handle paginated GET /tasks?limit=N&offset=M requests."""
    if "limit" not in url.params:
        return None
    all_tasks: list[object] = []
    if "GET /tasks" in responses and responses["GET /tasks"].status_code == 200:
        all_tasks = responses["GET /tasks"].json()
    else:
        all_tasks = _aggregate_status_tasks(responses)
        if not all_tasks and not any(k.startswith("GET /tasks?status=") for k in responses):
            return None
    offset_val = int(url.params.get("offset", "0"))
    limit_val = int(url.params.get("limit", "100"))
    page = all_tasks[offset_val : offset_val + limit_val]
    return httpx.Response(200, json={"tasks": page, "total": len(all_tasks), "limit": limit_val, "offset": offset_val})


def _mock_transport(responses: dict[str, httpx.Response]) -> httpx.MockTransport:
    """Build a mock transport that returns canned responses by URL path+query.

    Args:
        responses: Mapping of "METHOD path?query" to httpx.Response.
                   e.g. {"GET /tasks?status=open": httpx.Response(200, json=[...])}
                   Also supports "GET /tasks" directly.  If "GET /tasks" is not
                   explicitly provided, it is auto-synthesised by aggregating all
                   200-status "GET /tasks?status=X" entries so that existing tests
                   do not need to be rewritten when the orchestrator switches to a
                   single bulk fetch.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        key = f"{request.method} {url.path}"
        if url.query:
            key += f"?{url.query.decode()}"
        if key in responses:
            return responses[key]
        if request.method == "GET" and url.path == "/tasks":
            # Try status filter, then paginated, then aggregate
            result = _handle_status_filter(key, url, responses)
            if result is not None:
                return result
            result = _handle_paginated_fetch(url, responses)
            if result is not None:
                return result
            if key == "GET /tasks":
                aggregated = _aggregate_status_tasks(responses)
                if aggregated or any(k.startswith("GET /tasks?status=") for k in responses):
                    return httpx.Response(200, json=aggregated)
        return httpx.Response(404, json={"detail": f"No mock for {key}"})

    return httpx.MockTransport(handler)


def _wrap_as_paginated(resp: httpx.Response, url: httpx.URL) -> httpx.Response:
    """Wrap a plain-list response in a paginated envelope if needed."""
    body = resp.json()
    if isinstance(body, dict) and "tasks" in body:
        return resp
    tasks_list = body if isinstance(body, list) else []
    offset_val = int(url.params.get("offset", "0"))
    limit_val = int(url.params.get("limit", "100"))
    page = tasks_list[offset_val : offset_val + limit_val]
    return httpx.Response(200, json={"tasks": page, "total": len(tasks_list), "limit": limit_val, "offset": offset_val})


def _paginated_transport(inner: httpx.MockTransport) -> httpx.MockTransport:
    """Wrap a mock transport to handle paginated /tasks requests."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        if request.method == "GET" and url.path == "/tasks" and "limit" in url.params:
            plain_params = {k: v for k, v in url.params.items() if k not in ("limit", "offset")}
            plain_url = url.copy_with(params=plain_params) if plain_params else url.copy_with(params={})
            plain = httpx.Request(request.method, plain_url, headers=request.headers)
            resp = inner.handle_request(plain)
            return _wrap_as_paginated(resp, url) if resp.status_code == 200 else resp
        return inner.handle_request(request)

    return httpx.MockTransport(handler)


def _build_orchestrator(
    tmp_path: Path,
    transport: httpx.MockTransport,
    adapter: CLIAdapter | None = None,
    config: OrchestratorConfig | None = None,
    default_model: str | None = "mock-model",
) -> Orchestrator:
    """Convenience: wire up orchestrator with mocked transport.

    ``default_model`` defaults to a mock value because routing now refuses
    to spawn when no model is configured anywhere; tests here exercise
    orchestrator scheduling, not model configuration. Pass ``None``
    explicitly to exercise the unconfigured-model refusal path.
    """
    cfg = config or OrchestratorConfig(
        max_agents=6,
        poll_interval_s=1,
        heartbeat_timeout_s=120,
        max_tasks_per_agent=3,
        server_url="http://testserver",
    )
    adp = adapter or _mock_adapter()
    templates_dir = tmp_path / "templates" / "roles"
    templates_dir.mkdir(parents=True)
    spawner = AgentSpawner(adp, templates_dir, tmp_path, default_model=default_model)
    client = httpx.Client(transport=_paginated_transport(transport), base_url="http://testserver")
    return Orchestrator(cfg, spawner, tmp_path, client=client)


def _authenticated_mailbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TaskMailbox:
    """Open the runtime mailbox under the same audit key as the orchestrator."""
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    return TaskMailbox(
        tmp_path / ".sdd" / "runtime" / "mailbox.jsonl",
        hmac_key=load_or_create_audit_key(),
        identity_dir=tmp_path / ".sdd" / "identity",
    )


def _post_two_task_wait_cycle(mailbox: TaskMailbox) -> None:
    """Append the smallest durable two-task rendezvous cycle."""
    question_a = mailbox.post(task_id="task-b", sender="worker-a", kind="question", body="ask b")
    mailbox.post(
        task_id="task-b",
        sender="worker-a",
        kind=RENDEZVOUS_OPEN_KIND,
        body=encode_open_body(
            question_entry_hash=question_a.entry_hash,
            waiter_task_id="task-a",
            awaited_task_id="task-b",
        ),
    )
    question_b = mailbox.post(task_id="task-a", sender="worker-b", kind="question", body="ask a")
    mailbox.post(
        task_id="task-a",
        sender="worker-b",
        kind=RENDEZVOUS_OPEN_KIND,
        body=encode_open_body(
            question_entry_hash=question_b.entry_hash,
            waiter_task_id="task-b",
            awaited_task_id="task-a",
        ),
    )


# --- Task.from_dict ---


class TestTaskFromDict:
    def test_round_trip(self) -> None:
        task = _make_task(id="T-099", role="qa", priority=1)
        raw = _task_as_dict(task)
        parsed = Task.from_dict(raw)

        assert parsed.id == "T-099"
        assert parsed.role == "qa"
        assert parsed.priority == 1
        assert parsed.status == TaskStatus.OPEN
        assert parsed.scope == Scope.MEDIUM

    def test_defaults_for_missing_fields(self) -> None:
        raw = {"id": "T-min", "title": "x", "description": "y", "role": "z"}
        parsed = Task.from_dict(raw)

        assert parsed.priority == 2
        assert parsed.scope == Scope.MEDIUM
        assert parsed.complexity == Complexity.MEDIUM
        assert parsed.status == TaskStatus.OPEN


# --- group_by_role ---


class TestGroupByRole:
    @pytest.mark.parametrize("merge_path", ["file_affinity", "file_bridge", "agent_affinity", "packing"])
    @pytest.mark.parametrize("left_tier", list(DispatchTier))
    @pytest.mark.parametrize("right_tier", list(DispatchTier))
    def test_dispatch_tiers_stay_separate(
        self, merge_path: str, left_tier: DispatchTier, right_tier: DispatchTier
    ) -> None:
        tasks = [_make_task(id=f"T-{i}") for i in range(3)]
        for task, tier in zip(tasks, (left_tier, right_tier, left_tier), strict=True):
            task.dispatch_tier = tier
            task.cli = "codex"
            task.model = "gpt-5"
        affinity = None
        if merge_path == "file_affinity":
            for task in tasks:
                task.owned_files = ["shared.py"]
        elif merge_path == "file_bridge":
            tasks[0].owned_files = ["a.py"]
            tasks[1].owned_files = ["b.py"]
            tasks[2].owned_files = ["a.py", "b.py"]
        elif merge_path == "agent_affinity":
            affinity = {task.id: "agent-1" for task in tasks}

        batches = group_by_role(tasks, max_per_batch=3, agent_affinity=affinity)

        assert len(batches) == (1 if left_tier == right_tier else 2)
        assert all(len({task.dispatch_tier for task in batch}) == 1 for batch in batches)
        assert sorted(task.id for batch in batches for task in batch) == [task.id for task in tasks]

    def test_single_role_single_batch(self) -> None:
        tasks = [_make_task(id="T-1"), _make_task(id="T-2")]
        batches = group_by_role(tasks, max_per_batch=3)

        assert len(batches) == 1
        assert len(batches[0]) == 2

    def test_single_role_splits_at_max(self) -> None:
        tasks = [_make_task(id=f"T-{i}") for i in range(5)]
        batches = group_by_role(tasks, max_per_batch=2)

        assert len(batches) == 3  # 2+2+1
        assert len(batches[0]) == 2
        assert len(batches[1]) == 2
        assert len(batches[2]) == 1

    def test_multiple_roles_separate_batches(self) -> None:
        tasks = [
            _make_task(id="T-1", role="backend"),
            _make_task(id="T-2", role="qa"),
            _make_task(id="T-3", role="backend"),
        ]
        batches = group_by_role(tasks, max_per_batch=3)

        assert len(batches) == 2
        for batch in batches:
            roles = {t.role for t in batch}
            assert len(roles) == 1  # each batch is same role

    def test_priority_ordering_within_role(self) -> None:
        tasks = [
            _make_task(id="T-low", priority=3),
            _make_task(id="T-crit", priority=1),
            _make_task(id="T-norm", priority=2),
        ]
        batches = group_by_role(tasks, max_per_batch=3)

        assert len(batches) == 1
        ids = [t.id for t in batches[0]]
        assert ids == ["T-crit", "T-norm", "T-low"]

    def test_empty_returns_empty(self) -> None:
        assert group_by_role([], max_per_batch=3) == []

    def test_critical_batch_sorted_first(self) -> None:
        tasks = [
            _make_task(id="T-1", role="qa", priority=3),
            _make_task(id="T-2", role="backend", priority=1),
        ]
        batches = group_by_role(tasks, max_per_batch=1)

        assert len(batches) == 2
        # The batch with priority=1 should come first
        assert batches[0][0].id == "T-2"
        assert batches[1][0].id == "T-1"

    def test_upgrade_proposal_gets_priority_boost(self) -> None:
        """Upgrade proposal tasks should be prioritized over same-priority standard tasks."""
        tasks = [
            _make_task(id="T-normal", priority=2, task_type=TaskType.STANDARD),
            _make_task(id="T-upgrade", priority=2, task_type=TaskType.UPGRADE_PROPOSAL),
        ]
        batches = group_by_role(tasks, max_per_batch=2)

        assert len(batches) == 1
        # Upgrade should come first due to priority boost
        assert batches[0][0].id == "T-upgrade"
        assert batches[0][1].id == "T-normal"

    def test_upgrade_proposal_boost_respects_minimum_priority(self) -> None:
        """Priority boost should not go below 1."""
        tasks = [
            _make_task(id="T-crit-normal", priority=1, task_type=TaskType.STANDARD),
            _make_task(id="T-crit-upgrade", priority=1, task_type=TaskType.UPGRADE_PROPOSAL),
        ]
        batches = group_by_role(tasks, max_per_batch=2)

        assert len(batches) == 1
        # Both have effective priority 1 (upgrade would be 0, but capped), so original priority breaks tie
        # The upgrade should still come first due to secondary sort
        assert batches[0][0].id == "T-crit-upgrade"

    def test_upgrade_proposal_beats_lower_priority_standard(self) -> None:
        """Upgrade proposal with priority=2 should beat standard task with priority=1."""
        tasks = [
            _make_task(id="T-crit", priority=1, task_type=TaskType.STANDARD),
            _make_task(id="T-upgrade", priority=2, task_type=TaskType.UPGRADE_PROPOSAL),
        ]
        batches = group_by_role(tasks, max_per_batch=2)

        assert len(batches) == 1
        # Upgrade with priority=2 gets boosted to effective priority=1, ties with crit
        # Original priority breaks tie, so crit (priority=1) comes first
        assert batches[0][0].id == "T-crit"
        assert batches[0][1].id == "T-upgrade"

    def test_multiple_upgrade_proposals_priority_ordering(self) -> None:
        """Multiple upgrade proposals should be ordered by their boosted priority."""
        tasks = [
            _make_task(id="T-upg-low", priority=3, task_type=TaskType.UPGRADE_PROPOSAL),
            _make_task(id="T-upg-crit", priority=1, task_type=TaskType.UPGRADE_PROPOSAL),
            _make_task(id="T-upg-norm", priority=2, task_type=TaskType.UPGRADE_PROPOSAL),
        ]
        batches = group_by_role(tasks, max_per_batch=3)

        assert len(batches) == 1
        ids = [t.id for t in batches[0]]
        # After boost: crit=0->1, norm=1, low=2
        assert ids == ["T-upg-crit", "T-upg-norm", "T-upg-low"]

    def test_round_robin_interleaves_roles(self) -> None:
        """Batches from different roles are interleaved so no role hogs all slots."""
        tasks = [
            _make_task(id="b1", role="backend", priority=2),
            _make_task(id="b2", role="backend", priority=2),
            _make_task(id="b3", role="backend", priority=2),
            _make_task(id="q1", role="qa", priority=2),
            _make_task(id="q2", role="qa", priority=2),
        ]
        batches = group_by_role(tasks, max_per_batch=1)

        assert len(batches) == 5
        # Round-robin: first 4 batches must alternate roles (b,q,b,q or q,b,q,b)
        roles = [b[0].role for b in batches[:4]]
        # No two consecutive batches should be the same role (for the interleaved portion)
        for i in range(len(roles) - 1):
            assert roles[i] != roles[i + 1], f"Consecutive same-role batches at index {i}: {roles}"

    def test_round_robin_starving_role_gets_first_slot(self) -> None:
        """A role with fewer tasks still gets an agent before over-represented role gets a 2nd."""
        tasks = [
            # backend has 3 tasks, qa has 1 task (same priority)
            _make_task(id="b1", role="backend", priority=2),
            _make_task(id="b2", role="backend", priority=2),
            _make_task(id="b3", role="backend", priority=2),
            _make_task(id="q1", role="qa", priority=2),
        ]
        batches = group_by_role(tasks, max_per_batch=1)

        assert len(batches) == 4
        # q1 must appear within the first 2 batches (round 1), not last
        first_two_roles = {b[0].role for b in batches[:2]}
        assert "qa" in first_two_roles, f"qa not in first 2 batches: {[b[0].id for b in batches]}"

    def test_round_robin_preserves_within_role_priority(self) -> None:
        """Within each role, priority ordering is still respected across rounds."""
        tasks = [
            _make_task(id="b-crit", role="backend", priority=1),
            _make_task(id="b-norm", role="backend", priority=2),
            _make_task(id="q-norm", role="qa", priority=2),
        ]
        batches = group_by_role(tasks, max_per_batch=1)

        assert len(batches) == 3
        # b-crit should appear before b-norm in the result
        backend_ids = [b[0].id for b in batches if b[0].role == "backend"]
        assert backend_ids == ["b-crit", "b-norm"]

    def test_group_by_role_with_alive_per_role_starving_first(self) -> None:
        """group_by_role with alive_per_role should order batches with starving roles first."""
        tasks = [
            _make_task(id="b1", role="backend", priority=2),
            _make_task(id="b2", role="backend", priority=2),
            _make_task(id="q1", role="qa", priority=2),
        ]
        # backend has 3 agents, qa has none (starving)
        alive_per_role = {"backend": 3}
        batches = group_by_role(tasks, max_per_batch=1, alive_per_role=alive_per_role)

        assert len(batches) == 3
        # qa (starving) should come first, even though it has fewer tasks
        roles = [b[0].role for b in batches]
        qa_index = roles.index("qa")
        backend_indices = [i for i, r in enumerate(roles) if r == "backend"]
        # All qa batches should come before backend batches
        assert all(qa_index < bi for bi in backend_indices)

    def test_group_by_role_multiple_starving_roles_prioritized(self) -> None:
        """Multiple starving roles should all come before well-served roles."""
        tasks = [
            _make_task(id="b1", role="backend", priority=2),
            _make_task(id="b2", role="backend", priority=2),
            _make_task(id="q1", role="qa", priority=2),
            _make_task(id="d1", role="docs", priority=2),
        ]
        # Only backend has agents; qa and docs are starving
        alive_per_role = {"backend": 5}
        batches = group_by_role(tasks, max_per_batch=1, alive_per_role=alive_per_role)

        assert len(batches) == 4
        roles = [b[0].role for b in batches]
        # Both qa and docs (starving) should appear before backend (well-served)
        first_backend_idx = next((i for i, r in enumerate(roles) if r == "backend"), None)
        assert first_backend_idx is not None
        for i, role in enumerate(roles[:first_backend_idx]):
            assert role in ("qa", "docs"), f"Expected starving role at index {i}, got {role}"


# --- prioritize_starving_roles ---


class TestPrioritizeStarvingRoles:
    """Unit tests for the starving-role reordering helper."""

    def test_starving_role_moves_before_served_role(self) -> None:
        """A role with 0 alive agents is moved before a role that already has agents."""
        batches = [
            [_make_task(id="b1", role="backend")],
            [_make_task(id="q1", role="qa")],
        ]
        # backend has 3 alive agents, qa has none
        alive_per_role = {"backend": 3}
        result = prioritize_starving_roles(batches, alive_per_role)
        roles = [b[0].role for b in result]
        assert roles[0] == "qa", "starving qa should come before well-served backend"

    def test_no_starving_roles_preserves_order(self) -> None:
        """When all roles have alive agents, the original order is unchanged."""
        batches = [
            [_make_task(id="b1", role="backend")],
            [_make_task(id="q1", role="qa")],
            [_make_task(id="d1", role="docs")],
        ]
        alive_per_role = {"backend": 2, "qa": 1, "docs": 1}
        result = prioritize_starving_roles(batches, alive_per_role)
        assert [b[0].id for b in result] == ["b1", "q1", "d1"]

    def test_empty_batches_returns_unchanged(self) -> None:
        assert prioritize_starving_roles([], {"backend": 1}) == []

    def test_empty_alive_per_role_returns_unchanged(self) -> None:
        """No alive-agent info → nothing to reorder."""
        batches = [
            [_make_task(id="b1", role="backend")],
            [_make_task(id="q1", role="qa")],
        ]
        assert prioritize_starving_roles(batches, {}) == batches

    def test_multiple_starving_roles_all_move_front(self) -> None:
        """All starving roles are moved before any served role."""
        batches = [
            [_make_task(id="b1", role="backend")],  # served (3 agents)
            [_make_task(id="q1", role="qa")],  # starving
            [_make_task(id="d1", role="docs")],  # starving
            [_make_task(id="b2", role="backend")],  # served
        ]
        alive_per_role = {"backend": 3}
        result = prioritize_starving_roles(batches, alive_per_role)
        result_roles = [b[0].role for b in result]
        # qa and docs (starving) must both appear before backend (served)
        first_backend_idx = result_roles.index("backend")
        for i, role in enumerate(result_roles[:first_backend_idx]):
            assert role in ("qa", "docs"), f"unexpected role {role!r} at index {i} before backend"


# --- Tick rebalancing integration ---


class TestTickStarvingRolePriority:
    """Integration tests: the tick reorders batches so starving roles get agents first."""

    def test_starving_role_gets_slot_when_capacity_is_tight(self, tmp_path: Path) -> None:
        """When max_agents capacity is near-full, a starving role gets the last slot
        instead of a role that already has an agent and is still under its per-role cap.
        """
        # Worktree creation requires a git repo with at least one commit.
        subprocess.run(["git", "init", str(tmp_path)], capture_output=True, check=True)
        subprocess.run(
            ["git", "-C", str(tmp_path), "commit", "--allow-empty", "-m", "init"], capture_output=True, check=True
        )

        backend_task = _make_task(id="T-be", role="backend", priority=2)
        qa_task = _make_task(id="T-qa", role="qa", priority=2)
        all_tasks = [_task_as_dict(backend_task), _task_as_dict(qa_task)]

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, all_tasks)
            if request.method == "POST" and "/claim" in url.path:
                # Return 200 for both task claims
                task_id = url.path.split("/")[-2]
                task_dict = next((t for t in all_tasks if t["id"] == task_id), all_tasks[0])
                return httpx.Response(200, json=task_dict)
            return httpx.Response(404)

        # max_agents=2, pre-seed ONE alive backend agent so only 1 slot remains.
        # Both backend and qa are under their per-role caps - without starving-first
        # prioritization, backend (appearing first in alphabetical round-robin) would
        # steal the last slot; with it, qa (starving) must get it.
        cfg = OrchestratorConfig(
            max_agents=2,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg, default_model="mock-model")
        be_session = AgentSession(
            id="existing-backend",
            role="backend",
            pid=12345,  # non-None so check_alive calls adapter.is_alive(pid)
            task_ids=["T-existing"],
            status="running",
            model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
            spawn_ts=time.time(),
        )
        orch._agents["existing-backend"] = be_session

        result = orch.tick()

        # Exactly one new agent should have been spawned (only 1 slot was free)
        assert len(result.spawned) == 1

        # That new agent must be for QA (the starving role), not backend
        new_session_id = result.spawned[0]
        new_session = orch._agents.get(new_session_id)
        assert new_session is not None, "spawned session must be tracked"
        assert new_session.role == "qa", f"starving qa role should have gotten the last slot; got {new_session.role}"


# --- Per-role cap enforcement ---


class TestPerRoleCapDistribution:
    """Integration tests: per-role cap prevents a single role from consuming all slots."""

    def _make_handler(self, task_dicts: list[dict]) -> object:
        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=task_dicts)
            if request.method == "POST" and "/claim" in url.path:
                task_id = url.path.split("/")[-2]
                td = next((t for t in task_dicts if t["id"] == task_id), task_dicts[0])
                return httpx.Response(200, json=td)
            return httpx.Response(404)

        return handler

    def test_backend_at_cap_does_not_get_more_agents(self, tmp_path: Path) -> None:
        """When backend is at its proportional cap, remaining slots go to other roles.

        Setup: max_agents=6, backend: 2 tasks (cap=4), qa: 1 task (cap=2).
        Pre-seed 4 alive backend agents (exactly at cap).
        Global slots: 6 - 4 = 2 free, but backend is at cap.
        Expected: only qa agent(s) spawn, not additional backend agents.
        """
        be1 = _make_task(id="T-be1", role="backend", title="Backend 1")
        be2 = _make_task(id="T-be2", role="backend", title="Backend 2")
        qa1 = _make_task(id="T-qa1", role="qa", title="QA 1")
        task_dicts = [_task_as_dict(be1), _task_as_dict(be2), _task_as_dict(qa1)]

        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(self._make_handler(task_dicts)), config=cfg)

        # Pre-seed 4 alive backend agents (at cap: ceil(6 * 2 / 3) = 4)
        for i in range(4):
            session = AgentSession(
                id=f"existing-backend-{i}",
                role="backend",
                pid=10000 + i,
                task_ids=[f"T-claimed-{i}"],
                status="running",
                model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
                spawn_ts=time.time(),
            )
            orch._agents[session.id] = session

        result = orch.tick()

        # Only QA agent(s) should spawn - backend is at its per-role cap
        spawned_roles = [orch._agents[sid].role for sid in result.spawned if sid in orch._agents]
        assert "backend" not in spawned_roles, (
            f"backend is at its per-role cap; should not spawn more. Got: {spawned_roles}"
        )
        assert "qa" in spawned_roles, f"qa should have gotten a slot; got: {spawned_roles}"

    def test_proportional_cap_allows_both_roles(self, tmp_path: Path) -> None:
        """Both roles stay under cap: each gets at least one agent this tick.

        Setup: max_agents=4, backend: 2 tasks, qa: 2 tasks (cap = 2 each).
        No pre-seeded agents. Both roles are starving.
        Expected: exactly 2 agents spawned (1 backend + 1 qa, capped by max_tasks_per_agent=2).
        """
        tasks = [
            _make_task(id="T-be1", role="backend", title="Backend 1"),
            _make_task(id="T-be2", role="backend", title="Backend 2"),
            _make_task(id="T-qa1", role="qa", title="QA 1"),
            _make_task(id="T-qa2", role="qa", title="QA 2"),
        ]
        task_dicts = [_task_as_dict(t) for t in tasks]

        cfg = OrchestratorConfig(
            max_agents=4,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=2,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(self._make_handler(task_dicts)), config=cfg)

        result = orch.tick()

        spawned_roles = [orch._agents[sid].role for sid in result.spawned if sid in orch._agents]
        assert "backend" in spawned_roles, "backend should get a slot"
        assert "qa" in spawned_roles, "qa should get a slot"

    def test_cap_minimum_one_per_role(self, tmp_path: Path) -> None:
        """ceil() ensures every role with tasks gets at least 1 cap slot.

        Setup: max_agents=5, backend: 9 tasks, qa: 1 task (total 10).
        Backend cap = ceil(5 * 9 / 10) = 5, qa cap = ceil(5 * 1 / 10) = 1.
        Pre-seed 5 backend agents (at cap). 0 free global slots - no qa spawn.
        This confirms the formula doesn't round qa cap to 0 (ceil enforces >= 1).
        """
        backend_tasks = [_make_task(id=f"T-be{i}", role="backend", title=f"Backend {i}") for i in range(9)]
        qa_task = _make_task(id="T-qa1", role="qa", title="QA 1")
        task_dicts = [_task_as_dict(t) for t in [*backend_tasks, qa_task]]

        cfg = OrchestratorConfig(
            max_agents=5,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(self._make_handler(task_dicts)), config=cfg)

        # Pre-seed 5 backend agents (at global cap AND at per-role cap)
        for i in range(5):
            session = AgentSession(
                id=f"existing-backend-{i}",
                role="backend",
                pid=20000 + i,
                task_ids=[f"T-claimed-{i}"],
                status="running",
                model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
                spawn_ts=time.time(),
            )
            orch._agents[session.id] = session

        result = orch.tick()

        # Global cap hit - no new spawns
        assert len(result.spawned) == 0, f"global cap (5/5) should block all spawns; got {result.spawned}"

    def test_qa_gets_slot_before_backend_third(self, tmp_path: Path) -> None:
        """Starving qa gets the last open slot; backend does not receive its 3rd agent.

        Setup: max_agents=3, backend: 5 tasks with 2 alive agents (per-role cap = 2),
        qa: 3 tasks with 0 alive agents (per-role cap = 2).
        Per-role cap for backend: ceil(3 * 5/8) = 2 - backend is already at cap.
        One global slot remains. qa is starving (0 agents) so it is promoted to the
        front of the spawn queue. The slot must go to qa, not to a 3rd backend agent.
        """
        backend_tasks = [_make_task(id=f"T-be{i}", role="backend", title=f"Backend {i}") for i in range(5)]
        qa_tasks = [_make_task(id=f"T-qa{i}", role="qa", title=f"QA {i}") for i in range(3)]
        task_dicts = [_task_as_dict(t) for t in backend_tasks + qa_tasks]

        cfg = OrchestratorConfig(
            max_agents=3,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(self._make_handler(task_dicts)), config=cfg)

        # Pre-seed 2 alive backend agents - exactly at their per-role cap (ceil(3 * 5/8) = 2)
        for i in range(2):
            session = AgentSession(
                id=f"existing-backend-{i}",
                role="backend",
                pid=30000 + i,
                task_ids=[f"T-claimed-be{i}"],
                status="running",
                model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
                spawn_ts=time.time(),
            )
            orch._agents[session.id] = session

        result = orch.tick()

        spawned_roles = [orch._agents[sid].role for sid in result.spawned if sid in orch._agents]
        assert "qa" in spawned_roles, f"qa should get the last slot (starving, under cap); got: {spawned_roles}"
        assert "backend" not in spawned_roles, (
            f"backend is at its per-role cap (2/2); should not get a 3rd agent. Got: {spawned_roles}"
        )

    def test_no_spawn_when_alive_agents_equal_open_batches(self, tmp_path: Path) -> None:
        """No new agents spawned when alive agents for a role already equal open task batches.

        Guards the rebalancing rule: alive_agents_for_role >= open_batches → skip.
        Backend has 2 open tasks (2 batches) and already 2 alive agents → no new spawn.
        QA has 1 open task and 0 agents → gets an agent.
        """
        be1 = _make_task(id="T-be1", role="backend", title="Backend 1")
        be2 = _make_task(id="T-be2", role="backend", title="Backend 2")
        qa1 = _make_task(id="T-qa1", role="qa", title="QA 1")
        task_dicts = [_task_as_dict(be1), _task_as_dict(be2), _task_as_dict(qa1)]

        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(self._make_handler(task_dicts)), config=cfg)

        # Pre-seed 2 alive backend agents - one per open backend batch
        for i in range(2):
            session = AgentSession(
                id=f"alive-backend-{i}",
                role="backend",
                pid=40000 + i,
                task_ids=[f"T-be{i + 1}"],  # matches the open tasks
                status="running",
                model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
                spawn_ts=time.time(),
            )
            orch._agents[session.id] = session

        result = orch.tick()

        spawned_roles = [orch._agents[sid].role for sid in result.spawned if sid in orch._agents]
        assert "backend" not in spawned_roles, (
            f"backend has {2} agents for {2} batches - must not spawn more. Got: {spawned_roles}"
        )
        assert "qa" in spawned_roles, f"qa (0 agents, 1 batch) should get a slot; got: {spawned_roles}"


# --- Role-filtered claiming ---


class TestRoleFilteredClaiming:
    """Tests: orchestrator enforces single-role batches; claim failures abort spawn."""

    def test_batches_contain_single_role_only(self) -> None:
        """group_by_role guarantees each batch holds tasks of exactly one role.

        This is the structural guarantee that prevents cross-role claiming:
        the spawner always receives a same-role batch, so any agent it creates
        only ever holds tasks for its own role.
        """
        tasks = [
            _make_task(id="T-be1", role="backend"),
            _make_task(id="T-qa1", role="qa"),
            _make_task(id="T-be2", role="backend"),
            _make_task(id="T-qa2", role="qa"),
            _make_task(id="T-sec1", role="security"),
        ]
        batches = group_by_role(tasks, max_per_batch=3)

        for batch in batches:
            roles = {t.role for t in batch}
            assert len(roles) == 1, f"batch mixes roles: {roles}"

    def test_role_mismatch_error_from_server_aborts_spawn(self, tmp_path: Path) -> None:
        """When the claim endpoint rejects with a server error (e.g. role mismatch),
        the orchestrator aborts the spawn without creating an agent.
        """
        qa_task = _make_task(id="T-qa-mismatch", role="qa")

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, [_task_as_dict(qa_task)])
            if request.method == "POST" and "/claim" in url.path:
                return httpx.Response(500, json={"detail": "role mismatch: task requires role 'qa'"})
            return httpx.Response(404)

        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler))
        result = orch.tick()

        assert len(result.spawned) == 0, "spawn must be aborted when claim is rejected"
        assert any("claim" in e for e in result.errors), "claim error should be recorded"

    def test_only_matching_role_tasks_per_agent(self, tmp_path: Path) -> None:
        """Spawned agents hold tasks of exactly one role - no cross-role mixing."""
        tasks = [
            _make_task(id="T-be1", role="backend", title="Backend 1"),
            _make_task(id="T-be2", role="backend", title="Backend 2"),
            _make_task(id="T-qa1", role="qa", title="QA 1"),
            _make_task(id="T-qa2", role="qa", title="QA 2"),
        ]
        task_dicts = [_task_as_dict(t) for t in tasks]

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, task_dicts)
            if request.method == "POST" and "/claim" in url.path:
                task_id = url.path.split("/")[-2]
                td = next((t for t in task_dicts if t["id"] == task_id), task_dicts[0])
                return httpx.Response(200, json=td)
            return httpx.Response(404)

        cfg = OrchestratorConfig(
            max_agents=4,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=2,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        result = orch.tick()

        spawned_roles = [orch._agents[sid].role for sid in result.spawned if sid in orch._agents]
        assert "backend" in spawned_roles, "backend role should get an agent"
        assert "qa" in spawned_roles, "qa role should get an agent"


# --- Agent rebalancing ---


class TestAgentRebalancing:
    """Tests: agents receive SHUTDOWN signal when their role's task queue empties."""

    def test_agent_gets_shutdown_when_all_tasks_done(self, tmp_path: Path) -> None:
        """Backend agent is recycled (SHUTDOWN written) when all its tasks are resolved."""
        done_task = _make_task(id="T-be-done", role="backend", status="done")
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[_task_as_dict(done_task)])})
        adapter = _mock_adapter()
        adapter.is_alive.return_value = True  # process is still running

        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-idle",
            role="backend",
            pid=12345,
            task_ids=["T-be-done"],
            status="running",
            model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
            spawn_ts=time.time(),
        )
        orch._agents["backend-idle"] = session

        orch.tick()

        shutdown_file = tmp_path / ".sdd" / "runtime" / "signals" / "backend-idle" / "SHUTDOWN"
        assert shutdown_file.exists(), "SHUTDOWN signal must be written when all role tasks are done"

    def test_no_shutdown_when_agent_task_still_claimed(self, tmp_path: Path) -> None:
        """Agent is NOT recycled when its task is still claimed (in progress)."""
        claimed_task = _make_task(id="T-be-claimed", role="backend", status="claimed")
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[_task_as_dict(claimed_task)])})
        adapter = _mock_adapter()
        adapter.is_alive.return_value = True

        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-active",
            role="backend",
            pid=12345,
            task_ids=["T-be-claimed"],
            status="running",
            model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
            spawn_ts=time.time(),
        )
        orch._agents["backend-active"] = session

        orch.tick()

        shutdown_file = tmp_path / ".sdd" / "runtime" / "signals" / "backend-active" / "SHUTDOWN"
        assert not shutdown_file.exists(), "no SHUTDOWN when agent's task is still in-progress"

    def test_only_idle_role_agent_gets_shutdown_not_active_role(self, tmp_path: Path) -> None:
        """When backend tasks are done but QA tasks are still active, only backend agent
        receives SHUTDOWN; QA agent is left running.
        """
        done_task = _make_task(id="T-be-done", role="backend", status="done")
        claimed_task = _make_task(id="T-qa-claimed", role="qa", status="claimed")
        task_dicts = [_task_as_dict(done_task), _task_as_dict(claimed_task)]

        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=task_dicts)})
        adapter = _mock_adapter()
        adapter.is_alive.return_value = True

        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        be_session = AgentSession(
            id="backend-done",
            role="backend",
            pid=11111,
            task_ids=["T-be-done"],
            status="running",
            model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
            spawn_ts=time.time(),
        )
        qa_session = AgentSession(
            id="qa-active",
            role="qa",
            pid=22222,
            task_ids=["T-qa-claimed"],
            status="running",
            model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
            spawn_ts=time.time(),
        )
        orch._agents["backend-done"] = be_session
        orch._agents["qa-active"] = qa_session

        orch.tick()

        be_shutdown = tmp_path / ".sdd" / "runtime" / "signals" / "backend-done" / "SHUTDOWN"
        qa_shutdown = tmp_path / ".sdd" / "runtime" / "signals" / "qa-active" / "SHUTDOWN"
        assert be_shutdown.exists(), "backend agent (all tasks done) must receive SHUTDOWN"
        assert not qa_shutdown.exists(), "qa agent (task still claimed) must NOT receive SHUTDOWN"

    def test_spawn_allowed_when_idle_agent_waiting_to_exit(self, tmp_path: Path) -> None:
        """New agents can be spawned for a role even when an idle agent is in grace period.

        Scenario:
        1. Agent A finishes its only task for role X
        2. Agent A gets SHUTDOWN signal (idle, waiting to exit)
        3. New tasks arrive for role X
        4. A new agent should be spawned, NOT blocked by Agent A's presence

        This tests the fix for (#333d-03a): _effective_role_cap calculation must
        exclude idle agents from the alive count, since they won't accept new work.
        """
        # Setup: idle agent + new open tasks for the same role
        idle_agent = AgentSession(
            id="backend-idle",
            role="backend",
            pid=11111,
            task_ids=[],  # no tasks (already completed/resolved)
            status="running",
            model_config=RouterModelConfig(model="claude-sonnet-4-6", effort="normal"),
            spawn_ts=time.time(),
        )

        new_task = _make_task(id="T-new", role="backend", title="New backend task")
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[_task_as_dict(new_task)])})
        adapter = _mock_adapter()
        adapter.is_alive.return_value = True

        config = OrchestratorConfig(
            max_agents=2,
            max_tasks_per_agent=1,
            poll_interval_s=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Add the idle agent to orchestrator and mark it as having received SHUTDOWN
        orch._agents["backend-idle"] = idle_agent
        orch._idle_shutdown_ts["backend-idle"] = time.time()  # mark as idle/waiting to exit

        result = orch.tick()

        # Should spawn new agent for the new task, not blocked by idle agent
        assert len(result.spawned) >= 1, "new agent should spawn despite idle agent in grace period"

        # Verify the newly spawned agent is for backend role
        spawned_backends = [
            sid for sid in result.spawned if sid in orch._agents and orch._agents[sid].role == "backend"
        ]
        assert len(spawned_backends) >= 1, "new backend agent must be spawned"


# --- Orchestrator.tick ---


class TestOrchestratorTick:
    def test_spawns_agent_for_open_tasks(self, tmp_path: Path) -> None:
        tasks = [_make_task(id="T-1"), _make_task(id="T-2")]
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(t) for t in tasks]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        result = orch.tick()

        assert result.open_tasks == 2
        assert len(result.spawned) == 1  # one batch of 2 tasks
        assert len(result.errors) == 0

    def test_respects_max_agents(self, tmp_path: Path) -> None:
        # 6 tasks across 3 roles -- but max_agents=2
        tasks = [
            _make_task(id="T-1", role="backend", title="Backend task 1"),
            _make_task(id="T-2", role="backend", title="Backend task 2"),
            _make_task(id="T-3", role="qa", title="QA task 1"),
            _make_task(id="T-4", role="qa", title="QA task 2"),
            _make_task(id="T-5", role="devops", title="Devops task 1"),
            _make_task(id="T-6", role="devops", title="Devops task 2"),
        ]
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(t) for t in tasks]),
            }
        )
        config = OrchestratorConfig(
            max_agents=2,
            poll_interval_s=1,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)

        result = orch.tick()

        assert len(result.spawned) == 2  # capped at max_agents

    def test_no_spawn_when_no_open_tasks(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        result = orch.tick()

        assert result.open_tasks == 0
        assert len(result.spawned) == 0

    def test_depends_on_blocks_scheduling_until_dep_done(self, tmp_path: Path) -> None:
        """Task B with depends_on=[A.id] is not scheduled until A is in status 'done'."""
        task_a = _make_task(id="T-A", role="backend")
        task_b = _make_task(id="T-B", role="backend")
        task_b.depends_on = ["T-A"]

        # Tick 1: A is open, B depends on A - only A should be scheduled
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task_a), _task_as_dict(task_b)]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        orch.tick()

        # Only task_a's batch spawned; task_b blocked by unmet dependency
        spawned_task_ids: list[str] = []
        for session in orch.active_agents.values():
            spawned_task_ids.extend(session.task_ids)
        assert "T-A" in spawned_task_ids
        assert "T-B" not in spawned_task_ids

    def test_depends_on_unblocked_when_dep_done(self, tmp_path: Path) -> None:
        """Task B with depends_on=[A.id] is scheduled once A appears in 'done'."""
        task_b = _make_task(id="T-B", role="backend")
        task_b.depends_on = ["T-A"]
        task_a_done = _make_task(id="T-A", role="backend", status="done")

        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task_b), _task_as_dict(task_a_done)]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        orch.tick()

        spawned_task_ids: list[str] = []
        for session in orch.active_agents.values():
            spawned_task_ids.extend(session.task_ids)
        assert "T-B" in spawned_task_ids

    def test_handles_server_error_on_fetch(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(500, text="Internal error"),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        result = orch.tick()

        assert len(result.errors) == 1
        assert "fetch_all" in result.errors[0]

    def test_tick_checks_durable_mailbox_for_rendezvous_deadlocks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Repeated ticks persist one receipt for the same durable cycle."""
        monkeypatch.setenv("BERNSTEIN_CONFIDENCE_DB", str(tmp_path / "confidence.db"))
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        orch = _build_orchestrator(tmp_path, transport)
        mailbox = _authenticated_mailbox(tmp_path, monkeypatch)
        _post_two_task_wait_cycle(mailbox)

        with patch(
            "bernstein.core.communication.deadlock_receipt.emit_deadlock_receipt",
            wraps=emit_deadlock_receipt,
        ) as emit:
            orch.tick()
            orch.tick()

        receipts = list((tmp_path / ".sdd" / "runtime" / "deadlock-receipts").glob("*.json"))
        assert len(receipts) == 1
        assert emit.call_count == 1

    def test_tick_retries_deadlock_receipt_after_emission_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A transient receipt failure must not mark the mailbox as processed."""
        monkeypatch.setenv("BERNSTEIN_CONFIDENCE_DB", str(tmp_path / "confidence.db"))
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        orch = _build_orchestrator(tmp_path, transport)
        mailbox = _authenticated_mailbox(tmp_path, monkeypatch)
        mailbox.post(task_id="task-b", sender="worker-a", kind="question", body="ask b")

        with patch(
            "bernstein.core.communication.deadlock_receipt.emit_deadlock_receipt",
            side_effect=OSError("transient write failure"),
        ) as emit:
            orch.tick()
            orch.tick()

        assert emit.call_count == 2

    def test_tick_rejects_mailbox_not_authenticated_by_the_audit_key(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Forged HMAC-chain entries never become signed deadlock evidence."""
        monkeypatch.setenv("BERNSTEIN_CONFIDENCE_DB", str(tmp_path / "confidence.db"))
        monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
        load_or_create_audit_key()
        mailbox = TaskMailbox(
            tmp_path / ".sdd" / "runtime" / "mailbox.jsonl",
            hmac_key=b"not-the-install-audit-key",
            identity_dir=tmp_path / ".sdd" / "identity",
        )
        _post_two_task_wait_cycle(mailbox)
        orch = _build_orchestrator(tmp_path, _mock_transport({"GET /tasks": httpx.Response(200, json=[])}))

        with (
            caplog.at_level(logging.WARNING),
            patch("bernstein.core.communication.deadlock_receipt.emit_deadlock_receipt") as emit,
        ):
            orch.tick()
            orch.tick()

        emit.assert_not_called()
        failures = [
            record.message for record in caplog.records if "mailbox chain verification failed" in record.message
        ]
        assert len(failures) == 1
        assert "entry hash mismatch" in failures[0]

    def test_tick_suppresses_unchanged_corrupt_receipt_but_retries_after_repair(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Corruption logs once, while replacing the receipt unblocks emission."""
        monkeypatch.setenv("BERNSTEIN_CONFIDENCE_DB", str(tmp_path / "confidence.db"))
        mailbox = _authenticated_mailbox(tmp_path, monkeypatch)
        _post_two_task_wait_cycle(mailbox)
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        emit_deadlock_receipt(messages=mailbox.all_messages(), sdd_dir=tmp_path / ".sdd")
        receipt_path = next((tmp_path / ".sdd" / "runtime" / "deadlock-receipts").glob("*.json"))
        valid_receipt = receipt_path.read_bytes()
        receipt_path.write_text("{", encoding="utf-8")

        restarted_orchestrator = _build_orchestrator(tmp_path, transport)
        with (
            caplog.at_level(logging.WARNING),
            patch(
                "bernstein.core.communication.deadlock_receipt.emit_deadlock_receipt",
                wraps=emit_deadlock_receipt,
            ) as emit,
        ):
            restarted_orchestrator.tick()
            restarted_orchestrator.tick()
            assert emit.call_count == 1

            receipt_path.write_bytes(valid_receipt)
            restarted_orchestrator.tick()
            assert emit.call_count == 2

        failures = [
            record.message for record in caplog.records if "existing deadlock receipt is invalid JSON" in record.message
        ]
        assert len(failures) == 1
        repaired = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert verify_receipt(repaired).ok is True

    def test_tracks_agents_across_ticks(self, tmp_path: Path) -> None:
        tasks_tick1 = [_make_task(id="T-1")]
        tasks_tick2 = [_make_task(id="T-1", status="claimed"), _make_task(id="T-2", role="qa")]

        # Switch to tick2 data once T-1 has been claimed (POST /tasks/T-1/claim).
        # This approach is agnostic to how many GET /tasks requests the orchestrator
        # makes per tick (works with both 1 bulk request and N per-status requests).
        phase = [1]  # mutable container to avoid nonlocal in nested fn

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "POST" and url.path == "/tasks/T-1/claim":
                phase[0] = 2
                return httpx.Response(200, json={})
            if request.method == "GET" and url.path == "/tasks":
                status_filter = url.params.get("status")
                tasks = tasks_tick1 if phase[0] == 1 else tasks_tick2
                filtered = [_task_as_dict(t) for t in tasks if status_filter is None or t.status.value == status_filter]
                return httpx.Response(200, json=filtered)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        orch = _build_orchestrator(tmp_path, transport)

        r1 = orch.tick()
        assert len(r1.spawned) == 1

        r2 = orch.tick()
        assert len(r2.spawned) == 1

        # Two agents should be tracked now
        assert len(orch.active_agents) == 2

    def test_writes_log_file(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        orch.tick()

        log_path = tmp_path / ".sdd" / "runtime" / "orchestrator.log"
        assert log_path.exists()
        content = log_path.read_text()
        assert "open=0" in content
        assert "agents=" in content

    def test_spawn_failure_records_error(self, tmp_path: Path) -> None:
        tasks = [_make_task(id="T-1")]
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(t) for t in tasks]),
            }
        )
        adapter = _mock_adapter()
        adapter.spawn.side_effect = RuntimeError("process failed to start")
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        result = orch.tick()

        assert len(result.errors) == 1
        assert "spawn" in result.errors[0]
        assert len(result.spawned) == 0

    def test_tick_skips_spawning_when_budget_exceeded(self, tmp_path: Path) -> None:
        """tick() must not spawn agents when cumulative cost has reached the budget cap."""
        task = _make_task(id="T-001")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task)]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            budget_usd=0.05,  # budget is $0.05, but $0.10 already spent
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Pre-seed the cost tracker with spend exceeding the budget
        orch._cost_tracker.record(
            agent_id="prev-agent",
            task_id="T-prev",
            model="sonnet",
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.10,
        )

        result = orch.tick()

        adapter.spawn.assert_not_called()
        assert result.spawned == []

    def test_tick_spawns_normally_when_under_budget(self, tmp_path: Path) -> None:
        """tick() spawns normally when spent < budget_usd."""
        task = _make_task(id="T-001")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task)]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            budget_usd=1.00,  # $0.01 spent < $1.00 budget
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Pre-seed with small spend under budget
        orch._cost_tracker.record(
            agent_id="prev-agent",
            task_id="T-prev",
            model="sonnet",
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.01,
        )

        result = orch.tick()

        assert len(result.spawned) == 1

    @pytest.mark.parametrize("soft_budget_usd", [0.0, 100.0], ids=["no-soft-budget", "higher-soft-budget"])
    def test_tick_stops_at_the_hard_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, soft_budget_usd: float
    ) -> None:
        """--hard-budget stops spawning and fires the kill switch, whatever the soft budget is."""
        monkeypatch.setenv("BERNSTEIN_HARD_BUDGET_USD", "1.0")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(_make_task(id="T-001"))]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            budget_usd=soft_budget_usd,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)
        orch._cost_tracker.record("prev-agent", "T-prev", "sonnet", 0, 0, cost_usd=2.0)

        result = orch.tick()

        adapter.spawn.assert_not_called()
        assert result.spawned == []
        assert orch._budget_stop_fired_at is not None

    def test_tick_spawns_below_the_hard_budget(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hard budget that is not reached yet holds nothing back."""
        monkeypatch.setenv("BERNSTEIN_HARD_BUDGET_USD", "1.0")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(_make_task(id="T-001"))]),
                "POST /tasks/T-001/claim": httpx.Response(
                    200, json=_task_as_dict(_make_task(id="T-001", status="claimed"))
                ),
            }
        )
        adapter = _mock_adapter()
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)
        orch._cost_tracker.record("prev-agent", "T-prev", "sonnet", 0, 0, cost_usd=0.5)

        result = orch.tick()

        assert len(result.spawned) == 1
        assert orch._budget_stop_fired_at is None

    def test_tick_no_budget_check_when_budget_is_zero(self, tmp_path: Path) -> None:
        """tick() never enforces a budget when budget_usd=0 (default)."""
        task = _make_task(id="T-001")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task)]),
            }
        )
        adapter = _mock_adapter()
        # Default config has budget_usd=0 (no cap)
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            budget_usd=0.0,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Even with huge recorded spend, budget=0 means unlimited
        orch._cost_tracker.record(
            agent_id="prev-agent",
            task_id="T-prev",
            model="sonnet",
            input_tokens=0,
            output_tokens=0,
            cost_usd=999.99,
        )

        result = orch.tick()

        assert len(result.spawned) == 1

    def test_dry_run_prevents_spawning(self, tmp_path: Path) -> None:
        """tick() with dry_run=True logs planned spawns but never calls adapter.spawn."""
        task = _make_task(id="T-dry", role="backend", title="Build something")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task)]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            dry_run=True,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        result = orch.tick()

        adapter.spawn.assert_not_called()
        assert result.spawned == []
        assert len(result.dry_run_planned) == 1
        role, title, _model, _effort = result.dry_run_planned[0]
        assert role == "backend"
        assert title == "Build something"


# --- Spawn resilience: claim-before-spawn, backoff, and failure escalation ---


class TestSpawnResiliency:
    """Server outage and spawn failure scenarios."""

    def test_claim_500_aborts_spawn(self, tmp_path: Path) -> None:
        """Server 500 on task claim aborts spawn - agent must not be launched."""
        task = _make_task(id="T-claim-500")

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, [_task_as_dict(task)])
            if request.method == "POST" and url.path == "/tasks/T-claim-500/claim":
                return httpx.Response(500, json={"detail": "internal server error"})
            return httpx.Response(404)

        adapter = _mock_adapter()
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), adapter=adapter)

        result = orch.tick()

        adapter.spawn.assert_not_called()
        assert len(result.spawned) == 0
        assert any("claim" in e for e in result.errors)

    def test_claim_connection_error_aborts_spawn(self, tmp_path: Path) -> None:
        """Server unreachable during claim aborts spawn without crashing."""
        task = _make_task(id="T-claim-conn")

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, [_task_as_dict(task)])
            if request.method == "POST" and url.path == "/tasks/T-claim-conn/claim":
                raise httpx.ConnectError("Connection refused")
            return httpx.Response(404)

        adapter = _mock_adapter()
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), adapter=adapter)

        result = orch.tick()

        adapter.spawn.assert_not_called()
        assert len(result.spawned) == 0
        assert any("claim" in e for e in result.errors)

    def test_spawn_failure_not_retried_within_backoff_window(self, tmp_path: Path) -> None:
        """A batch that failed to spawn is not retried until the backoff window expires."""
        task = _make_task(id="T-backoff")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(task)]),
            }
        )
        adapter = _mock_adapter()
        adapter.spawn.side_effect = RuntimeError("subprocess died")
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        # Tick 1: spawn attempt fails, failure is recorded
        r1 = orch.tick()
        assert adapter.spawn.call_count == 1
        assert any("spawn" in e for e in r1.errors)

        # Tick 2: immediately after - still within backoff window, batch must be skipped
        r2 = orch.tick()
        assert len(r2.spawned) == 0
        assert adapter.spawn.call_count == 1  # not retried

    def test_consecutive_spawn_failures_mark_tasks_failed(self, tmp_path: Path) -> None:
        """After MAX_SPAWN_FAILURES consecutive failures, tasks are marked failed on the server."""
        task = _make_task(id="T-maxfail")

        fail_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_called
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                status_filter = url.params.get("status")
                all_tasks = [_task_as_dict(task)]
                filtered = [t for t in all_tasks if status_filter is None or t.get("status") == status_filter]
                return httpx.Response(200, json=filtered)
            if request.method == "POST" and url.path == "/tasks/T-maxfail/fail":
                fail_called = True
                return httpx.Response(200, json={"status": "failed"})
            return httpx.Response(404)

        adapter = _mock_adapter()
        adapter.spawn.side_effect = RuntimeError("always fails")
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), adapter=adapter)

        # Pre-seed failure count at (max - 1) with a timestamp that is:
        # - Past the exponential backoff window (so the batch is retried), but
        # - Within the cleanup purge window (so the entry is NOT purged).
        # Backoff for fail_count=2 is base*2^1 = 60s, cleanup purge is 300s.
        import time as _time

        batch_key = frozenset(["T-maxfail"])
        max_failures = orch._MAX_SPAWN_FAILURES
        expired_ts = _time.time() - 120  # 120s ago: past 60s backoff, within 300s purge
        orch._spawn_failures[batch_key] = (max_failures - 1, expired_ts)

        # This tick hits the limit and should mark the task as failed
        orch.tick()

        assert fail_called
        # Failure tracking is cleared after escalation
        assert batch_key not in orch._spawn_failures


# --- Reaping stale agents ---


class TestReaping:
    # NB: ``agent_lifecycle._refresh_heartbeat_from_signals`` calls a *local*
    # ``_is_process_alive`` symbol (not the one in ``agent_recycling``). Without
    # patching that second binding the real ``os.kill(pid, 0)`` runs against the
    # synthetic ``pid=999``; on macOS CI runners that PID is often in use by a
    # system daemon, the heartbeat is refreshed to "now", and the agent is no
    # longer considered stale (failure mode: ``assert 'backend-stale' in []``).
    # Patching both bindings keeps the test deterministic on every platform.
    @patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False)
    @patch("bernstein.core.agent_recycling._is_process_alive", return_value=False)
    def test_reaps_stale_heartbeat(
        self,
        _mock_alive: MagicMock,
        _mock_alive_lifecycle: MagicMock,
        tmp_path: Path,
    ) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=60,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Inject a stale agent
        stale_session = AgentSession(
            id="backend-stale",
            role="backend",
            pid=999,
            task_ids=["T-stale"],
            heartbeat_ts=time.time() - 120,  # 120s ago, threshold is 60
            status="working",
        )
        orch._agents["backend-stale"] = stale_session

        # Need fail endpoint for the reaped task
        fail_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_called
            url = request.url
            key = f"{request.method} {url.path}"
            if key == "GET /tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-stale":
                return httpx.Response(200, json=_task_as_dict(_make_task(id="T-stale")))
            if key == "POST /tasks":
                return httpx.Response(201, json={"id": "T-stale-retry"})
            if key == "POST /tasks/T-stale/fail":
                fail_called = True
                return httpx.Response(200, json=_task_as_dict(_make_task(id="T-stale", status="failed")))
            return httpx.Response(404)

        # Rebuild with custom transport
        client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")
        orch._client = client

        result = orch.tick()

        assert "backend-stale" in result.reaped
        assert stale_session.status == "dead"
        assert fail_called
        adapter.kill.assert_called_once_with(999)

    def test_does_not_reap_fresh_heartbeat(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        adapter.is_alive.return_value = True
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=60,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Inject a fresh agent
        fresh_session = AgentSession(
            id="backend-fresh",
            role="backend",
            pid=100,
            task_ids=["T-fresh"],
            heartbeat_ts=time.time(),  # just now
            status="working",
        )
        orch._agents["backend-fresh"] = fresh_session

        result = orch.tick()

        assert len(result.reaped) == 0
        assert fresh_session.status == "working"

    def test_dead_process_marked_dead_on_refresh(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False  # process exited
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-dead",
            role="backend",
            pid=77,
            status="working",
        )
        orch._agents["backend-dead"] = session

        orch.tick()

        assert session.status == "dead"

    @patch("bernstein.core.agent_recycling._is_process_alive", return_value=True)
    def test_zero_heartbeat_not_reaped_if_alive(self, _mock_alive: MagicMock, tmp_path: Path) -> None:
        """An agent that never heartbeated but whose process is alive is NOT reaped."""
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            heartbeat_timeout_s=60,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        session = AgentSession(
            id="backend-new",
            role="backend",
            pid=55,
            heartbeat_ts=0.0,  # never heartbeated
            status="working",
        )
        orch._agents["backend-new"] = session

        result = orch.tick()

        assert len(result.reaped) == 0
        assert session.status == "working"


# --- run / stop ---


class TestRunStop:
    def test_live_otel_stream_attaches_and_finalizes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The orchestrator wires journal appends and finalizes the live stream."""
        rows: list[dict[str, Any]] = []
        stream = MagicMock()

        def attach(journal: Any, *, workdir: Path) -> MagicMock:
            assert workdir == tmp_path
            journal.set_observer(rows.append)
            return stream

        monkeypatch.setattr("bernstein.core.observability.otel_bridge.attach_live_export", attach)
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        config = OrchestratorConfig(
            poll_interval_s=0,
            server_url="http://testserver",
            dry_run=True,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)

        def seal_capsule_event(_key: bytes) -> None:
            AuditChainStore(tmp_path / ".sdd" / "audit").log(
                event_type="intent.journal_seal",
                actor="test",
                resource_type="run",
                resource_id=orch._run_id,
                details={"run_id": orch._run_id},
            )

        orch._seal_intent_capsules = seal_capsule_event  # type: ignore[method-assign]

        def finalize_with_run_event() -> None:
            AuditChainStore(tmp_path / ".sdd" / "audit").log(
                event_type="otel.projection",
                actor="test",
                resource_type="run",
                resource_id=orch._run_id,
                details={"run_id": orch._run_id},
            )

        stream.finalize.side_effect = finalize_with_run_event
        orch.run()

        assert [row["event"] for row in rows] == [
            "run_started",
            "loaded_extension_set",
            "tick_start",
            "run_completed",
            # Appended before the seal so the sealed head and the run receipt
            # cover whether execution had actually stopped (#5272).
            "run_quiescence",
        ]
        stream.finalize.assert_called_once_with()
        chain = AuditChainStore(tmp_path / ".sdd" / "audit")
        closure = project_run_closure(chain, orch._run_id)
        assert closure.status is RunClosureStatus.CLOSED
        target_events = [event.event_type for event in chain.query() if event.details.get("run_id") == orch._run_id]
        assert target_events[-3:] == ["intent.journal_seal", "otel.projection", "run.closure"]

    @pytest.mark.parametrize("write_fails", [False, True])
    def test_run_close_declares_delegation_head_in_manifest(self, tmp_path: Path, monkeypatch, write_fails) -> None:
        from bernstein.core.config.manifest import load_manifest
        from bernstein.core.identity import delegation

        monkeypatch.setenv("BERNSTEIN_CONFIDENCE_DB", str(tmp_path / "confidence.sqlite"))
        monkeypatch.setattr(delegation, "_audit_key", lambda: b"k" * 32)
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        config = OrchestratorConfig(poll_interval_s=0, server_url="http://testserver", dry_run=True)
        orch = _build_orchestrator(tmp_path, transport, config=config)
        ledger = delegation.DelegationLedger(tmp_path / ".sdd" / "audit", b"k" * 32)
        receipt = ledger.record_hop(run_id=orch._run_id, issuer="p", subject="o", audience="a", act="spawn")
        manifest_path = tmp_path / ".sdd" / "runtime" / "manifests" / f"{orch._run_id}.json"
        startup = manifest_path.read_bytes()
        cleanup = orch._cleanup

        def finish_writers():
            nonlocal receipt
            cleanup()
            receipt = ledger.record_hop(run_id=orch._run_id, issuer="o", subject="a", audience="a", act="spawn")

        monkeypatch.setattr(orch, "_cleanup", finish_writers)
        if write_fails:
            from bernstein.core.persistence import atomic_write

            replace_file = atomic_write.os.replace

            def fail_manifest_replace(source, target):
                if str(target) == str(manifest_path):
                    raise OSError("simulated manifest commit failure")
                return replace_file(source, target)

            monkeypatch.setattr(atomic_write.os, "replace", fail_manifest_replace)
        orch.run()
        manifest = load_manifest(tmp_path / ".sdd", orch._run_id)
        if write_fails:
            assert manifest_path.read_bytes() == startup
            assert manifest.delegation_head_hmac is None
            result = delegation.verify_run(orch._run_id, root=ledger.root)
            assert result.incomplete and not result.valid
        else:
            assert getattr(manifest, "delegation_head_hmac", None) == receipt.hmac
            assert getattr(manifest, "delegation_hop_count", None) == 2
            assert manifest.manifest_hash == manifest.compute_hash()

    def test_stop_breaks_loop(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        config = OrchestratorConfig(
            poll_interval_s=0,  # no sleep between ticks for test speed
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)

        # Patch tick to stop after 3 calls
        call_count = 0
        original_tick = orch.tick

        def counting_tick() -> TickResult:
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                orch.stop()
            return original_tick()

        orch.tick = counting_tick  # type: ignore[assignment]
        orch.run()

        assert call_count == 3
        closure = project_run_closure(AuditChainStore(tmp_path / ".sdd" / "audit"), orch._run_id)
        assert closure.status is RunClosureStatus.CLOSED
        assert closure.outcome is RunClosureOutcome.CANCELLED

    def test_tick_does_not_claim_or_spawn_after_stop_requested(self, tmp_path: Path) -> None:
        task = _make_task(id="T-stop", title="Update docs", description="Refresh docs.")
        requests: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            key = f"{request.method} {request.url.path}"
            requests.append(key)
            if key == "GET /tasks":
                return httpx.Response(200, json=[_task_as_dict(task)])
            pytest.fail(f"unexpected request after stop(): {key}")

        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler))
        orch._spawner.spawn_for_tasks = MagicMock(side_effect=AssertionError("spawn should not be called"))

        orch.stop()
        result = orch.tick()

        orch._spawner.spawn_for_tasks.assert_not_called()
        assert requests == ["GET /tasks"]
        assert result.spawned == []


# --- TickResult ---


class TestTickResult:
    def test_defaults(self) -> None:
        r = TickResult()
        assert r.open_tasks == 0
        assert r.active_agents == 0
        assert r.spawned == []
        assert r.reaped == []
        assert r.verified == []
        assert r.verification_failures == []
        assert r.errors == []


# --- Feature 1: Agent Completion Protocol ---


class TestAgentCompletionProtocol:
    """When an agent dies, orphaned tasks are verified and completed/failed."""

    def test_orphaned_task_with_signals_passes_janitor(self, tmp_path: Path) -> None:
        """Dead agent + open task + passing janitor => auto-complete."""
        # Create the file that the signal checks for
        (tmp_path / "output.txt").write_text("done")

        task = _make_task(id="T-orphan", status="in_progress")
        task_dict = _task_as_dict(task)
        task_dict["completion_signals"] = [{"type": "path_exists", "value": "output.txt"}]
        task_dict["status"] = "in_progress"

        complete_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal complete_called
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if key in (
                "GET /tasks",
                "GET /tasks?status=open",
                "GET /tasks?status=claimed",
                "GET /tasks?status=done",
                "GET /tasks?status=failed",
            ):
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-orphan":
                return httpx.Response(200, json=task_dict)
            if key == "POST /tasks/T-orphan/complete":
                complete_called = True
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False  # process died
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-dying",
            role="backend",
            pid=42,
            task_ids=["T-orphan"],
            status="working",
        )
        orch._agents["backend-dying"] = session

        orch.tick()

        assert session.status == "dead"
        assert complete_called

    def test_orphaned_task_with_signals_fails_janitor(self, tmp_path: Path) -> None:
        """Dead agent + open task + failing janitor => fail task."""
        # Do NOT create "missing.txt" so the signal fails

        task = _make_task(id="T-orphan-fail", status="in_progress")
        task_dict = _task_as_dict(task)
        task_dict["completion_signals"] = [{"type": "path_exists", "value": "missing.txt"}]
        task_dict["status"] = "in_progress"

        fail_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_called
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if key in (
                "GET /tasks",
                "GET /tasks?status=open",
                "GET /tasks?status=claimed",
                "GET /tasks?status=done",
                "GET /tasks?status=failed",
            ):
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-orphan-fail":
                return httpx.Response(200, json=task_dict)
            if key == "POST /tasks/T-orphan-fail/fail":
                fail_called = True
                return httpx.Response(200, json={"status": "failed"})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-fail",
            role="backend",
            pid=42,
            task_ids=["T-orphan-fail"],
            status="working",
        )
        orch._agents["backend-fail"] = session

        orch.tick()

        assert session.status == "dead"
        assert fail_called

    def test_orphaned_task_no_signals_fails(self, tmp_path: Path) -> None:
        """Dead agent + open task + no completion signals => fail task."""
        task_dict = _task_as_dict(_make_task(id="T-nosig", status="in_progress"))
        task_dict["status"] = "in_progress"
        # no completion_signals field

        fail_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_called
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-nosig":
                return httpx.Response(200, json=task_dict)
            if key == "POST /tasks/T-nosig/fail":
                fail_called = True
                return httpx.Response(200, json={"status": "failed"})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-nosig",
            role="backend",
            pid=42,
            task_ids=["T-nosig"],
            status="working",
        )
        orch._agents["backend-nosig"] = session

        orch.tick()

        assert session.status == "dead"
        assert fail_called

    def test_orphaned_task_already_done_skipped(self, tmp_path: Path) -> None:
        """If the task is already done on the server, do nothing."""
        task_dict = _task_as_dict(_make_task(id="T-done", status="done"))

        complete_called = False
        fail_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal complete_called, fail_called
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if key == "GET /tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-done":
                return httpx.Response(200, json=task_dict)
            if "complete" in key:
                complete_called = True
                return httpx.Response(200, json={})
            if key.endswith("/fail"):
                fail_called = True
                return httpx.Response(200, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-done",
            role="backend",
            pid=42,
            task_ids=["T-done"],
            status="working",
        )
        orch._agents["backend-done"] = session

        orch.tick()

        assert not complete_called
        assert not fail_called


# --- Feature 2: File Ownership Enforcement ---


class TestFileOwnership:
    """Track file ownership and skip batches with conflicting files."""

    def test_skips_batch_with_conflicting_files(self, tmp_path: Path) -> None:
        """Batch with owned_files that overlap active agent is skipped."""
        # Two tasks that own the same file, in different roles
        task1 = _make_task(id="T-1", role="backend")
        task1.owned_files = ["src/main.py"]
        task2 = _make_task(id="T-2", role="qa")
        task2.owned_files = ["src/main.py"]

        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                call_count += 1
                if call_count == 1:
                    return _tasks_response(url, [_task_as_dict(task1)])
                return _tasks_response(url, [_task_as_dict(task2)])
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        orch = _build_orchestrator(tmp_path, transport)

        # First tick: spawns agent for task1, claims src/main.py
        r1 = orch.tick()
        assert len(r1.spawned) == 1
        assert "src/main.py" in orch._file_ownership

        # Second tick: task2 also needs src/main.py => skipped
        r2 = orch.tick()
        assert len(r2.spawned) == 0

    def test_releases_ownership_on_death(self, tmp_path: Path) -> None:
        """File ownership is released when an agent dies."""
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False  # process died
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        # Pre-claim through the lock manager, which is the only writer of
        # ownership: `_file_ownership` is a read-only projection of it, so an
        # assignment here would raise rather than seed anything.
        orch._lock_manager.acquire(["src/main.py"], agent_id="backend-owner", task_id="T-own", task_title="owns main")
        session = AgentSession(
            id="backend-owner",
            role="backend",
            pid=42,
            task_ids=[],  # no tasks to avoid orphan handler needing endpoints
            status="working",
        )
        orch._agents["backend-owner"] = session

        orch.tick()

        assert session.status == "dead"
        assert "src/main.py" not in orch._file_ownership

    def test_no_conflict_when_files_differ(self, tmp_path: Path) -> None:
        """Batches with non-overlapping owned_files spawn normally."""
        task1 = _make_task(id="T-1", role="backend")
        task1.owned_files = ["src/a.py"]
        task2 = _make_task(id="T-2", role="qa")
        task2.owned_files = ["src/b.py"]

        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                call_count += 1
                if call_count == 1:
                    return _tasks_response(url, [_task_as_dict(task1)])
                return _tasks_response(url, [_task_as_dict(task2)])
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        orch = _build_orchestrator(tmp_path, transport)

        r1 = orch.tick()
        assert len(r1.spawned) == 1

        r2 = orch.tick()
        assert len(r2.spawned) == 1  # no conflict, spawns fine

    # The reap path calls agent_lifecycle's own local _is_process_alive, not this
    # one; patch both bindings so the outcome no longer depends on whether the
    # real PID 99 is alive on the host (same fix as #1476's sibling test).
    @patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False)
    @patch("bernstein.core.agent_recycling._is_process_alive", return_value=False)
    def test_ownership_released_on_reap(
        self,
        _mock_alive: MagicMock,
        _mock_alive_lifecycle: MagicMock,
        tmp_path: Path,
    ) -> None:
        """File ownership released when a stale agent is reaped."""
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            heartbeat_timeout_s=60,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Use lock_manager to acquire ownership (property is now read-only)
        orch._lock_manager.acquire(
            ["src/owned.py"],
            agent_id="backend-stale",
            task_id="T-stale",
            task_title="Stale task",
        )
        session = AgentSession(
            id="backend-stale",
            role="backend",
            pid=99,
            task_ids=["T-stale"],
            heartbeat_ts=time.time() - 120,  # stale
            status="working",
        )
        orch._agents["backend-stale"] = session

        # Add fail endpoint for reaped tasks
        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if key == "POST /tasks/T-stale/fail":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )

        orch.tick()

        assert "src/owned.py" not in orch._file_ownership
        from bernstein.core.persistence.file_locks import FileLockManager

        assert FileLockManager(tmp_path).all_locks() == []

    def test_spawn_prompt_includes_file_lock_manager_ownership(self, tmp_path: Path) -> None:
        """A prompt reads ownership from the orchestrator's lock manager."""
        task = _make_task(id="T-spawn", role="backend")
        adapter = _mock_adapter()
        orch = _build_orchestrator(
            tmp_path,
            _mock_transport({"GET /tasks": httpx.Response(200, json=[_task_as_dict(task)])}),
            adapter=adapter,
        )
        # The tick releases locks no live session holds, so the owner is a live session.
        owner = AgentSession(id="qa-owner", role="qa", pid=7, task_ids=["T-owner"])
        owner.status = "working"
        owner.heartbeat_ts = time.time()
        orch._agents[owner.id] = owner
        orch._lock_manager.acquire(
            ["src/locked.py"],
            agent_id="qa-owner",
            task_id="T-owner",
            task_title="Owns locked file",
        )

        orch.tick()

        prompt = adapter.spawn.call_args.kwargs["prompt"]
        assert "src/locked.py (by qa-owner)" in prompt


# --- Feature 3: Metrics Emission ---


def _make_task_transport(
    routes: dict[str, httpx.Response],
) -> httpx.MockTransport:
    """Build a MockTransport that returns empty task lists by default."""

    def _handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        key = f"{request.method} {url.path}"
        if url.query:
            key += f"?{url.query.decode()}"
        if request.method == "GET" and url.path == "/tasks":
            return httpx.Response(200, json=[])
        return routes.get(key, httpx.Response(404))

    return httpx.MockTransport(_handler)


def _find_metrics_record(tmp_path: Path, task_id: str) -> dict[str, Any] | None:
    """Read all JSONL metrics files and return the first record matching *task_id*."""
    metrics_dir = tmp_path / ".sdd" / "metrics"
    for jf in metrics_dir.glob("*.jsonl"):
        for line in jf.read_text().strip().split("\n"):
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("task_id") == task_id:
                return record
    return None


class TestOrphanMetrics:
    """Orphaned task handling emits MetricsRecord to .sdd/metrics/."""

    def test_metrics_written_on_orphan_complete(self, tmp_path: Path) -> None:
        """Successful auto-complete writes a metrics JSONL record."""
        (tmp_path / "result.txt").write_text("ok")

        task_dict = _task_as_dict(_make_task(id="T-met", status="in_progress"))
        task_dict["completion_signals"] = [{"type": "path_exists", "value": "result.txt"}]
        task_dict["status"] = "in_progress"

        routes = {
            "GET /tasks/T-met": httpx.Response(200, json=task_dict),
            "POST /tasks/T-met/complete": httpx.Response(200, json={}),
        }
        transport = _make_task_transport(routes)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-met",
            role="backend",
            pid=42,
            task_ids=["T-met"],
            status="working",
        )
        orch._agents["backend-met"] = session

        orch.tick()

        record = _find_metrics_record(tmp_path, "T-met")
        assert record is not None, "No metrics record for T-met"
        assert record.get("task_id") == "T-met"
        assert "duration_seconds" in record or "cost_usd" in record

    def test_metrics_written_on_orphan_fail(self, tmp_path: Path) -> None:
        """Failed orphan writes a metrics record with error_type set."""
        task_dict = _task_as_dict(_make_task(id="T-fail-met", status="claimed"))
        task_dict["status"] = "claimed"

        routes = {
            "GET /tasks/T-fail-met": httpx.Response(200, json=task_dict),
            "POST /tasks/T-fail-met/fail": httpx.Response(200, json={}),
        }
        transport = _make_task_transport(routes)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        session = AgentSession(
            id="backend-failmet",
            role="backend",
            pid=42,
            task_ids=["T-fail-met"],
            status="working",
        )
        orch._agents["backend-failmet"] = session

        orch.tick()

        record = _find_metrics_record(tmp_path, "T-fail-met")
        assert record is not None, "No metrics record for T-fail-met"
        assert record.get("task_id") == "T-fail-met"


# --- TierAwareRouter wiring ---


def _make_router_with_provider() -> TierAwareRouter:
    """Create a TierAwareRouter with a single test provider."""
    router = TierAwareRouter()
    router.register_provider(
        ProviderConfig(
            name="test_provider",
            models={
                "sonnet": RouterModelConfig("sonnet", "high"),
                "opus": RouterModelConfig("opus", "max"),
            },
            tier=Tier.STANDARD,
            cost_per_1k_tokens=0.003,
        )
    )
    return router


class TestTierAwareRouterWiring:
    """Verify TierAwareRouter is wired into the orchestrator correctly."""

    def test_orchestrator_accepts_router(self, tmp_path: Path) -> None:
        router = _make_router_with_provider()
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)
        orch._router = router

        assert orch._router is router

    def test_orchestrator_constructor_with_router(self, tmp_path: Path) -> None:
        router = _make_router_with_provider()
        cfg = OrchestratorConfig(server_url="http://testserver")
        adapter = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adapter, templates_dir, tmp_path, router=router)
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, router=router)

        assert orch._router is router
        assert orch._router.state.providers["test_provider"].name == "test_provider"

    def test_record_provider_health_updates_router(self, tmp_path: Path) -> None:
        router = _make_router_with_provider()
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        cfg = OrchestratorConfig(server_url="http://testserver")
        adapter = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adapter, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, router=router)

        session = AgentSession(
            id="backend-123",
            role="backend",
            pid=42,
            provider="test_provider",
        )
        orch._record_provider_health(session, success=True, latency_ms=100.0)

        provider = router.state.providers["test_provider"]
        assert provider.health.consecutive_successes == 1
        assert provider.health.avg_latency_ms > 0

    def test_record_provider_cost_updates_router(self, tmp_path: Path) -> None:
        router = _make_router_with_provider()
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        cfg = OrchestratorConfig(server_url="http://testserver")
        adapter = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adapter, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, router=router)

        session = AgentSession(
            id="backend-123",
            role="backend",
            pid=42,
            provider="test_provider",
        )
        orch._record_provider_health(
            session,
            success=True,
            cost_usd=0.05,
            tokens=1000,
        )

        provider = router.state.providers["test_provider"]
        assert provider.cost_tracker.total_cost_usd == pytest.approx(0.05)
        assert provider.cost_tracker.total_tokens == 1000

    def test_no_router_is_noop(self, tmp_path: Path) -> None:
        """When no router is configured, health/cost recording is a no-op."""
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)
        assert orch._router is None

        session = AgentSession(
            id="backend-123",
            role="backend",
            pid=42,
            provider="x",
        )
        # Should not raise
        orch._record_provider_health(session, success=True, cost_usd=1.0, tokens=500)

    def test_loads_router_from_providers_yaml(self, tmp_path: Path) -> None:
        """TierAwareRouter auto-loads providers when providers.yaml exists."""
        config_dir = tmp_path / ".sdd" / "config"
        config_dir.mkdir(parents=True)
        providers_yaml = config_dir / "providers.yaml"
        providers_yaml.write_text(
            "providers:\n"
            "  yaml_provider:\n"
            "    tier: standard\n"
            "    cost_per_1k_tokens: 0.01\n"
            "    models:\n"
            "      opus:\n"
            "        model: opus\n"
            "        effort: max\n"
        )

        router = TierAwareRouter()
        # Router starts with no providers; constructor loads from YAML
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        cfg = OrchestratorConfig(server_url="http://testserver")
        adapter = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adapter, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, router=router)

        # The orchestrator's __init__ should have loaded from YAML
        assert "yaml_provider" in orch._router.state.providers


# --- Feature 5: Evolve Mode (idle detection + re-planning) ---


def _write_evolve_config(
    tmp_path: Path,
    *,
    enabled: bool = True,
    max_cycles: int = 0,
    budget_usd: float = 0.0,
    interval_s: int = 0,
    cycle_count: int = 0,
    last_cycle_ts: float = 0.0,
    consecutive_empty: int = 0,
    spent_usd: float = 0.0,
) -> Path:
    """Write an evolve.json config for testing."""
    runtime = tmp_path / ".sdd" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    config = {
        "enabled": enabled,
        "max_cycles": max_cycles,
        "budget_usd": budget_usd,
        "interval_s": interval_s,
        "_cycle_count": cycle_count,
        "_last_cycle_ts": last_cycle_ts,
        "_consecutive_empty": consecutive_empty,
        "_spent_usd": spent_usd,
    }
    path = runtime / "evolve.json"
    path.write_text(json.dumps(config))
    return path


def _evolve_handler(
    *,
    open_tasks: list[dict[str, object]] | None = None,
    claimed_tasks: list[dict[str, object]] | None = None,
    done_tasks: list[dict[str, object]] | None = None,
    manager_task_created: list[dict[str, object]] | None = None,
) -> httpx.MockTransport:
    """Build a transport that tracks manager task creation for evolve tests."""
    _open = open_tasks or []
    _claimed = claimed_tasks or []
    _done = done_tasks or []
    created = manager_task_created if manager_task_created is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        if request.method == "GET" and url.path == "/tasks":
            return _tasks_response(url, _open + _claimed + _done)
        if request.method == "POST" and url.path == "/tasks":
            body = json.loads(request.content)
            created.append(body)
            return httpx.Response(200, json={"id": "T-evolve-mgr"})
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler)


class TestEvolveIdleDetection:
    """Tests for _check_evolve: idle detection and re-planning trigger."""

    def test_no_evolve_config_is_noop(self, tmp_path: Path) -> None:
        """No evolve.json => evolve check silently does nothing."""
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)
        result = orch.tick()
        assert result.errors == []

    def test_evolve_disabled_is_noop(self, tmp_path: Path) -> None:
        """evolve.json with enabled=false does nothing."""
        _write_evolve_config(tmp_path, enabled=False)
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)
        result = orch.tick()
        assert result.errors == []

    def test_evolve_triggers_when_idle(self, tmp_path: Path) -> None:
        """When idle (no open/claimed tasks, no agents), creates a manager task."""
        _write_evolve_config(tmp_path, interval_s=0)
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,  # disable EvolutionCoordinator to isolate _check_evolve
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)

        # Patch out test/commit steps to avoid subprocess calls
        orch._evolve_run_tests = lambda: {"passed": 5, "failed": 0, "summary": "5 passed"}  # type: ignore[assignment]
        orch._evolve_auto_commit = lambda: False  # type: ignore[assignment]

        orch.tick()

        assert len(created) == 1
        assert created[0]["role"] == "manager"
        assert "Evolve cycle" in str(created[0]["title"])

    def test_evolve_does_not_trigger_when_tasks_open(self, tmp_path: Path) -> None:
        """Evolve does NOT trigger when there are still open tasks."""
        _write_evolve_config(tmp_path, interval_s=0)
        task = _make_task(id="T-open")
        created: list[dict[str, object]] = []
        transport = _evolve_handler(
            open_tasks=[_task_as_dict(task)],
            manager_task_created=created,
        )
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch.tick()

        assert len(created) == 0

    def test_evolve_does_not_trigger_when_agents_alive(self, tmp_path: Path) -> None:
        """Evolve does NOT trigger when agents are still running."""
        _write_evolve_config(tmp_path, interval_s=0)
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = True
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        # Inject an alive agent
        session = AgentSession(
            id="backend-busy",
            role="backend",
            pid=42,
            task_ids=["T-x"],
            status="working",
        )
        orch._agents["backend-busy"] = session

        orch.tick()

        assert len(created) == 0

    def test_evolve_stops_at_max_cycles(self, tmp_path: Path) -> None:
        """Evolve does NOT trigger after max_cycles is reached."""
        _write_evolve_config(tmp_path, max_cycles=3, cycle_count=3, interval_s=0)
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch.tick()

        assert len(created) == 0

    def test_evolve_stops_at_budget(self, tmp_path: Path) -> None:
        """Evolve does NOT trigger after budget_usd is exhausted."""
        _write_evolve_config(
            tmp_path,
            budget_usd=10.0,
            spent_usd=10.0,
            interval_s=0,
        )
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch.tick()

        assert len(created) == 0

    def test_evolve_respects_interval(self, tmp_path: Path) -> None:
        """Evolve does NOT trigger before the interval elapses."""
        _write_evolve_config(
            tmp_path,
            interval_s=9999,
            last_cycle_ts=time.time(),  # just ran
        )
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch.tick()

        assert len(created) == 0

    def test_evolve_logs_cycle_to_jsonl(self, tmp_path: Path) -> None:
        """Each evolve cycle is logged to evolve_cycles.jsonl."""
        _write_evolve_config(tmp_path, interval_s=0)
        transport = _evolve_handler()
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch._evolve_run_tests = lambda: {"passed": 0, "failed": 0, "summary": ""}  # type: ignore[assignment]
        orch._evolve_auto_commit = lambda: False  # type: ignore[assignment]

        orch.tick()

        log_path = tmp_path / ".sdd" / "metrics" / "evolve_cycles.jsonl"
        assert log_path.exists()
        entry = json.loads(log_path.read_text().strip())
        assert entry["cycle"] == 1
        assert "focus_area" in entry
        assert "timestamp" in entry

    def test_evolve_rotates_focus_areas(self, tmp_path: Path) -> None:
        """Successive cycles rotate through different focus areas."""
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch._evolve_run_tests = lambda: {"passed": 0, "failed": 0, "summary": ""}  # type: ignore[assignment]
        orch._evolve_auto_commit = lambda: False  # type: ignore[assignment]

        titles: list[str] = []
        for i in range(3):
            _write_evolve_config(tmp_path, interval_s=0, cycle_count=i)
            created.clear()
            orch.tick()
            if created:
                titles.append(str(created[0]["title"]))

        # Each cycle should have a different focus
        assert len(titles) == 3
        assert titles[0] != titles[1]

    def test_evolve_updates_cycle_count(self, tmp_path: Path) -> None:
        """After a cycle, _cycle_count is incremented in evolve.json."""
        evolve_path = _write_evolve_config(tmp_path, interval_s=0)
        transport = _evolve_handler()
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch._evolve_run_tests = lambda: {"passed": 0, "failed": 0, "summary": ""}  # type: ignore[assignment]
        orch._evolve_auto_commit = lambda: False  # type: ignore[assignment]

        orch.tick()

        updated = json.loads(evolve_path.read_text())
        assert updated["_cycle_count"] == 1
        assert updated["_last_cycle_ts"] > 0

    def test_evolve_diminishing_returns_backoff(self, tmp_path: Path) -> None:
        """After 3+ consecutive empty cycles, interval increases via backoff."""
        # 3 consecutive empty cycles with interval_s=100 => effective interval = 100 * 2 = 200
        _write_evolve_config(
            tmp_path,
            interval_s=100,
            consecutive_empty=3,
            last_cycle_ts=time.time() - 150,  # 150s ago (< 200s effective interval)
        )
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch.tick()

        # Should NOT trigger: 150s < 200s (100 * 2^1)
        assert len(created) == 0

    def test_evolve_includes_research_context(self, tmp_path: Path) -> None:
        """When Tavily research succeeds, the manager task gets market context."""
        from unittest.mock import patch

        from bernstein.core.researcher import ResearchReport, ResearchResult

        _write_evolve_config(tmp_path, interval_s=0)
        created: list[dict[str, object]] = []
        transport = _evolve_handler(manager_task_created=created)
        config = OrchestratorConfig(
            server_url="http://testserver",
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch._evolve_run_tests = lambda: {"passed": 0, "failed": 0, "summary": ""}  # type: ignore[assignment]
        orch._evolve_auto_commit = lambda: False  # type: ignore[assignment]

        fake_report = ResearchReport(
            competitors=[ResearchResult(query="q", content="CompetitorX data", timestamp=1.0)],
            searches_performed=1,
        )
        with patch("bernstein.core.researcher.run_research_sync", return_value=fake_report):
            orch.tick()

        assert len(created) == 1
        desc = str(created[0]["description"])
        assert "CompetitorX data" in desc


# --- Provider health recording and evolution metrics ---


class TestProviderHealthRecording:
    """Orchestrator records provider health feedback on done task processing."""

    def _build_with_router(self, tmp_path: Path) -> tuple[Orchestrator, MagicMock]:
        router = MagicMock(spec=TierAwareRouter)
        router.state = RouterState(providers={})
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(
                    200, json=[_task_as_dict(_make_task(id="T-done", status="done"))]
                ),
            }
        )
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=False,
        )
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, router=router)
        return orch, router

    def test_tick_records_provider_health_on_success(self, tmp_path: Path) -> None:
        orch, router = self._build_with_router(tmp_path)

        # Inject a session that owns T-done with a known provider
        session = AgentSession(
            id="backend-a",
            role="backend",
            pid=10,
            task_ids=["T-done"],
            provider="anthropic",
            status="working",
        )
        orch._agents["backend-a"] = session
        orch._task_to_session["T-done"] = "backend-a"

        orch.tick()

        router.update_provider_health.assert_called_once_with("anthropic", True, 0.0)

    def test_tick_records_provider_health_on_failure(self, tmp_path: Path) -> None:
        orch, router = self._build_with_router(tmp_path)

        # Build task JSON with completion_signals so the janitor runs
        done_task_json = _task_as_dict(_make_task(id="T-done-sig", status="done"))
        done_task_json["completion_signals"] = [{"type": "file_exists", "value": "definitely_missing_file.txt"}]

        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[done_task_json]),
            }
        )
        orch._client = httpx.Client(transport=transport, base_url="http://testserver")

        session = AgentSession(
            id="backend-c",
            role="backend",
            pid=12,
            task_ids=["T-done-sig"],
            provider="openai",
            status="working",
        )
        orch._agents["backend-c"] = session
        orch._task_to_session["T-done-sig"] = "backend-c"

        orch.tick()

        # Janitor fails (file does not exist) → success=False
        router.update_provider_health.assert_called_once_with("openai", False, 0.0)

    def test_tick_without_router_skips_health(self, tmp_path: Path) -> None:
        """No crash when router is None and a done task is processed."""
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(
                    200, json=[_task_as_dict(_make_task(id="T-done2", status="done"))]
                ),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)
        assert orch._router is None

        session = AgentSession(
            id="backend-d",
            role="backend",
            pid=13,
            task_ids=["T-done2"],
            provider="anthropic",
            status="working",
        )
        orch._agents["backend-d"] = session
        orch._task_to_session["T-done2"] = "backend-d"

        # Should not raise even without a router
        result = orch.tick()
        assert len(result.errors) == 0


class TestEvolutionMetricsRecording:
    """Orchestrator records task completion to EvolutionCoordinator."""

    def _build_with_evolution(self, tmp_path: Path) -> tuple[Orchestrator, MagicMock]:
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(
                    200, json=[_task_as_dict(_make_task(id="T-evo", status="done"))]
                ),
            }
        )
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)
        return orch, evolution

    def test_tick_records_evolution_metrics(self, tmp_path: Path) -> None:
        orch, evolution = self._build_with_evolution(tmp_path)

        session = AgentSession(
            id="backend-evo",
            role="backend",
            pid=20,
            task_ids=["T-evo"],
            provider="anthropic",
            spawn_ts=time.time() - 5.0,  # 5 seconds ago
            status="working",
        )
        orch._agents["backend-evo"] = session

        orch.tick()

        evolution.record_task_completion.assert_called_once()
        call_kwargs = evolution.record_task_completion.call_args
        assert call_kwargs.kwargs["janitor_passed"] is True
        assert call_kwargs.kwargs["duration_seconds"] >= 0.0

    def test_tick_evolution_record_failure_logged(self, tmp_path: Path) -> None:
        """If record_task_completion raises, the orchestrator catches it and does not crash."""
        orch, evolution = self._build_with_evolution(tmp_path)
        evolution.record_task_completion.side_effect = RuntimeError("db failure")

        session = AgentSession(
            id="backend-evo2",
            role="backend",
            pid=21,
            task_ids=["T-evo"],
            status="working",
        )
        orch._agents["backend-evo2"] = session

        # Must not raise
        result = orch.tick()
        assert len(result.errors) == 0
        evolution.record_task_completion.assert_called_once()

    def test_complete_agent_task_called_before_end_agent(self, tmp_path: Path) -> None:
        """complete_agent_task() is called before end_agent() so AGENT_SUCCESS metric is written."""
        import bernstein.core.metrics as _metrics_mod
        from bernstein.core.metrics import get_collector

        # Reset the global so we get a fresh collector for this test.
        _metrics_mod._default_collector = None

        orch, _evolution = self._build_with_evolution(tmp_path)
        session = AgentSession(
            id="backend-agent-task",
            role="backend",
            pid=22,
            task_ids=["T-evo"],
            spawn_ts=time.time() - 3.0,
            status="working",
        )
        orch._agents["backend-agent-task"] = session
        orch._task_to_session["T-evo"] = "backend-agent-task"

        collector = get_collector(tmp_path / ".sdd" / "metrics")
        collector.start_agent(
            agent_id="backend-agent-task",
            role="backend",
            model="sonnet",
            provider="anthropic",
        )
        collector.start_task(
            task_id="T-evo",
            role="backend",
            model="sonnet",
            provider="anthropic",
        )

        orch.tick()

        agent_m = collector._agent_metrics.get("backend-agent-task")
        assert agent_m is not None, "AgentMetrics not found in collector"
        total = agent_m.tasks_completed + agent_m.tasks_failed
        assert total == 1, (
            f"complete_agent_task() was not called: tasks_completed={agent_m.tasks_completed}, "
            f"tasks_failed={agent_m.tasks_failed}"
        )

        # Cleanup global collector so other tests are not affected.
        _metrics_mod._default_collector = None


class TestOrphanEvolutionMetrics:
    """Orphaned task handling feeds the evolution coordinator via record_task_completion."""

    def _build_with_evolution(self, tmp_path: Path) -> MagicMock:
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        evolution.execute_pending_upgrades.return_value = []
        return evolution

    def test_orphan_success_feeds_evolution(self, tmp_path: Path) -> None:
        """Successful orphan auto-complete calls evolution.record_task_completion."""
        (tmp_path / "result.txt").write_text("ok")
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        task_dict = _task_as_dict(_make_task(id="T-orp-evo", status="in_progress"))
        task_dict["completion_signals"] = [{"type": "path_exists", "value": "result.txt"}]
        task_dict["status"] = "in_progress"

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-orp-evo":
                return httpx.Response(200, json=task_dict)
            if key == "POST /tasks/T-orp-evo/complete":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        adp = adapter
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)

        session = AgentSession(
            id="backend-orp-evo",
            role="backend",
            pid=42,
            task_ids=["T-orp-evo"],
            status="working",
        )
        orch._agents["backend-orp-evo"] = session

        orch.tick()

        evolution.record_task_completion.assert_called_once()
        call_kwargs = evolution.record_task_completion.call_args
        assert call_kwargs.kwargs["janitor_passed"] is True
        assert call_kwargs.kwargs["duration_seconds"] >= 0.0

    def test_orphan_fail_feeds_evolution(self, tmp_path: Path) -> None:
        """Failed orphan (no completion signals) calls evolution.record_task_completion."""
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        task_dict = _task_as_dict(_make_task(id="T-orp-fail", status="claimed"))
        task_dict["status"] = "claimed"

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-orp-fail":
                return httpx.Response(200, json=task_dict)
            if key == "POST /tasks/T-orp-fail/fail":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adapter, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)

        session = AgentSession(
            id="backend-orp-fail",
            role="backend",
            pid=43,
            task_ids=["T-orp-fail"],
            status="working",
        )
        orch._agents["backend-orp-fail"] = session

        orch.tick()

        evolution.record_task_completion.assert_called_once()
        call_kwargs = evolution.record_task_completion.call_args
        assert call_kwargs.kwargs["janitor_passed"] is False

    def test_orphan_evolution_failure_does_not_crash(self, tmp_path: Path) -> None:
        """If evolution.record_task_completion raises for an orphan, orchestrator does not crash."""
        (tmp_path / "result.txt").write_text("ok")
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        evolution.record_task_completion.side_effect = RuntimeError("evolution down")
        task_dict = _task_as_dict(_make_task(id="T-orp-err", status="in_progress"))
        task_dict["completion_signals"] = [{"type": "path_exists", "value": "result.txt"}]
        task_dict["status"] = "in_progress"

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-orp-err":
                return httpx.Response(200, json=task_dict)
            if key == "POST /tasks/T-orp-err/complete":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adapter, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)

        session = AgentSession(
            id="backend-orp-err",
            role="backend",
            pid=44,
            task_ids=["T-orp-err"],
            status="working",
        )
        orch._agents["backend-orp-err"] = session

        # Must not raise
        result = orch.tick()
        assert len(result.errors) == 0


class TestConsecutiveTickFailureCircuitBreaker:
    """run() exits after max_consecutive_failures tick exceptions."""

    def test_run_stops_after_max_consecutive_failures(self, tmp_path: Path) -> None:
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        config = OrchestratorConfig(
            poll_interval_s=0,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)

        call_count = 0

        def always_failing_tick() -> TickResult:
            nonlocal call_count
            call_count += 1
            raise RuntimeError("tick exploded")

        orch.tick = always_failing_tick  # type: ignore[assignment]
        orch.run()

        # 10 consecutive failures → loop breaks
        assert call_count == 10


# --- New edge-case coverage ---


class TestDeadAgentFileOwnershipEdgeCases:
    """Edge cases for file ownership release and respawn after agent death."""

    def test_dead_agent_file_ownership_released(self, tmp_path: Path) -> None:
        """When an agent process dies, all its file ownership entries are removed."""
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        # Pre-claim two files for the dying agent, through the lock manager --
        # the projection is read-only. Assigning into it used to seed nothing
        # at all, which made the post-condition below vacuously true: the
        # entries were "released" because they had never been claimed.
        orch._lock_manager.acquire(
            ["src/main.py", "src/utils.py"],
            agent_id="backend-dying",
            task_id="T-dying",
            task_title="owns two files",
        )

        session = AgentSession(
            id="backend-dying",
            role="backend",
            pid=42,
            task_ids=[],  # no tasks avoids needing orphan-handler endpoints
            status="working",
        )
        orch._agents["backend-dying"] = session

        orch.tick()

        assert session.status == "dead"
        assert "src/main.py" not in orch._file_ownership
        assert "src/utils.py" not in orch._file_ownership

    def test_file_overlap_cleared_after_dead_agent_allows_respawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Spawn is blocked while an agent owns a file; after it dies the next tick spawns."""
        task1 = _make_task(id="T-owner", role="backend")
        task1.owned_files = ["src/shared.py"]
        task2 = _make_task(id="T-waiter", role="qa")
        task2.owned_files = ["src/shared.py"]

        # Reflect task1 as "in_progress" so the orphan handler skips completing it
        task1_inprog = _make_task(id="T-owner", role="backend", status="in_progress")

        tick = 0
        is_alive_flag = True

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal tick
            url = request.url
            key = f"{request.method} {url.path}"
            if request.method == "GET" and url.path == "/tasks":
                tick += 1
                if tick == 1:
                    return _tasks_response(url, [_task_as_dict(task1)])
                return _tasks_response(url, [_task_as_dict(task2)])
            if key == "GET /tasks/T-owner":
                # Orphan handler fetches the task; return it as in_progress (no signals → fail)
                return httpx.Response(200, json=_task_as_dict(task1_inprog))
            if key == "POST /tasks/T-owner/fail":
                return httpx.Response(200, json={})
            # claim endpoint and other best-effort calls
            return httpx.Response(200, json={})

        adapter = _mock_adapter()
        adapter.is_alive.side_effect = lambda session: is_alive_flag

        transport = httpx.MockTransport(handler)
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        # Tick 1: spawns agent for task1, claims src/shared.py
        r1 = orch.tick()
        assert len(r1.spawned) == 1
        assert "src/shared.py" in orch._file_ownership

        # Tick 2: task2 blocked because src/shared.py is still owned (agent alive)
        r2 = orch.tick()
        assert len(r2.spawned) == 0

        # Capture the id of the agent that owns the file before it dies
        dead_agent_id = orch._file_ownership["src/shared.py"]

        # Agent for task1 dies
        is_alive_flag = False

        # Tick 3: dead agent detected → file released → task2 can spawn
        r3 = orch.tick()
        assert len(r3.spawned) == 1
        # The dead agent must no longer own the file
        assert orch._file_ownership.get("src/shared.py") != dead_agent_id


class TestStaleHeartbeatReapingDefault:
    """An agent whose heartbeat exceeds the configured timeout is reaped and its tasks failed."""

    @patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False)
    @patch("bernstein.core.agent_recycling._is_process_alive", return_value=False)
    def test_stale_heartbeat_reaps_agent(
        self, _mock_recycle_alive: MagicMock, _mock_lifecycle_alive: MagicMock, tmp_path: Path
    ) -> None:
        """Heartbeat older than heartbeat_timeout_s triggers reaping and task failure."""
        adapter = _mock_adapter()
        config = OrchestratorConfig(
            heartbeat_timeout_s=600,
            server_url="http://testserver",
        )

        fail_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_called
            url = request.url
            key = f"{request.method} {url.path}"
            if url.query:
                key += f"?{url.query.decode()}"
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if key == "GET /tasks/T-stale":
                return httpx.Response(200, json=_task_as_dict(_make_task(id="T-stale")))
            if key == "POST /tasks":
                return httpx.Response(201, json={"id": "T-stale-retry"})
            if key == "POST /tasks/T-stale/fail":
                fail_called = True
                return httpx.Response(200, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=config)

        stale_session = AgentSession(
            id="backend-stale-hb",
            role="backend",
            pid=77,
            task_ids=["T-stale"],
            heartbeat_ts=time.time() - 700,  # 700s ago > 600s threshold
            status="working",
            # spawn_ts defaults to time.time() so wall-clock timeout won't fire
        )
        orch._agents["backend-stale-hb"] = stale_session

        result = orch.tick()

        assert "backend-stale-hb" in result.reaped
        assert stale_session.status != "working"
        assert fail_called
        adapter.kill.assert_called()


class TestAssignedTaskIdDoubleSpawn:
    """Two consecutive ticks with identical open tasks must not double-spawn agents."""

    def test_assigned_task_ids_prevents_double_spawn(self, tmp_path: Path) -> None:
        """Second tick skips batches whose tasks are already owned by alive agents."""
        task = _make_task(id="T-singleton", role="backend")

        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                call_count += 1
                # Same task returned on every tick (simulate server not yet updated)
                return _tasks_response(url, [_task_as_dict(task)])
            # claim / other endpoints
            return httpx.Response(200, json={})

        adapter = _mock_adapter()
        adapter.is_alive.return_value = True  # agent stays alive between ticks

        transport = httpx.MockTransport(handler)
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter)

        r1 = orch.tick()
        assert len(r1.spawned) == 1  # first tick spawns

        r2 = orch.tick()
        assert len(r2.spawned) == 0  # second tick skips - task already assigned

        # Only one agent should exist in total
        non_dead = [s for s in orch.active_agents.values() if s.status != "dead"]
        assert len(non_dead) == 1


class TestCriticalPathBoostFirstBatch:
    """The critical-path priority boost must feed the very first spawn batch.

    Tick 1 is a fast tick (the tick counter is incremented to 1 before the
    normal-phase modulo check, and 1 % normal_tick_phase != 0), so the
    critical path must be recomputed on fast ticks too. Before the fix the
    first batch saw an empty critical-path cache and ordered a low-priority
    dependency of a high-priority task behind unrelated fillers.
    """

    def test_first_tick_claims_critical_path_dependency_first(self, tmp_path: Path) -> None:
        """With one agent slot, tick 1 must claim the dependency of the P1 task."""
        # Filler ids sort lexicographically BEFORE the dependency id, so
        # without the boost the priority tie (all 3s) would break on task id
        # and a filler would be claimed first.
        dep = _make_task(id="T-z-dep", title="Dependency", priority=3)
        blocked = _make_task(id="T-z-blocked", title="Critical path", priority=1)
        blocked.depends_on = ["T-z-dep"]
        fillers = [_make_task(id=f"T-a-filler-{i}", title=f"Filler {i}", priority=3) for i in range(3)]
        all_tasks = [_task_as_dict(t) for t in [dep, blocked, *fillers]]

        claimed_order: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, all_tasks)
            if request.method == "POST" and url.path.endswith("/claim"):
                claimed_order.append(url.path.split("/")[2])
                return httpx.Response(200, json={})
            return httpx.Response(200, json={})

        config = OrchestratorConfig(
            max_agents=1,
            max_tasks_per_agent=1,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            server_url="http://testserver",
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=config)

        result = orch.tick()

        assert len(result.spawned) == 1
        assert claimed_order and claimed_order[0] == "T-z-dep"


class TestEvolveAutoCommitRuntimeExclusion:
    """_evolve_auto_commit stages all changes then unstages .sdd/runtime/ and .sdd/metrics/."""

    def test_evolve_auto_commit_excludes_runtime_files(self, tmp_path: Path) -> None:
        """git add -A is followed by git reset HEAD -- .sdd/runtime/ .sdd/metrics/."""
        from unittest.mock import patch

        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        status_result = MagicMock()
        status_result.stdout = "M src/bernstein/foo.py\n"
        status_result.returncode = 0

        test_result = MagicMock()
        test_result.returncode = 0

        # conventional_commit calls diff_cached_names (git diff --cached --name-only)
        # before committing; return at least one staged file so it doesn't bail out.
        diff_result = MagicMock()
        diff_result.returncode = 0
        diff_result.stdout = "src/bernstein/foo.py\n"

        completed_ok = MagicMock()
        completed_ok.returncode = 0
        completed_ok.stdout = ""

        def _fake_run(cmd: list[str], **kwargs: object) -> MagicMock:
            if cmd[:2] == ["git", "status"]:
                return status_result
            if cmd[:2] == ["git", "diff"]:
                return diff_result
            if cmd[:2] == ["uv", "run"]:
                return test_result
            return completed_ok

        with patch("subprocess.run", side_effect=_fake_run) as mock_run:
            result = orch._evolve_auto_commit()

        assert result is True

        cmds = [c.args[0] for c in mock_run.call_args_list]

        # git add -A must appear
        assert ["git", "add", "-A"] in cmds

        # git reset HEAD -- must include .sdd/runtime/ and .sdd/metrics/
        reset_calls = [c for c in cmds if c[:4] == ["git", "reset", "HEAD", "--"]]
        assert len(reset_calls) >= 1, "Expected at least one git reset HEAD -- call"
        reset_args = reset_calls[0]
        assert ".sdd/runtime/" in reset_args
        assert ".sdd/metrics/" in reset_args

        # reset must come after add
        add_idx = cmds.index(["git", "add", "-A"])
        reset_idx = next(i for i, c in enumerate(cmds) if c[:4] == ["git", "reset", "HEAD", "--"])
        assert reset_idx > add_idx


# --- _retry_or_fail_task ---


class TestRetryOrFailTask:
    """Unit tests for Orchestrator._retry_or_fail_task."""

    def _build(
        self,
        tmp_path: Path,
        task: Task,
        *,
        max_retries: int = 2,
    ) -> tuple[Orchestrator, list[dict]]:
        """Return (orchestrator, captured_post_bodies).

        The mock transport:
        - GET /tasks/{id} → returns task JSON
        - POST /tasks       → records body, returns 201
        - POST /tasks/{id}/fail → returns 200
        """
        posted: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path == f"/tasks/{task.id}":
                return httpx.Response(200, json=_task_as_dict(task))
            if request.method == "POST" and path == "/tasks":
                posted.append(request.read() and __import__("json").loads(request.content))
                return httpx.Response(201, json={"id": "NEW-001"})
            if request.method == "POST" and path.endswith("/fail"):
                return httpx.Response(200, json={})
            return httpx.Response(404, json={"detail": f"No mock for {request.method} {path}"})

        transport = httpx.MockTransport(handler)
        cfg = OrchestratorConfig(
            server_url="http://testserver",
            max_task_retries=max_retries,
        )
        orch = _build_orchestrator(tmp_path, transport, config=cfg)
        return orch, posted

    def test_first_retry_creates_new_task(self, tmp_path: Path) -> None:
        # audit-017: retry_count is the typed source of truth (no description marker).
        task = _make_task(id="T-retry", description="Do the thing.")
        orch, posted = self._build(tmp_path, task, max_retries=2)

        orch._retry_or_fail_task("T-retry", "agent crashed")

        assert len(posted) == 1
        assert posted[0]["description"] == "Do the thing."
        assert posted[0]["retry_count"] == 1

    def test_second_retry_increments_counter(self, tmp_path: Path) -> None:
        task = _make_task(id="T-retry", description="Do the thing.", retry_count=1)
        orch, posted = self._build(tmp_path, task, max_retries=2)

        orch._retry_or_fail_task("T-retry", "agent crashed again")

        assert len(posted) == 1
        assert posted[0]["description"] == "Do the thing."
        assert posted[0]["retry_count"] == 2

    def test_max_retries_exceeded_does_not_create_new_task(self, tmp_path: Path) -> None:
        task = _make_task(id="T-retry", description="Do the thing.", retry_count=2)
        orch, posted = self._build(tmp_path, task, max_retries=2)

        orch._retry_or_fail_task("T-retry", "agent crashed yet again")

        # No new task should be created
        assert posted == []

    def test_zero_max_retries_always_fails(self, tmp_path: Path) -> None:
        task = _make_task(id="T-retry", description="Do the thing.")
        orch, posted = self._build(tmp_path, task, max_retries=0)

        orch._retry_or_fail_task("T-retry", "agent crashed")

        assert posted == []

    def test_retry_preserves_task_fields(self, tmp_path: Path) -> None:
        task = _make_task(
            id="T-retry",
            role="security",
            priority=1,
            scope="large",
            complexity="high",
            description="Fix the vuln.",
        )
        orch, posted = self._build(tmp_path, task, max_retries=2)

        orch._retry_or_fail_task("T-retry", "agent crashed")

        assert len(posted) == 1
        body = posted[0]
        assert body["role"] == "security"
        assert body["priority"] == 1
        assert body["scope"] == "large"
        assert body["complexity"] == "high"
        # audit-017: title is passed through verbatim (no `[RETRY N]` prefix).
        assert body["title"] == task.title


# --- _maybe_retry_task ---


class TestMaybeRetryTask:
    """Unit tests for Orchestrator._maybe_retry_task."""

    def _build(
        self,
        tmp_path: Path,
        *,
        max_retries: int = 2,
        default_model: str | None = "mock-model",
        adapter_name: str | None = None,
    ) -> tuple[Orchestrator, list[dict]]:
        """Return (orchestrator, captured_post_bodies) with POST /tasks mocked.

        ``default_model`` is the run-level ``--model`` pin. Tests that assert
        the Claude tier ladder must pass ``default_model=None`` and a
        Claude-compatible ``adapter_name`` (e.g. ``"claude"``): a pinned model
        is carried through retries verbatim (#4274), and non-Claude adapters
        do not use the Claude tier ladder (#6605).
        """
        posted: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tasks":
                posted.append(__import__("json").loads(request.content))
                return httpx.Response(201, json={"id": "NEW-RETRY"})
            return httpx.Response(404, json={"detail": "no mock"})

        transport = httpx.MockTransport(handler)
        cfg = OrchestratorConfig(server_url="http://testserver", max_task_retries=max_retries)
        adapter = _mock_adapter()
        if adapter_name is not None:
            adapter.name.return_value = adapter_name
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=cfg, default_model=default_model)
        return orch, posted

    def test_first_retry_bumps_effort_keeps_model(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="Do work",
            description="Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
            model="sonnet",
            effort="low",
        )
        # No run-level pin on a Claude adapter: this test is about the Claude tier ladder itself.
        orch, posted = self._build(tmp_path, default_model=None, adapter_name="claude")

        result = orch._maybe_retry_task(task)

        assert result is True
        assert len(posted) == 1
        body = posted[0]
        assert body["model"] == "sonnet"  # model unchanged
        assert body["effort"] == "medium"  # low → medium

    def test_first_retry_title_unchanged(self, tmp_path: Path) -> None:
        # audit-017: retry_count tracks attempts - no `[RETRY N]` prefix on
        # title or description.
        task = Task(
            id="T-fail",
            title="Do work",
            description="Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
        )
        orch, posted = self._build(tmp_path)

        orch._maybe_retry_task(task)

        assert posted[0]["title"] == "Do work"
        assert posted[0]["description"] == "Do the thing."
        assert posted[0]["retry_count"] == 1

    def test_second_retry_escalates_model(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="[RETRY 1] Do work",
            description="[RETRY 1] Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
            model="sonnet",
            effort="medium",
            retry_count=1,
        )
        # No run-level pin on a Claude adapter: this test is about the Claude tier ladder itself.
        orch, posted = self._build(tmp_path, default_model=None, adapter_name="claude")

        result = orch._maybe_retry_task(task)

        assert result is True
        body = posted[0]
        assert body["model"] == "opus"  # sonnet → opus
        assert body["effort"] == "high"  # reset to high

    def test_max_retries_respected(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="[RETRY 2] Do work",
            description="[RETRY 2] Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
            retry_count=2,
            max_retries=2,
        )
        orch, posted = self._build(tmp_path, max_retries=2)

        result = orch._maybe_retry_task(task)

        assert result is False
        assert posted == []

    def test_already_retried_task_not_retried_again(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="Do work",
            description="Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
        )
        orch, posted = self._build(tmp_path)

        orch._maybe_retry_task(task)
        result = orch._maybe_retry_task(task)  # second call same task

        assert result is False
        assert len(posted) == 1  # only one POST made

    def test_retry_records_task_id_in_retried_set(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="Do work",
            description="Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
        )
        orch, _ = self._build(tmp_path)

        orch._maybe_retry_task(task)

        assert "T-fail" in orch._retried_task_ids

    def test_effort_capped_at_max(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="Do work",
            description="Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
            model="sonnet",
            effort="max",
        )
        orch, posted = self._build(tmp_path)

        orch._maybe_retry_task(task)

        assert posted[0]["effort"] == "max"  # already at max, stays max

    def test_haiku_escalates_to_sonnet_on_second_retry(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="[RETRY 1] Do work",
            description="[RETRY 1] Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
            model="haiku",
            effort="medium",
            retry_count=1,
        )
        # No run-level pin on a Claude adapter: this test is about the Claude tier ladder itself.
        orch, posted = self._build(tmp_path, default_model=None, adapter_name="claude")

        orch._maybe_retry_task(task)

        assert posted[0]["model"] == "sonnet"

    def test_zero_max_retries_never_retries(self, tmp_path: Path) -> None:
        task = Task(
            id="T-fail",
            title="Do work",
            description="Do the thing.",
            role="backend",
            status=TaskStatus.FAILED,
            max_retries=0,
        )
        orch, posted = self._build(tmp_path, max_retries=0)

        result = orch._maybe_retry_task(task)

        assert result is False
        assert posted == []


# --- _replenish_backlog ---


class TestReplenishBacklog:
    """Tests for Orchestrator._replenish_backlog()."""

    _RUFF_VIOLATIONS = [
        {
            "filename": "src/foo.py",
            "code": "E501",
            "message": "Line too long (92 > 88 characters)",
            "location": {"row": 10, "column": 1},
        },
        {
            "filename": "src/bar.py",
            "code": "F401",
            "message": "`os` imported but unused",
            "location": {"row": 1, "column": 1},
        },
        {
            "filename": "src/baz.py",
            "code": "E501",  # duplicate rule - should deduplicate
            "message": "Line too long (99 > 88 characters)",
            "location": {"row": 20, "column": 1},
        },
    ]

    def _build_orch_evolve(
        self,
        tmp_path: Path,
        *,
        evolve_mode: bool = True,
        open_tasks_json: list[object] | None = None,
        done_tasks_json: list[object] | None = None,
        post_handler: object = None,
    ) -> tuple[Orchestrator, list[dict[str, object]]]:
        """Build an orchestrator in evolve mode with mocked HTTP and collected POST /tasks bodies."""
        if open_tasks_json is None:
            open_tasks_json = []
        if done_tasks_json is None:
            done_tasks_json = []

        posted: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, open_tasks_json + done_tasks_json)
            if request.method == "POST" and url.path == "/tasks":
                body = json.loads(request.content)
                posted.append(body)
                return httpx.Response(201, json={"id": f"T-ruff-{len(posted)}"})
            return httpx.Response(404)

        cfg = OrchestratorConfig(
            max_agents=4,
            poll_interval_s=1,
            server_url="http://testserver",
            evolve_mode=evolve_mode,
            evolution_enabled=False,
        )
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client)
        return orch, posted

    def test_creates_tasks_from_ruff_output(self, tmp_path: Path) -> None:
        """Replenishment creates one task per unique ruff rule code (async two-phase)."""
        from unittest.mock import patch

        orch, posted = self._build_orch_evolve(tmp_path)

        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (json.dumps(self._RUFF_VIOLATIONS), "")
        mock_proc.pid = 9999

        with patch("subprocess.Popen", return_value=mock_proc):
            result = MagicMock()
            result.open_tasks = 0
            # Phase 1: submit future
            orch._replenish_backlog(result)
            assert len(posted) == 0  # no tasks yet - future is pending
            # Wait for background thread to finish
            assert orch._pending_ruff_future is not None
            orch._pending_ruff_future.result()
            # Phase 2: harvest result and create tasks
            orch._replenish_backlog(result)

        # E501 appears twice but should produce only one task; F401 = one task
        assert len(posted) == 2
        codes = {p["title"].split()[-1] for p in posted}
        assert codes == {"E501", "F401"}
        # Verify required fields
        for body in posted:
            assert body["role"] == "backend"
            assert body["priority"] == 3
            assert body["model"] == "sonnet"
            assert body["effort"] == "low"

    def test_does_not_run_when_evolve_mode_false(self, tmp_path: Path) -> None:
        """Replenishment is a no-op when evolve_mode=False."""
        from unittest.mock import patch

        orch, posted = self._build_orch_evolve(tmp_path, evolve_mode=False)

        with patch("subprocess.run") as mock_run:
            result = MagicMock()
            result.open_tasks = 0
            orch._replenish_backlog(result)
            mock_run.assert_not_called()

        assert posted == []

    def test_does_not_run_when_open_tasks_present(self, tmp_path: Path) -> None:
        """Replenishment is a no-op when there are open tasks."""
        from unittest.mock import patch

        orch, posted = self._build_orch_evolve(tmp_path)

        with patch("subprocess.run") as mock_run:
            result = MagicMock()
            result.open_tasks = 3
            orch._replenish_backlog(result)
            mock_run.assert_not_called()

        assert posted == []

    def test_caps_at_five_tasks(self, tmp_path: Path) -> None:
        """At most 5 tasks are created per replenishment cycle."""
        from unittest.mock import patch

        many_violations = [
            {
                "filename": f"src/f{i}.py",
                "code": f"E{100 + i}",
                "message": "some issue",
                "location": {"row": i, "column": 1},
            }
            for i in range(10)
        ]
        orch, posted = self._build_orch_evolve(tmp_path)

        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (json.dumps(many_violations), "")
        mock_proc.pid = 9999
        with patch("subprocess.Popen", return_value=mock_proc):
            result = MagicMock()
            result.open_tasks = 0
            orch._replenish_backlog(result)  # submit
            assert orch._pending_ruff_future is not None
            orch._pending_ruff_future.result()  # wait for thread
            orch._replenish_backlog(result)  # harvest

        assert len(posted) == 5

    def test_respects_60s_cooldown(self, tmp_path: Path) -> None:
        """After harvesting, a second submission is blocked by cooldown."""
        from unittest.mock import patch

        orch, posted = self._build_orch_evolve(tmp_path)

        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (json.dumps(self._RUFF_VIOLATIONS), "")
        mock_proc.pid = 9999
        with patch("subprocess.Popen", return_value=mock_proc):
            result = MagicMock()
            result.open_tasks = 0
            # Phase 1: submit future
            orch._replenish_backlog(result)
            assert orch._pending_ruff_future is not None
            orch._pending_ruff_future.result()  # wait for thread
            # Phase 2: harvest - creates 2 tasks
            orch._replenish_backlog(result)
            tasks_after_harvest = len(posted)
            # Phase 3: immediate retry - cooldown blocks new submission
            orch._replenish_backlog(result)

        assert tasks_after_harvest == 2
        assert len(posted) == 2  # no new tasks from the third call

    def test_cooldown_resets_after_60s(self, tmp_path: Path) -> None:
        """After 60s the replenishment runs again."""
        from unittest.mock import patch

        orch, posted = self._build_orch_evolve(tmp_path)

        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (json.dumps(self._RUFF_VIOLATIONS), "")
        mock_proc.pid = 9999
        with patch("subprocess.Popen", return_value=mock_proc):
            result = MagicMock()
            result.open_tasks = 0
            # First cycle: submit → wait → harvest
            orch._replenish_backlog(result)
            assert orch._pending_ruff_future is not None
            orch._pending_ruff_future.result()
            orch._replenish_backlog(result)
            # Fake that 61 seconds have passed
            orch._last_replenish_ts -= 61
            # Second cycle: submit → wait → harvest
            orch._replenish_backlog(result)
            assert orch._pending_ruff_future is not None
            orch._pending_ruff_future.result()
            orch._replenish_backlog(result)

        assert len(posted) == 4  # 2 unique rules × 2 cycles

    def test_tick_does_not_block_on_ruff_or_pytest(self, tmp_path: Path) -> None:
        """tick() must return in under 1 second even when ruff/pytest are slow."""
        import time
        from unittest.mock import patch

        orch, _posted = self._build_orch_evolve(tmp_path)

        def slow_popen(*_args: object, **_kwargs: object) -> object:
            m = MagicMock()

            def slow_communicate(timeout: object = None) -> tuple[str, str]:
                time.sleep(2)
                return ("[]", "")

            m.communicate = slow_communicate
            m.pid = 9999
            return m

        result = MagicMock()
        result.open_tasks = 0

        with patch("subprocess.Popen", side_effect=slow_popen):
            start = time.monotonic()
            orch._replenish_backlog(result)
            elapsed = time.monotonic() - start

            assert elapsed < 1.0, f"_replenish_backlog blocked for {elapsed:.2f}s; expected < 1s"
            # Future should be pending (submitted to thread pool, not yet complete)
            assert orch._pending_ruff_future is not None
            # Clean up inside the patch block so the thread sees the mock
            orch._pending_ruff_future.result()


# --- Per-task timeout calculation ---


def test_per_task_timeout_short_task(tmp_path: Path) -> None:
    """Small-scope work gets the fixed 15-minute timeout bucket."""
    task = Task(
        id="T-short",
        title="Short task",
        description=".",
        role="backend",
        estimated_minutes=5,
        status=TaskStatus.OPEN,
        scope=Scope.SMALL,
        complexity=Complexity.LOW,
    )
    task_dict = {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "role": task.role,
        "estimated_minutes": task.estimated_minutes,
        "status": "open",
        "scope": "small",
        "complexity": "low",
        "priority": 2,
        "depends_on": [],
        "owned_files": [],
        "assigned_agent": None,
        "result_summary": None,
        "task_type": "standard",
    }
    transport = _mock_transport(
        {
            "GET /tasks?status=open": httpx.Response(200, json=[task_dict]),
            "GET /tasks?status=done": httpx.Response(200, json=[]),
            "GET /tasks?status=failed": httpx.Response(200, json=[]),
            "GET /status": httpx.Response(200, json={"open": 1, "done": 0}),
            f"POST /tasks/{task.id}/claim": httpx.Response(200, json={}),
        }
    )
    cfg = OrchestratorConfig(
        max_agents=6,
        poll_interval_s=1,
        max_agent_runtime_s=600,
        max_tasks_per_agent=1,
        server_url="http://testserver",
    )
    orch = _build_orchestrator(tmp_path, transport, config=cfg)
    orch.tick()

    # Verify that the spawned session has the per-task timeout set
    sessions = list(orch._agents.values())
    assert sessions, "Expected one agent to be spawned"
    session = sessions[0]
    assert session.timeout_s == 900


def test_per_task_timeout_medium_bucket(tmp_path: Path) -> None:
    """Medium-scope work gets the fixed 30-minute timeout bucket."""
    task = Task(
        id="T-long",
        title="Long task",
        description=".",
        role="backend",
        estimated_minutes=60,
        status=TaskStatus.OPEN,
        scope=Scope.MEDIUM,
        complexity=Complexity.HIGH,
    )
    task_dict = {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "role": task.role,
        "estimated_minutes": task.estimated_minutes,
        "status": "open",
        "scope": "medium",
        "complexity": "high",
        "priority": 2,
        "depends_on": [],
        "owned_files": [],
        "assigned_agent": None,
        "result_summary": None,
        "task_type": "standard",
    }
    transport = _mock_transport(
        {
            "GET /tasks?status=open": httpx.Response(200, json=[task_dict]),
            "GET /tasks?status=done": httpx.Response(200, json=[]),
            "GET /tasks?status=failed": httpx.Response(200, json=[]),
            "GET /status": httpx.Response(200, json={"open": 1, "done": 0}),
            f"POST /tasks/{task.id}/claim": httpx.Response(200, json={}),
        }
    )
    cfg = OrchestratorConfig(
        max_agents=6,
        poll_interval_s=1,
        max_agent_runtime_s=600,
        max_tasks_per_agent=1,
        server_url="http://testserver",
    )
    orch = _build_orchestrator(tmp_path, transport, config=cfg)
    orch.tick()

    sessions = list(orch._agents.values())
    assert sessions, "Expected one agent to be spawned"
    session = sessions[0]
    assert session.timeout_s == 1800


def test_raised_max_agent_runtime_floor_reaches_spawn_timeout(tmp_path: Path) -> None:
    """A raised runtime floor is applied before the adapter watchdog is armed."""
    task = _make_task(id="T-floor", scope="small", complexity="low")
    task_dict = _task_as_dict(task)
    transport = _mock_transport(
        {
            "GET /tasks?status=open": httpx.Response(200, json=[task_dict]),
            "GET /tasks?status=done": httpx.Response(200, json=[]),
            "GET /tasks?status=failed": httpx.Response(200, json=[]),
            "GET /status": httpx.Response(200, json={"open": 1, "done": 0}),
            f"POST /tasks/{task.id}/claim": httpx.Response(200, json={}),
        }
    )
    cfg = OrchestratorConfig(
        max_agents=6,
        poll_interval_s=1,
        max_agent_runtime_s=5400,
        max_tasks_per_agent=1,
        server_url="http://testserver",
    )
    adapter = _mock_adapter()
    orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=cfg)

    orch.tick()

    sessions = list(orch._agents.values())
    assert sessions
    assert sessions[0].timeout_s == 5400
    assert adapter.spawn.call_args.kwargs["timeout_seconds"] == 5400


def test_reap_uses_per_session_timeout(tmp_path: Path) -> None:
    """_reap_dead_agents uses session.timeout_s when set, not config.max_agent_runtime_s."""
    cfg = OrchestratorConfig(
        max_agents=6,
        poll_interval_s=1,
        max_agent_runtime_s=600,
        server_url="http://testserver",
    )
    transport = _mock_transport(
        {
            "GET /tasks?status=open": httpx.Response(200, json=[]),
            "GET /tasks?status=done": httpx.Response(200, json=[]),
            "GET /tasks?status=failed": httpx.Response(200, json=[]),
            "GET /status": httpx.Response(200, json={"open": 0, "done": 0}),
        }
    )
    orch = _build_orchestrator(tmp_path, transport, config=cfg)

    # Inject a session with a short timeout (120s) that has been running for 130s
    session = AgentSession(id="sess-1", role="backend", pid=9999, task_ids=["T-x"])
    session.timeout_s = 120
    session.spawn_ts = time.time() - 130  # running for 130s > 120s timeout
    orch._agents[session.id] = session

    result = TickResult()
    orch._spawner.kill = MagicMock()  # type: ignore[method-assign]
    orch._reap_dead_agents(result, {})

    assert session.id in result.reaped, "Session should be reaped due to per-session timeout"


# --- Run completion summary ---


class TestRunCompletionSummary:
    """tick() writes .sdd/runtime/summary.md when all tasks are done and evolve_mode is off."""

    def _build(
        self,
        tmp_path: Path,
        *,
        done_tasks: list[dict] | None = None,
        failed_tasks: list[dict] | None = None,
    ) -> Orchestrator:
        _done = done_tasks or []
        _failed = failed_tasks or []

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, _done + _failed)
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(handler)
        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=False,
            evolution_enabled=False,
        )
        return _build_orchestrator(tmp_path, transport, config=cfg)

    def test_summary_created_when_all_tasks_done(self, tmp_path: Path) -> None:
        """summary.md is created when open=0, agents=0, evolve_mode=False."""
        done = [_task_as_dict(_make_task(id="T-1", title="Fix auth bug", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        orch.tick()

        summary_path = tmp_path / ".sdd" / "runtime" / "summary.md"
        assert summary_path.exists(), "summary.md should be created"

    def test_summary_contains_task_counts(self, tmp_path: Path) -> None:
        done = [_task_as_dict(_make_task(id=f"T-{i}", title=f"Task {i}", status="done")) for i in range(3)]
        failed = [_task_as_dict(_make_task(id="T-fail", title="Failed task", status="failed"))]
        orch = self._build(tmp_path, done_tasks=done, failed_tasks=failed)

        orch.tick()

        content = (tmp_path / ".sdd" / "runtime" / "summary.md").read_text()
        assert "**Total completed:** 3" in content
        assert "**Total failed:** 1" in content

    def test_summary_lists_task_titles(self, tmp_path: Path) -> None:
        done = [_task_as_dict(_make_task(id="T-1", title="Implement login", status="done"))]
        failed = [_task_as_dict(_make_task(id="T-2", title="Write tests", status="failed"))]
        orch = self._build(tmp_path, done_tasks=done, failed_tasks=failed)

        orch.tick()

        content = (tmp_path / ".sdd" / "runtime" / "summary.md").read_text()
        assert "Implement login" in content
        assert "Write tests" in content
        assert "*(failed)*" in content

    def test_summary_not_written_twice(self, tmp_path: Path) -> None:
        """Second tick with same state does not overwrite summary.md."""
        done = [_task_as_dict(_make_task(id="T-1", title="Task A", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        orch.tick()
        summary_path = tmp_path / ".sdd" / "runtime" / "summary.md"
        first_mtime = summary_path.stat().st_mtime

        orch.tick()
        second_mtime = summary_path.stat().st_mtime

        assert first_mtime == second_mtime, "summary.md should not be rewritten on second tick"

    def test_summary_not_created_in_evolve_mode(self, tmp_path: Path) -> None:
        """summary.md is NOT created when evolve_mode=True."""

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, [_task_as_dict(_make_task(id="T-1", status="done"))])
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(handler)
        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=True,
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, config=cfg)

        orch.tick()

        summary_path = tmp_path / ".sdd" / "runtime" / "summary.md"
        assert not summary_path.exists(), "summary.md should not be created in evolve_mode"

    def test_summary_includes_duration_and_cost(self, tmp_path: Path) -> None:
        done = [_task_as_dict(_make_task(id="T-1", title="Deploy", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        orch.tick()

        content = (tmp_path / ".sdd" / "runtime" / "summary.md").read_text()
        assert "**Wall-clock duration:**" in content
        assert "**Estimated cost:**" in content
        assert "**Files modified:**" in content


class TestShutdownFinalOnQuiescenceSelfStop:
    """Regression for the D2 openrouter final leg (2026-07-02,
    work/bernstein/proofs/d2/openrouter/attempt-final-f15a2a9e).

    Ground truth from that run: a lone manager task's agent died cleanly
    with an empty diff; `reap_dead_agents` orphan-auto-completed the task
    within the SAME tick that detected the death (spawner.log:
    ``orphan_auto_complete: task_id=d6c31deb34f7 ...``). But:

    1. The 8b "queue looks empty" mid-run retrospective read
       `tasks_by_status` fetched at the TOP of that tick - before the
       orphan auto-complete ran - so it vacuously reported "HEALTHY" /
       "Auto-completed after agent death: 0" even though the event had
       already happened moments earlier in the same tick.
    2. The A5 shutdown-final regeneration (added in aac43032) only runs
       from `run()`'s post-tick-loop code, which only executes once
       something calls `orchestrator.stop()`. But this run exited via
       `bernstein run --quiet`'s `_wait_for_run_completion()`
       (cli/run_bootstrap.py), which polls this process's HTTP server from
       a SEPARATE process and never signals it - so the orchestrator
       subprocess (launched detached via `start_new_session=True` in
       server_launch._start_spawner) just idled until the container's
       PID-namespace teardown SIGKILLed it, running no shutdown code at
       all. The final retrospective was never regenerated.

    This test drives the exact same shape through the real
    `reap_dead_agents` / orphan-auto-complete code path (like
    `TestOrphanMetrics` above) via a single `orch.tick()` call - the same
    call `orchestrator.run()`'s tick loop makes internally regardless of
    which CLI surface is waiting on it - and asserts both bugs are fixed.
    """

    def _build_manager_dies_orphan_transport(self, task_id: str) -> tuple[httpx.MockTransport, dict[str, Any]]:
        """A stateful mock server: GET reflects current state, POST .../complete mutates it.

        This lets a single tick() exercise the real race: the bulk GET
        /tasks fetched at the top of the tick sees "claimed" (pre-reap),
        while a later refetch in the SAME tick (after reap_dead_agents
        posts the completion) must see "done".
        """
        state: dict[str, Any] = {
            "id": task_id,
            "title": "Decompose goal",
            "description": "Break down the goal into child tasks.",
            "role": "manager",
            "priority": 1,
            "scope": "medium",
            "complexity": "medium",
            "estimated_minutes": 5,
            "status": "claimed",
            "depends_on": [],
            "owned_files": [],
            "assigned_agent": "manager-e7bfd5e6",
            "result_summary": None,
            "task_type": "standard",
            "retry_count": 0,
            "max_retries": 3,
        }

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, [dict(state)])
            if request.method == "GET" and url.path == f"/tasks/{task_id}":
                return httpx.Response(200, json=dict(state))
            if request.method == "GET" and url.path == f"/tasks/{task_id}/snapshots":
                return httpx.Response(200, json=[])
            if request.method == "POST" and url.path == f"/tasks/{task_id}/complete":
                state["status"] = "done"
                state["result_summary"] = (
                    "Auto-completed (no changes needed): agent manager-e7bfd5e6 exited "
                    "cleanly with empty diff (exit code 0, no signals to verify) -- task "
                    "was auto-completed because its agent died, not because the agent "
                    "reported completion itself"
                )
                return httpx.Response(200, json={})
            return httpx.Response(200, json={})

        return httpx.MockTransport(handler), state

    def test_orphan_auto_complete_self_stop_produces_unhealthy_final_retrospective(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No need to eat the real 2s settle window in a unit test.
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        task_id = "d6c31deb34f7"
        transport, state = self._build_manager_dies_orphan_transport(task_id)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False  # agent already dead when tick() runs
        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=False,
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=cfg)
        session = AgentSession(
            id="manager-e7bfd5e6",
            role="manager",
            pid=99,
            task_ids=[task_id],
            status="working",
            exit_code=0,  # clean exit -> "auto-completed, no changes needed" path
            # Long-lived so this is a genuine "no changes needed" clean exit,
            # not the suspicious fast exit that is now failed/unverified
            # (#2810/#2806). The auto-complete-after-death -> UNHEALTHY /
            # self-stop mechanics under test are the same either way.
            spawn_ts=time.time() - 300.0,
        )
        orch._agents["manager-e7bfd5e6"] = session

        orch.tick()

        # The orphan auto-complete must have actually fired within this tick.
        assert state["status"] == "done", "reap_dead_agents should have auto-completed the task"
        assert "auto-completed" in (state["result_summary"] or "").lower()

        # Bug 1 fix: the mid-run summary (8b) must reflect the SAME-TICK
        # completion, not the pre-reap "claimed" snapshot fetched at the
        # top of the tick.
        summary_content = (tmp_path / ".sdd" / "runtime" / "summary.md").read_text()
        assert "**Total completed:** 1" in summary_content

        # Bug 2 fix: quiescence self-stop must fire so shutdown-final
        # regeneration actually runs on this terminal path, without
        # depending on an external stop signal that the --quiet CLI path
        # never sends.
        assert orch._running is False, "orchestrator should self-stop once quiescence is confirmed"
        assert orch._final_retrospective_regenerated is True

        retro_content = (tmp_path / ".sdd" / "runtime" / "retrospective.md").read_text()
        assert "INTERIM" not in retro_content, "the FINAL retrospective must not be labeled interim"
        assert "**Verdict:** UNHEALTHY" in retro_content
        assert "Auto-completed after agent death | 1" in retro_content, (
            "the auto-completed-after-death task must be counted, not undercounted as 0"
        )
        assert "No issues detected; run looks healthy." not in retro_content

    def test_regeneration_is_not_duplicated_by_run_post_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`_regenerate_final_retrospective` must be idempotent: calling it again
        (as run()'s post-tick-loop code does on every normal exit) after the
        tick-level self-stop already wrote the final report must be a no-op,
        not a second write."""
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        task_id = "d6c31deb34f7"
        transport, _state = self._build_manager_dies_orphan_transport(task_id)
        adapter = _mock_adapter()
        adapter.is_alive.return_value = False
        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=False,
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=cfg)
        orch._agents["manager-e7bfd5e6"] = AgentSession(
            id="manager-e7bfd5e6",
            role="manager",
            pid=99,
            task_ids=[task_id],
            status="working",
            exit_code=0,
            # Long-lived clean exit -> genuine auto-complete path (see the
            # sibling test above); the suspicious fast exit is failed/unverified.
            spawn_ts=time.time() - 300.0,
        )

        orch.tick()
        retro_path = tmp_path / ".sdd" / "runtime" / "retrospective.md"
        first_mtime = retro_path.stat().st_mtime

        # Simulate run()'s post-tick-loop call after the while loop exits
        # because orch._running is now False.
        orch._regenerate_final_retrospective(trigger_path="tick-loop-drain")

        assert retro_path.stat().st_mtime == first_mtime, "second call must not rewrite the report"

    def test_regeneration_fires_on_later_quiescence_after_unconfirmed_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Regression for the D2 minimax leg (2026-07-02,
        work/bernstein/proofs/d2/minimax/attempt-e938bd33).

        Archived shape: tick #7 detected quiescence and wrote the summary +
        INTERIM retrospective; the settle-window refetch then found a retry
        task (open=1) so the run correctly continued. But because the whole
        8b block was gated on `not self._summary_written`, every LATER
        quiescent tick skipped quiescence handling entirely - the self-stop
        and shutdown-final regeneration never fired again, and the run
        exited with the stale tick-7 interim retrospective on disk
        (3 tasks/$0.0174 vs the real 5 rows/$0.0375).

        This test drives that exact shape: tick 1 quiesces but the settle
        refetch reveals a new open (retry) task; tick 2 quiesces for real.
        The FINAL retrospective must be regenerated on tick 2, must differ
        from the interim, and the explicit trigger log line must fire.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        def _mk(task_id: str, title: str, status: str) -> dict[str, Any]:
            return {
                "id": task_id,
                "title": title,
                "description": title,
                "role": "qa",
                "priority": 1,
                "scope": "small",
                "complexity": "low",
                "estimated_minutes": 5,
                "status": status,
                "depends_on": [],
                "owned_files": [],
                "assigned_agent": None,
                "result_summary": "done" if status == "done" else None,
                "task_type": "standard",
                "retry_count": 0,
                "max_retries": 3,
            }

        done_task = _mk("aaaa11112222", "Implement hello subcommand", "done")
        retry_task_open = _mk("bbbb33334444", "Add test for hello subcommand (retry)", "open")
        retry_task_failed = dict(retry_task_open, status="failed")

        phase = {"n": 1, "tasks_calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                phase["tasks_calls"] += 1
                if phase["n"] == 1:
                    # Fetches 1 (top-of-tick) and 2 (8b refetch) see a
                    # quiescent queue; fetch 3 (settle re-check) reveals the
                    # retry task that appeared during the settle window.
                    if phase["tasks_calls"] >= 3:
                        return _tasks_response(request.url, [done_task, retry_task_open])
                    return _tasks_response(request.url, [done_task])
                # Phase 2: the retry permanently failed; queue is truly quiescent.
                return _tasks_response(request.url, [done_task, retry_task_failed])
            return httpx.Response(200, json={})

        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=False,
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        orch._running = True  # as run() sets before its tick loop

        with caplog.at_level(logging.INFO):
            # Tick 1: quiescence detected -> summary + INTERIM retro written,
            # settle window finds the retry task -> run continues.
            orch.tick()

        retro_path = tmp_path / ".sdd" / "runtime" / "retrospective.md"
        assert orch._summary_written is True, "tick 1 must have written the run summary"
        assert orch._running is True, "tick 1 settle check must NOT self-stop (open retry task)"
        assert orch._final_retrospective_regenerated is False
        interim_content = retro_path.read_text()
        assert "INTERIM" in interim_content, "tick 1 writes the interim snapshot"
        assert "shutdown-final regeneration triggered" not in caplog.text

        with caplog.at_level(logging.INFO):
            # Tick 2: truly quiescent. Before the fix this tick skipped the
            # entire 8b block (summary already written) and the final
            # retrospective was never regenerated.
            phase["n"] = 2
            orch.tick()

        assert orch._running is False, "tick 2 must self-stop on confirmed quiescence"
        assert orch._final_retrospective_regenerated is True
        assert "shutdown-final regeneration triggered via tick-quiescence-self-stop" in caplog.text, (
            "the explicit trigger log line must fire (this missing line hid the bug twice)"
        )

        final_content = retro_path.read_text()
        assert final_content != interim_content, "final retrospective must overwrite the interim snapshot"
        assert "INTERIM" not in final_content, "the FINAL retrospective must not be labeled interim"

    def test_summary_json_reflects_final_state_not_stale_interim_quiescence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue #4223: ``summary.json`` has the same stale-interim problem the
        retrospective test above already covers, but for the machine-readable
        report instead of the human-readable one.

        Same two-tick shape as
        ``test_regeneration_fires_on_later_quiescence_after_unconfirmed_first``:
        tick 1 quiesces on a single done task and writes summary.json via the
        8b interim path, then the settle window finds a retry task so the run
        continues; tick 2 quiesces for real once the retry has permanently
        failed. Before the fix, tick 2 skipped ``_generate_run_summary``
        entirely (gated on ``_summary_written``) and nothing else ever
        rewrote summary.json, so the file shipped with the run's true
        terminal state was the tick-1 snapshot: 1 task, no failure recorded,
        even though the run went on to fail a task afterward.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        def _mk(task_id: str, title: str, status: str) -> dict[str, Any]:
            return {
                "id": task_id,
                "title": title,
                "description": title,
                "role": "qa",
                "priority": 1,
                "scope": "small",
                "complexity": "low",
                "estimated_minutes": 5,
                "status": status,
                "depends_on": [],
                "owned_files": [],
                "assigned_agent": None,
                "result_summary": "done" if status == "done" else None,
                "task_type": "standard",
                "retry_count": 0,
                "max_retries": 3,
            }

        done_task = _mk("aaaa11112222", "Implement hello subcommand", "done")
        retry_task_open = _mk("bbbb33334444", "Add test for hello subcommand (retry)", "open")
        retry_task_failed = dict(retry_task_open, status="failed")

        phase = {"n": 1, "tasks_calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                phase["tasks_calls"] += 1
                if phase["n"] == 1:
                    if phase["tasks_calls"] >= 3:
                        return _tasks_response(request.url, [done_task, retry_task_open])
                    return _tasks_response(request.url, [done_task])
                return _tasks_response(request.url, [done_task, retry_task_failed])
            return httpx.Response(200, json={})

        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=False,
            evolution_enabled=False,
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        orch._running = True  # as run() sets before its tick loop

        # Tick 1: quiescence detected -> summary.json written with the
        # interim (1-task, 0-failed) snapshot; settle window finds the
        # retry task -> run continues.
        orch.tick()

        summary_path = tmp_path / ".sdd" / "runs" / orch._run_id / "summary.json"
        interim_summary = json.loads(summary_path.read_text())
        assert interim_summary["tasks_total"] == 1, "tick 1 sees only the already-done task"
        assert interim_summary["tasks_failed"] == 0
        assert orch._summary_written is True

        # Tick 2: truly quiescent - the retry task has permanently failed.
        phase["n"] = 2
        orch.tick()

        assert orch._running is False, "tick 2 must self-stop on confirmed quiescence"
        assert orch._final_retrospective_regenerated is True

        final_summary = json.loads(summary_path.read_text())
        assert final_summary["tasks_total"] == 2, (
            "summary.json must be regenerated at shutdown to include the retry task "
            "that appeared after the interim fire"
        )
        assert final_summary["tasks_completed"] == 1
        assert final_summary["tasks_failed"] == 1, (
            "the retry task's eventual failure must reach summary.json, not just the retrospective"
        )


# --- DryRun ---


class TestDryRun:
    """dry_run=True should populate TickResult.dry_run_planned but never spawn agents."""

    def test_dry_run_populates_planned(self, tmp_path: Path) -> None:
        open_task = _task_as_dict(_make_task(id="T-1", role="backend", title="Add feature"))
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[open_task]),
            }
        )
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            server_url="http://testserver",
            dry_run=True,
        )
        orch = _build_orchestrator(tmp_path, transport, config=cfg)

        result = orch.tick()

        assert len(result.dry_run_planned) == 1
        role, title, _model, _effort = result.dry_run_planned[0]
        assert role == "backend"
        assert title == "Add feature"

    def test_dry_run_does_not_spawn_agents(self, tmp_path: Path) -> None:
        adapter = _mock_adapter()
        open_task = _task_as_dict(_make_task(id="T-1", role="backend", title="Add feature"))
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[open_task]),
            }
        )
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            server_url="http://testserver",
            dry_run=True,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=cfg)

        orch.tick()

        adapter.spawn.assert_not_called()

    def test_dry_run_false_does_spawn(self, tmp_path: Path) -> None:
        """Sanity check: without dry_run, spawn IS called for open tasks."""
        adapter = _mock_adapter()
        open_task = _task_as_dict(_make_task(id="T-1", role="backend", title="Add feature"))
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[open_task]),
                "POST /tasks/T-1/claim": httpx.Response(
                    200, json=_task_as_dict(_make_task(id="T-1", status="claimed"))
                ),
            }
        )
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            server_url="http://testserver",
            dry_run=False,
        )
        orch = _build_orchestrator(tmp_path, transport, adapter=adapter, config=cfg)

        orch.tick()

        adapter.spawn.assert_called_once()


# --- _run_evolution_cycle ---


class TestRunEvolutionCycle:
    """Unit tests for Orchestrator._run_evolution_cycle."""

    def _build_with_evolution_mock(self, tmp_path: Path) -> tuple[Orchestrator, MagicMock]:
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        evolution.execute_pending_upgrades.return_value = []
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[]),
            }
        )
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)
        # Seed a finished goal task so AutoSpawnGuard's terminal-baseline
        # check (#4226) doesn't refuse upgrade_proposal spawns in tests that
        # aren't exercising that check themselves.
        goal = Task(
            id="goal",
            title="Implement the feature",
            description="desc",
            role="backend",
            task_type=TaskType.STANDARD,
            status=TaskStatus.DONE,
        )
        orch._latest_tasks_by_id = {goal.id: goal}
        return orch, evolution

    def _make_proposal(self, proposal_id: str = "P-001", title: str = "Improve routing") -> MagicMock:
        from bernstein.evolution.detector import UpgradeCategory
        from bernstein.evolution.proposals import UpgradeStatus

        proposal = MagicMock()
        proposal.id = proposal_id
        proposal.title = title
        proposal.description = f"Description for {title}"
        proposal.status = UpgradeStatus.PENDING
        proposal.category = UpgradeCategory.MODEL_ROUTING
        return proposal

    def test_happy_path_creates_http_task_per_proposal(self, tmp_path: Path) -> None:
        """run_analysis_cycle returns proposals → POST /tasks for each."""
        posted: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tasks":
                posted.append(json.loads(request.content))
                return httpx.Response(200, json={"id": "T-new"})
            return httpx.Response(200, json=[])

        orch, evolution = self._build_with_evolution_mock(tmp_path)
        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )

        p1 = self._make_proposal("P-001", "Proposal One")
        p2 = self._make_proposal("P-002", "Proposal Two")
        evolution.run_analysis_cycle.return_value = [p1, p2]

        result = TickResult()
        orch._run_evolution_cycle(result)

        assert len(posted) == 2
        assert posted[0]["title"] == "Upgrade: Proposal One"
        assert posted[1]["title"] == "Upgrade: Proposal Two"
        assert result.errors == []

    def test_task_payload_structure(self, tmp_path: Path) -> None:
        """Posted task body has correct fields: title, description, role, priority, task_type."""
        posted: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tasks":
                posted.append(json.loads(request.content))
                return httpx.Response(200, json={"id": "T-new"})
            return httpx.Response(200, json=[])

        orch, evolution = self._build_with_evolution_mock(tmp_path)
        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )

        p = self._make_proposal("P-001", "Optimize model router")
        evolution.run_analysis_cycle.return_value = [p]

        result = TickResult()
        orch._run_evolution_cycle(result)

        assert len(posted) == 1
        body = posted[0]
        assert body["title"] == "Upgrade: Optimize model router"
        assert body["description"] == p.description
        assert body["role"] == "backend"
        assert body["priority"] == 2
        assert body["task_type"] == TaskType.UPGRADE_PROPOSAL.value

    def test_no_proposals_makes_no_http_calls(self, tmp_path: Path) -> None:
        """When run_analysis_cycle returns [], no POST /tasks calls are made."""
        posted: list[object] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tasks":
                posted.append(request)
            return httpx.Response(200, json=[])

        orch, evolution = self._build_with_evolution_mock(tmp_path)
        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )
        evolution.run_analysis_cycle.return_value = []

        result = TickResult()
        orch._run_evolution_cycle(result)

        assert posted == []
        assert result.errors == []

    def test_http_post_failure_logs_warning_and_continues(self, tmp_path: Path) -> None:
        """If one POST fails, logs warning, adds to errors, continues with remaining proposals."""
        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            if request.method == "POST" and request.url.path == "/tasks":
                call_count += 1
                if call_count == 1:
                    return httpx.Response(500, json={"detail": "server error"})
                return httpx.Response(200, json={"id": "T-new"})
            return httpx.Response(200, json=[])

        orch, evolution = self._build_with_evolution_mock(tmp_path)
        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )

        p1 = self._make_proposal("P-001", "First proposal")
        p2 = self._make_proposal("P-002", "Second proposal")
        evolution.run_analysis_cycle.return_value = [p1, p2]

        result = TickResult()
        orch._run_evolution_cycle(result)

        # Both proposals attempted
        assert call_count == 2
        # One error recorded for the failed POST
        assert len(result.errors) == 1
        assert "evolution_task:" in result.errors[0]

    def test_analysis_cycle_raises_adds_error(self, tmp_path: Path) -> None:
        """If run_analysis_cycle raises, error is added to result.errors."""
        orch, evolution = self._build_with_evolution_mock(tmp_path)
        evolution.run_analysis_cycle.side_effect = RuntimeError("analysis failed")

        result = TickResult()
        orch._run_evolution_cycle(result)

        assert len(result.errors) == 1
        assert "evolution:" in result.errors[0]
        assert "analysis failed" in result.errors[0]

    def test_auto_applied_proposals_skip_task_creation(self, tmp_path: Path) -> None:
        """Proposals already applied by execute_pending_upgrades do NOT create server tasks."""
        from bernstein.evolution.proposals import UpgradeStatus

        posted: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tasks":
                posted.append(json.loads(request.content))
                return httpx.Response(200, json={"id": "T-new"})
            return httpx.Response(200, json=[])

        orch, evolution = self._build_with_evolution_mock(tmp_path)
        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )

        # p1 was auto-applied, p2 is still pending
        p_applied = self._make_proposal("P-auto", "Auto-applied proposal")
        p_applied.status = UpgradeStatus.APPLIED
        p_pending = self._make_proposal("P-pend", "Pending proposal")
        p_pending.status = UpgradeStatus.PENDING
        evolution.run_analysis_cycle.return_value = [p_applied, p_pending]

        result = TickResult()
        orch._run_evolution_cycle(result)

        # Only the PENDING proposal should create a task - APPLIED one is skipped.
        assert len(posted) == 1
        assert posted[0]["title"] == "Upgrade: Pending proposal"
        assert result.errors == []

    def test_rejected_proposals_skip_task_creation(self, tmp_path: Path) -> None:
        """Proposals rejected during execute_pending_upgrades do NOT create server tasks."""
        from bernstein.evolution.proposals import UpgradeStatus

        posted: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tasks":
                posted.append(json.loads(request.content))
                return httpx.Response(200, json={"id": "T-new"})
            return httpx.Response(200, json=[])

        orch, evolution = self._build_with_evolution_mock(tmp_path)
        orch._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://testserver",
        )

        p_rejected = self._make_proposal("P-rej", "Rejected proposal")
        p_rejected.status = UpgradeStatus.REJECTED
        p_rolled_back = self._make_proposal("P-rb", "Rolled-back proposal")
        p_rolled_back.status = UpgradeStatus.ROLLED_BACK
        evolution.run_analysis_cycle.return_value = [p_rejected, p_rolled_back]

        result = TickResult()
        orch._run_evolution_cycle(result)

        assert posted == []
        assert result.errors == []


# --- _collect_completion_data ---


class TestExtractFromAgentLog:
    def _make_session(self, session_id: str = "sess-001") -> AgentSession:
        from bernstein.core.models import ModelConfig

        return AgentSession(id=session_id, role="backend", model_config=ModelConfig("sonnet", "high"))

    def _make_orch(self, tmp_path: Path) -> Orchestrator:
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        return _build_orchestrator(tmp_path, transport)

    def _write_log(self, tmp_path: Path, session_id: str, content: str) -> Path:
        log_dir = tmp_path / ".sdd" / "runtime"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{session_id}.log"
        log_path.write_text(content, encoding="utf-8")
        return log_path

    def test_modified_and_created_files(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        session = self._make_session("s1")
        self._write_log(
            tmp_path,
            "s1",
            ("Some output\nModified: src/foo.py\nCreated: src/bar.py\nMore output\nModified: tests/test_foo.py\n"),
        )
        result = orch._collect_completion_data(session)
        assert result["files_modified"] == ["src/foo.py", "src/bar.py", "tests/test_foo.py"]

    def test_deduplicates_file_paths(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        session = self._make_session("s2")
        self._write_log(
            tmp_path, "s2", ("Modified: src/foo.py\nModified: src/foo.py\nCreated: src/foo.py\nModified: src/bar.py\n")
        )
        result = orch._collect_completion_data(session)
        assert result["files_modified"] == ["src/foo.py", "src/bar.py"]

    def test_extracts_pytest_summary(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        session = self._make_session("s3")
        self._write_log(
            tmp_path, "s3", ("collecting ...\ntest_foo.py::test_bar PASSED\n===== 3 passed, 1 failed in 0.42s =====\n")
        )
        result = orch._collect_completion_data(session)
        assert result["test_results"] == {"summary": "===== 3 passed, 1 failed in 0.42s ====="}

    def test_log_file_does_not_exist(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        session = self._make_session("missing-session")
        result = orch._collect_completion_data(session)
        assert result == {"files_modified": [], "test_results": {}}

    def test_oserror_on_read(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        orch = self._make_orch(tmp_path)
        session = self._make_session("s4")
        log_path = tmp_path / ".sdd" / "runtime" / "s4.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("some content")
        with patch.object(log_path.__class__, "read_text", side_effect=OSError("disk error")):
            result = orch._collect_completion_data(session)
        assert result == {"files_modified": [], "test_results": {}}

    def test_empty_log_file(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        session = self._make_session("s5")
        self._write_log(tmp_path, "s5", "")
        result = orch._collect_completion_data(session)
        assert result["files_modified"] == []


# --- _check_evolve: cycle management unit tests ---


class TestCheckEvolve:
    """Direct unit tests for Orchestrator._check_evolve."""

    def _make_orch(self, tmp_path: Path) -> Orchestrator:
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            server_url="http://testserver",
            evolution_enabled=False,
        )
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True, exist_ok=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        return Orchestrator(cfg, spawner, tmp_path, client=client)

    def _patch_evolve_helpers(
        self,
        orch: Orchestrator,
        *,
        committed: bool = False,
        test_info: dict[str, object] | None = None,
    ) -> tuple[MagicMock, MagicMock, MagicMock]:
        """Patch sub-methods to avoid subprocess/git calls; return mocks."""

        _test_info = test_info or {"passed": 5, "failed": 0, "summary": "5 passed"}
        mock_run_tests = MagicMock(return_value=_test_info)
        mock_auto_commit = MagicMock(return_value=committed)
        mock_spawn_manager = MagicMock(return_value=None)
        orch._evolve_run_tests = mock_run_tests  # type: ignore[assignment]
        orch._evolve_auto_commit = mock_auto_commit  # type: ignore[assignment]
        orch._evolve_spawn_manager = mock_spawn_manager  # type: ignore[assignment]
        orch._log_evolve_cycle = MagicMock(return_value=None)  # type: ignore[assignment]
        return mock_run_tests, mock_auto_commit, mock_spawn_manager

    def test_no_evolve_json_is_noop(self, tmp_path: Path) -> None:
        """No evolve.json → _check_evolve returns without doing anything."""
        orch = self._make_orch(tmp_path)
        mock_run, mock_commit, mock_spawn = self._patch_evolve_helpers(orch)

        orch._check_evolve(TickResult(), {})

        mock_run.assert_not_called()
        mock_commit.assert_not_called()
        mock_spawn.assert_not_called()

    def test_invalid_json_is_noop(self, tmp_path: Path) -> None:
        """evolve.json with invalid JSON → no crash, no cycle triggered."""
        runtime = tmp_path / ".sdd" / "runtime"
        runtime.mkdir(parents=True)
        (runtime / "evolve.json").write_text("{not valid json!!")
        orch = self._make_orch(tmp_path)
        mock_run, _mock_commit, mock_spawn = self._patch_evolve_helpers(orch)

        orch._check_evolve(TickResult(), {})  # must not raise

        mock_run.assert_not_called()
        mock_spawn.assert_not_called()

    def test_oserror_on_read_is_noop(self, tmp_path: Path) -> None:
        """OSError reading evolve.json → no crash, no cycle triggered."""
        from unittest.mock import patch

        runtime = tmp_path / ".sdd" / "runtime"
        runtime.mkdir(parents=True)
        evolve_path = runtime / "evolve.json"
        evolve_path.write_text('{"enabled": true}')
        orch = self._make_orch(tmp_path)
        mock_run, _mock_commit, mock_spawn = self._patch_evolve_helpers(orch)

        with patch.object(evolve_path.__class__, "read_text", side_effect=OSError("disk error")):
            orch._check_evolve(TickResult(), {})  # must not raise

        mock_run.assert_not_called()
        mock_spawn.assert_not_called()

    def test_enabled_false_is_noop(self, tmp_path: Path) -> None:
        """enabled=false in evolve.json → no cycle triggered."""
        _write_evolve_config(tmp_path, enabled=False)
        orch = self._make_orch(tmp_path)
        mock_run, _mock_commit, mock_spawn = self._patch_evolve_helpers(orch)

        orch._check_evolve(TickResult(), {})

        mock_run.assert_not_called()
        mock_spawn.assert_not_called()

    def test_triggers_cycle_when_all_tasks_complete(self, tmp_path: Path) -> None:
        """When enabled and no open/claimed tasks or alive agents, cycle runs."""
        _write_evolve_config(tmp_path, interval_s=0)
        orch = self._make_orch(tmp_path)
        mock_run, mock_commit, mock_spawn = self._patch_evolve_helpers(orch)

        orch._check_evolve(TickResult(), {"done": [_make_task(id="T-1", status="done")]})

        mock_run.assert_called_once()
        mock_commit.assert_called_once()
        mock_spawn.assert_called_once()

    def test_cycle_count_increments_and_written_back(self, tmp_path: Path) -> None:
        """After a successful cycle, _cycle_count increments in evolve.json."""
        evolve_path = _write_evolve_config(tmp_path, interval_s=0, cycle_count=2)
        orch = self._make_orch(tmp_path)
        self._patch_evolve_helpers(orch)

        orch._check_evolve(TickResult(), {})

        updated = json.loads(evolve_path.read_text())
        assert updated["_cycle_count"] == 3
        assert updated["_last_cycle_ts"] > 0

    def test_focus_area_uses_cycle_count_modulo(self, tmp_path: Path) -> None:
        """Focus area passed to _evolve_spawn_manager rotates by cycle_count % len."""
        focus_areas = Orchestrator._EVOLVE_FOCUS_AREAS
        for i, expected_focus in enumerate(focus_areas):
            _write_evolve_config(tmp_path, interval_s=0, cycle_count=i)
            orch = self._make_orch(tmp_path)
            _, _, mock_spawn = self._patch_evolve_helpers(orch)

            orch._check_evolve(TickResult(), {})

            call_kwargs = mock_spawn.call_args
            assert call_kwargs is not None
            actual_focus = call_kwargs.kwargs.get("focus_area") or call_kwargs.args[1]
            assert actual_focus == expected_focus, (
                f"cycle_count={i}: expected focus={expected_focus!r}, got {actual_focus!r}"
            )

    def test_focus_area_wraps_around(self, tmp_path: Path) -> None:
        """Focus area wraps when cycle_count exceeds len(_EVOLVE_FOCUS_AREAS)."""
        areas = Orchestrator._EVOLVE_FOCUS_AREAS
        wrap_cycle = len(areas)  # should map back to index 0
        _write_evolve_config(tmp_path, interval_s=0, cycle_count=wrap_cycle)
        orch = self._make_orch(tmp_path)
        _, _, mock_spawn = self._patch_evolve_helpers(orch)

        orch._check_evolve(TickResult(), {})

        call_kwargs = mock_spawn.call_args
        actual_focus = call_kwargs.kwargs.get("focus_area") or call_kwargs.args[1]
        assert actual_focus == areas[0]

    def test_spawn_manager_receives_cycle_number_and_test_summary(self, tmp_path: Path) -> None:
        """_evolve_spawn_manager is called with correct cycle_number and test_summary."""
        _write_evolve_config(tmp_path, interval_s=0, cycle_count=4)
        orch = self._make_orch(tmp_path)
        _, _, mock_spawn = self._patch_evolve_helpers(
            orch, test_info={"passed": 7, "failed": 1, "summary": "7 passed, 1 failed"}
        )

        orch._check_evolve(TickResult(), {})

        mock_spawn.assert_called_once()
        kwargs = mock_spawn.call_args.kwargs
        assert kwargs["cycle_number"] == 5
        assert kwargs["test_summary"] == "7 passed, 1 failed"

    def test_consecutive_empty_resets_when_committed(self, tmp_path: Path) -> None:
        """If committed=True, _consecutive_empty resets to 0."""
        evolve_path = _write_evolve_config(tmp_path, interval_s=0, consecutive_empty=5)
        orch = self._make_orch(tmp_path)
        self._patch_evolve_helpers(orch, committed=True)

        orch._check_evolve(TickResult(), {})

        updated = json.loads(evolve_path.read_text())
        assert updated["_consecutive_empty"] == 0

    def test_consecutive_empty_increments_when_no_changes(self, tmp_path: Path) -> None:
        """If nothing committed and no done tasks, _consecutive_empty increments."""
        evolve_path = _write_evolve_config(tmp_path, interval_s=0, consecutive_empty=2)
        orch = self._make_orch(tmp_path)
        self._patch_evolve_helpers(orch, committed=False)

        # tasks_by_status has no "done" key → tasks_completed = 0
        orch._check_evolve(TickResult(), {})

        updated = json.loads(evolve_path.read_text())
        assert updated["_consecutive_empty"] == 3


# --- Parallel verification ---


class TestParallelVerification:
    """verify_task_completion() calls for multiple done tasks run concurrently."""

    def test_multiple_done_tasks_verified_concurrently(self, tmp_path: Path) -> None:
        """Multiple done tasks with signals are verified in parallel.

        Each verify call blocks on a shared barrier that only releases once
        all 4 calls have arrived. A serial implementation would leave the
        first call waiting at the barrier alone, so the bounded wait below
        raises ``BrokenBarrierError`` for it instead of hanging the shard;
        genuine parallel execution releases the barrier immediately. This
        proves overlap directly rather than inferring it from elapsed
        wall-clock time, which flakes under ordinary CI scheduling noise
        (see #4248).
        """
        import threading
        from unittest.mock import patch

        num_tasks = 4
        barrier = threading.Barrier(num_tasks, timeout=5.0)

        def parallel_verify(task: object, workdir: object) -> tuple[bool, list[str]]:
            barrier.wait()
            return (True, [])

        task_dicts = []
        for i in range(num_tasks):
            t = _make_task(id=f"T-par-{i}", status="done")
            td = _task_as_dict(t)
            td["completion_signals"] = [{"type": "path_exists", "value": "x"}]
            task_dicts.append(td)
        tasks_with_signals = [Task.from_dict(td) for td in task_dicts]

        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=task_dicts),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        # Patch the symbol the janitor enqueue actually submits to the pool.
        # #2990 moved the completion dispatch seam from ``verify_task`` to
        # ``verify_task_completion`` so an artifact-mode task resolves to the
        # receipt path; a code_diff task still reaches ``verify_task`` beneath
        # it. Patching the retired name binds nothing.
        with patch("bernstein.core.tasks.task_lifecycle.verify_task_completion", side_effect=parallel_verify):
            result = TickResult()
            orch._process_completed_tasks(tasks_with_signals, result)

        # All 4 tasks verified. This is only possible because the barrier
        # released, which requires all 4 verify calls to have been in
        # flight at once.
        assert len(result.verified) == num_tasks


# --- Parallel verification ---


class TestProcessCompletedTasksParallel:
    """_process_completed_tasks runs verify_task_completion() concurrently."""

    def test_multiple_done_tasks_verified_concurrently(self, tmp_path: Path) -> None:
        """Verification for N done tasks must run in parallel, not serially.

        We mock verify_task_completion to sleep 0.2 s per task.  With 4 tasks
        the serial total would be >= 0.8 s; the parallel total (max_workers=4)
        should be well under 0.5 s.
        """
        import time
        from unittest.mock import patch

        SLEEP = 0.2
        N = 4

        task_dicts = []
        for i in range(N):
            t = _make_task(id=f"T-par-{i}", status="done")
            d = _task_as_dict(t)
            d["status"] = "done"
            d["completion_signals"] = [{"type": "path_exists", "value": "x.txt"}]
            task_dicts.append(d)

        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=task_dicts),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        # Record the [start, end) interval of every verify call. Proving
        # parallelism by total wall-clock is unreliable on a loaded CI runner
        # (shard-level oversubscription can serialize threads and inflate the
        # elapsed time past the serial baseline). Instead assert the calls
        # OVERLAP: with a real thread pool every call starts before the first
        # one returns, so the peak number of concurrently-open intervals must
        # exceed one. That signal is immune to absolute scheduler slowness.
        import threading

        lock = threading.Lock()
        intervals: list[tuple[float, float]] = []

        def slow_verify(task: object, workdir: object) -> tuple[bool, list[str]]:
            begin = time.monotonic()
            time.sleep(SLEEP)
            with lock:
                intervals.append((begin, time.monotonic()))
            return True, []

        # See the sibling test: the dispatch seam is ``verify_task_completion``
        # since #2990.
        with patch("bernstein.core.tasks.task_lifecycle.verify_task_completion", side_effect=slow_verify):
            tick_result = TickResult()
            orch._process_completed_tasks([Task.from_dict(d) for d in task_dicts], tick_result)

        # All tasks verified successfully
        assert len(tick_result.verified) == N
        assert tick_result.verification_failures == []
        assert len(intervals) == N

        # Peak concurrency: sweep the interval endpoints and count how many
        # calls were open at once. Serial execution peaks at 1; a working
        # thread pool peaks at >= 2 (here up to N).
        events: list[tuple[float, int]] = []
        for begin, end in intervals:
            events.append((begin, 1))
            events.append((end, -1))
        events.sort()
        open_now = 0
        peak = 0
        for _ts, delta in events:
            open_now += delta
            peak = max(peak, open_now)
        assert peak >= 2, f"Expected concurrent verification (peak >= 2), got peak={peak}"


class TestComputeTotalSpentCache:
    """Tests for mtime-based caching in _compute_total_spent."""

    def test_no_reparse_when_files_unchanged(self, tmp_path: Path) -> None:
        """Second call with unchanged files must not re-parse them."""
        from unittest.mock import patch

        import pytest
        from bernstein.core.orchestrator import _compute_total_spent, _total_spent_cache

        from bernstein.core import tick_pipeline as pipeline_mod

        metrics_dir = tmp_path / ".sdd" / "metrics"
        metrics_dir.mkdir(parents=True)
        jsonl = metrics_dir / "cost_efficiency_agent1.jsonl"
        jsonl.write_text('{"value": 0.05, "labels": {"task_id": "t1"}}\n{"value": 0.10, "labels": {"task_id": "t2"}}\n')

        _total_spent_cache.clear()

        first = _compute_total_spent(tmp_path)
        assert first == pytest.approx(0.15)

        # Second call: _parse_file_total should not be called at all.
        with patch.object(pipeline_mod, "_parse_file_total", wraps=pipeline_mod._parse_file_total) as mock_parse:
            second = _compute_total_spent(tmp_path)
            assert second == pytest.approx(0.15)
            mock_parse.assert_not_called()

    def test_reparsed_after_modification(self, tmp_path: Path) -> None:
        """Cache is invalidated when a file's mtime changes."""
        import time as _time

        import pytest
        from bernstein.core.orchestrator import _compute_total_spent, _total_spent_cache

        metrics_dir = tmp_path / ".sdd" / "metrics"
        metrics_dir.mkdir(parents=True)
        jsonl = metrics_dir / "cost_efficiency_agent1.jsonl"
        jsonl.write_text('{"value": 0.05, "labels": {"task_id": "t1"}}\n')

        _total_spent_cache.clear()

        first = _compute_total_spent(tmp_path)
        assert first == pytest.approx(0.05)

        _time.sleep(0.01)
        jsonl.write_text('{"value": 0.05, "labels": {"task_id": "t1"}}\n{"value": 0.20, "labels": {"task_id": "t3"}}\n')

        second = _compute_total_spent(tmp_path)
        assert second == pytest.approx(0.25)

    def test_empty_metrics_dir(self, tmp_path: Path) -> None:
        """Returns 0.0 when no cost_efficiency files exist."""
        from bernstein.core.orchestrator import _compute_total_spent, _total_spent_cache

        metrics_dir = tmp_path / ".sdd" / "metrics"
        metrics_dir.mkdir(parents=True)
        _total_spent_cache.clear()

        assert _compute_total_spent(tmp_path) == pytest.approx(0.0)


# --- Metrics wiring ---


class TestMetricsWiring:
    """Verify the operational MetricsCollector is correctly wired in the orchestrator.

    Each test resets the global _default_collector singleton so tests are isolated.
    """

    def _reset_collector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import bernstein.core.metric_collector as _mc

        monkeypatch.setattr(_mc, "_default_collector", None)

    def test_spawn_records_start_task_for_each_task(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """start_task() is called for every task in the spawned batch."""
        self._reset_collector(monkeypatch)

        task1 = _make_task(id="T-m1", role="backend")
        task2 = _make_task(id="T-m2", role="backend")
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(
                    200,
                    json=[
                        _task_as_dict(task1),
                        _task_as_dict(task2),
                    ],
                ),
                "POST /tasks/T-m1/claim": httpx.Response(200, json=_task_as_dict(task1)),
                "POST /tasks/T-m2/claim": httpx.Response(200, json=_task_as_dict(task2)),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)
        orch.tick()

        from bernstein.core.metrics import get_collector

        collector = get_collector(tmp_path / ".sdd" / "metrics")
        assert "T-m1" in collector._task_metrics
        assert "T-m2" in collector._task_metrics

    def test_process_completed_tasks_calls_complete_task(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """complete_task() is called for each done task, setting end_time and success."""
        self._reset_collector(monkeypatch)

        done_task = _make_task(id="T-done-ct", status="done")
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[_task_as_dict(done_task)]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        from bernstein.core.metrics import get_collector

        collector = get_collector(tmp_path / ".sdd" / "metrics")
        # Pre-register the task so complete_task() finds it
        collector.start_task("T-done-ct", "backend", "sonnet", "claude")

        orch.tick()

        tm = collector._task_metrics["T-done-ct"]
        assert tm.end_time is not None
        # No completion_signals → janitor_passed=True
        assert tm.success is True
        assert tm.janitor_passed is True

    def test_process_completed_tasks_calls_end_agent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """end_agent() is called when the session is found for a done task."""
        self._reset_collector(monkeypatch)

        done_task = _make_task(id="T-done-ea", status="done")
        transport = _mock_transport(
            {
                "GET /tasks?status=open": httpx.Response(200, json=[]),
                "GET /tasks?status=done": httpx.Response(200, json=[_task_as_dict(done_task)]),
            }
        )
        orch = _build_orchestrator(tmp_path, transport)

        from bernstein.core.metrics import get_collector

        collector = get_collector(tmp_path / ".sdd" / "metrics")
        collector.start_agent("sess-ea", "backend", "sonnet", "claude")
        collector.start_task("T-done-ea", "backend", "sonnet", "claude")

        session = AgentSession(
            id="sess-ea",
            role="backend",
            pid=55,
            task_ids=["T-done-ea"],
            status="working",
        )
        orch._agents["sess-ea"] = session
        orch._task_to_session["T-done-ea"] = "sess-ea"

        orch.tick()

        am = collector._agent_metrics["sess-ea"]
        assert am.end_time is not None

    def test_wall_clock_reap_records_end_agent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """end_agent() is called for agents reaped by wall-clock timeout."""
        self._reset_collector(monkeypatch)

        adapter = _mock_adapter()
        adapter.is_alive.return_value = True
        config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            max_agent_runtime_s=60,
            server_url="http://testserver",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return httpx.Response(200, json=[])
            if url.path == "/tasks/T-wct":
                return httpx.Response(200, json=_task_as_dict(_make_task(id="T-wct")))
            if request.method == "POST" and url.path.startswith("/tasks/T-wct"):
                return httpx.Response(200, json={})
            if request.method == "POST" and url.path == "/tasks":
                return httpx.Response(201, json={"id": "T-retry"})
            return httpx.Response(404)

        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), adapter=adapter, config=config)

        from bernstein.core.metrics import get_collector

        collector = get_collector(tmp_path / ".sdd" / "metrics")
        collector.start_agent("sess-wct", "backend", "sonnet", "claude")

        timeout_session = AgentSession(
            id="sess-wct",
            role="backend",
            pid=88,
            task_ids=["T-wct"],
            spawn_ts=time.time() - 200,  # 200s > 60s limit → wall-clock reap
            heartbeat_ts=time.time() - 130,  # >120s ago so extension logic doesn't kick in, <900s so no heartbeat reap
            status="working",
        )
        orch._agents["sess-wct"] = timeout_session

        orch.tick()

        assert "sess-wct" in orch._agents
        am = collector._agent_metrics.get("sess-wct")
        assert am is not None, "end_agent() was not called for wall-clock-reaped agent"
        assert am.end_time is not None


# --- Evolution agent-lifetime recording ---


class TestEvolutionAgentLifetimeRecording:
    """Evolution coordinator receives agent-lifetime metrics from all reaping paths."""

    def _build_with_evolution(
        self,
        tmp_path: Path,
        transport: httpx.MockTransport,
    ) -> tuple[Orchestrator, MagicMock]:
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        evolution.record_task_completion.return_value = None
        evolution.record_agent_lifetime.return_value = None
        evolution.run_analysis_cycle.return_value = []
        evolution.execute_pending_upgrades.return_value = []
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            max_agent_runtime_s=300,
            heartbeat_timeout_s=60,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        adp = _mock_adapter()
        adp.is_alive.return_value = True
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)
        return orch, evolution

    def test_normal_completion_records_agent_lifetime(self, tmp_path: Path) -> None:
        """_process_completed_tasks calls record_agent_lifetime on evolution coordinator."""
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(_make_task(id="T-lt", status="done"))]),
            }
        )
        orch, evolution = self._build_with_evolution(tmp_path, transport)
        session = AgentSession(
            id="sess-lt",
            role="backend",
            pid=10,
            task_ids=["T-lt"],
            spawn_ts=time.time() - 30.0,
            status="working",
        )
        orch._agents["sess-lt"] = session
        orch._task_to_session["T-lt"] = "sess-lt"

        orch.tick()

        evolution.record_agent_lifetime.assert_called_once()
        kw = evolution.record_agent_lifetime.call_args.kwargs
        assert kw["agent_id"] == "sess-lt"
        assert kw["role"] == "backend"
        assert kw["lifetime_seconds"] >= 0.0

    def test_multi_task_agent_lifetime_recorded_once(self, tmp_path: Path) -> None:
        """When an agent owns two tasks that both complete in the same tick,
        record_agent_lifetime is called exactly once."""
        done_tasks = [
            _task_as_dict(_make_task(id="T-lt1", status="done")),
            _task_as_dict(_make_task(id="T-lt2", status="done")),
        ]
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=done_tasks),
            }
        )
        orch, evolution = self._build_with_evolution(tmp_path, transport)
        session = AgentSession(
            id="sess-multi",
            role="backend",
            pid=11,
            task_ids=["T-lt1", "T-lt2"],
            spawn_ts=time.time() - 20.0,
            status="working",
        )
        orch._agents["sess-multi"] = session
        orch._task_to_session["T-lt1"] = "sess-multi"
        orch._task_to_session["T-lt2"] = "sess-multi"

        orch.tick()

        # Lifetime should be recorded exactly once even though two tasks completed
        assert evolution.record_agent_lifetime.call_count == 1

    def test_wall_clock_reap_records_agent_lifetime(self, tmp_path: Path) -> None:
        """_reap_dead_agents (wall-clock path) calls record_agent_lifetime."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                return httpx.Response(200, json=[])
            if request.url.path == "/tasks/T-wlt":
                return httpx.Response(200, json=_task_as_dict(_make_task(id="T-wlt")))
            if request.method == "POST":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            max_agent_runtime_s=60,  # short timeout
            server_url="http://testserver",
            evolution_enabled=True,
        )
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        evolution.record_agent_lifetime.return_value = None
        evolution.record_task_completion.return_value = None
        evolution.run_analysis_cycle.return_value = []
        evolution.execute_pending_upgrades.return_value = []

        adp = _mock_adapter()
        adp.is_alive.return_value = True
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(
            transport=_paginated_transport(httpx.MockTransport(handler)), base_url="http://testserver"
        )
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)

        session = AgentSession(
            id="sess-wlt",
            role="qa",
            pid=55,
            task_ids=["T-wlt"],
            spawn_ts=time.time() - 200,  # exceeds 60s limit
            heartbeat_ts=time.time() - 130,  # >120s so extension logic doesn't kick in
            status="working",
        )
        orch._agents["sess-wlt"] = session

        orch.tick()

        evolution.record_agent_lifetime.assert_called()
        kw = evolution.record_agent_lifetime.call_args.kwargs
        assert kw["agent_id"] == "sess-wlt"
        assert kw["role"] == "qa"
        assert kw["tasks_completed"] == 0  # timed out before completing

    @patch("bernstein.core.agents.agent_lifecycle._is_process_alive", return_value=False)
    @patch("bernstein.core.agent_recycling._is_process_alive", return_value=False)
    def test_heartbeat_reap_records_agent_lifetime(
        self, _mock_recycle_alive: MagicMock, _mock_lifecycle_alive: MagicMock, tmp_path: Path
    ) -> None:
        """_reap_dead_agents (heartbeat path) calls record_agent_lifetime."""
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            max_agent_runtime_s=9999,
            heartbeat_timeout_s=30,
            server_url="http://testserver",
            evolution_enabled=True,
        )
        from bernstein.core.evolution import EvolutionCoordinator

        evolution = MagicMock(spec=EvolutionCoordinator)
        evolution.record_agent_lifetime.return_value = None
        evolution.record_task_completion.return_value = None
        evolution.run_analysis_cycle.return_value = []
        evolution.execute_pending_upgrades.return_value = []

        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, evolution=evolution)

        stale_session = AgentSession(
            id="sess-hbt",
            role="security",
            pid=66,
            task_ids=[],
            spawn_ts=time.time() - 50,
            heartbeat_ts=time.time() - 60,  # stale: 60s > 30s timeout
            status="working",
        )
        orch._agents["sess-hbt"] = stale_session

        orch.tick()

        evolution.record_agent_lifetime.assert_called()
        kw = evolution.record_agent_lifetime.call_args.kwargs
        assert kw["agent_id"] == "sess-hbt"
        assert kw["role"] == "security"
        assert kw["tasks_completed"] == 0  # heartbeat-reaped

    def test_lifetime_failure_does_not_crash(self, tmp_path: Path) -> None:
        """If record_agent_lifetime raises, the orchestrator silently suppresses it."""
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(_make_task(id="T-lf", status="done"))]),
            }
        )
        orch, evolution = self._build_with_evolution(tmp_path, transport)
        evolution.record_agent_lifetime.side_effect = RuntimeError("db offline")

        session = AgentSession(
            id="sess-lf",
            role="backend",
            pid=77,
            task_ids=["T-lf"],
            spawn_ts=time.time() - 10,
            status="working",
        )
        orch._agents["sess-lf"] = session

        # Must not raise and must not produce errors
        result = orch.tick()
        assert len(result.errors) == 0


# ---------------------------------------------------------------------------
# Bulletin board integration
# ---------------------------------------------------------------------------


class TestOrchestratorBulletinIntegration:
    """Bulletin board is wired into the single-cell Orchestrator lifecycle."""

    def _build_with_bulletin(
        self,
        tmp_path: Path,
        transport: httpx.MockTransport,
    ) -> tuple[Orchestrator, BulletinBoard]:
        from bernstein.core.bulletin import BulletinBoard

        board = BulletinBoard()
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=3,
            server_url="http://testserver",
        )
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, bulletin=board)
        return orch, board

    def test_bulletin_property_returns_board(self, tmp_path: Path) -> None:
        """Orchestrator.bulletin returns the injected BulletinBoard."""

        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        orch, board = self._build_with_bulletin(tmp_path, transport)
        assert orch.bulletin is board

    def test_bulletin_none_when_not_provided(self, tmp_path: Path) -> None:
        """Orchestrator.bulletin is None when no board is injected."""
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        orch = _build_orchestrator(tmp_path, transport)
        assert orch.bulletin is None

    def test_run_started_posted_on_run(self, tmp_path: Path) -> None:
        """run() posts 'run started' to the bulletin board before the loop."""

        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        orch, board = self._build_with_bulletin(tmp_path, transport)

        # Patch dry_run so run() exits after one tick
        orch._config = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=0,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=3,
            server_url="http://testserver",
            dry_run=True,
        )
        orch.run()

        statuses = [m.content for m in board.read_by_type("status")]
        assert any("run started" in s for s in statuses)

    def test_task_completed_posted_to_bulletin(self, tmp_path: Path) -> None:
        """A done task that passes janitor verification posts a 'task completed' status."""

        done_task = _make_task(id="T-bb1", title="BB task", status="done")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(done_task)]),
            }
        )

        orch, board = self._build_with_bulletin(tmp_path, transport)
        orch._processed_done_tasks = collections.OrderedDict()  # ensure not pre-processed

        orch.tick()

        contents = [m.content for m in board.read_by_type("status")]
        assert any("task completed" in c and "T-bb1" in c for c in contents)

    def test_task_failed_janitor_posts_alert(self, tmp_path: Path) -> None:
        """A done task that fails janitor verification posts an alert."""

        done_task = _make_task(id="T-bb2", title="Fail task", status="done")
        # Add a completion signal that will fail (file does not exist)
        done_task = Task(
            id=done_task.id,
            title=done_task.title,
            description=done_task.description,
            role=done_task.role,
            priority=done_task.priority,
            scope=done_task.scope,
            complexity=done_task.complexity,
            status=done_task.status,
            completion_signals=[CompletionSignal(type="file_exists", value="/nonexistent/path/file.txt")],
        )

        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(done_task)]),
            }
        )

        orch, board = self._build_with_bulletin(tmp_path, transport)
        orch.tick()

        # Either a 'task completed' or 'task failed janitor' alert should be posted
        all_msgs = board.read_since(0.0)
        assert len(all_msgs) > 0

    def test_no_bulletin_no_crash(self, tmp_path: Path) -> None:
        """_post_bulletin is a no-op when no board is configured."""
        done_task = _make_task(id="T-bb3", title="No board task", status="done")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(done_task)]),
            }
        )

        orch = _build_orchestrator(tmp_path, transport)
        assert orch.bulletin is None
        # Should not raise
        result = orch.tick()
        assert len(result.errors) == 0

    def test_run_summary_posted_to_bulletin(self, tmp_path: Path) -> None:
        """When all tasks are done and no agents are alive, a run complete message is posted."""
        from bernstein.core.bulletin import BulletinBoard

        done_task = _make_task(id="T-bb4", title="Done summary task", status="done")
        transport = _mock_transport(
            {
                "GET /tasks": httpx.Response(200, json=[_task_as_dict(done_task)]),
            }
        )

        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=1,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=3,
            server_url="http://testserver",
            evolve_mode=False,
        )
        board = BulletinBoard()
        adp = _mock_adapter()
        templates_dir = tmp_path / "templates" / "roles"
        templates_dir.mkdir(parents=True)
        spawner = AgentSpawner(adp, templates_dir, tmp_path)
        client = httpx.Client(transport=transport, base_url="http://testserver")
        orch = Orchestrator(cfg, spawner, tmp_path, client=client, bulletin=board)

        orch.tick()

        # The run summary bulletin should have been posted
        status_msgs = [m.content for m in board.read_by_type("status")]
        assert any("run complete" in c for c in status_msgs)


# --- Adaptive polling backoff ---


class TestAdaptivePollingBackoff:
    """Adaptive backoff in the run loop: idle ticks double the sleep, active ticks reset it."""

    def _make_orch(self, tmp_path: Path, poll_interval_s: int = 3) -> Orchestrator:
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        cfg = OrchestratorConfig(
            max_agents=6,
            poll_interval_s=poll_interval_s,
            heartbeat_timeout_s=120,
            max_tasks_per_agent=3,
            server_url="http://testserver",
        )
        return _build_orchestrator(tmp_path, transport, config=cfg)

    def test_idle_ticks_double_sleep_up_to_30s(self, tmp_path: Path, monkeypatch: object) -> None:
        orch = self._make_orch(tmp_path, poll_interval_s=3)
        sleep_calls: list[float] = []

        monkeypatch.setattr(orch, "_pace", lambda s: sleep_calls.append(float(s)))

        call_count = 0

        def fake_tick() -> TickResult:
            nonlocal call_count
            call_count += 1
            if call_count >= 5:
                orch._running = False
            return TickResult()  # idle: no spawned, no verified

        monkeypatch.setattr(orch, "tick", fake_tick)
        monkeypatch.setattr(orch, "_has_active_agents", lambda: False)
        monkeypatch.setattr(orch, "_drain_before_cleanup", lambda: None)
        monkeypatch.setattr(orch, "_cleanup", lambda: None)
        orch.run()

        # After each idle tick, sleep doubles: 6, 12, 24, 24 (cap at 8x), 24.
        # ``_pace`` is the loop's own seam, so this list is the schedule and
        # nothing else - no sleep performed elsewhere in the process can
        # enter it.
        assert sleep_calls == [
            pytest.approx(6.0),
            pytest.approx(12.0),
            pytest.approx(24.0),
            pytest.approx(24.0),
            pytest.approx(24.0),
        ]

    def test_active_tick_resets_sleep_to_poll_interval(self, tmp_path: Path, monkeypatch: object) -> None:
        orch = self._make_orch(tmp_path, poll_interval_s=3)
        sleep_calls: list[float] = []

        monkeypatch.setattr(orch, "_pace", lambda s: sleep_calls.append(float(s)))

        call_count = 0

        def fake_tick() -> TickResult:
            nonlocal call_count
            call_count += 1
            if call_count >= 4:
                orch._running = False
            r = TickResult()
            if call_count == 3:
                r.spawned.append("agent-1")  # active tick: work was done
            return r

        monkeypatch.setattr(orch, "tick", fake_tick)
        # Prevent drain loop and post-loop cleanup from generating extra sleeps.
        # run() has: while _running or _has_active_agents(), then
        # _drain_before_cleanup() and _cleanup() which also call time.sleep.
        monkeypatch.setattr(orch, "_has_active_agents", lambda: False)
        monkeypatch.setattr(orch, "_drain_before_cleanup", lambda: None)
        monkeypatch.setattr(orch, "_cleanup", lambda: None)
        orch.run()

        # tick 1 (idle) → sleep 6, tick 2 (idle) → sleep 12,
        # tick 3 (active, resets) → sleep 3, tick 4 (idle, stops loop) → sleep 6
        assert sleep_calls == [6.0, 12.0, 3.0, 6.0]

    def test_pacing_record_excludes_sleeps_the_loop_did_not_perform(self, tmp_path: Path, monkeypatch: object) -> None:
        """A sleep performed by anything else must not read as a pacing decision.

        ``time.sleep`` is one function object for the whole process. Before the
        loop had its own seam, a test that patched it recorded every sleep any
        code performed while ``run()`` was on the stack - CPython reaps a
        finished subprocess with a 1ms/2ms/4ms/8ms busy-wait, so on a machine
        where a startup subprocess outlived the first tick those four values
        were the first four entries and the schedule assertions read them
        instead of the loop's own. Here a tick sleeps like that on purpose: the
        record must still hold only what the loop paced.
        """
        orch = self._make_orch(tmp_path, poll_interval_s=3)
        paced: list[float] = []
        monkeypatch.setattr(orch, "_pace", lambda s: paced.append(float(s)))

        call_count = 0

        def fake_tick() -> TickResult:
            nonlocal call_count
            call_count += 1
            # Stands in for CPython's subprocess reaping busy-wait.
            for delay in (0.001, 0.002, 0.004, 0.008):
                time.sleep(delay)
            if call_count >= 2:
                orch._running = False
            return TickResult()

        monkeypatch.setattr(orch, "tick", fake_tick)
        monkeypatch.setattr(orch, "_has_active_agents", lambda: False)
        monkeypatch.setattr(orch, "_drain_before_cleanup", lambda: None)
        monkeypatch.setattr(orch, "_cleanup", lambda: None)
        orch.run()

        assert paced == [pytest.approx(6.0), pytest.approx(12.0)]

    def test_idle_multiplier_field_exists(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        assert hasattr(orch, "_idle_multiplier")
        assert orch._idle_multiplier == 1


# --- Reverse task-to-session index ---


class TestReverseTaskSessionIndex:
    """_task_to_session provides O(1) lookup from task_id to agent_id."""

    def _make_orch(self, tmp_path: Path) -> Orchestrator:
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[])})
        return _build_orchestrator(tmp_path, transport)

    def test_find_session_returns_correct_session(self, tmp_path: Path) -> None:
        """_find_session_for_task returns the session that owns the task."""
        orch = self._make_orch(tmp_path)
        session = AgentSession(id="backend-x", role="backend", task_ids=["T-x1", "T-x2"])
        orch._agents["backend-x"] = session
        orch._task_to_session["T-x1"] = "backend-x"
        orch._task_to_session["T-x2"] = "backend-x"

        assert orch._find_session_for_task("T-x1") is session
        assert orch._find_session_for_task("T-x2") is session

    def test_find_session_returns_none_for_unknown_task(self, tmp_path: Path) -> None:
        """_find_session_for_task returns None when task is not in the index."""
        orch = self._make_orch(tmp_path)
        assert orch._find_session_for_task("T-missing") is None

    def test_find_session_returns_none_after_release(self, tmp_path: Path) -> None:
        """After _release_task_to_session, the task is no longer findable."""
        orch = self._make_orch(tmp_path)
        session = AgentSession(id="backend-y", role="backend", task_ids=["T-y1"])
        orch._agents["backend-y"] = session
        orch._task_to_session["T-y1"] = "backend-y"

        orch._release_task_to_session(["T-y1"])

        assert orch._find_session_for_task("T-y1") is None

    def test_release_only_removes_specified_tasks(self, tmp_path: Path) -> None:
        """_release_task_to_session removes only the listed task IDs."""
        orch = self._make_orch(tmp_path)
        session_a = AgentSession(id="agent-a", role="backend", task_ids=["T-a1"])
        session_b = AgentSession(id="agent-b", role="backend", task_ids=["T-b1"])
        orch._agents["agent-a"] = session_a
        orch._agents["agent-b"] = session_b
        orch._task_to_session["T-a1"] = "agent-a"
        orch._task_to_session["T-b1"] = "agent-b"

        orch._release_task_to_session(["T-a1"])

        assert orch._find_session_for_task("T-a1") is None
        assert orch._find_session_for_task("T-b1") is session_b

    def test_release_empty_list_is_noop(self, tmp_path: Path) -> None:
        """_release_task_to_session with empty list leaves index unchanged."""
        orch = self._make_orch(tmp_path)
        session = AgentSession(id="agent-c", role="backend", task_ids=["T-c1"])
        orch._agents["agent-c"] = session
        orch._task_to_session["T-c1"] = "agent-c"

        orch._release_task_to_session([])

        assert orch._find_session_for_task("T-c1") is session

    def test_release_unknown_task_ids_is_safe(self, tmp_path: Path) -> None:
        """_release_task_to_session with unknown IDs does not raise."""
        orch = self._make_orch(tmp_path)
        # Should not raise even when task_ids are not in the index
        orch._release_task_to_session(["T-phantom"])
        assert orch._task_to_session == {}


# ---------------------------------------------------------------------------
# Manager queue review trigger (#333f)
# ---------------------------------------------------------------------------


class TestShouldTriggerManagerReview:
    """Tests for Orchestrator._should_trigger_manager_review."""

    def _make_orch(self, tmp_path: Path) -> Orchestrator:
        transport = _mock_transport({})
        return _build_orchestrator(tmp_path, transport)

    def test_triggers_when_completions_reach_threshold(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = orch._MANAGER_REVIEW_COMPLETION_THRESHOLD  # == THRESHOLD
        assert orch._should_trigger_manager_review(failed_count=0) is True

    def test_triggers_when_completions_exceed_threshold(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = 10
        assert orch._should_trigger_manager_review(failed_count=0) is True

    def test_does_not_trigger_when_below_threshold_no_failures(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = 2  # < THRESHOLD
        assert orch._should_trigger_manager_review(failed_count=0) is False

    def test_triggers_on_any_failure(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = 0
        assert orch._should_trigger_manager_review(failed_count=1) is True

    def test_triggers_on_stall_after_previous_review(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = 0
        # Simulate a review that happened long enough ago to exceed the stall guard
        orch._last_review_ts = time.time() - (orch._MANAGER_REVIEW_STALL_S + 60)
        assert orch._should_trigger_manager_review(failed_count=0) is True

    def test_does_not_trigger_stall_when_no_prior_review(self, tmp_path: Path) -> None:
        """Stall guard only fires after a previous review (last_review_ts > 0)."""
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = 0
        orch._last_review_ts = 0.0  # no prior review
        assert orch._should_trigger_manager_review(failed_count=0) is False

    def test_does_not_trigger_stall_when_recent_review(self, tmp_path: Path) -> None:
        orch = self._make_orch(tmp_path)
        orch._completions_since_review = 0
        orch._last_review_ts = time.time() - 60  # only 1 minute ago
        assert orch._should_trigger_manager_review(failed_count=0) is False


# ---------------------------------------------------------------------------
# Manager queue review corrections (#333f)
# ---------------------------------------------------------------------------


class TestRunManagerQueueReview:
    """Tests for Orchestrator._run_manager_queue_review - mocked ManagerAgent."""

    def _make_orch(self, tmp_path: Path, transport: httpx.MockTransport) -> Orchestrator:
        return _build_orchestrator(tmp_path, transport)

    def _make_correction_result(
        self,
        corrections: list[dict],  # type: ignore[type-arg]
        reasoning: str = "test reasoning",
    ):  # type: ignore[no-untyped-def]
        from bernstein.core.manager import QueueCorrection, QueueReviewResult

        parsed_corrections = [
            QueueCorrection(
                action=c["action"],
                task_id=c.get("task_id"),
                new_role=c.get("new_role"),
                new_priority=c.get("new_priority"),
                reason=c.get("reason", ""),
                new_task=c.get("new_task"),
            )
            for c in corrections
        ]
        return QueueReviewResult(corrections=parsed_corrections, reasoning=reasoning)

    def test_resets_counters_and_sets_last_review_ts(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from bernstein.core.manager import QueueReviewResult

        transport = _mock_transport({})
        orch = self._make_orch(tmp_path, transport)
        orch._completions_since_review = 5
        orch._failures_since_review = 2

        skipped_result = QueueReviewResult(corrections=[], reasoning="skipped", skipped=True)
        with patch("bernstein.core.manager.ManagerAgent") as mock_cls:
            mock_agent = MagicMock()
            mock_agent.review_queue_sync.return_value = skipped_result
            mock_cls.return_value = mock_agent
            orch._run_manager_queue_review()

        assert orch._completions_since_review == 0
        assert orch._failures_since_review == 0
        assert orch._last_review_ts > 0

    def test_reassign_sends_patch_with_new_role(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        patched: list[tuple[str, dict]] = []  # type: ignore[type-arg]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "PATCH":
                patched.append((request.url.path, json.loads(request.content)))
                return httpx.Response(200, json={"id": "t1", "status": "open", "role": "frontend"})
            return httpx.Response(200, json=[])

        transport = httpx.MockTransport(handler)
        orch = self._make_orch(tmp_path, transport)
        # Create role template so validation accepts 'frontend'
        (tmp_path / "templates" / "roles" / "frontend").mkdir(parents=True, exist_ok=True)
        (tmp_path / "templates" / "roles" / "frontend" / "system_prompt.md").write_text("# Frontend\n")

        result = self._make_correction_result(
            [{"action": "reassign", "task_id": "t1", "new_role": "frontend", "reason": "CSS work"}]
        )
        with patch("bernstein.core.manager.ManagerAgent") as mock_cls:
            mock_agent = MagicMock()
            mock_agent.review_queue_sync.return_value = result
            mock_cls.return_value = mock_agent
            orch._run_manager_queue_review()

        assert len(patched) == 1
        path, body = patched[0]
        assert path == "/tasks/t1"
        assert body == {"role": "frontend"}

    def test_cancel_sends_post_to_cancel_endpoint(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        posted: list[tuple[str, dict]] = []  # type: ignore[type-arg]

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "POST" and url.path.endswith("/cancel"):
                posted.append((url.path, json.loads(request.content)))
                return httpx.Response(200, json={"id": "t2", "status": "cancelled"})
            return httpx.Response(200, json=[])

        transport = httpx.MockTransport(handler)
        orch = self._make_orch(tmp_path, transport)

        result = self._make_correction_result([{"action": "cancel", "task_id": "t2", "reason": "stalled > 5 min"}])
        with patch("bernstein.core.manager.ManagerAgent") as mock_cls:
            mock_agent = MagicMock()
            mock_agent.review_queue_sync.return_value = result
            mock_cls.return_value = mock_agent
            orch._run_manager_queue_review()

        assert len(posted) == 1
        path, body = posted[0]
        assert path == "/tasks/t2/cancel"
        assert body["reason"] == "stalled > 5 min"

    def test_change_priority_sends_patch_with_priority(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        patched: list[tuple[str, dict]] = []  # type: ignore[type-arg]

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "PATCH":
                patched.append((url.path, json.loads(request.content)))
                return httpx.Response(200, json={"id": "t3", "status": "open", "priority": 1})
            return httpx.Response(200, json=[])

        transport = httpx.MockTransport(handler)
        orch = self._make_orch(tmp_path, transport)

        result = self._make_correction_result(
            [{"action": "change_priority", "task_id": "t3", "new_priority": 1, "reason": "urgent"}]
        )
        with patch("bernstein.core.manager.ManagerAgent") as mock_cls:
            mock_agent = MagicMock()
            mock_agent.review_queue_sync.return_value = result
            mock_cls.return_value = mock_agent
            orch._run_manager_queue_review()

        assert len(patched) == 1
        path, body = patched[0]
        assert path == "/tasks/t3"
        assert body == {"priority": 1}

    def test_add_task_sends_post_to_tasks(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        posted: list[tuple[str, dict]] = []  # type: ignore[type-arg]

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "POST" and url.path == "/tasks":
                posted.append((url.path, json.loads(request.content)))
                return httpx.Response(201, json={"id": "new-t", "status": "open"})
            return httpx.Response(200, json=[])

        transport = httpx.MockTransport(handler)
        orch = self._make_orch(tmp_path, transport)

        result = self._make_correction_result(
            [
                {
                    "action": "add_task",
                    "new_task": {
                        "title": "Write E2E tests",
                        "role": "qa",
                        "description": "Add E2E test suite",
                        "priority": 2,
                    },
                    "reason": "missing coverage",
                }
            ]
        )
        with patch("bernstein.core.manager.ManagerAgent") as mock_cls:
            mock_agent = MagicMock()
            mock_agent.review_queue_sync.return_value = result
            mock_cls.return_value = mock_agent
            orch._run_manager_queue_review()

        assert len(posted) == 1
        path, body = posted[0]
        assert path == "/tasks"
        assert body["title"] == "Write E2E tests"
        assert body["role"] == "qa"

    def test_skipped_result_applies_no_corrections(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from bernstein.core.manager import QueueReviewResult

        requests_made: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_made.append(f"{request.method} {request.url.path}")
            return httpx.Response(200, json=[])

        transport = httpx.MockTransport(handler)
        orch = self._make_orch(tmp_path, transport)

        skipped = QueueReviewResult(corrections=[], reasoning="budget < 10%", skipped=True)
        with patch("bernstein.core.manager.ManagerAgent") as mock_cls:
            mock_agent = MagicMock()
            mock_agent.review_queue_sync.return_value = skipped
            mock_cls.return_value = mock_agent
            orch._run_manager_queue_review()

        # No PATCH/POST/cancel calls - only the ManagerAgent was invoked
        assert not any(m for m in requests_made if "PATCH" in m or "cancel" in m)


def test_record_live_costs_enforces_max_cost_per_agent(tmp_path: Path) -> None:
    """_record_live_costs should kill agents that exceed the per-session cost cap."""
    config = OrchestratorConfig(
        max_agents=2,
        poll_interval_s=1,
        heartbeat_timeout_s=60,
        server_url="http://testserver",
        max_cost_per_agent=0.001,
    )
    transport = _mock_transport({})
    orch = _build_orchestrator(tmp_path, transport=transport, config=config)
    session = AgentSession(
        id="agent-cap",
        role="backend",
        task_ids=["task-cap"],
        status="working",
    )
    session.tokens_used = 1000  # Sonnet estimate exceeds the 0.001 USD cap
    orch._agents[session.id] = session
    orch._spawner.kill = MagicMock()
    orch._release_file_ownership = MagicMock()
    orch._release_task_to_session = MagicMock()
    orch._record_provider_health = MagicMock()

    with (
        patch("bernstein.core.orchestrator.retry_or_fail_task") as mock_retry,
        patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop"),
    ):
        orch._record_live_costs()

    assert session.id in orch._cost_cap_killed_agents
    assert session.status == "dead"
    orch._spawner.kill.assert_called_once()
    mock_retry.assert_called_once()


def test_orchestrator_honors_external_bernstein_run_id(tmp_path: Path) -> None:
    """An externally-set BERNSTEIN_RUN_ID (exported by run.py before the
    orchestrator starts) must be adopted as the orchestrator's run id, not
    overwritten with a fresh timestamp -- otherwise phase results and
    per-agent instrumentation land under two different run directories."""
    import os

    transport = _mock_transport({})
    with patch.dict(os.environ, {"BERNSTEIN_RUN_ID": "external-run-42"}, clear=False):
        orch = _build_orchestrator(tmp_path, transport=transport)
        assert orch._run_id == "external-run-42"
        assert os.environ["BERNSTEIN_RUN_ID"] == "external-run-42"


def test_orchestrator_generates_run_id_when_env_unset(tmp_path: Path) -> None:
    """Without an external BERNSTEIN_RUN_ID the orchestrator still generates
    a timestamp id and exports it for spawned-agent instrumentation."""
    import os

    transport = _mock_transport({})
    env = {k: v for k, v in os.environ.items() if k != "BERNSTEIN_RUN_ID"}
    with patch.dict(os.environ, env, clear=True):
        orch = _build_orchestrator(tmp_path, transport=transport)
        assert orch._run_id
        assert os.environ["BERNSTEIN_RUN_ID"] == orch._run_id


def test_kill_agent_for_cost_cap_reaps_heartbeat_loop(tmp_path: Path) -> None:
    """The cost-cap forced-kill path must reap the session's backgrounded
    heartbeat shell loop (Defect-10) so it does not outlive the agent."""
    config = OrchestratorConfig(
        max_agents=2,
        poll_interval_s=1,
        heartbeat_timeout_s=60,
        server_url="http://testserver",
        max_cost_per_agent=0.001,
    )
    transport = _mock_transport({})
    orch = _build_orchestrator(tmp_path, transport=transport, config=config)
    session = AgentSession(
        id="agent-cap-reap",
        role="backend",
        task_ids=["task-cap"],
        status="working",
    )
    session.tokens_used = 1000
    orch._agents[session.id] = session
    orch._spawner.kill = MagicMock()
    orch._release_file_ownership = MagicMock()
    orch._release_task_to_session = MagicMock()
    orch._record_provider_health = MagicMock()

    with (
        patch("bernstein.core.orchestrator.retry_or_fail_task"),
        patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop") as reap,
    ):
        orch._record_live_costs()

    orch._spawner.kill.assert_called_once()
    reap.assert_called_once()
    assert reap.call_args.args[1] is session
    assert reap.call_args.kwargs["reason"] == "cost_cap_kill"


def test_handle_anomaly_signal_kill_reaps_heartbeat_loop(tmp_path: Path) -> None:
    """The anomaly kill_agent path must reap the session's backgrounded
    heartbeat shell loop (Defect-10) so it does not outlive the agent."""
    import time as _time

    from bernstein.core.cost_anomaly import AnomalySignal

    transport = _mock_transport({})
    orch = _build_orchestrator(tmp_path, transport=transport)
    session = AgentSession(id="agent-anomaly", role="backend", status="working")
    orch._agents[session.id] = session
    orch._spawner.kill = MagicMock()

    signal = AnomalySignal(
        rule="burn_rate",
        severity="critical",
        action="kill_agent",
        agent_id=session.id,
        task_id=None,
        message="burn rate exceeded",
        details={},
        timestamp=_time.time(),
    )

    with patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop") as reap:
        orch._handle_anomaly_signal(signal)

    orch._spawner.kill.assert_called_once_with(session)
    reap.assert_called_once()
    assert reap.call_args.args[1] is session
    assert reap.call_args.kwargs["reason"] == "anomaly_kill"


def test_record_live_costs_accumulates_from_tokens_sidecar(tmp_path: Path) -> None:
    """Ledger spent_usd must accumulate from the .tokens sidecar (bug item-7).

    openai_agents sessions never populate ``session.tokens_used``; before the
    fix the run ledger's spent_usd stayed 0.0 all run. Simulated session cost
    (sidecar rows) must flow into the tracker: spent_usd > 0 and equal to the
    priced sum of the sidecar tokens, delta-safe across repeated ticks.
    """
    from bernstein.core.cost.cost_tracker import estimate_cost

    transport = _mock_transport({})
    orch = _build_orchestrator(tmp_path, transport=transport)
    session = AgentSession(
        id="agent-sidecar",
        role="backend",
        task_ids=["task-sidecar"],
        status="working",
    )
    assert session.tokens_used == 0  # openai_agents path: never populated
    orch._agents[session.id] = session

    sidecar = tmp_path / ".sdd" / "runtime" / f"{session.id}.tokens"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        '{"ts": 1.0, "in": 1000, "out": 500}\n{"ts": 2.0, "in": 2000, "out": 1500}\n',
        encoding="utf-8",
    )

    with patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop"):
        orch._record_live_costs()
    expected = estimate_cost("sonnet", 3000, 2000)
    assert expected > 0
    status = orch._cost_tracker.status()
    assert status.spent_usd > 0
    assert status.spent_usd == pytest.approx(expected)

    # Delta-safe: a second tick over the same sidecar adds nothing.
    with patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop"):
        orch._record_live_costs()
    assert orch._cost_tracker.status().spent_usd == pytest.approx(expected)

    # New sidecar rows increment by exactly the newly-priced delta.
    with sidecar.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 3.0, "in": 500, "out": 250}\n')
    with patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop"):
        orch._record_live_costs()
    expected_total = estimate_cost("sonnet", 3500, 2250)
    assert orch._cost_tracker.status().spent_usd == pytest.approx(expected_total)


def test_record_live_costs_falls_back_to_session_tokens(tmp_path: Path) -> None:
    """Providers without a sidecar still meter via session.tokens_used."""
    from bernstein.core.cost.cost_tracker import estimate_cost

    transport = _mock_transport({})
    orch = _build_orchestrator(tmp_path, transport=transport)
    session = AgentSession(
        id="agent-legacy",
        role="backend",
        task_ids=["task-legacy"],
        status="working",
    )
    session.tokens_used = 4000
    orch._agents[session.id] = session

    with patch("bernstein.core.agents.heartbeat._reap_session_heartbeat_loop"):
        orch._record_live_costs()
    assert orch._cost_tracker.status().spent_usd == pytest.approx(estimate_cost("sonnet", 4000, 0))


def test_build_notification_manager_includes_seed_webhooks() -> None:
    """Seed-level webhooks should be threaded into NotificationManager targets."""
    from bernstein.core.orchestrator import _build_notification_manager

    seed = SimpleNamespace(
        notify=SimpleNamespace(webhook_url="https://legacy.example/hook", on_complete=True, on_failure=False),
        webhooks=(SimpleNamespace(url="https://events.example/hook", events=("task.completed", "task.failed")),),
    )
    manager = _build_notification_manager(seed)
    assert manager is not None
    targets = manager._targets  # pyright: ignore[reportPrivateUsage]
    assert len(targets) == 2
    assert any(t.url == "https://legacy.example/hook" and t.events == ["run.completed"] for t in targets)
    assert any(
        t.url == "https://events.example/hook" and t.events == ["task.completed", "task.failed"] for t in targets
    )


def test_build_notification_manager_includes_desktop_target() -> None:
    """Desktop notify config should create a local task lifecycle target."""
    from bernstein.core.orchestrator import _build_notification_manager

    seed = SimpleNamespace(
        notify=SimpleNamespace(webhook_url=None, on_complete=True, on_failure=True, desktop=True),
        webhooks=(),
        smtp=None,
    )

    manager = _build_notification_manager(seed)
    assert manager is not None
    targets = manager._targets  # pyright: ignore[reportPrivateUsage]
    assert any(t.type == "desktop" and t.events == ["task.completed", "task.failed"] for t in targets)


# --- Defect 29: self-stop ordering race (D2 MiniMax re-proof) -------------


class TestSelfStopOrderingDrain:
    """Defect 29 (2026-07-02, work/bernstein/proofs/d2/minimax/attempt-83808a8a).

    Regression for the run-summary firing BEFORE the post-/complete chain
    (task_done -> ``_reap_and_cleanup_session`` -> ``_apply_janitor_verdict_action``)
    had drained for the just-completed tasks. On MiniMax-M2.7-highspeed's
    ~40 s child runtimes, the orchestrator's ``open_tasks == active_agents == 0``
    predicate fired the run-summary in the same poll cycle that first
    detected quiescence, but before ``process_completed_tasks`` had run the
    chain for the children - so ``generate_retrospective`` was skipped (no
    chain-registered completion) and no merge-to-main happened before
    self-stop.

    The fix introduces a drain counter (incremented when a task is first
    seen in done/failed state, decremented once ``_processed_done_tasks``
    contains it AND its session is dead/None). The summary gate now waits
    on that counter reaching zero.
    """

    def _build(
        self,
        tmp_path: Path,
        *,
        done_tasks: list[dict] | None = None,
        failed_tasks: list[dict] | None = None,
    ) -> Orchestrator:
        _done = done_tasks or []
        _failed = failed_tasks or []

        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if request.method == "GET" and url.path == "/tasks":
                return _tasks_response(url, _done + _failed)
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(handler)
        cfg = OrchestratorConfig(
            server_url="http://testserver",
            evolve_mode=False,
            evolution_enabled=False,
        )
        return _build_orchestrator(tmp_path, transport, config=cfg)

    @pytest.mark.parametrize("passes", [True, False])
    def test_refetch_records_each_verdict_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passes: bool
    ) -> None:
        """The final refetch repeats an earlier result and adds a newly done task."""
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")
        monkeypatch.setenv("BERNSTEIN_JANITOR_REOPEN_MAX", "0")
        early = _task_as_dict(_make_task(id="early", status="done"))
        late = _task_as_dict(_make_task(id="late", status="done"))
        late["completion_signals"] = [{"type": "path_exists", "value": "result.txt"}]
        if passes:
            (tmp_path / "result.txt").write_text("done")
        failed = _task_as_dict(_make_task(id="failed", status="failed"))
        initial = iter([[early]])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                return _tasks_response(request.url, next(initial, [early, late, failed]))
            if request.method == "POST" and request.url.path == "/tasks/late/fail":
                late["status"] = "failed"
            return httpx.Response(200, json={})

        cfg = OrchestratorConfig(server_url="http://testserver", evolve_mode=False, evolution_enabled=False)
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        result = orch.tick()

        expected = ["early", "late"] if passes else ["early"]
        assert result.verified == expected
        assert [tid for tid, _ in result.verification_failures] == ([] if passes else ["late"])
        events = [json.loads(line) for line in orch._recorder.path.read_text().splitlines()]
        assert [e["task_id"] for e in events if e["event"] == "task_completed"] == expected
        failures = [(e["task_id"], e["failed_signals"]) for e in events if e["event"] == "task_verification_failed"]
        assert failures == result.verification_failures
        if not passes:
            assert "result.txt" in failures[0][1][0]
        assert "failed" in orch._processed_done_tasks

    @pytest.mark.parametrize(
        ("case", "action", "failure"),
        [
            ("gate_error", "reopen", "verification_gate_exception"),
            ("merge_reopen", "reopen", "merge_back_failed"),
            ("merge_exhausted", "fail", "merge_back_failed"),
            ("merge_success", "close", None),
            ("review", None, None),
        ],
    )
    def test_late_completion_waits_for_verification_and_merge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, action: str | None, failure: str | None
    ) -> None:
        """A provisional pass must not survive an interrupted gate or a rejected merge."""
        from bernstein.core.approval import ApprovalGate
        from bernstein.core.git.git_pr import MergeResult
        from bernstein.core.quality.quality_gates import QualityGatesConfig

        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")
        monkeypatch.setenv("BERNSTEIN_JANITOR_REOPEN_MAX", "0" if case == "merge_exhausted" else "1")
        early, accepted, late = [
            _task_as_dict(_make_task(id=tid, status="done")) for tid in ("early", "accepted", "late")
        ]
        first = iter([[early]])
        posts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                return _tasks_response(request.url, next(first, [early, accepted, late]))
            if request.method == "POST" and request.url.path.startswith("/tasks/late/"):
                posts.append(request.url.path.split("/")[-1])
                late["status"] = {"reopen": "open", "fail": "failed", "close": "closed"}[posts[-1]]
            return httpx.Response(200, json={})

        cfg = OrchestratorConfig(server_url="http://testserver", merge_strategy="direct", evolution_enabled=False)
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        session = AgentSession(id="worker", role="backend", task_ids=["late"], status="dead", exit_code=0)
        orch._agents[session.id] = session
        orch._task_to_session["late"] = session.id
        if case == "gate_error":
            orch._quality_gate_config = QualityGatesConfig(enabled=True)
            gate = MagicMock(spec=orch._gate_coalescer.run, side_effect=OSError("unavailable input"))
            monkeypatch.setattr(orch._gate_coalescer, "run", gate)
        if case == "review":
            orch._approval_gate = MagicMock(spec=ApprovalGate)
            orch._approval_gate.evaluate.return_value = SimpleNamespace(approved=False, rejected=False)
        merge = MergeResult(success=case == "merge_success", conflicting_files=[])
        with (
            patch.object(orch._spawner, "reap_completed_agent", return_value=merge) as reap,
            patch.object(orch._spawner, "cleanup_worktree"),
        ):
            result = orch.tick()

        expected = ["early", "accepted"] if failure else ["early", "accepted", "late"]
        assert result.verified == expected
        assert result.verification_failures == ([("late", [failure])] if failure else [])
        assert posts == ([action] if action else [])
        assert reap.call_count == (0 if case == "gate_error" else 1)
        events = [json.loads(line) for line in orch._recorder.path.read_text().splitlines()]
        assert [e["task_id"] for e in events if e["event"] == "task_completed"] == expected
        assert [e["task_id"] for e in events if e["event"] == "task_merged"] == (["late"] if action == "close" else [])
        assert [e["failed_signals"] for e in events if e["event"] == "task_verification_failed"] == (
            [[failure]] if failure else []
        )

    @pytest.mark.parametrize("case", ["fail", "reopen", "approved", "held"])
    @pytest.mark.parametrize("marker", [False, True])
    def test_active_verification_interruption_reaps_without_merging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, marker: bool
    ) -> None:
        """A marker arriving during verification cannot turn a failed check into a merge."""
        from bernstein.core.agents import agent_lifecycle
        from bernstein.core.approval import ApprovalGate
        from bernstein.core.git.git_pr import MergeResult
        from bernstein.core.quality.quality_gates import QualityGatesConfig
        from bernstein.core.tasks import task_lifecycle

        interrupted = case in {"fail", "reopen"}
        action = {"fail": "fail", "reopen": "reopen", "approved": "close", "held": None}[case]
        monkeypatch.setenv("BERNSTEIN_JANITOR_REOPEN_MAX", "0" if case == "fail" else "1")
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")
        early, active = [_task_as_dict(_make_task(id=tid, status="done", max_retries=0)) for tid in ("early", "active")]
        posts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                return _tasks_response(request.url, [early, active])
            if request.method == "POST" and request.url.path.startswith("/tasks/active/"):
                posts.append(request.url.path.split("/")[-1])
                active["status"] = {"reopen": "open", "fail": "failed", "close": "closed"}[posts[-1]]
            return httpx.Response(200, json={})

        cfg = OrchestratorConfig(
            server_url="http://testserver", merge_strategy="direct", evolve_mode=False, evolution_enabled=False
        )
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        session = AgentSession(
            id="active-worker", role="backend", task_ids=["active"], status="working", isolation="worktree", pid=4242
        )
        orch._agents[session.id] = session
        orch._task_to_session["active"] = session.id
        assert orch._spawner.check_alive(session)
        orch._quality_gate_config = QualityGatesConfig(enabled=True)
        order: list[str] = []

        def gate_result(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
            order.append("gate")
            if marker:
                completed = tmp_path / ".sdd" / "runtime" / "completed" / session.id
                completed.parent.mkdir(parents=True, exist_ok=True)
                completed.write_text("finished")
            if interrupted:
                raise TimeoutError("verification unavailable")
            return SimpleNamespace(passed=True, gate_results=[])

        monkeypatch.setattr(orch._gate_coalescer, "run", gate_result)
        if case == "held":
            orch._approval_gate = MagicMock(spec=ApprovalGate)
            orch._approval_gate.evaluate.return_value = SimpleNamespace(approved=False, rejected=False)
        worktree = tmp_path / "synthetic-worker"
        worktree.mkdir()
        no_git = MagicMock(spec=subprocess)
        no_git.run.return_value.returncode = 1

        def reap_result(_session: AgentSession, *, skip_merge: bool, defer_cleanup: bool) -> MergeResult | None:
            order.append("reap" if skip_merge else "merge")
            return None if skip_merge else MergeResult(success=True, conflicting_files=[])

        try:
            with (
                patch.object(orch._spawner, "get_worktree_path", return_value=worktree),
                patch.object(orch._spawner, "reap_completed_agent", side_effect=reap_result) as reap,
                patch.object(orch._spawner, "cleanup_worktree") as cleanup,
                patch.object(orch._spawner, "kill", side_effect=lambda s: setattr(s, "status", "dead")),
                patch.object(agent_lifecycle, "subprocess", no_git),
                patch.object(agent_lifecycle, "_capture_salvage_diff"),
                patch.object(task_lifecycle, "_capture_review_diff"),
                patch.object(task_lifecycle, "_get_git_diff_line_count_in_worktree", return_value=1),
                patch.object(task_lifecycle, "_create_approval_pr"),
            ):
                result = orch.tick()

            assert order == ["gate", "merge" if case == "approved" else "reap"]
            assert posts == ([action] if action else [])
            assert result.verified == (["early"] if interrupted else ["early", "active"])
            assert result.verification_failures == (
                [("active", ["verification_gate_exception"])] if interrupted else []
            )
            rows = [json.loads(line) for line in orch._recorder.path.read_text().splitlines()]
            events = [
                (row["event"], row["task_id"])
                for row in rows
                if row["event"] in {"task_completed", "task_merged", "task_verification_failed"}
            ]
            assert events.count(("task_completed", "early")) == 1
            assert events.count(("task_completed", "active")) == (0 if interrupted else 1)
            assert events.count(("task_merged", "active")) == (1 if case == "approved" else 0)
            assert reap.call_count == 1
            assert reap.call_args.kwargs["skip_merge"] is (case != "approved")
            assert session.status == "dead"
            if interrupted:
                assert reap.call_args.kwargs["defer_cleanup"] is True
                cleanup.assert_not_called()
        finally:
            orch._executor.shutdown(wait=True, cancel_futures=True)
            orch._client.close()

    def test_failed_refetch_does_not_retry_a_verdict_on_a_stale_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reopening clears the processed marker, but the old done row is still stale."""
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")
        monkeypatch.setenv("BERNSTEIN_JANITOR_REOPEN_MAX", "1")
        task = _task_as_dict(_make_task(id="retry", status="done"))
        task["completion_signals"] = [{"type": "path_exists", "value": "missing.txt"}]
        reopens: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/tasks":
                if reopens:
                    return httpx.Response(503)
                return _tasks_response(request.url, [task])
            if request.method == "POST" and request.url.path == "/tasks/retry/reopen":
                reopens.append(request.url.path)
            return httpx.Response(200, json={})

        cfg = OrchestratorConfig(server_url="http://testserver", evolve_mode=False, evolution_enabled=False)
        orch = _build_orchestrator(tmp_path, httpx.MockTransport(handler), config=cfg)
        result = orch.tick()

        assert [tid for tid, _ in result.verification_failures] == ["retry"]
        assert reopens == ["/tasks/retry/reopen"]

    def test_summary_defers_when_post_complete_chain_not_yet_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Defect 29 (a) regression: terminal tasks visible, but
        ``process_completed_tasks`` has not registered them in
        ``_processed_done_tasks`` yet (e.g. a /complete POST landed AFTER
        the tick-1 snapshot was taken, and the step-1c call already ran
        against the pre-/complete snapshot). The drain counter is
        positive, so the run summary MUST NOT be written.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        done = [_task_as_dict(_make_task(id="T-1", title="Backend feature", status="done"))]
        failed = [_task_as_dict(_make_task(id="T-2", title="QA test", status="failed"))]
        orch = self._build(tmp_path, done_tasks=done, failed_tasks=failed)

        # Simulate "chain not yet run": patch ``process_completed_tasks`` to
        # a no-op so it never adds the task ids to ``_processed_done_tasks``.
        # This is the exact shape the fix targets: tasks are terminal in the
        # server, the orchestrator can see them, but the chain that drains
        # them has not run yet (or has been bypassed).
        import bernstein.core.orchestration.orchestrator as orch_mod

        monkeypatch.setattr(
            orch_mod,
            "process_completed_tasks",
            lambda *_args, **_kwargs: None,
        )

        orch.tick()

        summary_path = tmp_path / ".sdd" / "runtime" / "summary.md"
        assert not summary_path.exists(), (
            "defect 29 regression: summary.md MUST NOT be written while "
            "pending_post_complete_count > 0; the post-/complete chain "
            "has not drained for the terminal tasks yet"
        )
        assert orch._pending_post_complete_count >= 1, (
            "drain tracker should still report pending tasks; tick should "
            "have re-evaluated and either processed or deferred"
        )

    def test_summary_fires_when_post_complete_chain_drains(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Defect 29 (b) positive: once every terminal task is in
        ``_processed_done_tasks`` AND its session is dead (or None), the
        drain counter reaches zero and the run summary fires.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        done = [_task_as_dict(_make_task(id="T-1", title="Backend feature", status="done"))]
        failed = [_task_as_dict(_make_task(id="T-2", title="QA test", status="failed"))]
        orch = self._build(tmp_path, done_tasks=done, failed_tasks=failed)

        orch.tick()

        summary_path = tmp_path / ".sdd" / "runtime" / "summary.md"
        assert summary_path.exists(), (
            "summary.md should fire once the post-/complete chain has "
            "drained: _processed_done_tasks has both task ids, no sessions "
            "are alive for them"
        )
        assert orch._pending_post_complete_count == 0
        assert orch._summary_written is True

    def test_summary_defers_until_session_transitions_to_dead(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Defect 29 (a) tighter: chain HAS run (``_processed_done_tasks``
        has the task id) but the session is still alive (status != dead).
        The drain counter MUST stay positive until the session is dead.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        task_id = "T-1"
        done = [_task_as_dict(_make_task(id=task_id, title="Live work", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        orch._processed_done_tasks[task_id] = None
        orch._post_complete_seen_task_ids.add(task_id)
        orch._pending_post_complete_count = 1
        orch._agents["backend-xyz"] = AgentSession(
            id="backend-xyz",
            role="backend",
            pid=12345,
            task_ids=[task_id],
            status="working",
            exit_code=None,
        )
        orch._task_to_session[task_id] = "backend-xyz"

        orch.tick()

        summary_path = tmp_path / ".sdd" / "runtime" / "summary.md"
        assert not summary_path.exists(), (
            "defect 29 regression: summary.md MUST NOT fire while the "
            "agent session is still alive (reap step inside "
            "_reap_and_cleanup_session has not transitioned it to dead)"
        )
        assert orch._pending_post_complete_count == 1, (
            "drain tracker should still report the live-session task as "
            "pending - the chain ran but the session has not been reaped"
        )

        orch._agents["backend-xyz"].status = "dead"

        orch.tick()

        assert summary_path.exists(), (
            "summary.md should fire once the session is dead and _processed_done_tasks has the task id (chain drained)"
        )
        assert orch._pending_post_complete_count == 0

    def test_run_end_check_log_emitted_with_all_inputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Defect 29 (c): the run-end decision MUST log every input that
        drove it (open, active, pending_post_complete, summary_written,
        action) so a 2-minute diagnosis from logs alone is possible.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        done = [_task_as_dict(_make_task(id="T-1", title="Real work", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        logging.getLogger().setLevel(logging.INFO)
        with caplog.at_level(logging.INFO):
            orch.tick()

        run_end_lines = [
            rec
            for rec in caplog.records
            if rec.name == "bernstein.core.orchestration.orchestrator" and rec.getMessage().startswith("run_end_check:")
        ]
        assert run_end_lines, (
            f"run_end_check log line MUST be emitted on the quiescent tick; "
            f"got {len(caplog.records)} records total. Records:"
            + "\n".join(r.getMessage()[:120] for r in caplog.records)
        )
        msg = run_end_lines[-1].getMessage()
        assert "tick=#" in msg
        assert "open=" in msg
        assert "active=" in msg
        assert "pending_post_complete=" in msg
        assert "summary_written=" in msg
        assert "-> action=" in msg
        action = msg.split("-> action=")[1].split(" ")[0].strip()
        assert action in {"fire_summary", "defer_summary", "wait"}, f"unexpected action value {action!r}"

    def test_run_summary_firing_log_emitted_with_all_inputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Defect 29 (c): the firing log line MUST emit every input that
        the run-summary generation saw, so logs alone diagnose the run.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        done = [_task_as_dict(_make_task(id="T-1", title="Work A", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        with caplog.at_level(logging.INFO):
            orch.tick()

        firing_lines = [rec for rec in caplog.records if rec.getMessage().startswith("run_summary_firing:")]
        assert firing_lines, (
            "run_summary_firing log line MUST be emitted at the top of _generate_run_summary with all inputs"
        )
        msg = firing_lines[-1].getMessage()
        assert "tick=#" in msg
        assert "tasks_completed=" in msg
        assert "tasks_failed=" in msg
        assert "files_modified=" in msg
        assert "cost_usd=" in msg
        assert "wall_clock_s=" in msg
        assert "pending_post_complete=" in msg
        assert "processed_done_tasks=" in msg
        assert "-> action=fire_summary" in msg

    def test_defer_summary_log_lists_pending_task_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Defect 29 (c): when the action is defer_summary, the log MUST
        list the task ids whose post-/complete chain is still pending.
        """
        monkeypatch.setenv("BERNSTEIN_QUIESCENCE_SETTLE_S", "0")

        done = [_task_as_dict(_make_task(id="T-stuck", title="Stuck work", status="done"))]
        orch = self._build(tmp_path, done_tasks=done)

        import bernstein.core.orchestration.orchestrator as orch_mod

        monkeypatch.setattr(
            orch_mod,
            "process_completed_tasks",
            lambda *_args, **_kwargs: None,
        )

        with caplog.at_level(logging.INFO):
            orch.tick()

        run_end_lines = [rec for rec in caplog.records if rec.getMessage().startswith("run_end_check:")]
        assert run_end_lines
        msg = run_end_lines[-1].getMessage()
        assert "defer_summary" in msg
        assert "T-stuck" in msg, "defer_summary log MUST include the task ids still pending the post-/complete chain"


# --- Cost-aware dispatch gate wired into the live spawn loop (#2354) ---


class TestCostPolicyDispatchWiring:
    """The deterministic USD dispatch policy consulted before a real spawn.

    #2354 shipped ``decide_dispatch`` + the dispatch receipt as a pure policy
    layer, but nothing consulted it inside the live ``bernstein run`` spawn
    loop, so a run only discovered a USD-cap breach after the fact. These tests
    drive a real orchestrator tick to the cap and assert the run halts before
    breaching, sealing a verifiable receipt -- and that a run with no cost
    policy configured is a clean no-op (fail-open).
    """

    @staticmethod
    def _priced_task_dict(task_id: str = "T-cost-1", model: str = "claude-sonnet-5") -> dict[str, object]:
        """A ready task carrying a priced model so its pre-spawn estimate is a
        deterministic, positive USD figure (round-trips via Task.from_dict)."""
        task = _make_task(id=task_id, scope="large", complexity="high")
        payload = _task_as_dict(task)
        payload["model"] = model
        return payload

    def test_run_halts_before_breaching_usd_cap_and_seals_receipt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bernstein.core.config.config_schema import CostCapsSchema, CostPolicySchema
        from bernstein.core.cost.scheduling.receipt import verify_dispatch_receipt
        from bernstein.core.cost.spend_ledger import CallTags
        from bernstein.core.security.audit import load_or_create_audit_key
        from bernstein.core.security.audit_chain import EVENT_COST_DISPATCH_RECEIPT, AuditChainStore

        monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[self._priced_task_dict()])})
        config = OrchestratorConfig(
            server_url="http://testserver",
            poll_interval_s=1,
            cost_policy=CostPolicySchema(caps=CostCapsSchema(per_run_usd=5.0)),
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        # The cap gate runs before claim/spawn; the spawner must never fire.
        orch._spawner.spawn_for_tasks = MagicMock(
            side_effect=AssertionError("spawn must not run once the USD cap gate halts")
        )
        # Seed prior run spend just under the cap; the projected next dispatch tips it over.
        orch._spend_ledger.record(
            tags=CallTags(task_id="T-prev", agent_id="prev", role="backend"),
            model="claude-sonnet-5",
            cost_usd=4.5,
        )

        result = orch.tick()

        assert result.spawned == []
        assert result.cost_dispatch_halt, "tick must record the halting decision hash"
        orch._spawner.spawn_for_tasks.assert_not_called()

        # The halt is a receipt that verifies offline, naming its inputs + overrun.
        verify = verify_dispatch_receipt(
            workdir=tmp_path,
            lineage_root=tmp_path / ".sdd" / "lineage",
            hmac_key=load_or_create_audit_key(),
            decision_hash=result.cost_dispatch_halt,
        )
        assert verify.ok is True
        assert verify.receipt is not None
        decision = verify.receipt.decision
        assert decision.admit is False
        assert decision.breached_dimension == "run"
        assert decision.projected_overrun_usd > 0
        assert decision.price_table_hash.startswith("sha256:")

        # Mirrored into the HMAC audit chain so the halt is chain-provable.
        chain = AuditChainStore(tmp_path / ".sdd" / "audit", key=load_or_create_audit_key())
        events = chain.query(event_type=EVENT_COST_DISPATCH_RECEIPT)
        assert len(events) == 1
        assert events[0].details["admit"] is False
        assert events[0].details["breached_dimension"] == "run"
        assert events[0].details["decision_hash"] == result.cost_dispatch_halt

    def test_no_cost_policy_is_fail_open_no_op(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
        tasks = [_make_task(id="T-1"), _make_task(id="T-2")]
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[_task_as_dict(t) for t in tasks])})
        # No cost_policy configured -> the gate is a clean no-op.
        config = OrchestratorConfig(server_url="http://testserver", poll_interval_s=1)
        orch = _build_orchestrator(tmp_path, transport, config=config)

        result = orch.tick()

        assert result.cost_dispatch_halt is None
        assert len(result.spawned) == 1  # normal spawn proceeds
        assert len(result.errors) == 0

    def test_zero_caps_are_fail_open_no_op(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from bernstein.core.config.config_schema import CostCapsSchema, CostPolicySchema
        from bernstein.core.cost.spend_ledger import CallTags

        monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
        transport = _mock_transport({"GET /tasks": httpx.Response(200, json=[_task_as_dict(_make_task(id="T-1"))])})
        # cost_policy present but every cap is 0 (unlimited) -> still a no-op.
        config = OrchestratorConfig(
            server_url="http://testserver",
            poll_interval_s=1,
            cost_policy=CostPolicySchema(caps=CostCapsSchema()),
        )
        orch = _build_orchestrator(tmp_path, transport, config=config)
        orch._spend_ledger.record(
            tags=CallTags(task_id="T-prev", agent_id="prev", role="backend"),
            model="claude-sonnet-5",
            cost_usd=1000.0,
        )

        result = orch.tick()

        assert result.cost_dispatch_halt is None
        assert len(result.spawned) == 1


def test_administrative_members_are_not_spawned(tmp_path: Path) -> None:
    """Manual container members stay claimable without automatic agent creation."""
    task = _make_task(id="T-manual")
    task.metadata["administrative_run_id"] = "admin-" + "a" * 32
    transport = _mock_transport({"GET /tasks?status=open": httpx.Response(200, json=[task.to_dict()])})
    adapter = _mock_adapter()
    orch = _build_orchestrator(tmp_path, transport, adapter=adapter)
    result = orch.tick()
    assert result.spawned == []
    adapter.spawn.assert_not_called()
