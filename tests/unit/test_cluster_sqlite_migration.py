"""NodeRegistry persistence and legacy JSON migration through SQLiteNodeStore."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

import pytest

from bernstein.core.protocols.cluster.cluster import NodeRegistry
from bernstein.core.protocols.cluster.sqlite_node_store import SQLiteNodeStore
from bernstein.core.tasks.models import ClusterConfig, NodeCapacity, NodeInfo, NodeStatus

if TYPE_CHECKING:
    from pathlib import Path


def _node(i: int) -> NodeInfo:
    return NodeInfo(id=f"n{i}", name=f"w{i}", url=f"http://w{i}:8052")


def _rows(db: Path) -> dict[str, float]:
    with sqlite3.connect(str(db)) as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT id, last_heartbeat FROM nodes")}


def test_restart_survival_nodes_come_back_offline(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), persist_path=db)
    reg.register(_node(1))
    reg.heartbeat("n1", disk_free_mb=50_000, mem_used_pct=40.0, mesh_rtt_ms=12.0, platform="linux")

    reloaded = NodeRegistry(ClusterConfig(), persist_path=db)
    node = reloaded.get("n1")
    assert node is not None
    assert node.status == NodeStatus.OFFLINE
    assert node.capacity.disk_free_mb == 50_000
    assert node.capacity.platform == "linux"
    assert node.health == "ok"


def test_json_path_migrates_to_sibling_db(tmp_path: Path) -> None:
    legacy = tmp_path / "nodes.json"
    legacy.write_text(
        json.dumps(
            [
                {
                    "id": "old",
                    "name": "w",
                    "url": "http://w",
                    "max_agents": 3,
                    "disk_free_mb": 128,
                    "health": "unhealthy:disk",
                    "unhealthy_since": 42.0,
                }
            ]
        )
    )
    reg = NodeRegistry(ClusterConfig(), persist_path=legacy)
    node = reg.get("old")
    assert node is not None
    assert node.capacity.max_agents == 3
    assert node.capacity.disk_free_mb == 128
    assert node.health == "unhealthy:disk"
    assert node.unhealthy_since == 42.0
    assert (tmp_path / "nodes.db").exists()
    assert not legacy.exists()
    assert (tmp_path / "nodes.json.migrated").exists()
    assert NodeRegistry(ClusterConfig(), persist_path=legacy).get("old") is not None


def test_legacy_json_migrates_when_db_path_given(tmp_path: Path) -> None:
    rows = [{"id": "x1", "name": "w", "url": "http://w"}]
    (tmp_path / "nodes.json").write_text(json.dumps(rows))
    reg = NodeRegistry(ClusterConfig(), persist_path=tmp_path / "nodes.db")
    assert reg.get("x1") is not None
    assert not (tmp_path / "nodes.json").exists()
    assert (tmp_path / "nodes.json.migrated").exists()


def test_register_writes_only_the_touched_row(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), persist_path=db)
    for i in range(1, 200):
        reg.register(_node(i))
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE nodes SET last_heartbeat = 1.0")
    reg.register(_node(200))
    rows = _rows(db)
    assert len(rows) == 200
    assert rows["n200"] > 1.0
    assert all(v == 1.0 for k, v in rows.items() if k != "n200")


def test_unregister_removes_row(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), persist_path=db)
    reg.register(_node(1))
    assert reg.unregister("n1")
    assert _rows(db) == {}


def test_failed_delete_keeps_node_until_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), persist_path=db)
    first = reg.register(_node(1))
    original = SQLiteNodeStore.delete
    attempts = 0

    def fail_once(store: SQLiteNodeStore, node_id: str) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(store, node_id)

    monkeypatch.setattr(SQLiteNodeStore, "delete", fail_once)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        reg.unregister("n1")
    assert reg.get("n1") is first
    assert "n1" in _rows(db)

    reg.register(_node(2))
    assert reg.unregister("n1")
    reloaded = NodeRegistry(ClusterConfig(), persist_path=db)
    assert reloaded.get("n1") is None
    assert reloaded.get("n2") is not None


def test_failed_archive_keeps_store_writable_and_does_not_reimport_deleted_nodes(tmp_path: Path) -> None:
    legacy = tmp_path / "nodes.json"
    legacy.write_text(json.dumps([{"id": "old"}]))
    (tmp_path / "nodes.json.migrated").mkdir()
    db = tmp_path / "nodes.db"

    reg = NodeRegistry(ClusterConfig(), persist_path=db)
    assert reg.get("old") is not None
    assert legacy.exists()
    reg.register(_node(1))
    assert set(_rows(db)) == {"old", "n1"}

    assert reg.unregister("old")
    assert reg.unregister("n1")
    assert _rows(db) == {}
    assert NodeRegistry(ClusterConfig(), persist_path=db).list_nodes() == []


def test_failed_import_rolls_back_nodes_and_migration_marker(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    store = SQLiteNodeStore(db)
    legacy = tmp_path / "nodes.json"
    legacy.write_text(json.dumps([{"id": "a"}, {"id": "b"}]))
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER reject_b BEFORE INSERT ON nodes WHEN NEW.id = 'b' "
            "BEGIN SELECT RAISE(ABORT, 'cannot import b'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="cannot import b"):
            store.migrate_from_json(legacy)
        assert store.count() == 0
        assert legacy.exists()
        conn.execute("DROP TRIGGER reject_b")

    assert store.migrate_from_json(legacy) == 2
    assert set(_rows(db)) == {"a", "b"}
    store.close()


def test_legacy_json_at_configured_extensionless_path_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "workers"
    path.write_text(json.dumps([{"id": "old", "status": "cordoned", "disk_free_mb": 128}]))
    reg = NodeRegistry(ClusterConfig(), persist_path=path)
    old = reg.get("old")
    assert old is not None
    assert old.status == NodeStatus.CORDONED
    assert old.capacity.disk_free_mb == 128
    reg.register(_node(1))

    reloaded = NodeRegistry(ClusterConfig(), persist_path=path)
    assert reloaded.get("old") is not None
    assert reloaded.get("n1") is not None
    assert set(_rows(path)) == {"old", "n1"}


def test_staging_collision_preserves_both_snapshots(tmp_path: Path) -> None:
    path = tmp_path / "workers"
    staged = tmp_path / "workers.legacy.json"
    path.write_text('[{"id": "current"}]')
    staged.write_text('[{"id": "previous"}]')

    NodeRegistry(ClusterConfig(), persist_path=path)
    assert path.read_text() == '[{"id": "current"}]'
    assert staged.read_text() == '[{"id": "previous"}]'


def test_startup_resumes_staged_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "workers"
    staged = tmp_path / "workers.legacy.json"
    staged.write_text('[{"id": "old"}]')

    assert NodeRegistry(ClusterConfig(), persist_path=path).get("old") is not None
    assert (tmp_path / "workers.legacy.json.migrated").read_text() == '[{"id": "old"}]'
    assert set(_rows(path)) == {"old"}


def test_existing_extensionless_sqlite_store_is_reused(tmp_path: Path) -> None:
    path = tmp_path / "workers"
    store = SQLiteNodeStore(path)
    store.upsert(_node(1))
    store.close()

    reg = NodeRegistry(ClusterConfig(), persist_path=path)
    assert reg.get("n1") is not None
    reg.register(_node(2))
    assert set(_rows(path)) == {"n1", "n2"}


def test_cordon_and_drain_survive_restart(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    reg = NodeRegistry(ClusterConfig(), persist_path=db)
    reg.register(_node(1))
    reg.register(_node(2))
    reg.cordon("n1")
    reg.start_drain("n2")
    reloaded = NodeRegistry(ClusterConfig(), persist_path=db)
    n1 = reloaded.get("n1")
    n2 = reloaded.get("n2")
    assert n1 is not None and n1.status == NodeStatus.CORDONED
    assert n2 is not None and n2.status == NodeStatus.DRAINING
    reloaded.uncordon("n1")
    after_uncordon = NodeRegistry(ClusterConfig(), persist_path=db).get("n1")
    assert after_uncordon is not None and after_uncordon.status == NodeStatus.OFFLINE


def test_unhealthy_node_is_skipped_on_sqlite_store(tmp_path: Path) -> None:
    reg = NodeRegistry(ClusterConfig(), persist_path=tmp_path / "nodes.db")
    sick, fine = _node(1), _node(2)
    sick.capacity = NodeCapacity(available_slots=6)
    fine.capacity = NodeCapacity(available_slots=1)
    reg.register(sick)
    reg.register(fine)
    reg.heartbeat("n1", disk_free_mb=1)
    n1 = reg.get("n1")
    assert n1 is not None and n1.health.startswith("unhealthy")
    best = reg.best_node_for_task()
    assert best is not None
    assert best.id == "n2"
