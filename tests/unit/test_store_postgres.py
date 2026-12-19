"""Unit tests for selected PostgreSQL task-store behaviors."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import bernstein.core.store_postgres as store_postgres
import pytest
from bernstein.core.models import TaskStatus, TaskType

from bernstein.core.server.server_models import TaskCreate
from bernstein.core.tasks.lifecycle import ClaimFenceError
from bernstein.core.tasks.models import DispatchTier


class _AcquireContext:
    def __init__(self, conn: object) -> None:
        self._conn = conn

    async def __aenter__(self) -> object:
        return self._conn

    async def __aexit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        return None


class _FakeTransaction:
    def __init__(self, conn: _TxAware | None = None) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeTransaction:
        if self._conn is not None:
            self._conn.transaction_entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        if self._conn is not None:
            self._conn.transaction_exited = True
        return None


class _TxAware:
    """Protocol-style marker for test connections that track transactions."""

    transaction_entered: bool = False
    transaction_exited: bool = False

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)


class _FakePool:
    def __init__(self, conn: object) -> None:
        self._conn = conn

    def acquire(self) -> _AcquireContext:
        return _AcquireContext(self._conn)


class _FakeRedis:
    def __init__(self) -> None:
        self.acquired: list[str] = []
        self.released: list[tuple[str, str]] = []

    async def acquire(self, task_id: str) -> str:
        await asyncio.sleep(0)  # Async interface requirement
        self.acquired.append(task_id)
        return "lock-token"

    async def release(self, task_id: str, token: str) -> bool:
        await asyncio.sleep(0)  # Async interface requirement
        self.released.append((task_id, token))
        return True


def _task_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "task-1",
        "title": "Review change",
        "description": "desc",
        "role": "backend",
        "priority": 2,
        "scope": "medium",
        "complexity": "medium",
        "estimated_minutes": 30,
        "status": "open",
        "task_type": "upgrade_proposal",
        "upgrade_details": {
            "current_state": "old",
            "proposed_change": "new",
            "risk_assessment": {"level": "high"},
            "rollback_plan": {"steps": ["revert"]},
        },
        "depends_on": [],
        "owned_files": ["src/demo.py"],
        "assigned_agent": None,
        "result_summary": None,
        "cell_id": None,
        "model": "sonnet",
        "effort": "high",
        "completion_signals": [{"type": "path_exists", "value": "src/demo.py"}],
        "created_at": 1.0,
        "progress_log": [{"message": "started"}],
        "version": 3,
    }
    row.update(overrides)
    return row


def test_row_to_task_parses_upgrade_details_and_completion_signals() -> None:
    task = store_postgres._row_to_task(_task_row())

    assert task.status is TaskStatus.OPEN
    assert task.task_type is TaskType.UPGRADE_PROPOSAL
    assert task.upgrade_details is not None
    assert task.upgrade_details.risk_assessment.level == "high"
    assert [(signal.type, signal.value) for signal in task.completion_signals] == [("path_exists", "src/demo.py")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "failed"])
async def test_terminal_update_checks_claim_in_sql_before_archiving(
    status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)
    conn = AsyncMock()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)
    transition = store.complete if status == "done" else store.fail
    conn.fetchrow.side_effect = [None, {"status": "claimed"}]
    with pytest.raises(ClaimFenceError):
        await transition("task-1", "late", claim_token="old")
    query, *params = conn.fetchrow.await_args_list[0].args
    assert "UPDATE tasks" in query
    assert "$4::text IS NULL" in query
    assert "status <> 'open' AND claim_token IS NOT DISTINCT FROM $4::text" in query
    assert params == ["task-1", "late", status, "old"]
    conn.execute.assert_not_awaited()

    conn.fetchrow.side_effect = [None, None]
    with pytest.raises(KeyError):
        await transition("missing", "absent", claim_token="old")
    conn.execute.assert_not_awaited()

    conn.fetchrow.side_effect = [_task_row(status=status, claim_token="current")]
    assert (await transition("task-1", "ok", claim_token="current")).claim_token == "current"
    conn.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["local", "edge", "search", "research", "sandbox", "omitted"])
async def test_dispatch_tier_persistence(monkeypatch: pytest.MonkeyPatch, tier: str) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)
    ddl = " ".join(store_postgres._DDL.split())
    assert "dispatch_tier TEXT NOT NULL DEFAULT 'local'" in ddl.split(");", 1)[0]
    assert "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS dispatch_tier TEXT NOT NULL DEFAULT 'local';" in ddl
    expected = DispatchTier.LOCAL if tier == "omitted" else DispatchTier(tier)

    class _Conn:
        row: dict[str, object] = {}

        async def execute(self, query: str, *args: object) -> None:
            await asyncio.sleep(0)
            columns = query.split("INSERT INTO tasks (", 1)[1].split(")", 1)[0].split(",")
            assert len(columns) == len(args)
            self.row = dict(zip((column.strip() for column in columns), args, strict=True))
            assert self.row["dispatch_tier"] == expected.value
            assert type(self.row["dispatch_tier"]) is str
            assert f"${len(args)}" in query

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)
    payload = {} if tier == "omitted" else {"dispatch_tier": tier}
    created = await store.create(TaskCreate(title="tier", description="d", **payload))
    assert created.dispatch_tier is expected
    assert store_postgres._row_to_task(_task_row(dispatch_tier=conn.row["dispatch_tier"])).dispatch_tier is expected
    assert store_postgres._row_to_task(_task_row()).dispatch_tier is DispatchTier.LOCAL


def test_claim_by_id_releases_distributed_lock_on_version_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            if "AND    version = $2" in query:
                return None
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return 1
            if "SELECT version FROM tasks" in query:
                return 7
            raise AssertionError(f"unexpected fetchval query: {query}")

    redis = _FakeRedis()
    store = store_postgres.PostgresTaskStore("postgresql://example", redis_coordinator=cast("Any", redis))
    cast("Any", store)._pool = _FakePool(_Conn())

    with pytest.raises(ValueError, match="Version conflict"):
        asyncio.run(store.claim_by_id("task-1", expected_version=3))

    assert redis.acquired == ["task-1"]
    assert redis.released == [("task-1", "lock-token")]


def test_claim_next_filters_unmet_dependencies_in_single_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dependency filtering is embedded in ``_CLAIM_NEXT_SQL`` - when the
    subquery returns no eligible row, ``claim_next`` returns ``None`` without
    executing any follow-up re-open statement.  The whole call must run
    inside a single acquired connection + transaction.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    # Verify the SQL embeds the dependency subquery so re-open is unreachable.
    assert "NOT EXISTS" in store_postgres._CLAIM_NEXT_SQL
    assert "unnest(c.depends_on)" in store_postgres._CLAIM_NEXT_SQL

    class _Conn(_TxAware):
        def __init__(self) -> None:
            self.fetchrow_calls: list[str] = []
            self.execute_calls: list[str] = []

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            self.fetchrow_calls.append(query)
            # Dependency not met → subquery returns no id → UPDATE matches no
            # row → RETURNING yields nothing.
            return None

        async def execute(self, query: str, *args: object) -> None:  # pragma: no cover
            await asyncio.sleep(0)  # Async interface requirement
            self.execute_calls.append(query)

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    claimed = asyncio.run(store.claim_next("backend"))

    assert claimed is None
    assert len(conn.fetchrow_calls) == 1
    assert "FOR    UPDATE SKIP LOCKED" in conn.fetchrow_calls[0]
    # No re-open - the race-prone second connection is gone.
    assert conn.execute_calls == []
    # Transaction was entered (and exited) exactly once.
    assert conn.transaction_entered is True
    assert conn.transaction_exited is True


def test_claim_next_returns_task_when_subquery_filters_return_eligible_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the SQL selects and claims a row, ``claim_next`` returns the
    mapped Task without any extra dependency round-trip.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn(_TxAware):
        def __init__(self) -> None:
            self.fetch_calls = 0
            self.execute_calls = 0

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            self.fetch_calls += 1
            assert "FOR    UPDATE SKIP LOCKED" in query
            return _task_row(status="claimed", depends_on=["dep-1"])

        async def fetch(self, query: str, *args: object) -> list[dict[str, object]]:  # pragma: no cover
            await asyncio.sleep(0)  # Async interface requirement
            raise AssertionError("claim_next should not run a second dependency fetch")

        async def execute(self, query: str, *args: object) -> None:  # pragma: no cover
            await asyncio.sleep(0)  # Async interface requirement
            self.execute_calls += 1

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    task = asyncio.run(store.claim_next("backend"))

    assert task is not None
    assert task.status is TaskStatus.CLAIMED
    assert conn.fetch_calls == 1
    assert conn.execute_calls == 0
    assert conn.transaction_entered is True
    assert conn.transaction_exited is True


def test_claim_by_id_raises_key_error_when_task_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            if "AND    status = 'open'" in query:
                return None
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return None
            raise AssertionError(f"unexpected fetchval query: {query}")

    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(_Conn())

    with pytest.raises(KeyError):
        asyncio.run(store.claim_by_id("missing-task"))


def test_claim_by_id_without_version_returns_existing_non_open_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.calls = 0

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            self.calls += 1
            if self.calls == 1 and "AND    status = 'open'" in query:
                return None
            if self.calls == 2 and "SELECT * FROM tasks" in query:
                return _task_row(status="claimed")
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return 1
            raise AssertionError(f"unexpected fetchval query: {query}")

    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(_Conn())

    task = asyncio.run(store.claim_by_id("task-1"))

    assert task.status is TaskStatus.CLAIMED


def test_claim_by_id_sql_gates_unmet_dependencies() -> None:
    """``claim_by_id`` and its CAS variant carry the same ``depends_on``
    predicate as ``_CLAIM_NEXT_SQL`` (#4311). ``claim_batch`` builds its
    SQL per call, so it is covered behaviourally instead.

    Before this fragment existed, only ``claim_next`` gated on dependencies -
    claiming a task by id, or as part of a batch, bypassed ``depends_on``
    entirely even though the in-memory store already enforced it there.
    """
    for sql in (
        store_postgres._CLAIM_BY_ID_SQL,
        store_postgres._CLAIM_BY_ID_CAS_SQL,
    ):
        assert "NOT EXISTS" in sql
        assert "unnest(depends_on)" in sql
        assert "d.status = 'done'" in sql


def test_claim_by_id_does_not_claim_task_with_unmet_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task whose ``depends_on`` predicate fails must not be reported as
    claimed. The gated UPDATE matches no row, so ``claim_by_id`` falls back
    to the existing "return current state" path instead of flipping status.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.calls = 0

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            self.calls += 1
            # First call is the gated UPDATE; unmet depends_on -> no row.
            if self.calls == 1 and "AND    status = 'open'" in query:
                return None
            # Fallback re-fetch of current (still-open) state.
            if self.calls == 2 and "SELECT * FROM tasks" in query:
                return _task_row(status="open", depends_on=["dep-1"])
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return 1  # the task exists - it just was not claimable
            raise AssertionError(f"unexpected fetchval query: {query}")

    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(_Conn())

    task = asyncio.run(store.claim_by_id("task-1"))

    # Not claimed - the row the gated UPDATE would have touched never matched.
    assert task.status is TaskStatus.OPEN


def test_claim_by_id_cas_does_not_claim_task_with_unmet_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CAS-locked variant must also refuse an unmet-dependency task.

    It surfaces through the existing conflict ``ValueError`` (409 at the
    HTTP layer) rather than silently claiming - the version genuinely did
    not change, since the gated UPDATE never touched the row.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            if "AND    version = $2" in query:
                return None  # gated UPDATE matched nothing - dependency unmet
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return 1
            if "SELECT version FROM tasks" in query:
                return 3  # unchanged - the row was never touched
            raise AssertionError(f"unexpected fetchval query: {query}")

    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(_Conn())

    with pytest.raises(ValueError):
        asyncio.run(store.claim_by_id("task-1", expected_version=3))


def test_claim_batch_reports_unmet_dependency_task_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A batch with one dependency-gated id and one eligible id claims only
    the eligible one - the gated UPDATE matches no row for the blocked id,
    so it comes back failed rather than claimed alongside the other.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn(_TxAware):
        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            task_id = args[0]
            if task_id == "blocked":
                return None  # dependency unmet - gated UPDATE touches nothing
            return {"id": task_id}

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    claimed, failed = asyncio.run(store.claim_batch(["blocked", "ready"], agent_id="worker-1"))

    assert claimed == ["ready"]
    assert failed == ["blocked"]


def test_list_tasks_limit_and_offset_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.queries: list[tuple[str, tuple[object, ...]]] = []
            self.all_rows = [_task_row(id=f"task-{i}", title=f"Task {i}") for i in range(10)]

        async def fetch(self, query: str, *args: object) -> list[dict[str, object]]:
            await asyncio.sleep(0)
            self.queries.append((query, args))
            if "FROM tasks" in query:
                # Emulate PostgreSQL parameterized LIMIT and OFFSET
                offset_val = 0
                limit_val = len(self.all_rows)
                for i, arg in enumerate(args, start=1):
                    if f"LIMIT ${i}" in query:
                        limit_val = int(arg)  # type: ignore[arg-type]
                    elif f"OFFSET ${i}" in query:
                        offset_val = int(arg)  # type: ignore[arg-type]
                return self.all_rows[offset_val : offset_val + limit_val]
            return []

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    # 1. Limit bound: inserting 10 rows, list_tasks(limit=3) returns exactly 3 rows
    tasks = asyncio.run(store.list_tasks(limit=3))
    assert len(tasks) == 3
    assert [t.id for t in tasks] == ["task-0", "task-1", "task-2"]
    assert "LIMIT $1" in conn.queries[-1][0]
    assert conn.queries[-1][1] == (3,)

    # 2. Offset bound: list_tasks(limit=3, offset=3) skips appropriately
    tasks_page2 = asyncio.run(store.list_tasks(limit=3, offset=3))
    assert len(tasks_page2) == 3
    assert [t.id for t in tasks_page2] == ["task-3", "task-4", "task-5"]
    assert "LIMIT $1" in conn.queries[-1][0]
    assert "OFFSET $2" in conn.queries[-1][0]
    assert conn.queries[-1][1] == (3, 3)

    # 3. Filtering with status + cell_id + limit + offset
    asyncio.run(store.list_tasks(status="claimed", cell_id="cell-1", limit=2, offset=4))
    assert "WHERE status = $1 AND cell_id = $2" in conn.queries[-1][0]
    assert "LIMIT $3" in conn.queries[-1][0]
    assert "OFFSET $4" in conn.queries[-1][0]
    assert conn.queries[-1][1] == ("claimed", "cell-1", 2, 4)

    # 4. Status="open" with limit
    tasks_open = asyncio.run(store.list_tasks(status="open", limit=2))
    assert len(tasks_open) == 2
    assert "WHERE status = $1" in conn.queries[-2][0]
    assert "LIMIT $2" in conn.queries[-2][0]
    assert conn.queries[-2][1] == ("open", 2)
    assert conn.queries[-1][0] == "SELECT id FROM tasks WHERE status='done'"


def test_list_tasks_bounded_by_default_without_explicit_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_tasks() must not fetch the entire table when the caller omits limit."""
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)
    bound = store_postgres._LIST_TASKS_DEFAULT_LIMIT

    class _Conn:
        def __init__(self, row_count: int) -> None:
            self.queries: list[tuple[str, tuple[object, ...]]] = []
            self.all_rows = [_task_row(id=f"task-{i}", title=f"Task {i}") for i in range(row_count)]

        async def fetch(self, query: str, *args: object) -> list[dict[str, object]]:
            await asyncio.sleep(0)
            self.queries.append((query, args))
            if "FROM tasks" in query:
                # Emulate PostgreSQL: only ever return up to the requested LIMIT.
                limit_val = len(self.all_rows)
                for i, arg in enumerate(args, start=1):
                    if f"LIMIT ${i}" in query:
                        limit_val = int(arg)  # type: ignore[arg-type]
                return self.all_rows[:limit_val]
            return []

    conn = _Conn(row_count=bound + 1)
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    tasks = asyncio.run(store.list_tasks())

    assert len(tasks) == bound
    assert f"LIMIT ${1}" in conn.queries[-1][0]
    assert conn.queries[-1][1] == (bound,)


