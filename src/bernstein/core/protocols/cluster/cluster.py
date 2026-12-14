"""Cluster coordination: node registration, heartbeats, topology management.

Manages a registry of Bernstein nodes for distributed multi-instance
coordination. The central server tracks which nodes are alive, their
capacity, and routes tasks accordingly.

Also provides NodeHeartbeatClient: a thread-safe client that a worker node
uses to auto-register itself and send periodic heartbeats to the central
server.
"""

from __future__ import annotations

import logging
import operator
import random
import shutil
import socket
import sys
import threading
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from pathlib import Path  # noqa: TC003 - used at runtime
from typing import TYPE_CHECKING, Any

import httpx

from bernstein.core.observability import prometheus as _metrics
from bernstein.core.protocols.cluster import cluster_audit as _audit
from bernstein.core.protocols.cluster import sqlite_node_store
from bernstein.core.protocols.cluster.cluster_tls import (
    TLSConfig,
    build_httpx_client_kwargs,
)
from bernstein.core.protocols.cluster.shard_ring import NodeShardStorage
from bernstein.core.tasks.models import (
    ClusterConfig,
    NodeCapacity,
    NodeInfo,
    NodeStatus,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, MutableMapping, Sequence

logger = logging.getLogger(__name__)

_HEARTBEAT_PERSIST_INTERVAL_S = 30.0


def local_worker_capacity(workdir: Path, capacity: NodeCapacity) -> NodeCapacity:
    """Attach locally observable readings. A missing reading stays unknown."""
    disk_mb = None
    with suppress(OSError):
        disk_mb = shutil.disk_usage(workdir).free // (1024 * 1024)
    memory_pct = None
    try:
        import psutil
    except ImportError:
        pass
    else:
        with suppress(OSError, psutil.Error):
            memory_pct = psutil.virtual_memory().percent
    return replace(capacity, disk_free_mb=disk_mb, mem_used_pct=memory_pct, platform=sys.platform)


class NodeRegistry:
    """Registry of cluster nodes with optional disk persistence.

    Concurrent request handlers serialize node mutations and publication of
    their registry snapshots. When ``persist_path`` is provided, the
    registry survives server restarts (nodes are loaded as OFFLINE and
    transition to ONLINE on first heartbeat).
    """

    def __init__(self, config: ClusterConfig, persist_path: Path | None = None) -> None:
        self._nodes: MutableMapping[str, NodeInfo] = (
            NodeShardStorage(config.shards, config.shard_vnodes) if config.shards else {}
        )
        self._config = config
        self._persist_path = persist_path
        self._store: sqlite_node_store.SQLiteNodeStore | None = None
        self._last_persisted: dict[str, float] = {}
        self._mutation_lock = threading.RLock()
        if persist_path is not None:
            self._open_store(persist_path)
            self._load_persisted()

    @property
    def config(self) -> ClusterConfig:
        return self._config

    def _open_store(self, persist_path: Path) -> None:
        db_path = persist_path.with_suffix(".db") if persist_path.suffix == ".json" else persist_path
        try:
            legacy = sqlite_node_store.prepare_legacy_node_file(db_path)
            self._store = sqlite_node_store.SQLiteNodeStore(db_path)
            if legacy.exists():
                self._store.migrate_from_json(legacy)
        except Exception as exc:
            logger.warning("Failed to open node store: %s", exc)
            self._store = None

    def _load_persisted(self) -> None:
        """Load nodes from the store; operator-set statuses survive, the rest start OFFLINE."""
        if self._store is None:
            return
        try:
            for node in self._store.list_nodes():
                if node.status not in _OPERATOR_INTENT_STATUSES:
                    node.status = NodeStatus.OFFLINE
                node.last_heartbeat = 0.0
                self._nodes[node.id] = node
            logger.info("Loaded %d persisted nodes", len(self._nodes))
        except Exception as exc:
            logger.warning("Failed to load persisted nodes: %s", exc)

    def _write_store(self) -> sqlite_node_store.SQLiteNodeStore | None:
        if self._store is None and self._persist_path is not None:
            raise RuntimeError("Configured node store is unavailable")
        return self._store

    def _commit_node(self, live: NodeInfo, pending: NodeInfo, *, persist: bool = True) -> None:
        """Publish only after a required write commits, keeping existing NodeInfo references live."""
        if persist and (store := self._write_store()) is not None:
            store.upsert(pending)
            self._last_persisted[pending.id] = time.time()
        # Readers may hold the original object while SQLite waits for its write lock.
        vars(live).update(vars(pending))

    def _persist_many(self, nodes: list[NodeInfo]) -> None:
        """Best-effort snapshot of stale observations.

        The reaper must still release claims on timeout if SQLite is busy.
        These nodes also load offline after a restart.
        """
        if self._store is None or not nodes:
            return
        try:
            self._store.upsert_many(nodes)
            now = time.time()
            for node in nodes:
                self._last_persisted[node.id] = now
        except Exception as exc:
            logger.warning("Failed to persist %d nodes: %s", len(nodes), exc)

    def register(self, node: NodeInfo, *, resolve_identity: bool = False) -> NodeInfo:
        """Register or re-register a node.

        REST and gRPC callers mint a fresh ID for each attempt. They request
        name and URL resolution under the same lock as persistence and
        publication so overlapping restarts cannot double-count a worker.

        If the node already exists, update its info (preserving
        registered_at, and any status the operator set). Otherwise create a new
        entry, which starts ``ONLINE``.
        """
        with self._mutation_lock:
            existing = self._nodes.get(node.id)
            if existing is None and resolve_identity:
                existing = self.find_by_identity(node.name, node.url)
            if existing is not None:
                pending = replace(
                    existing,
                    name=node.name or existing.name,
                    url=node.url or existing.url,
                    last_heartbeat=time.time(),
                    labels=node.labels or existing.labels,
                    cell_ids=node.cell_ids or existing.cell_ids,
                )
                self._update_capacity(pending, replace(node.capacity))
                pending.status = _status_after_reregistration(existing.status, pending)
                self._commit_node(existing, pending)
                logger.info("Re-registered node %s (%s)", existing.id, existing.name)
                self._sync_node_count_metrics()
                return existing

            now = time.time()
            pending = replace(node, registered_at=now, last_heartbeat=now, status=NodeStatus.ONLINE)
            self._update_capacity(pending, pending.capacity)
            self._commit_node(node, pending)
            self._nodes[node.id] = node
            logger.info("Registered new node %s (%s) at %s", node.id, node.name, node.url)
            self._sync_node_count_metrics()
            _audit.record_node_registered(
                node.id,
                role=node.labels.get("role", "worker"),
                registered_at=node.registered_at,
                initial_capacity=node.capacity.max_agents,
            )
            return node

    def heartbeat(
        self,
        node_id: str,
        capacity: NodeCapacity | None = None,
        *,
        disk_free_mb: int | None = None,
        mem_used_pct: float | None = None,
        mesh_rtt_ms: float | None = None,
        platform: str | None = None,
        persist: bool = True,
    ) -> NodeInfo | None:
        """Record worker telemetry and evaluate scheduling health.

        The row is rewritten when status or health/telemetry readings change,
        or when the previous write is older than ``_HEARTBEAT_PERSIST_INTERVAL_S``.
        With ``persist=False`` the caller persists the touched rows itself.
        """
        with self._mutation_lock:
            node = self._nodes.get(node_id)
            if node is None:
                _metrics.record_heartbeat("rejected_unknown_node")
                return None
            pending = replace(node, last_heartbeat=time.time())
            status_flipped = node.status == NodeStatus.OFFLINE
            if status_flipped:
                pending.status = NodeStatus.ONLINE
            cap = replace(capacity or node.capacity)
            cap.disk_free_mb = disk_free_mb if disk_free_mb is not None else cap.disk_free_mb
            cap.mem_used_pct = mem_used_pct if mem_used_pct is not None else cap.mem_used_pct
            cap.mesh_rtt_ms = mesh_rtt_ms if mesh_rtt_ms is not None else cap.mesh_rtt_ms
            cap.platform = platform if platform is not None else cap.platform
            readings_changed = self._update_capacity(pending, cap)
            write = persist and (
                status_flipped
                or readings_changed
                or pending.last_heartbeat - self._last_persisted.get(node.id, 0.0) >= _HEARTBEAT_PERSIST_INTERVAL_S
            )
            self._commit_node(node, pending, persist=write)
            if status_flipped:
                self._sync_node_count_metrics()
            _metrics.record_heartbeat("accepted")
            return node

    def _update_capacity(self, node: NodeInfo, capacity: NodeCapacity) -> bool:
        """An omitted reading leaves the last observation in force until a fresh one arrives."""
        previous = node.capacity
        if capacity.disk_free_mb is None:
            capacity.disk_free_mb = previous.disk_free_mb
        if capacity.mem_used_pct is None:
            capacity.mem_used_pct = previous.mem_used_pct
        if capacity.mesh_rtt_ms is None:
            capacity.mesh_rtt_ms = previous.mesh_rtt_ms
        if capacity.platform is None:
            capacity.platform = previous.platform
        node.capacity = capacity
        verdict = health_verdict(
            disk_free_mb=capacity.disk_free_mb,
            mem_used_pct=capacity.mem_used_pct,
            mesh_rtt_ms=capacity.mesh_rtt_ms,
            thresholds=HealthThresholds(
                self._config.min_disk_free_mb, self._config.max_mem_used_pct, self._config.max_mesh_rtt_ms
            ),
        )
        changed = verdict != node.health
        if changed and node.health == "ok":
            node.unhealthy_since = time.time()
        elif verdict == "ok":
            node.unhealthy_since = None
        node.health = verdict
        return (
            changed
            or capacity.disk_free_mb != previous.disk_free_mb
            or capacity.mem_used_pct != previous.mem_used_pct
            or capacity.mesh_rtt_ms != previous.mesh_rtt_ms
            or capacity.platform != previous.platform
        )

    def unregister(self, node_id: str) -> bool:
        """Remove a node from the registry."""
        with self._mutation_lock:
            if self._store is not None and node_id in self._nodes:
                # Leave the node registered on failure so the caller can retry.
                self._store.delete(node_id)
                self._last_persisted.pop(node_id, None)
            removed = self._nodes.pop(node_id, None) is not None
            if removed:
                self._sync_node_count_metrics()
                _audit.record_node_left(node_id, reason="unregistered")
            return removed

    def cordon(self, node_id: str) -> NodeInfo | None:
        """Cordon a node -- exclude from scheduling but keep accepting heartbeats."""
        with self._mutation_lock:
            node = self._nodes.get(node_id)
            if node is None:
                return None
            self._commit_node(node, replace(node, status=NodeStatus.CORDONED))
            logger.info("Cordoned node %s (%s)", node.id, node.name)
            self._sync_node_count_metrics()
            _audit.record_node_cordoned(node.id)
            return node

    def uncordon(self, node_id: str) -> NodeInfo | None:
        """Uncordon a node -- resume accepting tasks."""
        with self._mutation_lock:
            node = self._nodes.get(node_id)
            if node is None:
                return None
            if node.status in (NodeStatus.CORDONED, NodeStatus.DRAINING):
                self._commit_node(node, replace(node, status=NodeStatus.ONLINE))
                logger.info("Uncordoned node %s (%s)", node.id, node.name)
                self._sync_node_count_metrics()
            return node

    def start_drain(self, node_id: str) -> NodeInfo | None:
        """Start draining a node -- cordon + mark as draining."""
        with self._mutation_lock:
            node = self._nodes.get(node_id)
            if node is None:
                return None
            self._commit_node(node, replace(node, status=NodeStatus.DRAINING))
            logger.info("Started draining node %s (%s)", node.id, node.name)
            self._sync_node_count_metrics()
            _audit.record_node_drained(node.id)
            return node

    def get(self, node_id: str) -> NodeInfo | None:
        """Look up a node by ID."""
        return self._nodes.get(node_id)

    def find_by_identity(self, name: str, url: str) -> NodeInfo | None:
        """Look up a node by its operator-visible identity (name + url).

        For registration use ``register(node, resolve_identity=True)`` so this
        lookup and the write are serialized with other registrations.

        A blank ``name`` or ``url`` never matches: those carry no identity, so
        collapsing them would merge unrelated anonymous nodes into one entry.
        """
        if not name or not url:
            return None
        return next((n for n in self._nodes.values() if n.name == name and n.url == url), None)

    def schedulable_snapshot(self) -> dict[str, NodeInfo]:
        """Copy eligible workers under the same lock used by heartbeats."""
        with self._mutation_lock:
            return {node.id: deepcopy(node) for node in self._nodes.values() if node.is_schedulable}

    def list_nodes(self, status: NodeStatus | None = None) -> list[NodeInfo]:
        """List all nodes, optionally filtered by status."""
        nodes = list(self._nodes.values())
        if status is not None:
            nodes = [n for n in nodes if n.status == status]
        return nodes

    def mark_stale(self, timeout_s: float | None = None) -> list[NodeInfo]:
        """Mark nodes that haven't heartbeated within timeout as offline.

        Returns the list of nodes that were marked offline.
        """
        with self._mutation_lock:
            timeout = self._config.node_timeout_s if timeout_s is None else timeout_s
            stale: list[NodeInfo] = []
            for node in self._nodes.values():
                if node.status == NodeStatus.ONLINE and not node.is_alive(timeout):
                    node.status = NodeStatus.OFFLINE
                    stale.append(node)
                    logger.warning("Node %s (%s) marked offline - no heartbeat for %ds", node.id, node.name, timeout)
                    _audit.record_node_left(node.id, reason="timeout")
            self._persist_many(stale)
            if stale:
                self._sync_node_count_metrics()
            return stale

    # ------------------------------------------------------------------
    # Observability - keep the cluster_nodes_total gauge in sync with the
    # registry's authoritative view.  Called from every mutation path.
    # ------------------------------------------------------------------

    def _sync_node_count_metrics(self) -> None:
        """Set the per-status node-count gauge from the current registry."""
        counts: dict[str, int] = {s.value: 0 for s in NodeStatus}
        for node in self._nodes.values():
            counts[node.status.value] = counts.get(node.status.value, 0) + 1
        for status, count in counts.items():
            _metrics.set_node_count(status, count)

    def online_count(self) -> int:
        """Number of online nodes."""
        return sum(1 for n in self._nodes.values() if n.status == NodeStatus.ONLINE)

    def total_capacity(self) -> int:
        """Total available agent slots across all online nodes."""
        return sum(n.capacity.available_slots for n in self._nodes.values() if n.status == NodeStatus.ONLINE)

    def best_node_for_task(
        self,
        required_model: str | None = None,
        require_gpu: bool = False,
        preferred_labels: dict[str, str] | None = None,
    ) -> NodeInfo | None:
        """Select the best node for a task based on capacity and affinity.

        Selection criteria (in order):
        1. Must be online with available slots
        2. Must support required model (if specified)
        3. Must have GPU (if required)
        4. Prefer nodes matching label affinities
        5. Among remaining, pick the one with most available slots
        """
        candidates = [n for n in self._nodes.values() if n.is_schedulable]
        if not candidates:
            return None

        if required_model:
            candidates = [n for n in candidates if required_model in n.capacity.supported_models]
        if require_gpu:
            candidates = [n for n in candidates if n.capacity.gpu_available]
        if not candidates:
            return None

        # Score by label affinity + available capacity
        def score(node: NodeInfo) -> tuple[int, int]:
            affinity = 0
            if preferred_labels:
                affinity = sum(1 for k, v in preferred_labels.items() if node.labels.get(k) == v)
            return (affinity, node.capacity.available_slots)

        return max(candidates, key=score)

    def cluster_summary(self) -> dict[str, Any]:
        """Build a summary of the cluster state."""
        nodes = list(self._nodes.values())
        online = [n for n in nodes if n.status == NodeStatus.ONLINE]
        return {
            "topology": self._config.topology.value,
            "total_nodes": len(nodes),
            "online_nodes": len(online),
            "offline_nodes": len(nodes) - len(online),
            "total_capacity": sum(n.capacity.max_agents for n in online),
            "available_slots": sum(n.capacity.available_slots for n in online),
            "active_agents": sum(n.capacity.active_agents for n in online),
            "nodes": [_node_to_dict(n) for n in nodes],
        }


#: Statuses that record what an *operator* decided, as opposed to what the
#: server last observed. Only these survive a re-registration.
#:
#: ``CORDONED`` and ``DRAINING`` are instructions -- keep work off this node --
#: and the node restarting is not an answer to either. ``DEGRADED`` and
#: ``OFFLINE`` are observations about a process, and the process re-registering
#: is direct evidence they no longer hold, so those are right to reset.
_OPERATOR_INTENT_STATUSES: frozenset[NodeStatus] = frozenset({NodeStatus.CORDONED, NodeStatus.DRAINING})


def _status_after_reregistration(current: NodeStatus, node: NodeInfo) -> NodeStatus:
    """What a re-registering node's status becomes: intent survives, health resets.

    ``register`` used to set ``ONLINE`` unconditionally on this path, so a node
    an operator had cordoned returned to ``ONLINE`` the moment it restarted and
    its slots re-entered ``total_capacity``.

    That inverts the property a cordon exists for. Cordoning is usually a
    response to a node misbehaving, and a misbehaving node restarts more often
    than a healthy one -- so the worse a worker behaved, the more reliably it
    escaped its cordon. The domain convention agrees: a kubelet restart does not
    clear ``spec.unschedulable``.

    Args:
        current: The status on the existing registry record.
        node: The re-registering node, for the log line only.

    Returns:
        ``current`` when it records operator intent, else ``ONLINE``.
    """
    if current not in _OPERATOR_INTENT_STATUSES:
        return NodeStatus.ONLINE
    # Nothing said either way before this, so an operator learned a cordon had
    # been cleared by watching work get scheduled onto the node. Say it plainly.
    logger.info(
        "Node %s (%s) re-registered; keeping operator-set status %s",
        node.id,
        node.name,
        current.value,
    )
    return current


def _node_to_dict(node: NodeInfo) -> dict[str, Any]:
    """Serialize a NodeInfo to a JSON-compatible dict."""
    return {
        "id": node.id,
        "name": node.name,
        "url": node.url,
        "status": node.status.value,
        "capacity": asdict(node.capacity),
        "health": node.health,
        "unhealthy_since": node.unhealthy_since,
        "last_heartbeat": node.last_heartbeat,
        "registered_at": node.registered_at,
        "labels": node.labels,
        "cell_ids": node.cell_ids,
    }


def node_from_dict(raw: dict[str, Any]) -> NodeInfo:
    """Deserialize a dict to a NodeInfo."""
    cap_raw = raw.get("capacity", {})
    capacity = NodeCapacity(
        disk_free_mb=cap_raw.get("disk_free_mb"),
        mem_used_pct=cap_raw.get("mem_used_pct"),
        mesh_rtt_ms=cap_raw.get("mesh_rtt_ms"),
        platform=cap_raw.get("platform"),
        max_agents=cap_raw.get("max_agents", 6),
        available_slots=cap_raw.get("available_slots", 6),
        active_agents=cap_raw.get("active_agents", 0),
        gpu_available=cap_raw.get("gpu_available", False),
        supported_models=cap_raw.get("supported_models", ["sonnet", "opus", "haiku"]),
    )
    return NodeInfo(
        id=raw.get("id", ""),
        name=raw.get("name", ""),
        url=raw.get("url", ""),
        capacity=capacity,
        health=raw.get("health", "ok"),
        unhealthy_since=raw.get("unhealthy_since"),
        status=NodeStatus(raw.get("status", "online")),
        last_heartbeat=raw.get("last_heartbeat", time.time()),
        registered_at=raw.get("registered_at", time.time()),
        labels=raw.get("labels", {}),
        cell_ids=raw.get("cell_ids", []),
    )


def _match_steal_pairs(
    donors: list[tuple[str, int]],
    receivers: list[tuple[str, int]],
    overload_threshold: int,
    max_steal_per_tick: int,
) -> list[tuple[str, str, int]]:
    """Match donor nodes to receiver nodes, returning (donor, receiver, count) tuples."""
    pairs: list[tuple[str, str, int]] = []
    for donor_id, depth in donors:
        excess = depth - overload_threshold
        for i, (recv_id, recv_slots) in enumerate(receivers):
            if recv_slots <= 0 or excess <= 0:
                continue
            steal_count = min(excess, recv_slots, max_steal_per_tick)
            if steal_count <= 0:
                continue
            pairs.append((donor_id, recv_id, steal_count))
            excess -= steal_count
            receivers[i] = (recv_id, recv_slots - steal_count)
    return pairs


class TaskStealPolicy:
    """Policy for when and how to steal tasks between nodes.

    A node is eligible to *donate* tasks when its queue depth exceeds
    ``overload_threshold``.  A node is eligible to *receive* stolen tasks
    when its available slots are above ``idle_threshold``.

    The central server evaluates this policy; individual workers just
    report their queue depth on each heartbeat.
    """

    def __init__(
        self,
        overload_threshold: int = 5,
        idle_threshold: int = 2,
        max_steal_per_tick: int = 3,
    ) -> None:
        self.overload_threshold = overload_threshold
        self.idle_threshold = idle_threshold
        self.max_steal_per_tick = max_steal_per_tick

    def find_steal_pairs(
        self,
        registry: NodeRegistry,
        queue_depths: dict[str, int],
    ) -> list[tuple[str, str, int]]:
        """Identify (donor_node_id, receiver_node_id, count) steal actions.

        Args:
            registry: The cluster node registry.
            queue_depths: Mapping of node_id → number of queued/claimed tasks.

        Returns:
            List of (donor_id, receiver_id, steal_count) tuples.
        """
        online = registry.list_nodes(NodeStatus.ONLINE)
        if len(online) < 2:
            return []

        donors: list[tuple[str, int]] = []
        receivers: list[tuple[str, int]] = []

        for node in online:
            depth = queue_depths.get(node.id, 0)
            if depth > self.overload_threshold:
                donors.append((node.id, depth))
            elif node.is_schedulable and node.capacity.available_slots >= self.idle_threshold:
                receivers.append((node.id, node.capacity.available_slots))

        # Sort donors by most overloaded first, receivers by most idle first
        donors.sort(key=operator.itemgetter(1), reverse=True)
        receivers.sort(key=operator.itemgetter(1), reverse=True)

        return _match_steal_pairs(donors, receivers, self.overload_threshold, self.max_steal_per_tick)


class NodeHeartbeatClient:
    """Background heartbeat client for worker nodes.

    Runs a daemon thread that periodically sends heartbeats to the
    central server. On first call, registers the node; subsequent
    calls update capacity and confirm liveness.

    Thread-safe: start/stop can be called from any thread.
    """

    def __init__(
        self,
        server_url: str,
        node_name: str | None = None,
        node_url: str | None = None,
        capacity: NodeCapacity | None = None,
        labels: dict[str, str] | None = None,
        cell_ids: list[str] | None = None,
        interval_s: int = 15,
        auth_token: str | None = None,
        capacity_fn: Callable[[], NodeCapacity] | None = None,
        tls: TLSConfig | None = None,
    ) -> None:
        self._server_url = server_url.rstrip("/")
        self._node_name = node_name or socket.gethostname()
        self._node_url = node_url or ""
        self._capacity = capacity or NodeCapacity()
        self._labels = labels or {}
        self._cell_ids = cell_ids or []
        self._interval_s = interval_s
        self._auth_token = auth_token
        self._capacity_fn = capacity_fn
        self._tls = tls

        self._node_id: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._registered = threading.Event()

    @property
    def node_id(self) -> str | None:
        """The ID assigned by the central server after registration."""
        return self._node_id

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        return headers

    def _register(self, client: httpx.Client) -> bool:
        """Register this node with the central server. Returns True on success."""
        payload = {
            "name": self._node_name,
            "url": self._node_url,
            "capacity": {
                "max_agents": self._capacity.max_agents,
                "available_slots": self._capacity.available_slots,
                "active_agents": self._capacity.active_agents,
                "gpu_available": self._capacity.gpu_available,
                "supported_models": self._capacity.supported_models,
            },
            "labels": self._labels,
            "cell_ids": self._cell_ids,
        }
        try:
            resp = client.post(
                f"{self._server_url}/cluster/nodes",
                json=payload,
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code == 201:
                data = resp.json()
                self._node_id = data.get("id")
                self._registered.set()
                logger.info("Registered as node %s with central server %s", self._node_id, self._server_url)
                return True
            logger.warning("Node registration failed: %d %s", resp.status_code, resp.text[:200])
        except httpx.HTTPError as exc:
            logger.warning("Node registration error: %s", exc)
        return False

    def _send_heartbeat(self, client: httpx.Client) -> bool:
        """Send a heartbeat to the central server. Returns True on success."""
        if self._node_id is None:
            return False

        capacity = self._capacity_fn() if self._capacity_fn else self._capacity
        payload = {
            "capacity": {
                "max_agents": capacity.max_agents,
                "available_slots": capacity.available_slots,
                "active_agents": capacity.active_agents,
                "gpu_available": capacity.gpu_available,
                "supported_models": capacity.supported_models,
                "disk_free_mb": capacity.disk_free_mb,
                "mem_used_pct": capacity.mem_used_pct,
                "mesh_rtt_ms": capacity.mesh_rtt_ms,
                "platform": capacity.platform,
            },
        }
        try:
            resp = client.post(
                f"{self._server_url}/cluster/nodes/{self._node_id}/heartbeat",
                json=payload,
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code == 200:
                return True
            if resp.status_code in (404, 410):
                # Node unknown (410) or evicted (404, older servers); re-register on next cycle
                logger.warning("Node %s not found on server; will re-register", self._node_id)
                self._node_id = None
                self._registered.clear()
                return False
            logger.warning("Heartbeat failed: %d %s", resp.status_code, resp.text[:200])
        except httpx.HTTPError as exc:
            logger.warning("Heartbeat error: %s", exc)
        return False

    def _run(self) -> None:
        """Main loop for the heartbeat daemon thread."""
        with httpx.Client(**build_httpx_client_kwargs(self._tls)) as client:
            while not self._stop_event.is_set():
                if self._node_id is None and not self._register(client):
                    # Retry registration after interval
                    self._stop_event.wait(self._interval_s)
                    continue

                self._send_heartbeat(client)
                self._stop_event.wait(self._interval_s)

    def start(self) -> None:
        """Start the heartbeat daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="bernstein-node-heartbeat",
            daemon=True,
        )
        self._thread.start()
        logger.info("Node heartbeat client started (interval=%ds, server=%s)", self._interval_s, self._server_url)

    def stop(self, timeout_s: float = 5.0) -> None:
        """Stop the heartbeat daemon and unregister from the central server."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

        # Best-effort unregister
        if self._node_id is not None:
            with suppress(httpx.HTTPError), httpx.Client(**build_httpx_client_kwargs(self._tls)) as client:
                client.delete(
                    f"{self._server_url}/cluster/nodes/{self._node_id}",
                    headers=self._headers(),
                    timeout=5.0,
                )
                logger.info("Unregistered node %s from central server", self._node_id)
            self._node_id = None
            self._registered.clear()

    def wait_registered(self, timeout_s: float = 30.0) -> bool:
        """Block until the node is registered, or timeout. Returns True if registered."""
        return self._registered.wait(timeout=timeout_s)

    def update_capacity(self, capacity: NodeCapacity) -> None:
        """Update the locally cached capacity (sent on next heartbeat)."""
        self._capacity = capacity


# ---------------------------------------------------------------------------
# Health verdict — evaluates worker-reported telemetry against thresholds.
# ---------------------------------------------------------------------------


@dataclass
class HealthThresholds:
    """Configurable thresholds for worker health evaluation."""

    min_disk_free_mb: int = 512
    max_mem_used_pct: float = 95.0
    max_mesh_rtt_ms: float = 5000.0


def health_verdict(
    *,
    disk_free_mb: int | None = None,
    mem_used_pct: float | None = None,
    mesh_rtt_ms: float | None = None,
    thresholds: HealthThresholds | None = None,
) -> str:
    """Return ``"ok"`` or ``"unhealthy:<reason>[,<reason>]"``."""
    t = thresholds or HealthThresholds()
    reasons: list[str] = []
    if disk_free_mb is not None and disk_free_mb < t.min_disk_free_mb:
        reasons.append("disk")
    if mem_used_pct is not None and mem_used_pct > t.max_mem_used_pct:
        reasons.append("memory")
    if mesh_rtt_ms is not None and mesh_rtt_ms > t.max_mesh_rtt_ms:
        reasons.append("mesh-rtt")
    return "ok" if not reasons else "unhealthy:" + ",".join(reasons)


# ---------------------------------------------------------------------------
# Batch task assignment - assign N tasks to the best N workers in one call.
# ---------------------------------------------------------------------------


def batch_assign[TaskT: Mapping[str, Any]](
    registry: NodeRegistry,
    tasks: Sequence[TaskT],
    *,
    preferred_labels: Mapping[str, str] | None = None,
    rng: random.Random | None = None,
) -> list[tuple[TaskT, NodeInfo | None]]:
    """Assign a batch of tasks to available schedulable workers.

    Each task mapping may carry ``required_model`` and ``require_gpu``.
    Returns ``(task, assigned_node_or_None)`` pairs from a single snapshot
    of eligible workers taken before iterating over the tasks. Slots are
    decremented in-memory between picks so the same node is not
    over-assigned within a single batch, while registry records remain
    unchanged until claims or heartbeats update them.

    When ``preferred_labels`` is supplied, candidates with the highest
    label-affinity match count are preferred first, spilling over to
    remaining eligible nodes once higher-affinity slots are exhausted.
    Within the selected candidate pool, power-of-two-choices samples two
    nodes and assigns to the one with more remaining slots.
    """
    if not tasks:
        return []

    node_map = registry.schedulable_snapshot()
    if not node_map:
        return [(t, None) for t in tasks]

    remaining = {nid: node.capacity.available_slots for nid, node in node_map.items()}
    sample: Callable[[Sequence[str], int], list[str]] = rng.sample if rng is not None else random.sample

    results: list[tuple[TaskT, NodeInfo | None]] = []
    for task in tasks:
        raw_model: object = task.get("required_model")
        req_model = raw_model if isinstance(raw_model, str) and raw_model else None
        req_gpu = bool(task.get("require_gpu", False))

        candidates = [
            nid
            for nid, slots in remaining.items()
            if slots > 0
            and (req_model is None or req_model in node_map[nid].capacity.supported_models)
            and (not req_gpu or node_map[nid].capacity.gpu_available)
        ]

        if not candidates:
            results.append((task, None))
            continue

        if preferred_labels and len(candidates) > 1:
            scores = {
                nid: sum(1 for k, v in preferred_labels.items() if node_map[nid].labels.get(k) == v)
                for nid in candidates
            }
            best_score = max(scores.values())
            if best_score > 0:
                candidates = [nid for nid in candidates if scores[nid] == best_score]

        if len(candidates) >= 2:
            a, b = sample(candidates, 2)
            pick = a if remaining[a] >= remaining[b] else b
        else:
            pick = candidates[0]

        remaining[pick] -= 1
        results.append((task, node_map[pick]))

    return results
