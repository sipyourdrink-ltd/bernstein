"""Focused tests for TaskStore CRUD, replay, and indexing behavior."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from bernstein.core.models import TaskStatus
from bernstein.core.task_store import TaskStore
from fastapi import HTTPException

from bernstein.core.tasks.models import ApprovalSpec


def _task_request(
    *,
    title: str = "Implement parser",
    description: str = "Write the parser module.",
    role: str = "backend",
    priority: int = 1,
    scope: str = "medium",
    complexity: str = "medium",
    depends_on: list[str] | None = None,
    parent_context: str | None = None,
) -> Any:
    """Build a create-task request object with the TaskCreate attributes TaskStore expects."""
    return SimpleNamespace(
        title=title,
        description=description,
        role=role,
        priority=priority,
        scope=scope,
        complexity=complexity,
        estimated_minutes=30,
        depends_on=depends_on or [],
        owned_files=[],
        cell_id=None,
        task_type="standard",
        upgrade_details=None,
        model=None,
        effort=None,
        batch_eligible=False,
        completion_signals=[],
        slack_context=None,
        parent_context=parent_context,
    )


@pytest.mark.anyio
async def test_create_claim_complete_and_archive_task(tmp_path: Path) -> None:
    """A task can be created, claimed, completed, and archived with persisted state."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl", archive_path=tmp_path / "archive" / "tasks.jsonl")

    task = await store.create(_task_request())
    claimed = await store.claim_next("backend")
    completed = await store.complete(task.id, "Parser shipped")
    await store.flush_buffer()

    assert task.status == TaskStatus.DONE
    assert claimed is not None
    assert claimed.id == task.id
    assert completed.result_summary == "Parser shipped"
    assert store.read_archive(limit=1)[0]["task_id"] == task.id