def test_read_archive_bound_keeps_passing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.queries: list[tuple[str, tuple[object, ...]]] = []
            self.all_rows = [
                {
                    "task_id": f"task-{i}",
                    "title": f"Archived {i}",
                    "role": "backend",
                    "status": "done",
                    "created_at": 100.0 + i,
                    "completed_at": 200.0 + i,
                    "duration_seconds": 100.0,
                    "result_summary": "ok",
                    "cost_usd": 0.01,
                }
                for i in range(10)
            ]

        async def fetch(self, query: str, *args: object) -> list[dict[str, object]]:
            await asyncio.sleep(0)
            self.queries.append((query, args))
            if "FROM   task_archive" in query:
                limit = int(args[0]) if args else len(self.all_rows)  # type: ignore[arg-type]
                desc_rows = sorted(self.all_rows, key=lambda r: float(r["completed_at"]), reverse=True)[:limit]
                return desc_rows
            return []

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    records = asyncio.run(store.read_archive(limit=5))
    assert len(records) == 5
    assert "LIMIT  $1" in conn.queries[0][0]
    assert conn.queries[0][1] == (5,)


def test_postgres_count_tasks_executes_select_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.executed_query: str | None = None
            self.executed_params: tuple[object, ...] = ()

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)
            self.executed_query = query
            self.executed_params = args
            return 42

    store = store_postgres.PostgresTaskStore("postgresql://example")
    conn = _Conn()
    cast("Any", store)._pool = _FakePool(conn)

    count = asyncio.run(store.count_tasks(status="done", cell_id="cell-1", tenant_id="tenant-a"))

    assert count == 42
    assert conn.executed_query == "SELECT COUNT(*) FROM tasks WHERE status = $1 AND cell_id = $2 AND tenant_id = $3"
    assert conn.executed_params == ("done", "cell-1", "tenant-a")


