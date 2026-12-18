"""Tests for POST /tasks/self-create - agent-initiated subtask creation."""

from __future__ import annotations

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