@pytest.mark.anyio
async def test_claim_next_prefers_highest_priority_open_task(tmp_path: Path) -> None:
    """claim_next returns the lowest-numbered priority task first."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    low = await store.create(_task_request(title="low", priority=3))
    high = await store.create(_task_request(title="high", priority=1))

    claimed = await store.claim_next("backend")

    assert claimed is not None
    assert claimed.id == high.id
    assert store.get_task(low.id) is not None


@pytest.mark.anyio
async def test_fail_marks_task_failed_and_writes_archive(tmp_path: Path) -> None:
    """Failing a task records the failure reason and writes an archive record."""
    archive_path = tmp_path / "archive" / "tasks.jsonl"
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl", archive_path=archive_path)

    task = await store.create(_task_request())
    await store.claim_by_id(task.id, expected_version=task.version)
    failed = await store.fail(task.id, "unit tests failed")
    await store.flush_buffer()

    assert failed.status == TaskStatus.FAILED
    assert failed.result_summary == "unit tests failed"
    assert store.read_archive(limit=1)[0]["status"] == "failed"


@pytest.mark.anyio
async def test_replay_jsonl_reconstructs_latest_task_state(tmp_path: Path) -> None:
    """Replaying the JSONL log rebuilds the in-memory state from disk."""
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)

    task = await store.create(_task_request())
    await store.claim_by_id(task.id, expected_version=task.version)
    await store.flush_buffer()

    replayed = TaskStore(jsonl_path)
    replayed.replay_jsonl()
    restored = replayed.get_task(task.id)

    assert restored is not None
    assert restored.status == TaskStatus.CLAIMED
    assert restored.version == task.version


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["done", "failed", "closed"])
async def test_replay_jsonl_terminal_times_survive_two_restarts(tmp_path: Path, outcome: str) -> None:
    from bernstein.core.server.server_app import task_to_response

    path = tmp_path / "tasks.jsonl"
    store = TaskStore(path, archive_path=tmp_path / "archive.jsonl")
    task = await store.create(_task_request())
    await store.claim_by_id(task.id, expected_version=task.version, claimed_by_session="a")
    if outcome == "failed":
        await store.fail(task.id, "synthetic failure")
    else:
        await store.complete(task.id, "Parser shipped")
        if outcome == "closed":
            await store.close(task.id)
    await store.flush_buffer()
    before = task_to_response(task)
    assert before.status == outcome
    assert before.completed_at is not None
    assert (before.closed_at is not None) == (outcome == "closed")
    journal = path.read_bytes()
    for _ in range(2):
        fresh = TaskStore(path)
        fresh.replay_jsonl()
        restored = fresh.get_task(task.id)
        assert restored is not None
        after = task_to_response(restored)
        assert (after.status, after.version, after.created_at) == (before.status, before.version, before.created_at)
        assert (after.claimed_at, after.claimed_by_session) == (before.claimed_at, before.claimed_by_session)
        assert (after.completed_at, after.closed_at) == (before.completed_at, before.closed_at)
        assert path.read_bytes() == journal
    assert all(json.loads(row).get("created_at") == before.created_at for row in journal.splitlines())


@pytest.mark.anyio
async def test_replay_jsonl_reopen_clears_completion_then_records_new_attempt(tmp_path: Path) -> None:
    path = tmp_path / "tasks.jsonl"
    archive = tmp_path / "archive.jsonl"
    store = TaskStore(path, archive_path=archive)
    task = await store.create(_task_request())
    await store.claim_by_id(task.id, claimed_by_session="first")
    await store.complete(task.id, "First attempt")
    await store.reopen(task.id, "retry")
    await store.flush_buffer()

    retry = TaskStore(path, archive_path=archive)
    retry.replay_jsonl()
    reopened = retry.get_task(task.id)
    assert reopened is not None and reopened.status == TaskStatus.OPEN
    assert reopened.priority == task.priority == 0
    assert reopened.created_at == task.created_at
    assert reopened.completed_at is None and reopened.claimed_at is None
    assert reopened.claimed_by_session is None
    assert reopened.metadata["janitor_reopen_count"] == 1
    await retry.claim_by_id(task.id, expected_version=reopened.version, claimed_by_session="second")
    failed = await retry.fail(task.id, "Second attempt")
    await retry.flush_buffer()
    final = TaskStore(path)
    final.replay_jsonl()
    restored = final.get_task(task.id)
    assert restored is not None and restored.status == TaskStatus.FAILED
    assert restored.claimed_by_session == "second"
    assert restored.created_at == task.created_at
    assert restored.completed_at == failed.completed_at and restored.completed_at is not None
    assert restored.version == failed.version


@pytest.mark.parametrize("bad", [None, True, -1, "not a clock", float("nan"), float("inf"), 10**400])
def test_replay_jsonl_sparse_and_malformed_times(tmp_path: Path, bad: object) -> None:
    path = tmp_path / "tasks.jsonl"
    base = {"id": "t", "title": "t", "description": "d", "role": "backend"}
    rows = [
        {**base, "status": "open", "created_at": bad},
        {"id": "t", "status": "done", "created_at": 100.5, "completed_at": 105.5},
        {"id": "t", "status": "done", "created_at": bad, "completed_at": bad},
        {"id": "t", "status": "done", "version": 4},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    store = TaskStore(path)
    store.replay_jsonl()
    task = store.get_task("t")
    assert task is not None and task.version == 4
    assert task.created_at == 100.5
    assert task.completed_at == (None if bad is None else 105.5)


@pytest.mark.anyio
async def test_replay_jsonl_legacy_time_is_unknown_not_elapsed(tmp_path: Path) -> None:
    from bernstein.core.tasks.priority_aging import apply_aging

    path = tmp_path / "tasks.jsonl"
    base = {"title": "t", "description": "d", "role": "backend", "priority": 3}
    rows = [
        {**base, "id": "old", "status": "open"},
        {"id": "old", "status": "failed", "completed_at": 123.5},
        {**base, "id": "waiting", "status": "waiting_for_subtasks"},
        {**base, "id": "manager", "role": "manager", "status": "claimed"},
        {**base, "id": "unrelated", "status": "open", "created_at": 4_000_000_000.5},
        {**base, "id": "pending", "status": "open"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    for _ in range(2):
        store = TaskStore(path, archive_path=tmp_path / "archive.jsonl")
        store.replay_jsonl()
        old = store.get_task("old")
        assert old is not None and old.created_at == 0.0 and old.completed_at == 123.5
        pending = store.get_task("pending")
        assert pending is not None and pending.created_at == 0.0
        assert apply_aging([pending], now=100_000.0) == []
        assert await store.check_subtask_timeouts(timeout_s=1) == []
    unrelated = store.get_task("unrelated")
    assert unrelated is not None and unrelated.created_at == 4_000_000_000.5
    planner = await store.complete("manager", "Unrelated work must not count as a child")
    assert planner.status == TaskStatus.FAILED
    await store.claim_by_id("pending")
    await store.fail("pending", "legacy")
    await store.flush_buffer()
    assert store.read_archive(limit=1)[0]["duration_seconds"] == 0.0


@pytest.mark.anyio
async def test_replay_jsonl_preserves_claim_for_cooperative_stop(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)

    task = await store.create(_task_request())
    claimed = await store.claim_by_id(task.id, expected_version=task.version, claimed_by_session="node-a")
    claimed_at = claimed.claimed_at
    claimed_by_session = claimed.claimed_by_session
    assert claimed_at is not None
    assert claimed_by_session == "node-a"
    await store.cancel_cascade(task.id, "operator", cooperative=True)
    await store.flush_buffer()

    replayed = TaskStore(jsonl_path)
    replayed.replay_jsonl()
    restored = replayed.get_task(task.id)

    assert restored is not None
    assert restored.status == TaskStatus.STOP_REQ
    assert (restored.claimed_at, restored.claimed_by_session) == (claimed_at, claimed_by_session)


@pytest.mark.parametrize(
    ("claim_update", "expected_claim"),
    [
        pytest.param({"claimed_at": 20.0}, (20.0, "node-a"), id="replace-timestamp"),
        pytest.param({"claimed_at": None}, (None, "node-a"), id="clear-timestamp"),
        pytest.param({"claimed_by_session": "node-b"}, (10.0, "node-b"), id="replace-session"),
        pytest.param({"claimed_by_session": None}, (10.0, None), id="clear-session"),
    ],
)
def test_replay_jsonl_merges_sparse_claim_updates(
    tmp_path: Path,
    claim_update: dict[str, float | str | None],
    expected_claim: tuple[float | None, str | None],
) -> None:
    jsonl_path = tmp_path / "tasks.jsonl"
    first_record = {
        "id": "T-1",
        "title": "Implement parser",
        "description": "Write the parser module.",
        "role": "backend",
        "status": "stop_req",
        "claimed_at": 10.0,
        "claimed_by_session": "node-a",
    }
    later_record = {"id": "T-1", "status": "stop_req", **claim_update}
    jsonl_path.write_text(f"{json.dumps(first_record)}\n{json.dumps(later_record)}\n", encoding="utf-8")

    replayed = TaskStore(jsonl_path)
    replayed.replay_jsonl()
    restored = replayed.get_task("T-1")

    assert restored is not None
    assert (restored.claimed_at, restored.claimed_by_session) == expected_claim


@pytest.mark.anyio
async def test_replay_jsonl_preserves_subtask_parent_context(tmp_path: Path) -> None:
    """A subtask's parent_context survives the JSONL write/replay round-trip.

    The parent agent's context summary is the only thing tying a subtask to
    the exploration that produced it. If the serialiser drops it, the subtask
    is silently rebuilt without that context after a restart and the spawned
    agent starts cold.
    """
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)
    parent_context = "Parent explored src/parser.py and chose a recursive-descent design."

    task = await store.create(_task_request(parent_context=parent_context))
    await store.flush_buffer()

    in_memory = store.get_task(task.id)
    assert in_memory is not None
    assert in_memory.parent_context == parent_context

    replayed = TaskStore(jsonl_path)
    replayed.replay_jsonl()
    restored = replayed.get_task(task.id)

    assert restored is not None
    assert restored.parent_context == parent_context


@pytest.mark.parametrize(
    "sensitivity", ["public", "internal", "confidential", None], ids=["public", "internal", "confidential", "legacy"]
)
def test_replay_jsonl_preserves_sensitivity_and_policy(tmp_path: Path, sensitivity: str | None) -> None:
    """Explicit and legacy records retain classification without losing policy or identity."""
    spec = ApprovalSpec(prompt="Synthetic operator gate?", timeout_seconds=123, default_action="fail")
    record: dict[str, Any] = {
        "id": "classification",
        "title": "Synthetic task",
        "description": "Replay classification",
        "role": "backend",
        "status": "claimed",
        "tenant_id": "team-a",
        "approval_required": True,
        "approval_spec": spec.to_dict(),
        "claimed_by_session": "synthetic-session",
        "assigned_agent": "synthetic-worker",
        "parent_session_id": "synthetic-parent",
        "version": 7,
    }
    if sensitivity is not None:
        record["sensitivity"] = sensitivity
    jsonl_path = tmp_path / "tasks.jsonl"
    jsonl_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    store = TaskStore(jsonl_path, archive_path=tmp_path / "archive.jsonl")

    store.replay_jsonl()
    restored = store.get_task("classification")

    assert restored is not None
    assert restored.approval_spec == spec
    assert restored.approval_required is True
    assert restored.claimed_by_session == "synthetic-session"
    assert restored.assigned_agent == "synthetic-worker"
    assert restored.parent_session_id == "synthetic-parent"
    assert restored.tenant_id == "team-a"
    assert restored.status is TaskStatus.CLAIMED
    assert restored.version == 7
    assert restored.sensitivity == (sensitivity if sensitivity is not None else "internal")


@pytest.mark.anyio
async def test_governance_journal_claim_roundtrip(tmp_path: Path) -> None:
    """Actual claim records retain policy and latest metadata after a fresh replay."""
    path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(path)
    task = await store.create(_task_request())
    spec = ApprovalSpec(prompt="Synthetic journal gate", timeout_seconds=137, default_action="fail")
    task.approval_required = True
    task.approval_spec = spec
    task.sensitivity = "confidential"
    await store.claim_by_id(task.id, expected_version=task.version, claimed_by_session="synthetic-holder")
    journal = path.read_bytes()
    records = [json.loads(line) for line in journal.splitlines()]
    assert len(records) >= 2
    assert records[-1]["approval_spec"] == spec.to_dict()
    assert records[-1]["sensitivity"] == "confidential"
    restored_store = TaskStore(path)
    restored_store.replay_jsonl()
    restored = restored_store.get_task(task.id)
    assert restored is not None and restored is not task
    assert (restored.approval_required, restored.approval_spec, restored.sensitivity) == (True, spec, "confidential")
    assert (restored.claimed_by_session, restored.version, restored.claimed_at) == (
        "synthetic-holder",
        task.version,
        task.claimed_at,
    )
    assert restored_store.list_tasks(status="claimed") == [restored]
    assert restored_store.list_tasks(status="open") == []
    assert path.read_bytes() == journal


@pytest.mark.parametrize("update", ["absent", "clear", "replace"])
def test_governance_journal_sparse_updates_preserve_identity(tmp_path: Path, update: str) -> None:
    """Absent legacy keys preserve prior values; explicit nullable values clear them."""
    spec = ApprovalSpec(prompt="First gate", timeout_seconds=137, default_action="fail")
    record: dict[str, Any] = {
        "id": "synthetic-journal",
        "title": "Synthetic",
        "description": "Journal fixture",
        "role": "backend",
        "status": "open",
        "approval_required": True,
        "approval_spec": spec.to_dict(),
        "sensitivity": "confidential",
        "claimed_by_session": "first-holder",
        "claimed_at": 10.0,
        "version": 7,
    }
    path = tmp_path / "tasks.jsonl"
    path.write_text(json.dumps(record) + "\n")
    store = TaskStore(path)
    store.replay_jsonl()
    original = store.get_task(record["id"])
    assert original is not None
    patch: dict[str, Any] = {"id": record["id"], "status": "claimed"}
    if update == "clear":
        patch.update(
            approval_required=False,
            approval_spec=None,
            sensitivity="internal",
            claimed_by_session=None,
            claimed_at=None,
            version=8,
        )
    elif update == "replace":
        patch.update(
            approval_required=True,
            approval_spec={"prompt": "Next gate", "timeout_seconds": 42, "default_action": "reject"},
            sensitivity="public",
            claimed_by_session="next-holder",
            claimed_at=20.0,
            version=9,
        )
    with path.open("a") as stream:
        stream.write(json.dumps(patch) + "\n")
    journal = path.read_bytes()
    for _ in range(2):
        store.replay_jsonl()
        restored = store.get_task(record["id"])
        assert restored is original
        body = restored.to_dict()
        for field in (
            "approval_required",
            "approval_spec",
            "sensitivity",
            "claimed_by_session",
            "claimed_at",
            "version",
        ):
            assert body[field] == patch.get(field, record[field])
        assert store.list_tasks(status="claimed") == [original]
        assert store.list_tasks(status="open") == []
        assert store._by_role_status[("backend", TaskStatus.CLAIMED)] == [original.id]
        assert store._by_role_status[("backend", TaskStatus.OPEN)] == []
    assert path.read_bytes() == journal


@pytest.mark.parametrize("malformed", ["a string", [], False, 0])
def test_governance_journal_malformed_approval_spec_keeps_valid_policy(
    tmp_path: Path, malformed: object, caplog: pytest.LogCaptureFixture
) -> None:
    """A later record with a malformed approval_spec keeps the last valid policy."""
    spec = ApprovalSpec(prompt="First gate", timeout_seconds=137, default_action="fail")
    record: dict[str, Any] = {
        "id": "synthetic-malformed",
        "title": "Synthetic",
        "description": "Journal fixture",
        "role": "backend",
        "status": "open",
        "approval_required": True,
        "approval_spec": spec.to_dict(),
    }
    path = tmp_path / "tasks.jsonl"
    path.write_text(
        json.dumps(record)
        + "\n"
        + json.dumps({"id": record["id"], "status": "open", "approval_spec": malformed})
        + "\n"
    )
    store = TaskStore(path)
    with caplog.at_level("WARNING"):
        store.replay_jsonl()
    restored = store.get_task(record["id"])
    assert restored is not None
    assert restored.approval_spec == spec
    assert restored.approval_required is True
    assert "invalid approval_spec" in caplog.text


@pytest.mark.parametrize("invalid", ["bogus", None, [], 0])
def test_replay_keeps_sensitivity_when_a_later_record_is_invalid(
    tmp_path: Path, invalid: object, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "tasks.jsonl"
    record = {"id": "t1", "title": "T", "description": "D", "role": "backend", "sensitivity": "confidential"}
    later = {"id": "t1", "status": "open", "sensitivity": invalid}
    path.write_text(json.dumps(record) + "\n" + json.dumps(later) + "\n")
    store = TaskStore(path)
    with caplog.at_level("WARNING"):
        store.replay_jsonl()
    restored = store.get_task("t1")
    assert restored is not None
    assert restored.sensitivity == "confidential"
    assert "invalid sensitivity for task t1" in caplog.text


def test_replay_applies_a_later_valid_sensitivity(tmp_path: Path) -> None:
    path = tmp_path / "tasks.jsonl"
    record = {"id": "t1", "title": "T", "description": "D", "role": "backend", "sensitivity": "confidential"}
    path.write_text(json.dumps(record) + "\n" + json.dumps({"id": "t1", "sensitivity": "public"}) + "\n")
    store = TaskStore(path)
    store.replay_jsonl()
    restored = store.get_task("t1")
    assert restored is not None
    assert restored.sensitivity == "public"


@pytest.mark.anyio
async def test_claim_by_id_rejects_stale_expected_version(tmp_path: Path) -> None:
    """claim_by_id enforces optimistic locking on task version."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    task = await store.create(_task_request())
    stale_version = task.version
    await store.claim_by_id(task.id, expected_version=stale_version)

    with pytest.raises(ValueError, match="Version conflict"):
        await store.claim_by_id(task.id, expected_version=stale_version)


