"""Upgrade and removal regressions for the SQLite node registry."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest

from bernstein.core.protocols.cluster.cluster import NodeRegistry
from bernstein.core.protocols.cluster.sqlite_node_store import SQLiteNodeStore
from bernstein.core.tasks.models import ClusterConfig, NodeInfo, NodeStatus

if TYPE_CHECKING:
    from pathlib import Path


def test_unarchived_pre_marker_snapshot_cannot_revive_deleted_nodes(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    legacy = tmp_path / "nodes.json"
    legacy.write_text('[{"id":"a","name":"old"},{"id":"b"}]')
    (tmp_path / "nodes.json.migrated").mkdir()
    # The old importer committed SQLite rows before its archive failed.
    # Subsequent changes to those rows must take precedence over the old file.
    with closing(SQLiteNodeStore(db)) as store:
        store.upsert(NodeInfo(id="a", name="new", status=NodeStatus.CORDONED))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE node_store_migrations")

    registry = NodeRegistry(ClusterConfig(), persist_path=db)
    node = registry.get("a")
    assert node is not None and node.name == "new" and node.status == NodeStatus.CORDONED
    assert registry.get("b") is None
    assert registry.unregister("a")
    assert legacy.exists()
    assert NodeRegistry(ClusterConfig(), persist_path=db).list_nodes() == []


def test_stale_snapshot_is_never_parsed_over_authoritative_rows(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    with closing(SQLiteNodeStore(db)) as store:
        store.upsert(NodeInfo(id="a"))
    legacy = tmp_path / "nodes.json"
    legacy.write_text('[{"id":"a","max_agents":"invalid"}]')
    registry = NodeRegistry(ClusterConfig(), persist_path=db)
    assert registry.unregister("a")
    legacy.write_text('[{"id":"a"}]')
    assert NodeRegistry(ClusterConfig(), persist_path=db).list_nodes() == []


def test_ignored_delete_keeps_registration_until_retry(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    registry = NodeRegistry(ClusterConfig(), persist_path=db)
    node = registry.register(NodeInfo(id="a"))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TRIGGER hold BEFORE DELETE ON nodes BEGIN SELECT RAISE(IGNORE); END")
        with pytest.raises(sqlite3.IntegrityError, match="not deleted"):
            registry.unregister("a")
        assert registry.get("a") is node
        assert conn.execute("SELECT id FROM nodes").fetchall() == [("a",)]
        conn.execute("DROP TRIGGER hold")
    assert registry.unregister("a")
    assert NodeRegistry(ClusterConfig(), persist_path=db).list_nodes() == []


def test_already_absent_row_allows_in_memory_removal(tmp_path: Path) -> None:
    db = tmp_path / "nodes.db"
    registry = NodeRegistry(ClusterConfig(), persist_path=db)
    registry.register(NodeInfo(id="a"))
    with closing(SQLiteNodeStore(db)) as store:
        assert store.delete("a")
    assert registry.unregister("a")
    assert registry.get("a") is None
    assert not registry.unregister("a")