class _ClaimBatchConn(_TxAware):
    """Fake connection that evaluates ``claim_batch``'s UPDATE predicates.

    Mimics PostgreSQL closely enough for the claim gate: a row is returned
    only when every predicate the query actually carries matches the stored
    row.  A predicate the query omits is therefore invisible here - which is
    exactly what a missing role gate looks like to a caller.
    """

    def __init__(self, rows: dict[str, dict[str, object]]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, tuple[object, ...]]] = []

    async def fetchrow(self, query: str, *args: object) -> object | None:
        await asyncio.sleep(0)  # Async interface requirement
        self.queries.append((query, args))
        task_id = args[0]
        # $1 is the id, $2 the agent and $3 the claim owner; the optional
        # predicates bind the remaining params in the order they appear.
        optional = [name for name in ("tenant_id", "role") if f"{name} = $" in query.split("WHERE", 1)[1]]
        optional.sort(key=lambda name: query.index(f"{name} = $"))
        bound = dict(zip(optional, args[3:], strict=True))

        row = self.rows.get(cast("str", task_id))
        if row is None or row["status"] != "open":
            return None
        if any(row[name] != value for name, value in bound.items()):
            return None
        return {"id": task_id}


def test_claim_batch_rejects_role_mismatched_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """``claim_batch`` must honor ``agent_role`` like the in-memory store.

    Without a role predicate in the UPDATE, a worker registered as one role
    could claim another role's task on the PostgreSQL backend - bypassing
    the role-locked claiming ``claim_next`` enforces via ``_CLAIM_NEXT_SQL``.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    conn = _ClaimBatchConn(
        {
            "task-backend": {"status": "open", "role": "backend", "tenant_id": None},
            "task-qa": {"status": "open", "role": "qa", "tenant_id": None},
        }
    )
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    claimed, failed = asyncio.run(store.claim_batch(["task-backend", "task-qa"], "agent-1", agent_role="backend"))

    assert claimed == ["task-backend"]
    assert failed == ["task-qa"]
    assert all("role = $" in query for query, _ in conn.queries)


def test_claim_batch_rejects_role_mismatch_within_tenant_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tenant-scoped variant carries the role gate too.

    Both predicates apply together: a task inside the tenant scope but owned
    by another role stays unclaimed.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    conn = _ClaimBatchConn(
        {
            "task-backend": {"status": "open", "role": "backend", "tenant_id": "tenant-a"},
            "task-qa": {"status": "open", "role": "qa", "tenant_id": "tenant-a"},
            "task-other-tenant": {"status": "open", "role": "backend", "tenant_id": "tenant-b"},
        }
    )
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    claimed, failed = asyncio.run(
        store.claim_batch(
            ["task-backend", "task-qa", "task-other-tenant"],
            "agent-1",
            agent_role="backend",
            tenant_id="tenant-a",
        )
    )

    assert claimed == ["task-backend"]
    assert failed == ["task-qa", "task-other-tenant"]


def test_claim_batch_without_role_claims_any_open_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """``agent_role=None`` keeps the pre-existing unrestricted behavior."""
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    conn = _ClaimBatchConn(
        {
            "task-backend": {"status": "open", "role": "backend", "tenant_id": None},
            "task-qa": {"status": "open", "role": "qa", "tenant_id": None},
        }
    )
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    claimed, failed = asyncio.run(store.claim_batch(["task-backend", "task-qa"], "agent-1"))

    assert claimed == ["task-backend", "task-qa"]
    assert failed == []
    assert all("role = $" not in query for query, _ in conn.queries)


def test_claim_by_id_rejects_role_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """``claim_by_id`` must honor ``agent_role`` like the in-memory store.

    The gated UPDATE matches nothing, and the diagnosis that follows has to
    tell a role mismatch apart from "already claimed": a mismatch raises
    ``ValueError`` (409 at the HTTP layer) instead of returning the task.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            self.queries.append(query)
            if "UPDATE tasks" in query:
                return None  # role predicate excluded the row
            if "SELECT * FROM tasks" in query:
                return _task_row(status="open", role="backend")
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return 1
            raise AssertionError(f"unexpected fetchval query: {query}")

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    with pytest.raises(ValueError, match="role mismatch"):
        asyncio.run(store.claim_by_id("task-1", agent_role="qa"))

    assert "role" in conn.queries[0]