@pytest.mark.anyio
async def test_create_rejects_missing_dependency_ids(tmp_path: Path) -> None:
    """Creating a task with a nonexistent dependency raises HTTP 422."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    with pytest.raises(HTTPException, match="non-existent"):
        await store.create(_task_request(depends_on=["missing-task"]))


@pytest.mark.anyio
async def test_list_tasks_filters_open_tasks_by_completed_dependencies(tmp_path: Path) -> None:
    """Open-task listing hides tasks whose dependencies are not yet done."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    dependency = await store.create(_task_request(title="dependency"))
    blocked = await store.create(_task_request(title="blocked", depends_on=[dependency.id]))

    open_before = {task.id for task in store.list_tasks(status="open")}
    await store.claim_by_id(dependency.id, expected_version=dependency.version)
    await store.complete(dependency.id, "done")
    open_after = {task.id for task in store.list_tasks(status="open")}

    assert blocked.id not in open_before
    assert blocked.id in open_after


@pytest.mark.anyio
async def test_closed_dependency_still_satisfies_dependents(tmp_path: Path) -> None:
    """A dependency that moved done -> closed keeps its dependents claimable.

    Done tasks transition to closed once their agent is reaped and its branch
    merged (soft-archive via status). Dependents must stay visible in the
    open listing and remain claimable after that transition.
    """
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    dependency = await store.create(_task_request(title="dependency"))
    blocked = await store.create(_task_request(title="blocked", depends_on=[dependency.id]))

    await store.claim_by_id(dependency.id, expected_version=dependency.version)
    await store.complete(dependency.id, "done")
    await store.close(dependency.id)

    open_ids = {task.id for task in store.list_tasks(status="open")}
    assert blocked.id in open_ids

    claimed = await store.claim_by_id(blocked.id, expected_version=blocked.version)
    assert claimed.status == TaskStatus.CLAIMED


