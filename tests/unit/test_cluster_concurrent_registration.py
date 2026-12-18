"""Registration by name and URL must not duplicate a worker during a slow write."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Request

from bernstein.core.grpc_gen import cluster_pb2
from bernstein.core.protocols.cluster.cluster import NodeRegistry
from bernstein.core.protocols.cluster.sqlite_node_store import SQLiteNodeStore
from bernstein.core.protocols.grpc.grpc_server import ClusterServiceImpl
from bernstein.core.routes.task_cluster import register_node
from bernstein.core.server.server_models import NodeCapacitySchema, NodeRegisterRequest
from bernstein.core.tasks.models import ClusterConfig, NodeInfo, NodeStatus

_URL = "http://worker.example.test:8052"


def _register(registry: NodeRegistry, transport: str, name: str = "worker", url: str = _URL) -> str:
    if transport == "rest":
        app = SimpleNamespace(state=SimpleNamespace(node_registry=registry))
        request = Request({"type": "http", "app": app})
        body = NodeRegisterRequest(name=name, url=url, capacity=NodeCapacitySchema(max_agents=3, available_slots=3))
        return register_node(body, request).id

    assert transport == "grpc"
    message = cluster_pb2.RegisterNodeRequest(
        name=name, url=url, capacity=cluster_pb2.NodeCapacity(max_agents=3, available_slots=3)
    )
    reply: cluster_pb2.RegisterNodeResponse = asyncio.run(ClusterServiceImpl(registry).RegisterNode(message, None))
    return reply.node.id


@pytest.mark.parametrize("first", ["rest", "grpc"])
@pytest.mark.parametrize("second", ["rest", "grpc"])
def test_overlapping_registrations_share_one_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    db = tmp_path / "nodes.db"
    registry = NodeRegistry(ClusterConfig(), db)
    writing = threading.Event()
    overlap = threading.Event()
    register = registry.register
    upsert = SQLiteNodeStore.upsert

    def entering(node: NodeInfo, **options: bool) -> NodeInfo:
        if writing.is_set():
            overlap.set()
        return register(node, **options)

    def slow_write(store: SQLiteNodeStore, node: NodeInfo) -> None:
        if not writing.is_set():
            writing.set()
            assert overlap.wait(5), "second request did not enter registration during the first write"
        upsert(store, node)

    # Both requests enter register before the first worker becomes visible.
    # The old per-handler lookups would already have selected two distinct IDs.
    monkeypatch.setattr(registry, "register", entering)
    monkeypatch.setattr(SQLiteNodeStore, "upsert", slow_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_register, registry, first)
        assert writing.wait(5)
        other = _register(registry, second)
        assert pending.result(timeout=5) == other

    assert registry.cluster_summary()["available_slots"] == 3
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT id FROM nodes").fetchall() == [(other,)]
    restored = NodeRegistry(ClusterConfig(), db)
    assert [node.id for node in restored.list_nodes()] == [other]
    assert _register(restored, first) == other
    assert restored.cluster_summary()["available_slots"] == 3
    restored.cordon(other)
    assert _register(restored, second) == other
    assert restored.list_nodes()[0].status == NodeStatus.CORDONED


@pytest.mark.parametrize(
    ("name", "url", "next_url"),
    [("worker", _URL, "http://worker.example.test:9052"), ("", _URL, _URL), ("worker", "", ""), ("", "", "")],
)
def test_distinct_or_incomplete_identities_stay_separate(name: str, url: str, next_url: str) -> None:
    registry = NodeRegistry(ClusterConfig())
    first = _register(registry, "rest", name, url)
    assert _register(registry, "grpc", name, next_url) != first
    assert registry.cluster_summary()["available_slots"] == 6


def test_reregistration_logs_the_returned_worker_id(caplog: pytest.LogCaptureFixture) -> None:
    registry = NodeRegistry(ClusterConfig())
    registry.register(NodeInfo(id="original", name="worker", url=_URL))
    retry = NodeInfo(id="temporary", name="worker", url=_URL)

    with caplog.at_level(logging.INFO, logger=NodeRegistry.__module__):
        worker = registry.register(retry, resolve_identity=True)

    assert worker.id == "original"
    assert f"Re-registered node {worker.id} ({worker.name})" in caplog.messages


def test_direct_registration_still_uses_explicit_ids() -> None:
    registry = NodeRegistry(ClusterConfig())
    for node_id in ("one", "two"):
        node = NodeInfo(id=node_id, name="worker", url=_URL)
        assert registry.register(node) is node
    assert len(registry.list_nodes()) == 2