def test_claim_by_id_cas_reports_role_mismatch_not_version_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CAS variant names the real reason.

    With the role gate in the statement, a mismatched role and a stale
    version both surface as an empty UPDATE - reporting the mismatch as a
    version conflict would send the caller into a pointless refetch/retry.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            if "UPDATE tasks" in query:
                return None
            if "SELECT * FROM tasks" in query:
                return _task_row(status="open", role="backend", version=3)
            raise AssertionError(f"unexpected fetchrow query: {query}")

        async def fetchval(self, query: str, *args: object) -> object:
            await asyncio.sleep(0)  # Async interface requirement
            if "SELECT 1 FROM tasks" in query:
                return 1
            if "SELECT version FROM tasks" in query:
                return 3
            raise AssertionError(f"unexpected fetchval query: {query}")

    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(_Conn())

    with pytest.raises(ValueError, match="role mismatch"):
        asyncio.run(store.claim_by_id("task-1", expected_version=3, agent_role="qa"))


def test_claim_by_id_matching_role_claims_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """A matching role claims normally, with the role bound as a parameter."""
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.args: tuple[object, ...] = ()

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            assert "UPDATE tasks" in query
            self.args = args
            return _task_row(status="claimed", role="backend")

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    task = asyncio.run(store.claim_by_id("task-1", agent_role="backend"))

    assert task.status is TaskStatus.CLAIMED
    assert conn.args == ("task-1", None, "backend")