@pytest.mark.anyio
async def test_status_summary_reports_counts_by_status(tmp_path: Path) -> None:
    """status_summary aggregates task counts and per-role breakdowns."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    open_task = await store.create(_task_request(title="open", role="backend"))
    claimed_task = await store.create(_task_request(title="claimed", role="backend"))
    failed_task = await store.create(_task_request(title="failed", role="qa"))

    await store.claim_by_id(claimed_task.id, expected_version=claimed_task.version)
    await store.claim_by_id(failed_task.id, expected_version=failed_task.version)
    await store.fail(failed_task.id, "boom")
    await store.flush_buffer()

    summary: dict[str, Any] = store.status_summary()

    assert summary["total"] == 3
    assert summary["open"] == 1
    assert summary["claimed"] == 1
    assert summary["failed"] == 1
    assert store.get_task(open_task.id) is not None


@pytest.mark.anyio
async def test_replay_progress_restores_entries_and_snapshots_after_restart(tmp_path: Path) -> None:
    """audit-023: progress entries + snapshots survive a simulated server restart.

    Writes 10 progress entries and 3 snapshots through one TaskStore, then
    instantiates a fresh store pointing at the same paths and verifies the
    full history is replayed back into memory.
    """
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)
    task = await store.create(_task_request(title="progress-persistence"))

    for i in range(10):
        await store.add_progress(task.id, f"step {i}", percent=i * 10)
    for i in range(3):
        store.add_snapshot(
            task.id,
            files_changed=i,
            tests_passing=i * 2,
            errors=0,
            last_file=f"file_{i}.py",
        )
    await store.flush_buffer()

    # Simulate a server restart: brand-new TaskStore, replay from disk only.
    restored = TaskStore(jsonl_path)
    restored.replay_jsonl()
    restored_task = restored.get_task(task.id)

    assert restored_task is not None
    entries = list(restored_task.progress_log)
    assert len(entries) == 10
    assert [entry["message"] for entry in entries] == [f"step {i}" for i in range(10)]
    assert [entry["percent"] for entry in entries] == [i * 10 for i in range(10)]

    snapshots = restored.get_snapshots(task.id)
    assert len(snapshots) == 3
    assert [snap.files_changed for snap in snapshots] == [0, 1, 2]
    assert [snap.last_file for snap in snapshots] == ["file_0.py", "file_1.py", "file_2.py"]

    # The progress file itself must exist under .sdd/runtime/progress/.
    progress_file = jsonl_path.parent / "progress" / f"{task.id}.jsonl"
    assert progress_file.exists()
    lines = progress_file.read_text().splitlines()
    assert len(lines) == 13  # 10 entries + 3 snapshots


def _write_archive(archive_path: Path, records: list[dict[str, Any]]) -> None:
    """Write archive rows verbatim, as a hand edit or an older writer would."""
    import json

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    archive_path.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )


def test_read_archive_does_not_coerce_a_stored_tenant_id(tmp_path: Path) -> None:
    """A non-string tenant id is a row that cannot be read, not one to convert.

    The archive is JSON, so the field holds whatever was written. Coercing
    before validating turns `true` into `"True"` and `null` into `"None"`,
    both of which satisfy the identifier rules, and the row is then handed to
    whichever tenant happens to carry that name.
    """
    archive_path = tmp_path / "archive" / "tasks.jsonl"
    _write_archive(
        archive_path,
        [
            {"task_id": "boolean-row", "tenant_id": True},
            {"task_id": "numeric-row", "tenant_id": 123},
            {"task_id": "owned-row", "tenant_id": "True"},
        ],
    )
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl", archive_path=archive_path)

    records = store.read_archive(limit=50, tenant_id="True")

    assert [record["task_id"] for record in records] == ["owned-row"]


def test_read_archive_keeps_filtering_out_malformed_tenant_ids(tmp_path: Path) -> None:
    """A string that no longer normalizes still matches no tenant."""
    archive_path = tmp_path / "archive" / "tasks.jsonl"
    _write_archive(
        archive_path,
        [
            {"task_id": "legacy-row", "tenant_id": "../escape"},
            {"task_id": "owned-row", "tenant_id": "team-a"},
        ],
    )
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl", archive_path=archive_path)

    records = store.read_archive(limit=50, tenant_id="team-a")

    assert [record["task_id"] for record in records] == ["owned-row"]


@pytest.mark.anyio
async def test_count_tasks_matches_len_list_tasks(tmp_path: Path) -> None:
    """count_tasks returns the exact same number len(list_tasks) returns across filters."""
    store = TaskStore(tmp_path / "runtime" / "tasks.jsonl")

    t1 = await store.create(_task_request(title="task 1"))
    t2 = await store.create(_task_request(title="task 2"))
    await store.claim_by_id(t1.id, expected_version=t1.version)
    await store.complete(t1.id, "done")

    assert store.count_tasks() == len(store.list_tasks())
    assert store.count_tasks(status="open") == len(store.list_tasks(status="open"))
    assert store.count_tasks(status="done") == len(store.list_tasks(status="done"))
    assert store.count_tasks(status="nonexistent") == len(store.list_tasks(status="nonexistent"))
    assert store.count_tasks(tenant_id=t2.tenant_id) == len(store.list_tasks(tenant_id=t2.tenant_id))


def _approval_spec() -> ApprovalSpec:
    """Return the valid gate spec used by the journal replay tests."""
    return ApprovalSpec(prompt="Approve the deploy", timeout_seconds=42, default_action="approve")


def _record_line(store: TaskStore, task: Any, **overrides: Any) -> str:
    """Serialise a task record with field overrides as one JSONL line."""
    record = dict(store._task_to_record(task))
    record.update(overrides)
    return json.dumps(record) + "\n"


async def _task_with_spec(store: TaskStore, jsonl_path: Path, spec: ApprovalSpec | dict[str, Any] | None) -> Any:
    """Create a task and write a creation line carrying the given approval spec."""
    task = await store.create(_task_request())
    if isinstance(spec, ApprovalSpec):
        task.approval_spec = spec
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    jsonl_path.write_text(
        _record_line(
            store,
            task,
            approval_spec=(spec.to_dict() if isinstance(spec, ApprovalSpec) else spec),
        ),
        encoding="utf-8",
    )
    return task


@pytest.mark.anyio
async def test_replay_round_trips_approval_spec(tmp_path: Path) -> None:
    """A valid approval_spec survives the JSONL write/replay round-trip."""
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)
    spec = _approval_spec()
    task = await _task_with_spec(store, jsonl_path, spec)

    assert store._task_to_record(task).get("approval_spec") == spec.to_dict()

    replayed = TaskStore(jsonl_path)
    replayed.replay_jsonl()
    restored = replayed.get_task(task.id)

    assert restored is not None
    assert restored.approval_spec == spec


@pytest.mark.anyio
async def test_replay_explicit_none_clears_approval_spec(tmp_path: Path) -> None:
    """An explicit null approval_spec in a later record clears the gate."""
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)
    task = await _task_with_spec(store, jsonl_path, _approval_spec())
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(_record_line(store, task, approval_spec=None))

    replayed = TaskStore(jsonl_path)
    replayed.replay_jsonl()
    restored = replayed.get_task(task.id)

    assert restored is not None
    assert restored.approval_spec is None


@pytest.mark.parametrize(
    ("malformed", "reason"),
    [
        ("a string", "str"),
        ([], "list"),
        (False, "bool"),
        (0, "int"),
        ({}, "prompt"),
        ({"prompt": "", "timeout_seconds": 10, "default_action": "reject"}, "non-empty"),
        ({"prompt": "Next gate", "timeout_seconds": None, "default_action": "reject"}, "NoneType"),
    ],
)
@pytest.mark.anyio
async def test_replay_malformed_approval_spec_keeps_valid_policy(
    tmp_path: Path, malformed: object, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Malformed approval_spec values keep the last valid gate and do not abort replay."""
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)
    original = _approval_spec()
    task = await _task_with_spec(store, jsonl_path, original)
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(_record_line(store, task, approval_spec=malformed))

    replayed = TaskStore(jsonl_path)
    with caplog.at_level("WARNING"):
        replayed.replay_jsonl()
    restored = replayed.get_task(task.id)

    assert restored is not None
    assert restored.approval_spec == original
    warning = caplog.text
    assert task.id in warning
    assert str(jsonl_path) in warning
    assert "2" in warning
    assert reason in warning

    # A valid record after the corrupt line must still be replayed.
    replacement = ApprovalSpec(prompt="Second gate", timeout_seconds=7, default_action="reject")
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(_record_line(store, task, approval_spec=replacement.to_dict()))
    replayed_again = TaskStore(jsonl_path)
    replayed_again.replay_jsonl()
    latest = replayed_again.get_task(task.id)

    assert latest is not None
    assert latest.approval_spec == replacement


