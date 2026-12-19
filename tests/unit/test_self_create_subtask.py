"""Tests for POST /tasks/self-create - agent-initiated subtask creation."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from bernstein.core.server import create_app

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture()
def app(tmp_path: Path):  # type: ignore[no-untyped-def]
    return create_app(jsonl_path=tmp_path / "tasks.jsonl")


@pytest.fixture()
async def client(app) -> AsyncClient:  # type: ignore[no-untyped-def]
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _create_parent(client: AsyncClient) -> dict:  # type: ignore[type-arg]
    resp = await client.post(
        "/tasks",
        json={"title": "parent task", "description": "the parent", "role": "backend"},
    )
    assert resp.status_code == 201
    return dict(resp.json())


@pytest.mark.anyio
async def test_self_create_subtask_appears_in_backlog(client: AsyncClient) -> None:
    """Agent creates subtask via self-create and it appears in backlog with correct parent."""
    parent = await _create_parent(client)

    resp = await client.post(
        "/tasks/self-create",
        json={
            "parent_task_id": parent["id"],
            "title": "subtask one",
            "description": "do the sub-thing",
            "role": "backend",
        },
    )
    assert resp.status_code == 201
    subtask = resp.json()
    assert subtask["parent_task_id"] == parent["id"]
    assert subtask["title"] == "subtask one"
    assert subtask["status"] == "open"

    # Subtask appears in the full task list
    list_resp = await client.get("/tasks")
    assert list_resp.status_code == 200
    task_ids = [t["id"] for t in list_resp.json()]
    assert subtask["id"] in task_ids


@pytest.mark.anyio
async def test_self_create_transitions_parent_to_waiting(client: AsyncClient) -> None:
    """Creating a subtask transitions the parent to waiting_for_subtasks."""
    parent = await _create_parent(client)

    # Claim the parent first so it can transition
    await client.post(f"/tasks/{parent['id']}/claim")

    resp = await client.post(
        "/tasks/self-create",
        json={
            "parent_task_id": parent["id"],
            "title": "child work",
            "description": "decomposed piece",
            "role": "qa",
        },
    )
    assert resp.status_code == 201

    assert "parent_wait_status" not in resp.json()
    assert "parent_wait_message" not in resp.json()

    # Parent should now be waiting
    parent_resp = await client.get(f"/tasks/{parent['id']}")
    assert parent_resp.status_code == 200
    assert parent_resp.json()["status"] == "waiting_for_subtasks"


@pytest.mark.anyio
async def test_self_create_rejects_missing_parent(client: AsyncClient) -> None:
    """Self-create with nonexistent parent returns 404."""
    resp = await client.post(
        "/tasks/self-create",
        json={
            "parent_task_id": "nonexistent123",
            "title": "orphan",
            "description": "no parent",
            "role": "backend",
        },
    )
    assert resp.status_code == 404


@pytest.mark.anyio
async def test_self_create_multiple_subtasks(client: AsyncClient) -> None:
    """Agent can create multiple subtasks under the same parent."""
    parent = await _create_parent(client)
    await client.post(f"/tasks/{parent['id']}/claim")

    for i in range(3):
        resp = await client.post(
            "/tasks/self-create",
            json={
                "parent_task_id": parent["id"],
                "title": f"subtask {i}",
                "description": f"piece {i}",
                "role": "backend",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["parent_task_id"] == parent["id"]
        assert "parent_wait_status" not in resp.json()
        assert "parent_wait_message" not in resp.json()

    # All 3 subtasks + parent = 4 tasks total
    list_resp = await client.get("/tasks")
    assert len(list_resp.json()) == 4


@pytest.mark.anyio
async def test_self_create_keeps_child_when_parent_wait_is_unconfirmed(
    client: AsyncClient, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = await _create_parent(client)
    assert (await client.post(f"/tasks/{parent['id']}/claim")).status_code == 200
    wait = AsyncMock(side_effect=OSError("private storage detail"))
    monkeypatch.setattr(app.state.store, "wait_for_subtasks", wait)

    resp = await client.post(
        "/tasks/self-create",
        json={"parent_task_id": parent["id"], "title": "child", "description": "one piece"},
    )

    assert resp.status_code == 201
    wait.assert_awaited_once_with(parent["id"], 1)
    child = resp.json()
    assert child["parent_wait_status"] == "unconfirmed"
    assert "check the parent" in child["parent_wait_message"].lower()
    assert "do not create" in child["parent_wait_message"].lower()
    assert "private storage detail" not in resp.text
    assert (await client.get(f"/tasks/{parent['id']}")).json()["status"] == "claimed"
    saved = (await client.get(f"/tasks/{child['id']}")).json()
    assert saved["parent_task_id"] == parent["id"]
    assert saved["status"] == "open"
    assert "parent_wait_status" not in saved
    assert len((await client.get("/tasks")).json()) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("failed_update", ["child", "parent"])
async def test_self_create_notification_failure_does_not_change_parent_wait(
    client: AsyncClient, app, monkeypatch: pytest.MonkeyPatch, failed_update: str
) -> None:
    parent = await _create_parent(client)
    await client.post(f"/tasks/{parent['id']}/claim")
    updates = []

    def publish(event: str, data: str, **kwargs: object) -> None:
        if event == "task_update":
            who = "parent" if json.loads(data)["id"] == parent["id"] else "child"
            updates.append(who)
            if who == failed_update:
                raise RuntimeError("notification unavailable")

    monkeypatch.setattr(app.state.sse_bus, "publish", publish)

    resp = await client.post(
        "/tasks/self-create",
        json={"parent_task_id": parent["id"], "title": "child", "description": "one piece"},
    )

    assert resp.status_code == 201
    assert updates == ["child", "parent"]
    assert "parent_wait_status" not in resp.json()
    assert "parent_wait_message" not in resp.json()
    assert (await client.get(f"/tasks/{parent['id']}")).json()["status"] == "waiting_for_subtasks"


def _keyed_body(parent_id: str) -> dict[str, str]:
    return {
        "parent_task_id": parent_id,
        "title": "child",
        "description": "one piece",
        "role": "qa",
        "idempotency_key": "split-step-01",
    }


@pytest.mark.anyio
async def test_keyed_split_survives_concurrent_retries_and_replay(client: AsyncClient, app, tmp_path: Path) -> None:
    parent = await _create_parent(client)
    pid = parent["id"]
    assert (await client.post(f"/tasks/{pid}/claim")).status_code == 200
    created: list[str] = []
    app.state.store.add_task_created_listener(lambda task: created.append(task.id))
    body = _keyed_body(pid)
    first, duplicate = await asyncio.gather(
        client.post("/tasks/self-create", json=body), client.post("/api/v1/tasks/self-create", json=body)
    )
    assert first.status_code == duplicate.status_code == 201
    cid = first.json()["id"]
    assert duplicate.json()["id"] == cid
    assert created == [cid]
    assert "split-step-01" not in first.text
    path = tmp_path / "tasks.jsonl"
    journal = path.read_bytes()
    assert b"split-step-01" not in journal
    assert app.state.store.get_task(pid).subtask_wait_started_at is not None

    restarted = create_app(jsonl_path=path)
    store = restarted.state.store
    store.replay_jsonl()
    store.recover_stale_claimed_tasks()
    assert store.get_task(pid).status.value == "waiting_for_subtasks"
    assert store.get_task(pid).subtask_wait_started_at == app.state.store.get_task(pid).subtask_wait_started_at
    assert store.count_subtasks(pid) == 1
    async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://test") as retry:
        repeated = await retry.post("/tasks/self-create", json=body)
        assert repeated.status_code == 201
        assert repeated.json()["id"] == cid
        conflict = await retry.post("/tasks/self-create", json={**body, "title": "different"})
        assert conflict.status_code == 409
        assert path.read_bytes() == journal
        assert (await retry.post(f"/tasks/{cid}/claim")).status_code == 200
        done = await retry.post(f"/tasks/{cid}/complete", json={"result_summary": "one accepted result"})
        assert done.status_code == 200
        later = await retry.post("/tasks/self-create", json=body)
        assert later.json()["id"] == cid
        assert later.json()["status"] == "done"
        assert store.get_task(pid).status.value == "done"
        assert store.count_subtasks(pid) == 1


@pytest.mark.anyio
async def test_keyed_split_rejects_another_parent_and_invalid_inputs(client: AsyncClient, app) -> None:
    first = await _create_parent(client)
    second = await client.post("/tasks", json={"title": "other", "description": "other", "role": "backend"})
    assert second.status_code == 201
    pid = first["id"]
    body = _keyed_body(pid)
    for key in ("", "  ", "k" * 129):
        assert (await client.post("/tasks/self-create", json={**body, "idempotency_key": key})).status_code == 422
    missing_dep = await client.post("/tasks/self-create", json={**body, "depends_on": ["absent"]})
    assert missing_dep.status_code == 422
    assert app.state.store.count_subtasks(pid) == 0
    assert (await client.post("/tasks/self-create", json=body)).status_code == 201
    other = second.json()["id"]
    assert (await client.post("/tasks/self-create", json=_keyed_body(other))).status_code == 409
    assert app.state.store.count_subtasks(other) == 0
    assert app.state.store.get_task(other).status.value == "open"
    sibling = await client.post("/tasks/self-create", json={**body, "idempotency_key": "split-step-02"})
    assert sibling.status_code == 201
    assert app.state.store.count_subtasks(pid) == 2


@pytest.mark.anyio
async def test_keyed_split_does_not_create_work_for_a_terminal_parent(client: AsyncClient, app) -> None:
    parent = await _create_parent(client)
    pid = parent["id"]
    assert (await client.post(f"/tasks/{pid}/claim")).status_code == 200
    assert (await client.post(f"/tasks/{pid}/complete", json={"result_summary": "finished"})).status_code == 200
    assert (await client.post("/tasks/self-create", json=_keyed_body(pid))).status_code == 409
    assert app.state.store.count_subtasks(pid) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["replace", "short-copy", "fsync"])
async def test_keyed_split_failed_publication_leaves_no_child_or_wait(
    client: AsyncClient, app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    import os
    import shutil

    from bernstein.core.tasks.task_store_core import TaskStore

    pid = (await _create_parent(client))["id"]
    assert (await client.post(f"/tasks/{pid}/claim")).status_code == 200
    path = tmp_path / "tasks.jsonl"
    before = path.read_bytes()
    created: list[str] = []
    app.state.store.add_task_created_listener(lambda task: created.append(task.id))
    replace = os.replace

    def refuse_publication(src: str, dst: str) -> None:
        if str(dst) == str(path):
            raise OSError("synthetic unavailable storage")
        replace(src, dst)

    with monkeypatch.context() as faults:
        if fault == "replace":
            faults.setattr(os, "replace", refuse_publication)
        elif fault == "short-copy":
            faults.setattr(shutil, "copyfileobj", lambda src, dst: dst.write(src.readline()))
        else:
            from unittest.mock import Mock

            faults.setattr(os, "fsync", Mock(side_effect=OSError("synthetic failed sync")))
        rejected = await client.post("/tasks/self-create", json=_keyed_body(pid))
    assert rejected.status_code == 503
    assert "synthetic" not in rejected.text
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".task-split-*"))
    assert created == []
    reloaded = TaskStore(path)
    reloaded.replay_jsonl()
    for store in (app.state.store, reloaded):
        assert store.count_subtasks(pid) == 0
        assert store.get_task(pid).status.value == "claimed"
    retry = await client.post("/tasks/self-create", json=_keyed_body(pid))
    assert retry.status_code == 201
    assert created == [retry.json()["id"]]
    assert app.state.store.get_task(pid).status.value == "waiting_for_subtasks"


@pytest.mark.anyio
async def test_keyed_split_mirror_failure_keeps_committed_id(
    client: AsyncClient, app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = (await _create_parent(client))["id"]
    body = _keyed_body(pid)
    mirror = AsyncMock(side_effect=OSError("synthetic mirror outage"))
    monkeypatch.setattr(app.state.store, "_append_tenant_backlog_record", mirror)
    first = await client.post("/tasks/self-create", json=body)
    retry = await client.post("/tasks/self-create", json=body)
    assert first.status_code == retry.status_code == 201
    assert first.json()["id"] == retry.json()["id"]
    mirror.assert_awaited_once()
    restarted = create_app(jsonl_path=tmp_path / "tasks.jsonl")
    restarted.state.store.replay_jsonl()
    assert restarted.state.store.count_subtasks(pid) == 1
    assert restarted.state.store.get_task(pid).status.value == "waiting_for_subtasks"


@pytest.mark.anyio
async def test_keyed_split_keys_are_tenant_scoped(app, tmp_path: Path) -> None:
    from bernstein.core.server.server_models import TaskCreate

    store = app.state.store
    requests = []
    for tenant in ("first", "second"):
        parent = await store.create(TaskCreate(title="parent", description="test", role="qa", tenant_id=tenant))
        req = TaskCreate(title="child", description="piece", role="qa", tenant_id=tenant, parent_task_id=parent.id)
        child, waiting, created = await store.create_subtask_once(
            req, key_digest="same-key-digest", request_digest=tenant
        )
        assert created
        assert waiting is parent
        requests.append((req, child.id))
    assert requests[0][1] != requests[1][1]

    restarted = create_app(jsonl_path=tmp_path / "tasks.jsonl")
    restarted.state.store.replay_jsonl()
    for req, cid in requests:
        child, waiting, created = await restarted.state.store.create_subtask_once(
            req, key_digest="same-key-digest", request_digest=req.tenant_id
        )
        assert not created
        assert waiting is None
        assert (child.id, child.tenant_id) == (cid, req.tenant_id)
