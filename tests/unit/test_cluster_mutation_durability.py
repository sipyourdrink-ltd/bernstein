"""Failed SQLite writes must leave live node references at their committed state."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import TYPE_CHECKING

import pytest

from bernstein.core.protocols.cluster.cluster import NodeRegistry
from bernstein.core.tasks.models import ClusterConfig, NodeCapacity, NodeInfo, NodeStatus

if TYPE_CHECKING:
    from pathlib import Path


def test_blocked_registration_does_not_publish_a_worker(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    registry = NodeRegistry(ClusterConfig(), db)
    worker = NodeInfo(id="a", status=NodeStatus.OFFLINE, last_heartbeat=0.0)
    before = deepcopy(worker)
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            registry.register(worker)
        assert worker == before
        assert registry.list_nodes() == []
        assert registry.best_node_for_task() is None

    registry.register(NodeInfo(id="b"))
    assert NodeRegistry(ClusterConfig(), db).get("a") is None
    assert registry.register(worker) is worker
    assert NodeRegistry(ClusterConfig(), db).get("a") is not None


@pytest.mark.parametrize("operation", ["cordon", "start_drain", "uncordon", "reregister", "heartbeat"])
def test_failed_update_keeps_live_worker_and_allows_retry(tmp_path: Path, operation: str) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), db)
    worker = reg.register(NodeInfo(id="a", name="first", capacity=NodeCapacity(disk_free_mb=4096)))
    if operation == "uncordon":
        reg.cordon("a")
    before = deepcopy(worker)
    original_capacity = worker.capacity

    def update() -> NodeInfo | None:
        if operation == "reregister":
            return reg.register(NodeInfo(id="a", name="new", labels={"zone": "west"}, cell_ids=["new"]))
        if operation == "heartbeat":
            return reg.heartbeat("a", disk_free_mb=1)
        if operation == "start_drain":
            return reg.start_drain("a")
        if operation == "uncordon":
            return reg.uncordon("a")
        return reg.cordon("a")

    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TRIGGER refuse BEFORE UPDATE ON nodes BEGIN SELECT RAISE(ABORT, 'refused'); END")
        with pytest.raises(sqlite3.IntegrityError, match="refused"):
            update()
        assert reg.get("a") is worker
        assert worker == before
        assert worker.capacity is original_capacity
        conn.execute("DROP TRIGGER refuse")

    reg.register(NodeInfo(id="b"))
    restored = NodeRegistry(ClusterConfig(), db).heartbeat("a")
    assert restored is not None and restored.status == before.status
    assert restored.name == before.name and restored.capacity == before.capacity
    assert update() is worker
    retried = NodeRegistry(ClusterConfig(), db).heartbeat("a")
    assert retried is not None and retried.status == worker.status
    assert retried.name == worker.name and retried.capacity == worker.capacity


def test_stale_workers_are_excluded_even_if_the_batch_write_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), db)
    nodes = [reg.register(NodeInfo(id=key)) for key in ("a", "b")]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TRIGGER refuse_b BEFORE UPDATE ON nodes WHEN NEW.id = 'b' BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        assert reg.mark_stale(timeout_s=0) == nodes
        assert "Failed to persist 2 nodes" in caplog.text
        assert all(node.status is NodeStatus.OFFLINE for node in nodes)
        assert reg.best_node_for_task() is None
        assert reg.mark_stale(timeout_s=0) == []
        assert conn.execute("SELECT count(*) FROM nodes WHERE status='online'").fetchone() == (2,)
        # A failed heartbeat must not silently put a stale worker back into rotation.
        with pytest.raises(sqlite3.IntegrityError, match="refused"):
            reg.heartbeat("b")
        assert reg.best_node_for_task() is None
        conn.execute("DROP TRIGGER refuse_b")
        assert reg.heartbeat("b") is nodes[1]
        assert reg.best_node_for_task() is nodes[1]
        assert reg.mark_stale(timeout_s=0) == [nodes[1]]
        assert conn.execute("SELECT status FROM nodes WHERE id='b'").fetchone() == ("offline",)


def test_configured_unavailable_store_cannot_acknowledge_registration(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    registry = NodeRegistry(ClusterConfig(), blocked / "nodes.db")
    with pytest.raises(RuntimeError, match="node store"):
        registry.register(NodeInfo(id="a"))
    assert registry.get("a") is None

    memory = NodeRegistry(ClusterConfig())
    worker = memory.register(NodeInfo(id="a"))
    assert memory.cordon("a") is worker
    assert worker.status is NodeStatus.CORDONED