def test_claim_paths_accept_the_contract_signature() -> None:
    """Every store's claim methods must accept what ``BaseTaskStore`` declares.

    The routes call these by keyword, so a parameter the base class carries
    and an implementation omits is a 500 at request time rather than an
    error at import time (#4328). A signature check is the cheapest thing
    that catches the drift.
    """
    from bernstein.core.persistence.store import BaseTaskStore
    from bernstein.core.tasks.task_store_core import TaskStore

    for method in ("claim_by_id", "claim_batch"):
        expected = set(inspect.signature(getattr(BaseTaskStore, method)).parameters)
        for store_cls in (TaskStore, store_postgres.PostgresTaskStore):
            actual = set(inspect.signature(getattr(store_cls, method)).parameters)
            missing = expected - actual
            assert not missing, f"{store_cls.__name__}.{method} is missing {sorted(missing)}"


def test_claim_by_id_accepts_route_call_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """``POST /tasks/{id}/claim`` passes ``claimed_by_session``; recording the
    owner happens in the claim statement itself, so a task is never left
    claimed with no owner.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.args: tuple[object, ...] = ()
            self.query = ""

        async def fetchrow(self, query: str, *args: object) -> object | None:
            await asyncio.sleep(0)  # Async interface requirement
            self.query = query
            self.args = args
            return _task_row(status="claimed", claimed_by_session="sess-1")

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    task = asyncio.run(store.claim_by_id("task-1", expected_version=None, claimed_by_session="sess-1"))

    assert task.claimed_by_session == "sess-1"
    assert "claimed_by_session" in conn.query
    assert "sess-1" in conn.args


def test_claim_batch_accepts_route_call_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """``POST /tasks/claim-batch`` passes ``claimed_by_session`` alongside the
    tenant scope."""
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    conn = _ClaimBatchConn({"task-1": {"status": "open", "role": "backend", "tenant_id": "tenant-a"}})
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    claimed, failed = asyncio.run(
        store.claim_batch(["task-1"], "agent-1", claimed_by_session="sess-1", tenant_id="tenant-a")
    )

    assert claimed == ["task-1"]
    assert failed == []
    assert "claimed_by_session" in conn.queries[0][0]
    assert "claim_token = gen_random_uuid()::text" in " ".join(conn.queries[0][0].split())
    assert "sess-1" in conn.queries[0][1]


def test_ddl_adds_claim_owner_column_to_existing_installs() -> None:
    """The column ships as an idempotent ALTER as well as in CREATE TABLE.

    ``CREATE TABLE IF NOT EXISTS`` is a no-op on an install that already has
    the table, so a new column reaches existing deployments only through the
    ALTER.
    """
    assert "claimed_by_session" in store_postgres._DDL
    assert "ADD COLUMN IF NOT EXISTS claimed_by_session" in store_postgres._DDL
    assert "ADD COLUMN IF NOT EXISTS claim_token TEXT" in store_postgres._DDL
    for sql in (store_postgres._CLAIM_NEXT_SQL, store_postgres._CLAIM_BY_ID_SQL, store_postgres._CLAIM_BY_ID_CAS_SQL):
        assert "claim_token = gen_random_uuid()::text" in sql


def test_ddl_defines_and_migrates_the_tenant_column() -> None:
    """Tenant-scoped queries reference a column the DDL must actually create.

    ``claim_batch`` and ``count_tasks`` both emit ``tenant_id = $n``, and the
    claim route always resolves a scope - so a missing column is not a
    multi-tenant-only problem, it is every batch claim (#4332).
    """
    assert "tenant_id" in store_postgres._DDL
    assert "ADD COLUMN IF NOT EXISTS tenant_id" in store_postgres._DDL


def test_create_persists_the_requested_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task created under a tenant is stored under it.

    The in-memory store normalizes ``req.tenant_id`` onto the task; this
    backend dropped it, so a task created under tenant B was stored with no
    scope at all and read back as the default one.
    """
    monkeypatch.setattr(store_postgres, "_ASYNCPG_AVAILABLE", True)

    class _Conn:
        def __init__(self) -> None:
            self.insert = ""
            self.params: tuple[object, ...] = ()

        async def fetch(self, query: str, *args: object) -> list[object]:
            await asyncio.sleep(0)  # Async interface requirement
            return []

        async def execute(self, query: str, *args: object) -> None:
            await asyncio.sleep(0)  # Async interface requirement
            self.insert = query
            self.params = args

    conn = _Conn()
    store = store_postgres.PostgresTaskStore("postgresql://example")
    cast("Any", store)._pool = _FakePool(conn)

    req = SimpleNamespace(
        title="Review change",
        description="desc",
        role="backend",
        priority=2,
        scope="medium",
        complexity="medium",
        estimated_minutes=30,
        depends_on=[],
        owned_files=[],
        cell_id=None,
        task_type="standard",
        upgrade_details=None,
        model=None,
        effort=None,
        completion_signals=[],
        tenant_id="tenant-a",
    )

    task = asyncio.run(store.create(cast("Any", req)))

    assert task.tenant_id == "tenant-a"
    assert "tenant_id" in conn.insert
    assert "tenant-a" in conn.params


def test_row_to_task_reads_the_tenant_back() -> None:
    """A stored tenant survives the round trip; a legacy row falls back."""
    scoped = store_postgres._row_to_task(_task_row(tenant_id="tenant-a"))
    assert scoped.tenant_id == "tenant-a"

    legacy = _task_row()
    legacy.pop("tenant_id", None)
    assert store_postgres._row_to_task(legacy).tenant_id == "default"