@pytest.mark.parametrize(
    ("malformed", "reason"),
    [
        ({"prompt": "", "timeout_seconds": 10, "default_action": "reject"}, "non-empty"),
        ({}, "prompt"),
        ({"prompt": "Gate", "timeout_seconds": None, "default_action": "reject"}, "NoneType"),
        ("a string", "str"),
        ([], "list"),
        (False, "bool"),
        (0, "int"),
    ],
)
@pytest.mark.anyio
async def test_replay_skips_creation_line_with_malformed_approval_spec(
    tmp_path: Path, malformed: object, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fail closed: a creation line with a malformed or non-mapping gate is skipped, never dropped to no gate."""
    jsonl_path = tmp_path / "runtime" / "tasks.jsonl"
    store = TaskStore(jsonl_path)
    corrupt = await store.create(_task_request(title="gated"))
    other = await store.create(_task_request(title="ungated"))
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    jsonl_path.write_text(
        _record_line(store, corrupt, approval_spec=malformed) + _record_line(store, other, approval_spec=None),
        encoding="utf-8",
    )

    replayed = TaskStore(jsonl_path)
    with caplog.at_level("WARNING"):
        replayed.replay_jsonl()

    assert replayed.get_task(corrupt.id) is None
    assert replayed.get_task(other.id) is not None
    warning = caplog.text
    assert corrupt.id in warning
    assert str(jsonl_path) in warning
    assert "1" in warning
    assert reason in warning
