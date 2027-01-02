"""Application factory and runtime classes for the Bernstein task server.

SSE bus, background loops, helper converters, and ``create_app()`` live here.
The parent ``server`` module re-exports every name for backward compatibility.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI
from starlette.responses import RedirectResponse  # noqa: TC002

from bernstein.core.a2a import A2AHandler
from bernstein.core.a2a_federation import A2AFederation
from bernstein.core.acp import ACPHandler
from bernstein.core.auth_rate_limiter import RequestRateLimitMiddleware
from bernstein.core.bulletin import BulletinBoard, DirectChannel, MessageBoard
from bernstein.core.cluster import NodeRegistry
from bernstein.core.models import (
    ClusterConfig,
    NodeInfo,
    Task,
)
from bernstein.core.protocols.a2a.server_receipts import build_receipt_issuer
from bernstein.core.security.tenanting import (
    DEFAULT_TENANT_ID,
    normalize_tenant_id,
    try_normalize_tenant_id,
)
from bernstein.core.server.access_log import StructuredAccessLogMiddleware
from bernstein.core.server.json_logging import setup_json_logging
from bernstein.core.server.orphan_watchdog import cluster_enabled_in_env, orphan_watchdog_loop, watchdog_enabled
from bernstein.core.server.server_middleware import (
    CrashGuardMiddleware,
    IPAllowlistMiddleware,
    LoopbackHostMiddleware,
    ReadOnlyMiddleware,
    WebSocketAdmissionEndpoint,
    WebSocketAdmissionMiddleware,
)
from bernstein.core.server.server_models import (
    A2AArtifactResponse,
    A2AMessageResponse,
    A2ATaskResponse,
    NodeCapacitySchema,
    NodeResponse,
    TaskResponse,
)
from bernstein.core.tasks.task_store import (
    ProgressEntry,
    TaskStore,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from starlette.requests import HTTPConnection

    from bernstein.core.fleet import FleetAggregator

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# body-size cap middleware
# ---------------------------------------------------------------------------

# Default cap for request bodies.  Starlette accepts unlimited bodies by
# default - without a cap, a single POST with a 200MB JSON body will load the
# full payload into memory before pydantic validation even runs, wedging the
# server and bloating tasks.jsonl by 200MB per request.
_DEFAULT_MAX_BODY_BYTES = 1_048_576  # 1 MB


class ContentLengthMiddleware:
    """Reject requests with bodies larger than ``max_body_bytes`` (413).

    Protects /tasks, /webhook, /broadcast, /hooks/* and every other write
    endpoint from trivial memory exhaustion.

    Implemented as a raw ASGI middleware (rather than ``BaseHTTPMiddleware``)
    so the streaming body-size check can terminate the request *before*
    invoking the inner app, returning a clean 413 response.  ``BaseHTTPMiddleware``
    swallows exceptions raised inside its wrapped ``receive`` channel, which
    would let truncated bodies reach the route handler as malformed 400s.

    Behaviour:
    - If the ``Content-Length`` header is present and exceeds the cap, reject
      immediately with 413 - no body bytes are consumed.
    - Streaming / chunked requests without a ``Content-Length`` header are
      tallied on the ASGI receive channel and rejected with 413 the moment
      the cap is crossed.
    - GET/HEAD/OPTIONS requests pass through unchanged.
    """

    def __init__(self, app: Any, max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES) -> None:
        self.app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        # Only HTTP requests carry bodies we care about.  WebSocket and lifespan
        # scopes pass through unchanged.
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        if method in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return

        # Fast-path: reject when Content-Length header reports an oversized body.
        headers_list = scope.get("headers", [])
        content_length: int | None = None
        for name, value in headers_list:
            if name == b"content-length":
                try:
                    content_length = int(value.decode("latin-1"))
                except ValueError:
                    await self._send_json(send, 400, {"detail": "Invalid Content-Length header"})
                    return
                break

        if content_length is not None and content_length > self._max_body_bytes:
            await self._send_json(
                send,
                413,
                {
                    "detail": (f"Request body {content_length} bytes exceeds {self._max_body_bytes}-byte limit"),
                },
            )
            return

        # Validate the complete write body before the handler can consume it
        # or act on a partial request. Retain at most the configured byte cap.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            seen_bytes = len(body) + len(chunk)
            if seen_bytes > self._max_body_bytes:
                await self._send_json(
                    send,
                    413,
                    {"detail": f"Request body {seen_bytes} bytes exceeds {self._max_body_bytes}-byte limit"},
                )
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        buffered: bytes | None = bytes(body)
        del body, chunk, message

        async def validated_receive() -> Any:
            nonlocal buffered
            if buffered is None:
                return await receive()
            payload, buffered = buffered, None
            return {"type": "http.request", "body": payload, "more_body": False}

        await self.app(scope, validated_receive, send)

    @staticmethod
    async def _send_json(send: Any, status: int, body: dict[str, Any]) -> None:
        """Emit a JSON response through the raw ASGI ``send`` channel."""
        payload = json.dumps(body).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("latin-1")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def a2a_task_to_response(task: Any, *, receipt: dict[str, Any] | None = None) -> A2ATaskResponse:
    """Convert an A2ATask to its Pydantic response model.

    Args:
        task: The A2A task record.
        receipt: Optional lineage receipt to attach (#2609). Set on the
            inbound write path; omitted on reads.
    """
    return A2ATaskResponse(
        receipt=receipt,
        id=task.id,
        bernstein_task_id=task.bernstein_task_id,
        sender=task.sender,
        message=task.message,
        status=task.status.value,
        artifacts=[
            A2AArtifactResponse(
                name=a.name,
                content_type=a.content_type,
                data=a.data,
                created_at=a.created_at,
            )
            for a in task.artifacts
        ],
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def a2a_message_to_response(message: Any) -> A2AMessageResponse:
    """Convert an A2A message record to its response schema."""

    return A2AMessageResponse(
        id=message.id,
        sender=message.sender,
        recipient=message.recipient,
        content=message.content,
        task_id=message.task_id,
        direction=message.direction,
        delivered=message.delivered,
        external_endpoint=message.external_endpoint,
        created_at=message.created_at,
    )


def node_to_response(node: NodeInfo) -> NodeResponse:
    """Convert a NodeInfo to a Pydantic response model."""
    return NodeResponse(
        id=node.id,
        name=node.name,
        url=node.url,
        status=node.status.value,
        capacity=NodeCapacitySchema(
            max_agents=node.capacity.max_agents,
            available_slots=node.capacity.available_slots,
            active_agents=node.capacity.active_agents,
            gpu_available=node.capacity.gpu_available,
            supported_models=node.capacity.supported_models,
            disk_free_mb=node.capacity.disk_free_mb,
            mem_used_pct=node.capacity.mem_used_pct,
            mesh_rtt_ms=node.capacity.mesh_rtt_ms,
            platform=node.capacity.platform,
        ),
        last_heartbeat=node.last_heartbeat,
        registered_at=node.registered_at,
        labels=node.labels,
        cell_ids=node.cell_ids,
    )


def task_to_response(task: Task) -> TaskResponse:
    """Convert a domain Task to a Pydantic response model."""
    return TaskResponse(
        id=task.id,
        title=task.title,
        description=task.description,
        role=task.role,
        tenant_id=task.tenant_id,
        priority=task.priority,
        dispatch_tier=task.dispatch_tier,
        scope=task.scope.value,
        complexity=task.complexity.value,
        eu_ai_act_risk=task.eu_ai_act_risk,
        approval_required=task.approval_required,
        risk_level=task.risk_level,
        estimated_minutes=task.estimated_minutes,
        status=task.status.value,
        depends_on=task.depends_on,
        parent_task_id=task.parent_task_id,
        depends_on_repo=task.depends_on_repo,
        owned_files=task.owned_files,
        assigned_agent=task.assigned_agent,
        result_summary=task.result_summary,
        cell_id=task.cell_id,
        repo=task.repo,
        task_type=task.task_type.value,
        upgrade_details=asdict(task.upgrade_details) if task.upgrade_details else None,
        model=task.model,
        effort=task.effort,
        cli=task.cli,
        requires=list(task.requires),
        batch_eligible=task.batch_eligible,
        completion_signals=[{"type": s.type, "value": s.value} for s in task.completion_signals],
        # Issue #3110: the declared artifact contract must survive the
        # response boundary, or a backlog/plan declaration is silently
        # dropped on the wire. The default contract serialises as code_diff.
        artifact_spec=task.artifact_spec.to_dict(),
        slack_context=task.slack_context,
        metadata=task.metadata,
        created_at=task.created_at,
        claimed_at=task.claimed_at,
        completed_at=task.completed_at,
        closed_at=task.closed_at,
        progress_log=cast("list[ProgressEntry]", task.progress_log).copy(),  # type: ignore[reportUnknownMemberType]
        version=task.version,
        parent_session_id=task.parent_session_id,
        claimed_by_session=task.claimed_by_session,
        # expose typed retry bookkeeping so clients read the
        # single source of truth rather than regex-ing the title.
        retry_count=task.retry_count,
        max_retries=task.max_retries,
        retry_delay_s=task.retry_delay_s,
        terminal_reason=task.terminal_reason,
        max_output_tokens=task.max_output_tokens,
        meta_messages=list(task.meta_messages),
        max_turns=task.max_turns,
        # Issue #6640: governance fields.
        approval_spec=task.approval_spec.to_dict() if task.approval_spec is not None else None,
        sensitivity=task.sensitivity,
    )


# ---------------------------------------------------------------------------
# SSE event bus - fan-out to all connected dashboard clients
# ---------------------------------------------------------------------------


class SSEBus:
    """Fan-out event bus for Server-Sent Events.

    Each connected client gets its own asyncio.Queue.  Publishing an event
    pushes it to every queue.  Disconnected clients are cleaned up lazily.

    Features:
    - Queue buffer size limit prevents unbounded memory growth.
    - Heartbeat pings enable disconnect detection.
    - Stale subscriber cleanup prevents leaked queue references.
    - reconnect-frequency limiter blocks IPs that churn
      subscribe/unsubscribe faster than ``RECONNECT_MAX_PER_WINDOW``
      inside ``RECONNECT_WINDOW_S``.
    - per-IP buffer budget caps total events across all
      queues belonging to the same IP (defends slow-client DoS).
    - dropped-event counter with warn logging to flag
      slow clients without killing the orchestrator.
    """

    # Maximum events buffered per subscriber before dropping
    MAX_BUFFER_SIZE: int = 256
    # Maximum total events buffered per IP across all its queues
    MAX_BUFFER_PER_IP: int = 1024
    # Seconds after which a subscriber with no reads is considered stale
    # (lowered from 120s to 30s for /events slow-client DoS)
    STALE_TIMEOUT_S: float = 30.0
    # Heartbeat interval for SSE keep-alive pings
    HEARTBEAT_INTERVAL_S: float = 15.0
    # reconnect-frequency limiter parameters. Three clean
    # reconnects inside RECONNECT_WINDOW_S tolerates a flaky wifi drop
    # (heartbeat timeout ~= 60s so one cycle per minute is realistic).
    RECONNECT_MAX_PER_WINDOW: int = 3
    RECONNECT_WINDOW_S: float = 60.0
    RECONNECT_COOLDOWN_S: float = 300.0

    def __init__(
        self,
        *,
        max_buffer: int = 256,
        stale_timeout_s: float = 30.0,
        max_buffer_per_ip: int = 1024,
        reconnect_max_per_window: int = 3,
        reconnect_window_s: float = 60.0,
        reconnect_cooldown_s: float = 300.0,
    ) -> None:
        self._subscribers: list[asyncio.Queue[str]] = []
        self._subscriber_last_read: dict[int, float] = {}
        # map queue id -> owning IP so per-IP accounting works
        self._subscriber_ip: dict[int, str] = {}
        self._subscriber_tenant: dict[int, str] = {}
        self._task_subscriptions: dict[int, tuple[str, str, frozenset[str]]] = {}
        self._max_buffer = max_buffer
        self._stale_timeout_s = stale_timeout_s
        self._max_buffer_per_ip = max_buffer_per_ip
        # sliding-window record of recent subscribe() timestamps
        # per IP. Bounded by RECONNECT_MAX_PER_WINDOW + 1 to avoid unbounded
        # growth for abusive clients.
        _max_hist = reconnect_max_per_window + 1
        self._recent_connects: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=_max_hist))
        # cooldown expiry per IP (monotonic timestamp)
        self._reconnect_cooldown_until: dict[str, float] = {}
        self._reconnect_max_per_window = reconnect_max_per_window
        self._reconnect_window_s = reconnect_window_s
        self._reconnect_cooldown_s = reconnect_cooldown_s
        # dropped-event counters (total + last warn ts)
        self._dropped_events_total: int = 0
        self._last_drop_warning_ts: float = 0.0

    # ---- reconnect tracking -----------------------------------

    def is_blocked(self, ip: str, *, now: float | None = None) -> bool:
        """Return ``True`` when *ip* is inside its reconnect-cooldown window."""
        ts = now if now is not None else time.monotonic()
        expiry = self._reconnect_cooldown_until.get(ip)
        if expiry is None:
            return False
        if ts >= expiry:
            self._reconnect_cooldown_until.pop(ip, None)
            return False
        return True

    def _record_connect_attempt(self, ip: str, *, now: float | None = None) -> bool:
        """Record a subscribe attempt for *ip*.

        Returns ``True`` when the attempt is permitted, ``False`` when the
        caller has exceeded ``reconnect_max_per_window`` reconnects inside
        ``reconnect_window_s``; in that case the IP is parked in a
        ``reconnect_cooldown_s``-long penalty box.
        """
        ts = now if now is not None else time.monotonic()
        if self.is_blocked(ip, now=ts):
            return False
        window = self._recent_connects[ip]
        cutoff = ts - self._reconnect_window_s
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self._reconnect_max_per_window:
            # Exceeded the window - trip the cooldown and reject.
            self._reconnect_cooldown_until[ip] = ts + self._reconnect_cooldown_s
            logger.warning(
                "SSE bus: blocking IP %s for %.0fs (>%d reconnects in %.0fs)",
                ip,
                self._reconnect_cooldown_s,
                self._reconnect_max_per_window,
                self._reconnect_window_s,
            )
            return False
        window.append(ts)
        return True

    # ---- subscribe / unsubscribe ------------------------------------------

    def subscribe(
        self,
        *,
        tenant_id: str,
        client_ip: str | None = None,
        task_role: str | None = None,
        task_ids: frozenset[str] = frozenset(),
    ) -> asyncio.Queue[str]:
        """Create a new tenant-scoped subscriber queue.

        Args:
            tenant_id: Required tenant identifier for this subscriber. No
                default is permitted; transports must resolve the caller's
                tenant via :meth:`subscribe_for_connection`.
            client_ip: Optional remote IP string. When provided, the
                connection is subject to the reconnect-frequency
                limiter and the per-IP buffer budget. ``None`` opts out
                (used by synthetic callers - heartbeat loop, unit tests).
            task_role: Optional role filter for ``/events/tasks`` streams.
            task_ids: Optional allowed task-id filter for role streams.

        Raises:
            ValueError: If *tenant_id* is missing, blank, or invalid.
            SSEReconnectRateLimitError: If *client_ip* has exceeded the
                reconnect limit and is currently in cooldown.
        """
        if not isinstance(tenant_id, str) or not tenant_id.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("SSEBus.subscribe requires a non-empty tenant_id")
        normalized_tenant = normalize_tenant_id(tenant_id)
        if client_ip is not None and not self._record_connect_attempt(client_ip):
            raise SSEReconnectRateLimitError(f"SSE reconnect rate limit exceeded for {client_ip}")
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._max_buffer)
        self._subscribers.append(queue)
        self._subscriber_tenant[id(queue)] = normalized_tenant
        if task_role is not None:
            self._task_subscriptions[id(queue)] = (task_role, normalized_tenant, task_ids)
        self._subscriber_last_read[id(queue)] = time.time()
        if client_ip is not None:
            self._subscriber_ip[id(queue)] = client_ip
        return queue

    def subscribe_for_connection(
        self,
        connection: HTTPConnection,
        *,
        client_ip: str | None = None,
        task_role: str | None = None,
        task_ids: frozenset[str] = frozenset(),
    ) -> asyncio.Queue[str]:
        """Resolve *connection*'s tenant via the shared HTTP gate and subscribe.

        Every stream transport (SSE, WebSocket, cost stream, role task stream)
        must subscribe through this single gate so no transport can invent its
        own default tenant.
        """
        from bernstein.core.security.tenant_gate import resolve_request_effective_tenant

        effective_tenant = resolve_request_effective_tenant(connection)
        return self.subscribe(
            tenant_id=effective_tenant,
            client_ip=client_ip,
            task_role=task_role,
            task_ids=task_ids,
        )

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        """Remove a subscriber queue."""
        with contextlib.suppress(ValueError):
            self._subscribers.remove(queue)
        self._subscriber_last_read.pop(id(queue), None)
        self._subscriber_ip.pop(id(queue), None)
        self._subscriber_tenant.pop(id(queue), None)
        self._task_subscriptions.pop(id(queue), None)

    def mark_read(self, queue: asyncio.Queue[str]) -> None:
        """Update the last-read timestamp for a subscriber."""
        self._subscriber_last_read[id(queue)] = time.time()

    @property
    def subscriber_count(self) -> int:
        """Number of active subscribers."""
        return len(self._subscribers)

    @property
    def dropped_events_total(self) -> int:
        """Return the cumulative count of events dropped due to buffer pressure."""
        return self._dropped_events_total

    def buffered_for_ip(self, ip: str) -> int:
        """Return the total number of buffered events across all *ip* queues."""
        total = 0
        for queue in self._subscribers:
            if self._subscriber_ip.get(id(queue)) == ip:
                total += queue.qsize()
        return total

    # ---- publish ----------------------------------------------------------

    def publish_heartbeat(self, data: str = "{}") -> None:
        """Broadcast a system-wide keepalive heartbeat to every active subscriber."""
        self._deliver(
            event_type="heartbeat",
            data=data,
            event_tenant=None,
            broadcast=True,
        )

    def publish(
        self,
        event_type: str,
        data: str = "{}",
        *,
        tenant_id: str,
        task_role: str | None = None,
        task_id: str | None = None,
    ) -> None:
        """Push a tenant-scoped event to matching subscribers (non-blocking).

        Every published event must carry a valid non-empty ``tenant_id``.
        In tests (``PYTEST_CURRENT_TEST`` set), a missing/blank/invalid
        ``tenant_id`` raises ``ValueError``; in production it fails closed and
        delivers to no subscriber.

        If a subscriber's queue is full, or pushing would exceed the
        per-IP buffer budget, the event is dropped for that
        subscriber. A warning is logged when drops are observed.
        """
        raw_tenant = tenant_id if isinstance(tenant_id, str) else ""  # pyright: ignore[reportUnnecessaryIsInstance]
        event_tenant = try_normalize_tenant_id(raw_tenant) if raw_tenant.strip() else None
        if event_tenant is None:
            if "PYTEST_CURRENT_TEST" in os.environ:
                raise ValueError(f"SSEBus.publish({event_type!r}) requires a valid non-empty tenant_id")
            logger.warning("SSE bus: dropping %s event with missing or invalid tenant_id", event_type)
            return
        self._deliver(
            event_type=event_type,
            data=data,
            event_tenant=event_tenant,
            task_role=task_role,
            task_id=task_id,
            broadcast=False,
        )

    def _deliver(
        self,
        *,
        event_type: str,
        data: str,
        event_tenant: str | None,
        task_role: str | None = None,
        task_id: str | None = None,
        broadcast: bool = False,
    ) -> None:
        """Deliver one formatted SSE frame to eligible subscriber queues."""
        message = f"event: {event_type}\ndata: {data}\n\n"
        dropped = 0
        # Compute the per-IP buffered totals once per publish so we do not
        # pay O(n) lookups per queue inside the loop.
        per_ip_used: dict[str, int] = defaultdict(int)
        for queue in self._subscribers:
            owner = self._subscriber_ip.get(id(queue))
            if owner is not None:
                per_ip_used[owner] += queue.qsize()
        # Snapshot the subscriber list so mutations during publish (tests
        # exercise this) do not raise.
        for queue in self._subscribers.copy():
            if not broadcast:
                if event_tenant is None:
                    continue
                subscription = self._task_subscriptions.get(id(queue))
                if event_type == "task.created":
                    # Titles only enter an explicitly authorized task subscription.
                    if subscription is None:
                        continue
                    role, sub_tenant, allowed_ids = subscription
                    if role != task_role or sub_tenant != event_tenant or (allowed_ids and task_id not in allowed_ids):
                        continue
                elif subscription is not None:
                    continue
                else:
                    sub_tenant = self._subscriber_tenant.get(id(queue))
                    if sub_tenant is None or sub_tenant != event_tenant:
                        continue
            owner = self._subscriber_ip.get(id(queue))
            if owner is not None and per_ip_used[owner] >= self._max_buffer_per_ip:
                dropped += 1
                continue
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                dropped += 1
                continue
            if owner is not None:
                per_ip_used[owner] += 1
        if dropped:
            self._dropped_events_total += dropped
            now = time.monotonic()
            # Rate-limit the warn log to once per second to avoid spam.
            if now - self._last_drop_warning_ts >= 1.0:
                self._last_drop_warning_ts = now
                logger.warning(
                    "SSE bus: dropped %d events (total=%d) on %s publish",
                    dropped,
                    self._dropped_events_total,
                    event_type,
                )

    def cleanup_stale(self) -> int:
        """Remove subscribers that haven't read in ``stale_timeout_s``.

        Returns:
            Number of stale subscribers removed.
        """
        now = time.time()
        stale: list[asyncio.Queue[str]] = []
        for queue in self._subscribers:
            last_read = self._subscriber_last_read.get(id(queue), 0.0)
            if (now - last_read) > self._stale_timeout_s:
                stale.append(queue)
        for queue in stale:
            self.unsubscribe(queue)
        return len(stale)


class SSEReconnectRateLimitError(PermissionError):
    """Raised by :meth:`SSEBus.subscribe` when a client IP trips reconnect cooldown."""


# ---------------------------------------------------------------------------
# SSE reconnect limiter middleware
# ---------------------------------------------------------------------------


class SSEReconnectLimiterMiddleware:
    """Front-door limiter for the /events, /events/cost and /events/thread SSE endpoints.

    The ``/api/v1`` aliases of these endpoints count against the same budget.

    Rejects requests from IPs that have reconnected more than
    ``RECONNECT_MAX_PER_WINDOW`` times inside ``RECONNECT_WINDOW_S`` for
    ``RECONNECT_COOLDOWN_S`` seconds. Reconnect counters live on the shared
    ``SSEBus`` instance so per-IP state is consistent with subscribe().

    Tuned to tolerate realistic wifi blips: 3 reconnects / 60 s is >2x the
    expected churn rate given a 60 s read-timeout on the /events stream.
    """

    _SSE_PATHS = frozenset({"/events", "/events/cost", "/events/thread"})

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method", "").upper() != "GET":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", ""))
        # Versioned aliases share the canonical routes' reconnect budget.
        if path.startswith("/api/v1/"):
            path = path[len("/api/v1") :]
        if path not in self._SSE_PATHS:
            await self.app(scope, receive, send)
            return
        fastapi_app = scope.get("app")
        bus = getattr(getattr(fastapi_app, "state", None), "sse_bus", None)
        if not isinstance(bus, SSEBus):
            await self.app(scope, receive, send)
            return
        raw_client: Any = scope.get("client") or ("unknown", 0)
        if isinstance(raw_client, tuple) and raw_client:
            client_ip: str = str(raw_client[0])  # type: ignore[reportUnknownArgumentType]
        else:
            client_ip = "unknown"
        if not bus._record_connect_attempt(client_ip):  # pyright: ignore[reportPrivateUsage]
            body = json.dumps(
                {
                    "detail": "Too many SSE reconnects. Try again later.",
                    "bucket": "sse_reconnect",
                }
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"retry-after", b"300"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Background: stale-agent reaper
# ---------------------------------------------------------------------------


async def _reaper_loop(store: TaskStore, interval_s: float = 30.0) -> None:
    """Periodically mark stale agents as dead."""
    while True:
        await asyncio.sleep(interval_s)
        store.mark_stale_dead()


async def _node_reaper_loop(node_reg: NodeRegistry, store: TaskStore, interval_s: float = 15.0) -> None:
    """Periodically mark stale cluster nodes offline and release their claims.

    A node that stops heartbeating is transitioned ONLINE -> OFFLINE, and any
    tasks it had claimed are re-queued to OPEN so a surviving worker can pick
    them up. Without the task release a crashed worker's claims would stay
    CLAIMED forever with no live agent (#2801).
    """
    while True:
        await asyncio.sleep(interval_s)
        for node in node_reg.mark_stale():
            store.reopen_tasks_for_node(node.id)


async def _sse_heartbeat_loop(bus: SSEBus, interval_s: float = 15.0) -> None:
    """Send periodic heartbeat events to keep SSE connections alive.

    Also cleans up stale subscribers that haven't consumed messages.
    """
    cleanup_counter = 0
    while True:
        await asyncio.sleep(interval_s)
        bus.publish_heartbeat(json.dumps({"ts": time.time()}))
        # Run stale subscriber cleanup every 4th heartbeat (~60s)
        cleanup_counter += 1
        if cleanup_counter % 4 == 0:
            removed = bus.cleanup_stale()
            if removed > 0:
                logger.info("SSE bus: cleaned up %d stale subscribers", removed)


async def _start_fleet_aggregator(app: FastAPI) -> FleetAggregator | None:
    """Attach a multi-project fleet aggregator when ``BERNSTEIN_FLEET_CONFIG`` is set.

    The operator UI's Fleet view reads ``/fleet/projects`` from the task
    server it is served by, and that route only has projects to show when
    an aggregator sits on ``app.state.fleet_aggregator``. Pointing
    ``BERNSTEIN_FLEET_CONFIG`` at a ``projects.toml`` (the file
    ``bernstein fleet`` reads) makes this server poll every listed task
    server and serve the overview itself. The aggregator authenticates the
    way every CLI client does, with ``BERNSTEIN_AUTH_TOKEN`` plus any
    access-proxy headers, so each listed server must accept that token.

    Returns:
        The started aggregator, or ``None`` when the variable is unset or
        the config lists no usable project (config errors are logged).
    """
    raw = os.environ.get("BERNSTEIN_FLEET_CONFIG", "").strip()
    if not raw:
        return None
    from bernstein.core.fleet import FleetAggregator, load_projects_config
    from bernstein.core.run_auth_token import auth_headers

    config = load_projects_config(Path(raw).expanduser())
    for err in config.errors:
        logger.warning("fleet config %s: %s", config.source_path or raw, err.message)
    if not config.projects:
        logger.warning("BERNSTEIN_FLEET_CONFIG=%s lists no usable project; the Fleet view stays empty", raw)
        return None
    aggregator = FleetAggregator(config.projects, headers=auth_headers())
    await aggregator.start()
    app.state.fleet_aggregator = aggregator
    logger.info("Fleet aggregator attached: %d project(s) from %s", len(config.projects), raw)
    return aggregator


def _install_artifact_event_publisher(bus: SSEBus | None, store: TaskStore | None = None) -> None:
    """Point the lineage write boundary's event sink at ``bus`` (issue #2559).

    Passing ``None`` clears the sink, which the lifespan does on shutdown so a
    stopped server does not leave the orchestrator publishing into a dead bus.

    The write boundary swallows anything this raises: an artifact write that
    landed in the spine must not be undone because a notification could not be
    delivered. Journaling happens either way, so a run with no server attached
    still replays the identical fan-out.
    """
    from bernstein.adapters.base import set_artifact_event_publisher
    from bernstein.core.server.sse_events import SSEEvent

    if bus is None:
        set_artifact_event_publisher(None)
        return

    def _resolve_artifact_tenant(event: Any) -> str:
        explicit = getattr(event, "tenant_id", None)
        if isinstance(explicit, str) and explicit.strip():
            return normalize_tenant_id(explicit)
        if store is not None:
            step_id = getattr(event, "step_id", None)
            if isinstance(step_id, str) and step_id:
                task = store.get_task(step_id)
                if task is not None:
                    return normalize_tenant_id(task.tenant_id)
            actor = getattr(event, "actor", None)
            if isinstance(actor, str) and actor:
                owners = {
                    normalize_tenant_id(t.tenant_id)
                    for tid in store.session_task_ids(actor)
                    if (t := store.get_task(tid)) is not None
                }
                if len(owners) == 1:
                    return next(iter(owners))
        return DEFAULT_TENANT_ID

    def _publish(event: Any) -> None:
        payload = event.to_payload()
        sse = SSEEvent.artifact_produced(
            uri=payload.pop("uri"),
            entry_hash=payload.pop("entry_hash"),
            **payload,
        )
        bus.publish(
            sse.event.value,
            json.dumps(sse.data, sort_keys=True),
            tenant_id=_resolve_artifact_tenant(event),
        )

    set_artifact_event_publisher(_publish)


# ---------------------------------------------------------------------------
# Helpers used by route modules
# ---------------------------------------------------------------------------

DEFAULT_JSONL_PATH = Path(".sdd/runtime/tasks.jsonl")


def read_log_tail(path: Path, offset: int = 0) -> str:
    """Read a log file from *offset* bytes, skipping the partial first line.

    Args:
        path: Path to the log file.
        offset: Byte offset to start reading from.

    Returns:
        Log content as a string, with partial leading line stripped when
        offset is mid-line.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size == 0:
        return ""
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read()
    if not data:
        return ""
    text = data.decode("utf-8", errors="replace")
    # When seeking into the middle of a file, the first partial line is
    # incomplete - strip it so callers only see whole lines.
    if offset > 0 and not text.startswith("\n"):
        idx = text.find("\n")
        if idx == -1:
            return ""
        text = text[idx + 1 :]
    return text


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def _split_cors_origins(
    allowed_origins: tuple[str, ...] | list[str],
) -> tuple[list[str], str | None]:
    """Separate literal CORS origins from glob patterns and build a regex.

    ``starlette.middleware.cors.CORSMiddleware`` compares ``allow_origins``
    literally - ``"http://localhost:*"`` never matches a real browser
    origin such as ``"http://localhost:3000"``. requires us to
    translate glob-style origins into an ``allow_origin_regex`` that
    CORSMiddleware actually honors.

    Args:
        allowed_origins: Origins as configured in bernstein.yaml, possibly
            mixing literal URLs (``https://app.example.com``) with glob
            patterns (``http://localhost:*``).

    Returns:
        A ``(literal_origins, origin_regex)`` tuple.  ``literal_origins`` is
        the subset containing no ``*`` - safe to pass to ``allow_origins``.
        ``origin_regex`` is ``None`` when no globs were present; otherwise
        it is a single combined regex matching any of the glob origins.
    """
    literal_origins: list[str] = []
    glob_origins: list[str] = []
    for origin in allowed_origins:
        if "*" in origin:
            glob_origins.append(origin)
        else:
            literal_origins.append(origin)

    if not glob_origins:
        return literal_origins, None

    # Translate each glob origin to a regex fragment.  Escape everything
    # except ``*`` - and translate ``*`` to either ``\d+`` (when it is the
    # port component, i.e. follows ``:``) or the generic ``[^/]*`` match.
    fragments: list[str] = []
    for origin in glob_origins:
        parts: list[str] = []
        i = 0
        while i < len(origin):
            ch = origin[i]
            if ch == "*":
                # A ``:*`` suffix means "any port" - restrict to digits so we
                # don't accept pathological inputs like ``http://localhost:evil``.
                if parts and parts[-1].endswith(":"):
                    parts.append(r"\d+")
                else:
                    parts.append(r"[^/]*")
            else:
                parts.append(re.escape(ch))
            i += 1
        fragments.append("".join(parts))

    combined = "^(?:" + "|".join(fragments) + ")$"
    return literal_origins, combined


def _do_reload_seed_config(workdir: Path, jsonl_path: Path, application: Any) -> dict[str, Any]:
    """Reload and persist bernstein.yaml metadata without restarting."""
    from bernstein.core.config_diff import (
        diff_config_snapshots,
        load_redacted_config,
        read_config_snapshot,
        write_config_snapshot,
    )
    from bernstein.core.runtime_state import hash_file, write_config_state
    from bernstein.core.security.tenant_isolation import ensure_tenant_data_layout
    from bernstein.core.seed import SeedError, parse_seed, resolve_seed_path
    from bernstein.core.tenanting import (
        InvalidTenantIdError,
        TenantRegistry,
        tenant_registry_from_seed,
    )

    # resolve_seed_path() checks BERNSTEIN_SEED_PATH env first so this reload
    # picks up the same seed file the bootstrap process actually parsed,
    # instead of silently falling back to workdir/bernstein.yaml.
    seed_path = resolve_seed_path(workdir)
    logger.info("_do_reload_seed_config: resolved seed_path=%s (exists=%s)", seed_path, seed_path.exists())
    sdd_dir = jsonl_path.parent.parent
    previous_snapshot = read_config_snapshot(sdd_dir)
    current_snapshot = load_redacted_config(seed_path if seed_path.exists() else None)
    diff = diff_config_snapshots(previous_snapshot, current_snapshot)
    config_hash = hash_file(seed_path if seed_path.exists() else None)
    # A reload that cannot use the seed must not widen what the running server
    # accepts. An empty registry reports `is_configured` false, and
    # `resolve_tenant_scope` skips its membership check when nothing is
    # configured, so blanking the registry on a bad reload turned a refusal
    # into "every tenant name is allowed". The last registry that loaded is
    # kept instead; only a server that never had one starts out empty.
    previous_registry = getattr(application.state, "tenant_registry", None)
    fallback_registry = previous_registry if isinstance(previous_registry, TenantRegistry) else TenantRegistry()
    payload: dict[str, Any] = {
        "seed_path": str(seed_path) if seed_path.exists() else None,
        "config_hash": config_hash,
        "reloaded_at": time.time(),
        "loaded": False,
        "config_last_diff": diff.to_dict(),
    }
    if seed_path.exists():
        try:
            application.state.seed_config = parse_seed(seed_path)  # type: ignore[attr-defined]
            application.state.tenant_registry = tenant_registry_from_seed(application.state.seed_config)  # type: ignore[attr-defined]
            for tenant in application.state.tenant_registry.tenants:  # type: ignore[attr-defined]
                # `ensure_tenant_layout` refuses a tenant directory whose
                # component is a symlink or is not a directory, because
                # following it would write one tenant's state through a path
                # another one controls. The refusal is the point; escaping as a
                # raw `OSError` was not, since it took the server down on boot
                # with nothing naming which tenant to look at. Only the layout
                # call is wrapped, so a filesystem error from anywhere else in
                # this block still surfaces as itself.
                try:
                    # The full data layout, not just backlog and metrics: the
                    # runtime, WAL and audit directories are anchored the same
                    # way, and validating only half of it left a linked `audit`
                    # to surface much later as a failed task write.
                    ensure_tenant_data_layout(sdd_dir, tenant.id)
                except OSError as exc:
                    msg = (
                        f"tenant '{tenant.id}' layout unusable under {sdd_dir}: {exc}. Replace the linked "
                        "or non-directory component with a real directory, copying its contents across "
                        "rather than linking them."
                    )
                    raise SeedError(msg) from exc
            payload["loaded"] = True
        except SeedError as exc:
            payload["error"] = str(exc)
            application.state.tenant_registry = fallback_registry  # type: ignore[attr-defined]
        except InvalidTenantIdError as exc:
            # Runs from lifespan startup and from SIGHUP, and both treat a seed
            # they cannot use as a configuration error to report rather than as
            # a reason to refuse to run. A tenant id that is not a usable path
            # segment is still refused -- no registry, no layout -- but it is
            # refused as an answer instead of as a crash on boot.
            payload["error"] = (
                f"tenant configuration rejected: {exc}. Rename the tenant in the seed file, then move its "
                "existing directory under .sdd to the new name."
            )
            application.state.tenant_registry = fallback_registry  # type: ignore[attr-defined]
            logger.error("Seed reload rejected a tenant id: %s", exc)
    else:
        # A seed that is gone is not a seed that says "no tenants". Blanking
        # the registry here dropped the allowlist a running server was already
        # enforcing, and an unconfigured registry accepts every tenant name, so
        # deleting the file or pointing BERNSTEIN_SEED_PATH at a missing one
        # widened the server rather than narrowing it. The last registry that
        # loaded is kept; a server that never had one still starts empty.
        application.state.seed_config = None  # type: ignore[attr-defined]
        application.state.tenant_registry = fallback_registry  # type: ignore[attr-defined]
    write_config_state(
        sdd_dir,
        config_hash=config_hash,
        seed_path=payload["seed_path"],
        reloaded_at=float(payload["reloaded_at"]),
        last_diff=diff.to_dict(),
    )
    write_config_snapshot(sdd_dir, current_snapshot)
    return payload


def _resolve_configured_workers() -> int:
    """Resolve the requested uvicorn worker count from env vars.

    Reads ``BERNSTEIN_WORKERS`` first, falling back to ``WEB_CONCURRENCY``
    (the conventional uvicorn/gunicorn env var). Invalid or missing values
    resolve to ``1``.

    Returns:
        Worker count (minimum 1).
    """
    for var in ("BERNSTEIN_WORKERS", "WEB_CONCURRENCY"):
        raw = os.environ.get(var)
        if raw is None or not raw.strip():
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        return max(1, value)
    return 1


def preflight_multi_worker_guard() -> None:
    """Refuse to boot when multi-worker mode is requested.

    Bernstein's ``TaskStore`` coordinates mutations with an in-process
    ``asyncio.Lock`` and appends to JSONL without ``fcntl.flock`` - running
    under ``uvicorn --workers N`` (or ``WEB_CONCURRENCY>1``) causes torn
    JSONL lines and duplicate task claims.

    The guard fires at app-factory time so each uvicorn worker subprocess
    re-runs it on import and bails out with a clear message instead of
    silently corrupting state.

    Raises:
        SystemExit: If the resolved worker count is greater than 1. The
            error message points operators to the single-supported
            configuration.
    """
    workers = _resolve_configured_workers()
    if workers > 1:
        raise SystemExit(
            "Bernstein TaskStore is single-process; refusing to boot with "
            f"workers={workers}. Set server.workers=1 in bernstein.yaml or "
            "use BERNSTEIN_WORKERS=1 (also clear WEB_CONCURRENCY). "
            "Multi-worker support is tracked as a separate ticket "
            "(fcntl.flock / SQLite WAL)."
        )


def create_app(
    jsonl_path: Path = DEFAULT_JSONL_PATH,
    metrics_jsonl_path: Path | None = None,
    auth_token: str | None = None,
    cluster_config: ClusterConfig | None = None,
    plan_mode: bool = False,
    readonly: bool = False,
    slack_signing_secret: str | None = None,
    readonly_writer_token: str | None = None,
    claim_control_path: Path | None = None,
    claim_controller_id: str | None = None,
    enforce_loopback_host: bool | None = None,
    defer_auth_dirs: bool = False,
) -> FastAPI:
    """Build and return the FastAPI application.

    Args:
        jsonl_path: Where to persist the JSONL task log.
        metrics_jsonl_path: Path to the metrics JSONL for cost reporting.
            Defaults to <jsonl_path.parent.parent>/metrics/tasks.jsonl.
        auth_token: If set, all API requests must include a matching
            ``Authorization: Bearer <token>`` header.
        cluster_config: Cluster mode configuration. If provided and
            enabled, node registration and cluster endpoints are active.
        readonly: If True, all write operations (POST/PUT/PATCH/DELETE) are
            rejected with 405.  The dashboard, events stream, and read
            endpoints remain fully accessible.  Useful for public demo
            deployments.
        readonly_writer_token: With ``readonly``, a write carrying exactly this
            bearer token is let through, so an orchestrator inside the same
            deployment can drive a public read-only demo. Ignored when
            ``readonly`` is False.
        claim_control_path: Explicit operator-owned persistent claim controller database.
            Paired with claim_controller_id; omitted keeps existing claim behavior.
        claim_controller_id: Operator-chosen installation controller identity.
        slack_signing_secret: Slack app signing secret for verifying webhook
            request signatures.  Defaults to ``SLACK_SIGNING_SECRET`` env var.

    Returns:
        Configured FastAPI app with all routes registered.

    Raises:
        SystemExit: Via ``preflight_multi_worker_guard`` when the operator
            requests more than one uvicorn worker - the ``TaskStore`` is
            single-process and multi-worker mode corrupts state
            .
    """
    preflight_multi_worker_guard()
    setup_json_logging()
    from bernstein.core.auth import AuthService, AuthStore, SSOConfig
    from bernstein.core.auth_middleware import SSOAuthMiddleware
    from bernstein.core.routes.agents import router as agents_router
    from bernstein.core.routes.auth import router as auth_router
    from bernstein.core.routes.claim_admission import router as claim_admission_router
    from bernstein.core.routes.costs import router as costs_router
    from bernstein.core.routes.dashboard import router as dashboard_router
    from bernstein.core.routes.discord import router as discord_router
    from bernstein.core.routes.graph import router as graph_router
    from bernstein.core.routes.observability import router as observability_router
    from bernstein.core.routes.quality import router as quality_router
    from bernstein.core.routes.slack import router as slack_router
    from bernstein.core.routes.status import router as status_router
    from bernstein.core.routes.tasks import router as tasks_router
    from bernstein.core.routes.team_dashboard import router as team_dashboard_router
    from bernstein.core.routes.telemetry_webhooks import (
        router as telemetry_webhooks_router,
    )
    from bernstein.core.routes.tracker_webhooks import (
        router as tracker_webhooks_router,
    )
    from bernstein.core.routes.webhooks import router as webhooks_router
    from bernstein.core.routes.workspace import router as workspace_router

    # Resolve auth token: explicit arg > env var > None
    effective_token = auth_token or os.environ.get("BERNSTEIN_AUTH_TOKEN")

    # Auth is enabled by default.  Operators can opt out via the
    # BERNSTEIN_AUTH_DISABLED env var or the ``auth.enabled`` seed key -
    # both paths log a loud warning on startup.
    from bernstein.core.security.auth_middleware import auth_disabled_via_opt_out

    auth_disabled_flag = auth_disabled_via_opt_out()

    # Cluster setup
    effective_cluster = cluster_config or ClusterConfig()
    # Persist node registry alongside the task store when inside .sdd/
    _runtime_dir = jsonl_path.parent
    _nodes_persist: Path | None = None
    if _runtime_dir.name == "runtime" and _runtime_dir.parent.name == ".sdd":
        _nodes_persist = _runtime_dir / "nodes.db"
    # Explicit override: always persist the node registry at this path so
    # registered nodes survive a server restart regardless of runtime layout.
    _nodes_persist_env = os.environ.get("BERNSTEIN_NODES_PERSIST_PATH", "").strip()
    if _nodes_persist_env:
        _nodes_persist = Path(_nodes_persist_env).expanduser()
    node_registry = NodeRegistry(effective_cluster, persist_path=_nodes_persist)

    # Cluster JWT authentication. Constructed below, once the API legacy
    # token is resolved, so the outer middleware and the inner cluster layer
    # can share one worker-join credential (#2805).
    from bernstein.core.cluster_auth import ClusterAuthConfig, ClusterAuthenticator

    _cluster_auth_secret = effective_cluster.auth_token or ""
    cluster_authenticator: ClusterAuthenticator | None = None

    store = TaskStore(
        jsonl_path,
        metrics_jsonl_path=metrics_jsonl_path,
        claim_control_path=claim_control_path,
        claim_controller_id=claim_controller_id,
    )
    sse_bus = SSEBus()

    def _publish_task_update(task_obj: Any) -> None:
        sse_bus.publish(
            "task_update",
            json.dumps({"id": task_obj.id, "status": task_obj.status.value}),
            tenant_id=task_obj.tenant_id,
        )

    def _publish_task_created(task_obj: Any) -> None:
        from bernstein.core.server.sse_events import SSEEvent

        event = SSEEvent.task_created(task_obj.id, task_obj.title)
        sse_bus.publish(
            event.event.value,
            json.dumps(event.data),
            task_role=task_obj.role,
            tenant_id=task_obj.tenant_id,
            task_id=task_obj.id,
        )

    store.add_task_created_listener(_publish_task_created)
    store.add_task_listener(_publish_task_update)
    workdir = (
        jsonl_path.parent.parent.parent
        if jsonl_path.parent.name == "runtime" and jsonl_path.parent.parent.name == ".sdd"
        else Path.cwd()
    )
    sdd_dir = jsonl_path.parent.parent
    auth_config = SSOConfig()
    auth_enabled = auth_config.enabled or auth_config.oidc.enabled or auth_config.saml.enabled

    # The audit chain the auth layers anchor into. Built here rather than at
    # the dashboard block below because ``AuthService`` needs it too: a token
    # bound to an X.509-SVID that is presented by something which cannot show
    # that SVID is refused, and the refusal is a chain event naming which
    # proof failed (#5030).
    from bernstein.core.security.audit_chain import AuditChainStore
    from bernstein.core.server.dashboard_tokens import resolve_dashboard_hmac_key

    _chain_key = resolve_dashboard_hmac_key(sdd_dir)
    _audit_chain = AuditChainStore(sdd_dir / "audit", key=_chain_key)

    auth_service = AuthService(auth_config, AuthStore(sdd_dir), audit_chain=_audit_chain) if auth_enabled else None
    legacy_auth_token = effective_token or auth_config.legacy_token or None

    # Wire the cluster authenticator with a single worker-join credential
    # story (#2805): a worker presenting either the cluster secret or the
    # operator API bearer token authenticates node registration/heartbeat.
    # The outer SSOAuthMiddleware already accepts the legacy API token on
    # every path, so teaching the inner cluster layer to accept it too means
    # one token clears both layers even when a distinct
    # BERNSTEIN_CLUSTER_AUTH_SECRET is configured.
    if effective_cluster.enabled and _cluster_auth_secret:
        _extra_cluster_secrets = tuple(s for s in (legacy_auth_token,) if s and s != _cluster_auth_secret)
        cluster_authenticator = ClusterAuthenticator(
            ClusterAuthConfig(
                secret=_cluster_auth_secret,
                require_auth=True,
                shared_secrets=_extra_cluster_secrets,
            ),
        )

    def _reload_seed_config() -> dict[str, Any]:
        """Reload and persist bernstein.yaml metadata without restarting."""
        return _do_reload_seed_config(workdir, jsonl_path, application)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        # Startup: replay persisted state
        store.replay_jsonl()
        store.recover_stale_claimed_tasks()
        _reload_seed_config()
        previous_sighup = signal.getsignal(signal.SIGHUP) if hasattr(signal, "SIGHUP") else None
        if hasattr(signal, "SIGHUP") and threading.current_thread() is threading.main_thread():

            def _handle_sighup(_signum: int, _frame: object | None) -> None:
                _reload_seed_config()

            signal.signal(signal.SIGHUP, _handle_sighup)
        # Launch the stale-agent reaper
        reaper = asyncio.create_task(_reaper_loop(store))
        # Launch SSE heartbeat loop
        sse_heartbeat = asyncio.create_task(_sse_heartbeat_loop(sse_bus))
        # Issue #2559: mirror artifact production events onto the SSE bus.
        # The events are journaled beside the spine regardless; this only adds
        # live delivery while a server is up, and the sink is cleared on
        # shutdown so a stopped server never holds a stale bus reference.
        store.add_task_created_listener(_publish_task_created)
        _install_artifact_event_publisher(sse_bus, store=store)
        # Launch the node-stale reaper whenever the /cluster/nodes routes are
        # mounted (always) rather than only when cluster auth is enabled. Node
        # liveness reaping is not part of the auth layer, and a worker can only
        # register in the auth-off configuration, so gating the reaper behind
        # the auth flag meant it never ran in any cluster a worker had joined
        # (#2801).
        node_reaper: asyncio.Task[None] = asyncio.create_task(
            _node_reaper_loop(
                node_registry,
                store,
                interval_s=effective_cluster.node_heartbeat_interval_s,
            )
        )
        fleet_aggregator = await _start_fleet_aggregator(app)
        orphan_watchdog: asyncio.Task[None] | None = None
        if not effective_cluster.enabled and watchdog_enabled():
            orphan_watchdog = asyncio.create_task(orphan_watchdog_loop(workdir / ".sdd" / "runtime" / "spawner.pid"))
        yield
        # Shutdown
        if orphan_watchdog is not None:
            orphan_watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await orphan_watchdog
        if fleet_aggregator is not None:
            app.state.fleet_aggregator = None
            await fleet_aggregator.stop()
        store.remove_task_created_listener(_publish_task_created)
        _install_artifact_event_publisher(None)
        reaper.cancel()
        sse_heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reaper
        with contextlib.suppress(asyncio.CancelledError):
            await sse_heartbeat
        if node_reaper is not None:
            node_reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await node_reaper
        if (
            hasattr(signal, "SIGHUP")
            and previous_sighup is not None
            and threading.current_thread() is threading.main_thread()
        ):
            signal.signal(signal.SIGHUP, previous_sighup)
        await store.flush_buffer()
        # Close the persistent access-log file handle.
        middleware_stack = getattr(app, "middleware_stack", None)
        while middleware_stack is not None:
            if isinstance(middleware_stack, StructuredAccessLogMiddleware):
                await middleware_stack.aclose()
                break
            middleware_stack = getattr(middleware_stack, "app", None)

    application = FastAPI(
        title="Bernstein Task Server",
        version="1.0.0",
        description=(
            "Bernstein REST API - an open-source governance layer for AI agents, "
            "one git worktree per task.\n\n"
            "## Authentication\n\n"
            "Authentication is ENABLED by default.  Include a Bearer token in "
            "all requests:\n\n"
            "```\nAuthorization: Bearer <token>\n```\n\n"
            "To run without auth (development only), set `BERNSTEIN_AUTH_DISABLED=1` "
            "- this logs a loud warning and passes every request through.\n\n"
            "Public endpoints (no auth required): `/health`, `/health/ready`, "
            "`/health/live`, `/ready`, `/alive`, `/.well-known/agent.json`, "
            "`/docs`, `/openapi.json`, and the auth-flow endpoints "
            "(`/auth/login`, `/auth/oidc/callback`, etc.).\n\n"
            "Webhook and hook endpoints (`/webhook`, `/webhooks/*`, "
            "`/hooks/{session_id}`) authenticate via HMAC-SHA256 signatures "
            "- they do NOT accept Bearer tokens.\n\n"
            "## Base URL\n\n"
            "Default: `http://127.0.0.1:8052`. Override with env vars `BERNSTEIN_HOST` and "
            "`BERNSTEIN_PORT`.\n\n"
            "## Error Format\n\n"
            "All errors return JSON with a `detail` field:\n\n"
            '```json\n{"detail": "Task not found: task-xyz"}\n```\n\n'
            "| Status | Meaning |\n"
            "|--------|---------|\n"
            "| 400 | Bad request (validation error) |\n"
            "| 401 | Unauthorized (missing/invalid token) |\n"
            "| 403 | Forbidden (IP not in allowlist) |\n"
            "| 404 | Resource not found |\n"
            "| 409 | Conflict (task already in terminal state) |\n"
            "| 429 | Rate limited - respect the `Retry-After` header |\n"
            "| 500 | Internal server error |\n"
        ),
        lifespan=lifespan,
    )

    # Must stay first so probes stop after every gate and before routing.
    application.add_middleware(WebSocketAdmissionEndpoint)

    # Crash guard - outermost middleware, catches unhandled exceptions
    application.add_middleware(CrashGuardMiddleware)

    # body-size cap. Added BEFORE auth/rate-limit so oversized bodies
    # are rejected with 413 without ever being buffered into memory.  Starlette
    # orders ``add_middleware`` calls from innermost (first to handle the
    # response) to outermost (first to see the request), so registering this
    # here places it outside the auth middleware layer.
    application.add_middleware(ContentLengthMiddleware)

    from bernstein.core.server.frame_headers import FrameHeadersMiddleware, load_frame_embedding_policy

    application.add_middleware(
        FrameHeadersMiddleware,
        policy=load_frame_embedding_policy(),
    )

    # Structured request logging - logs after crash-guard normalization so the
    # final status code is always captured.
    application.add_middleware(
        StructuredAccessLogMiddleware,
        log_path=jsonl_path.parent / "access.jsonl",
    )

    # WEB-010: Request/response logging middleware (method, path, status, duration)
    from bernstein.core.server.request_logging import RequestLoggingMiddleware

    application.add_middleware(RequestLoggingMiddleware)

    # Read-only mode - blocks all writes before auth is even checked
    if readonly:
        application.add_middleware(ReadOnlyMiddleware, writer_token=readonly_writer_token)

    # Auth middleware - supports SSO JWTs, agent identity JWTs (zero-trust),
    # and legacy bearer tokens.  The agent identity store is shared with
    # application state so spawned agents can authenticate per-request.
    from bernstein.core.identity.agent_jwt import AgentIdentityStore

    _auth_dir = sdd_dir / "auth"
    _agent_identity_store = AgentIdentityStore(_auth_dir, create_dir=not defer_auth_dirs)
    application.state.identity_store = _agent_identity_store  # type: ignore[attr-defined]

    # RFC 8707: optional resource-indicator binding. Configured via the
    # ``BERNSTEIN_AUTH_EXPECTED_RESOURCE`` env var or
    # ``auth.expected_resource`` (comma-separated for multi-audience setups).
    # Empty string disables the check (legacy behaviour).
    expected_resource = auth_config.expected_resource or None

    # In cluster mode the worker credential (the cluster secret) must clear
    # the outer middleware too, not only the inner cluster route layer (#2805).
    _mw_cluster_secret = _cluster_auth_secret if (effective_cluster.enabled and _cluster_auth_secret) else None

    application.add_middleware(
        SSOAuthMiddleware,
        auth_service=auth_service,
        legacy_token=legacy_auth_token,
        agent_identity_store=_agent_identity_store,
        auth_disabled=auth_disabled_flag,
        expected_resource=expected_resource,
        cluster_secret=_mw_cluster_secret,
    )

    # Dashboard auth (#2366) - scoped sessions / tokens for the /dashboard
    # surface. Added AFTER the SSO middleware so it sees the request first:
    # a validated dashboard credential stamps
    # ``request.state.dashboard_principal``, which the SSO layer honours for
    # dashboard paths. The audit-chain key and store are constructed here
    # (shared with the mailbox block below) because every dashboard authz
    # decision is anchored in the ``dashboard-auth`` lineage run and mirrored
    # onto the chain with the acting principal attached.
    from bernstein.core.server.dashboard_auth import DashboardAuthMiddleware, DashboardAuthState
    from bernstein.core.server.dashboard_tokens import (
        DashboardGovernance,
        DashboardTokenRegistry,
    )

    dashboard_auth_state = DashboardAuthState(
        token_registry=DashboardTokenRegistry(sdd_dir / "auth" / "dashboard_tokens.jsonl", hmac_key=_chain_key),
        governance=DashboardGovernance(
            sdd_dir / "lineage",
            hmac_key=_chain_key,
            audit_chain=_audit_chain,
        ),
    )
    application.add_middleware(DashboardAuthMiddleware, state=dashboard_auth_state)
    application.state.dashboard_auth_state = dashboard_auth_state  # type: ignore[attr-defined]

    # Per-endpoint request rate limiting - reads buckets from app.state.seed_config.
    application.add_middleware(RequestRateLimitMiddleware)

    # SSE reconnect-frequency limiter. Rejects /events clients that
    # reconnect faster than 3 times per 60 s for a 5-minute cooldown.
    application.add_middleware(SSEReconnectLimiterMiddleware)

    # IP allowlist - reads allowed_ips from app.state.seed_config.network dynamically.
    application.add_middleware(IPAllowlistMiddleware)

    # CORS middleware - configured from bernstein.yaml or defaults to localhost:*
    from bernstein.core.seed import CORSConfig

    cors_config = CORSConfig()  # default; overridden after seed_config loads
    from bernstein.core.seed import resolve_seed_path

    seed_path = resolve_seed_path(workdir)
    logger.info("create_app: resolved seed_path=%s (exists=%s)", seed_path, seed_path.exists())
    if seed_path.exists():
        with contextlib.suppress(Exception):
            from bernstein.core.seed import parse_seed

            _temp_seed = parse_seed(seed_path)
            if _temp_seed.cors is not None:
                cors_config = _temp_seed.cors

    from starlette.middleware.cors import CORSMiddleware

    # starlette.middleware.cors.CORSMiddleware compares
    # ``allow_origins`` LITERALLY - so ``http://localhost:*`` never matches
    # a real ``http://localhost:3000``.  Detect glob patterns, strip them
    # from the literal list, and translate them to a regex passed via
    # ``allow_origin_regex`` so wildcard ports actually work.
    literal_origins, origin_regex = _split_cors_origins(cors_config.allowed_origins)

    cors_kwargs: dict[str, Any] = {
        "allow_origins": literal_origins,
        "allow_methods": list(cors_config.allow_methods),
        "allow_headers": list(cors_config.allow_headers),
        "allow_credentials": cors_config.allow_credentials,
        "max_age": cors_config.max_age,
    }
    if origin_regex is not None:
        cors_kwargs["allow_origin_regex"] = origin_regex

    application.add_middleware(CORSMiddleware, **cors_kwargs)

    # DNS-rebinding defense on loopback binds: rejects non-loopback Host
    # headers (including static /ui/ requests) before CORS/auth/routing run.
    loopback_guard = (
        enforce_loopback_host
        if enforce_loopback_host is not None
        else os.environ.get("BERNSTEIN_LOOPBACK_HOST_GUARD", "").strip().lower() in ("1", "true", "yes")
    )
    if loopback_guard:
        application.add_middleware(LoopbackHostMiddleware)

    # Must stay last so WebSocket probes traverse every installed gate.
    application.add_middleware(WebSocketAdmissionMiddleware)

    # Attach shared state for route modules to access via request.app.state
    bulletin = BulletinBoard()
    message_board = MessageBoard()
    direct_channel = DirectChannel()
    # Persist A2A state alongside the rest of the server's runtime state so an
    # inbound task and its receipt survive a restart (#2609).
    a2a_handler = A2AHandler(
        server_url="http://localhost:8052",
        state_path=sdd_dir / "a2a" / "state.json",
    )
    a2a_federation = A2AFederation(local_endpoint="http://localhost:8052")
    acp_handler = ACPHandler(server_url="http://localhost:8052")

    application.state.store = store  # type: ignore[attr-defined]
    application.state.bulletin = bulletin  # type: ignore[attr-defined]
    application.state.message_board = message_board  # type: ignore[attr-defined]
    application.state.direct_channel = direct_channel  # type: ignore[attr-defined]
    application.state.a2a_handler = a2a_handler  # type: ignore[attr-defined]
    application.state.a2a_federation = a2a_federation  # type: ignore[attr-defined]
    # Mints the lineage receipt every inbound A2A response carries (#2609).
    # Built eagerly only when A2A server mode is enabled or keys already exist;
    # otherwise deferred until an A2A route needs it so uninitialized workdirs
    # are not populated with key material on passive `gui serve` boots.
    a2a_enabled = os.environ.get("BERNSTEIN_A2A_SERVER_ENABLED", "").strip().lower() in ("1", "true", "yes")
    application.state.a2a_receipt_issuer = (  # type: ignore[attr-defined]
        build_receipt_issuer(sdd_dir) if (a2a_enabled or (sdd_dir / "a2a").is_dir()) else None
    )
    # Inbound A2A JSON-RPC auth (#2609): API key + OAuth2 client-credentials,
    # both declared in the agent card. Built from ``BERNSTEIN_A2A_*`` env at
    # app creation; the JSON-RPC surface is inert unless
    # ``BERNSTEIN_A2A_SERVER_ENABLED`` is set, so this stays dormant by default.
    from bernstein.core.protocols.a2a.server_auth import A2AServerAuth

    application.state.a2a_server_auth = A2AServerAuth.from_env()  # type: ignore[attr-defined]
    application.state.acp_handler = acp_handler  # type: ignore[attr-defined]
    application.state.node_registry = node_registry  # type: ignore[attr-defined]
    # MESH topology branch (#2558): only a MESH node carries a coordinator, so
    # ``POST /cluster/claims/gossip`` answers 409 everywhere else rather than
    # folding a peer's receipts into a journal nothing arbitrates through.
    # STAR keeps ``node_registry`` as its sole coordination surface, unchanged.
    from bernstein.core.protocols.cluster.mesh_coordinator import build_mesh_coordinator

    application.state.mesh_coordinator = build_mesh_coordinator(  # type: ignore[attr-defined]
        effective_cluster,
        sdd_dir=sdd_dir,
        chain=_audit_chain,
    )
    application.state.cluster_authenticator = cluster_authenticator  # type: ignore[attr-defined]
    application.state.sse_bus = sse_bus  # type: ignore[attr-defined]
    application.state.runtime_dir = jsonl_path.parent  # type: ignore[attr-defined]  # .sdd/runtime/
    application.state.sdd_dir = sdd_dir  # type: ignore[attr-defined]  # .sdd/
    application.state.workdir = workdir  # type: ignore[attr-defined]

    # Worker mailbox + audit chain (#2357). The mailbox journal shares the
    # audit chain's HMAC key domain so the delivered message log
    # cross-verifies against the chain. The key stays inside the server's
    # state dir (self-contained, cwd-independent) but outside the log
    # directory, mirroring the key/log separation the audit module
    # documents; an explicit BERNSTEIN_AUDIT_KEY_PATH override still wins
    # so operators can point every verifier at one key.
    from bernstein.core.communication.task_mailbox import TaskMailbox

    application.state.audit_chain = _audit_chain  # type: ignore[attr-defined]
    # Both halves of the claim ledger land on this chain (#3037). The claim
    # routes mirror every granted claim as ``task.claim_receipt``; the store
    # mirrors every transition that surrenders a held claim as the matching
    # ``task.release_receipt``. Attached here rather than behind
    # ``BERNSTEIN_AUDIT`` so a plain ``bernstein serve`` node records both --
    # an acquisition-only ledger replays as node A holding a task node B is
    # already running.
    store.attach_audit_chain(_audit_chain)
    from bernstein.core.administrative_runs import AdministrativeRuns

    application.state.administrative_runs = AdministrativeRuns(_audit_chain, store.get_task, store.list_tasks)
    store.administrative_runs = application.state.administrative_runs
    application.state.task_mailbox = TaskMailbox(  # type: ignore[attr-defined]
        jsonl_path.parent / "mailbox.jsonl",
        hmac_key=_chain_key,
        identity_dir=sdd_dir / "identity",
    )

    # Verifiable claim-receipt loop (#2555). The MCP claim path atomically
    # claims from a shared JSON backlog and signs the returned receipt with a
    # dedicated install identity alongside the mailbox identity. The backlog
    # path aligns with the ``bernstein backlog`` CLI default so both surfaces
    # claim from one file.
    application.state.claim_backlog_path = jsonl_path.parent / "task-backlog.json"  # type: ignore[attr-defined]
    application.state.claim_identity_dir = sdd_dir / "identity"  # type: ignore[attr-defined]

    # Real-time behavior anomaly monitor - checks file access and output-size on
    # every progress update and writes kill signals for compromised sessions.
    from bernstein.core.behavior_anomaly import RealtimeBehaviorMonitor

    application.state.realtime_behavior_monitor = RealtimeBehaviorMonitor(workdir)  # type: ignore[attr-defined]
    application.state.seed_config = None  # type: ignore[attr-defined]
    application.state.tenant_registry = None  # type: ignore[attr-defined]

    # Multi-tenant task isolation manager
    from bernstein.core.tenant_isolation import TenantIsolationManager

    tenant_isolation_mgr = TenantIsolationManager(sdd_dir)
    tenant_isolation_mgr.load_state()
    application.state.tenant_isolation_manager = tenant_isolation_mgr  # type: ignore[attr-defined]
    application.state.reload_seed_config = _reload_seed_config  # type: ignore[attr-defined]
    application.state.draining = False  # type: ignore[attr-defined]
    application.state.readonly = readonly  # type: ignore[attr-defined]

    # Config drift watcher - snapshot current config file checksums
    from bernstein.core.config_watcher import ConfigWatcher

    application.state.config_watcher = ConfigWatcher.snapshot(workdir)  # type: ignore[attr-defined]
    application.state.auth_service = auth_service  # type: ignore[attr-defined]
    application.state.legacy_auth_token = legacy_auth_token  # type: ignore[attr-defined]
    application.state.slack_signing_secret = (  # type: ignore[attr-defined]
        slack_signing_secret or os.environ.get("SLACK_SIGNING_SECRET") or ""
    )

    # Plan mode: initialize PlanStore when enabled
    if plan_mode:
        from bernstein.core.plan_approval import PlanStore

        application.state.plan_store = PlanStore(jsonl_path.parent.parent)  # type: ignore[attr-defined]
    else:
        application.state.plan_store = None  # type: ignore[attr-defined]

    # Root redirect -> /status
    @application.get("/")
    def root() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"name": "Bernstein Task Server", "status": "running", "docs": "/docs"}

    # WEB-011: Paginated task search - must precede tasks_router so /tasks/search
    # is matched before /tasks/{task_id}.
    from bernstein.core.routes.a2a_jsonrpc import router as a2a_jsonrpc_router
    from bernstein.core.routes.acp import router as acp_router
    from bernstein.core.routes.agent_comparison import router as agent_comparison_router
    from bernstein.core.routes.api_v1 import build_router as build_api_v1_router
    from bernstein.core.routes.approvals import router as approvals_router
    from bernstein.core.routes.artifacts import router as artifacts_router
    from bernstein.core.routes.audit_log import router as audit_log_router
    from bernstein.core.routes.batch_ops import router as batch_ops_router
    from bernstein.core.routes.custom_metrics import router as custom_metrics_router
    from bernstein.core.routes.drain import router as drain_router
    from bernstein.core.routes.export import router as export_router
    from bernstein.core.routes.file_health import router as file_health_router
    from bernstein.core.routes.fleet import router as fleet_router
    from bernstein.core.routes.gateway import router as gateway_router
    from bernstein.core.routes.governance import router as governance_router
    from bernstein.core.routes.graduation import router as graduation_router
    from bernstein.core.routes.grafana import router as grafana_router
    from bernstein.core.routes.graphql_api import router as graphql_router
    from bernstein.core.routes.handoff import router as handoff_router
    from bernstein.core.routes.health import router as health_deps_router
    from bernstein.core.routes.hooks import router as hooks_router
    from bernstein.core.routes.identities import router as identities_router
    from bernstein.core.routes.mcp_bot_tools import router as mcp_bot_tools_router
    from bernstein.core.routes.missions import router as missions_router
    from bernstein.core.routes.orchestrator_holds import router as orchestrator_holds_router
    from bernstein.core.routes.paginated_tasks import router as paginated_tasks_router
    from bernstein.core.routes.plans import router as plans_router
    from bernstein.core.routes.predictive import router as predictive_router
    from bernstein.core.routes.provider_latency import router as provider_latency_router
    from bernstein.core.routes.review_board import router as review_board_router
    from bernstein.core.routes.sbom import router as sbom_router
    from bernstein.core.routes.scim import router as scim_router
    from bernstein.core.routes.session_peek import router as session_peek_router
    from bernstein.core.routes.sla import router as sla_router
    from bernstein.core.routes.slo import router as slo_router
    from bernstein.core.routes.task_detail import router as task_detail_router
    from bernstein.core.routes.task_trace import router as task_trace_router
    from bernstein.core.routes.team import router as team_router
    from bernstein.core.routes.websocket import router as ws_router
    from bernstein.core.routes.well_known import router as well_known_router

    # Full roster of application routers.
    #
    # AUDIT-126 - the /api/v1 mount used to receive only a hand-picked subset
    # (tasks, status, costs, export, grafana, health, batch_ops, etc.), so
    # newer routes silently lacked a versioned counterpart. Collecting every
    # router here and iterating once guarantees that adding a new router
    # mounts it under both the legacy root path and /api/v1 in lockstep.
    #
    # Order matters: paginated_tasks_router must precede tasks_router so that
    # /tasks/search is matched before the /tasks/{task_id} catch-all.
    all_routers = [
        paginated_tasks_router,
        agents_router,
        auth_router,
        tasks_router,
        status_router,
        workspace_router,
        webhooks_router,
        telemetry_webhooks_router,
        tracker_webhooks_router,
        discord_router,
        slack_router,
        costs_router,
        dashboard_router,
        team_dashboard_router,
        graph_router,
        observability_router,
        quality_router,
        file_health_router,
        fleet_router,
        drain_router,
        claim_admission_router,
        identities_router,
        acp_router,
        approvals_router,
        plans_router,
        gateway_router,
        slo_router,
        sla_router,
        custom_metrics_router,
        sbom_router,
        scim_router,
        hooks_router,
        ws_router,
        export_router,
        grafana_router,
        task_detail_router,
        task_trace_router,
        health_deps_router,
        batch_ops_router,
        agent_comparison_router,
        audit_log_router,
        graphql_router,
        graduation_router,
        governance_router,
        handoff_router,
        team_router,
        provider_latency_router,
        predictive_router,
        well_known_router,
        mcp_bot_tools_router,
        session_peek_router,
        orchestrator_holds_router,
        review_board_router,
        artifacts_router,
        missions_router,
        a2a_jsonrpc_router,
    ]

    # Fresh per-app router: including route groups mutates the target router,
    # so reusing the module-level instance would grow it by a full copy of
    # the v1 route set on every create_app call (unbounded route/memory
    # growth in app-per-test suites, ending in RecursionError at startup).
    api_v1_router = build_api_v1_router()

    for r in all_routers:
        application.include_router(r)
        # WEB-007 / AUDIT-126: expose the same router under /api/v1/* so the
        # versioned surface stays in parity with the legacy root paths.
        api_v1_router.include_router(r)

    # Gateway metrics - active only when a gateway session is running.
    application.state.mcp_gateway = None  # type: ignore[attr-defined]

    application.include_router(api_v1_router)

    # Alias so callers that expect the versioned path can fetch the OpenAPI
    # schema too.  FastAPI auto-mounts /openapi.json on the root app; the
    # versioned surface previously 404'd because the schema route lives
    # outside ``api_v1_router``.  We redirect rather than duplicate the
    # schema route so the SPA's swagger-ui pickup keeps the single source
    # of truth.
    from starlette.responses import RedirectResponse

    @application.get("/api/v1/openapi.json", include_in_schema=False)
    async def _openapi_v1_alias() -> RedirectResponse:
        return RedirectResponse(url="/openapi.json", status_code=307)

    # Web GUI auto-mount (best-effort): if the SPA build is present in the
    # wheel, expose it at /ui/* and add /api/v1/gui-meta. Failure is silent -
    # source-checkout installs without `cd web && npm run build` simply do
    # not get the GUI mounted, and `bernstein gui serve` is the explicit
    # entry point in that case.
    with contextlib.suppress(Exception):
        from bernstein.gui import mount as _gui_mount

        _gui_mount(application)

    return application


# Default app instance for `uvicorn bernstein.core.server:app`
# Auth token and cluster config are read from environment at import time.
_default_cluster_enabled = cluster_enabled_in_env(os.environ)


def _env_int(name: str, default: int) -> int:
    """Read an int env var, returning default on missing/invalid."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


_default_cluster_config = (
    ClusterConfig(
        enabled=_default_cluster_enabled,
        auth_token=os.environ.get("BERNSTEIN_CLUSTER_AUTH_SECRET") or os.environ.get("BERNSTEIN_AUTH_TOKEN"),
        bind_host=os.environ.get("BERNSTEIN_BIND_HOST", "127.0.0.1"),
        node_heartbeat_interval_s=_env_int("BERNSTEIN_CLUSTER_HEARTBEAT_INTERVAL_S", 15),
        node_timeout_s=_env_int("BERNSTEIN_CLUSTER_NODE_TIMEOUT_S", 60),
    )
    if _default_cluster_enabled
    else None
)


def get_app() -> FastAPI:
    """Get or create the default FastAPI app (lazy singleton)."""
    from dataclasses import replace

    from bernstein.core.config.seed_parser import SeedError, _load_seed_mapping, _parse_cluster
    from bernstein.core.seed import resolve_seed_path

    cluster_config = _default_cluster_config
    seed_path = resolve_seed_path(Path.cwd())
    if seed_path.exists():
        # The server child receives the selected seed path, not a serialized
        # ClusterConfig. Load startup-only partition settings before serving
        # requests; reloading metadata later must not replace a live ring.
        try:
            # Full metadata loads retain layer validation. Here only effective
            # registry settings are validated, below, outside this read-error path.
            seed_data = _load_seed_mapping(seed_path, validate_layers=False)
        except SeedError:
            # Metadata loading already handles unreadable or malformed seeds.
            # Shard opt-in must not turn those errors into a new boot failure.
            seed_data = {}
        raw_cluster = seed_data.get("cluster")
        registry_fields = ("shards", "shard_vnodes", "min_disk_free_mb", "max_mem_used_pct", "max_mesh_rtt_ms")
        registry_settings = (
            {key: raw_cluster[key] for key in registry_fields if key in raw_cluster}
            if isinstance(raw_cluster, dict)
            else {}
        )
        seed_cluster = _parse_cluster(registry_settings) if registry_settings else None
        if seed_cluster is not None:
            cluster_config = replace(
                cluster_config or ClusterConfig(),
                shards=seed_cluster.shards,
                shard_vnodes=seed_cluster.shard_vnodes,
                min_disk_free_mb=seed_cluster.min_disk_free_mb,
                max_mem_used_pct=seed_cluster.max_mem_used_pct,
                max_mesh_rtt_ms=seed_cluster.max_mesh_rtt_ms,
            )
    return create_app(
        auth_token=os.environ.get("BERNSTEIN_AUTH_TOKEN"),
        cluster_config=cluster_config,
        readonly=os.environ.get("BERNSTEIN_READONLY", "").lower() in ("1", "true", "yes"),
        readonly_writer_token=os.environ.get("BERNSTEIN_READONLY_WRITER_TOKEN") or None,
        slack_signing_secret=os.environ.get("SLACK_SIGNING_SECRET"),
    )


# Lazy app instance for uvicorn (bernstein.core.server:app).
# Uses __getattr__ to avoid circular import at module load time.
_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """Lazy module-level attribute for ``app``."""
    global _app
    if name == "app":
        if _app is None:
            _app = get_app()
        return _app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---------------------------------------------------------------------------
# Task notification protocol for agent status reports (T574)
# ---------------------------------------------------------------------------


@dataclass
class AgentStatusNotification:
    """Notification for agent status reports."""

    agent_id: str
    session_id: str
    role: str
    status: str  # "starting", "working", "completed", "failed", "stalled"
    task_id: str | None = None
    progress: float = 0.0  # 0.0 to 1.0
    message: str = ""
    timestamp: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)


class TaskNotificationManager:
    """Manages task notifications for agent status reports."""

    def __init__(self):
        self.notifications: list[AgentStatusNotification] = []
        # 1. Add generic type to the list
        self._subscribers: list[asyncio.Queue[AgentStatusNotification]] = []
        self._lock = asyncio.Lock()
        self._max_notifications = 1000  # Keep last 1000 notifications

    async def notify_agent_status(self, notification: AgentStatusNotification) -> None:
        """Notify agent status to all subscribers."""
        async with self._lock:
            # Add notification
            self.notifications.append(notification)

            # Keep only recent notifications
            if len(self.notifications) > self._max_notifications:
                self.notifications = self.notifications[-self._max_notifications :]

            # Notify subscribers
            for queue in self._subscribers:
                try:
                    await queue.put(notification)
                except Exception as e:
                    logger.warning("Failed to notify subscriber: %s", e)

    # 2. Add generic type to return value
    async def subscribe(self) -> asyncio.Queue[AgentStatusNotification]:
        """Subscribe to agent status notifications."""
        # 3. Add type annotation to the variable
        queue: asyncio.Queue[AgentStatusNotification] = asyncio.Queue()
        async with self._lock:
            self._subscribers.append(queue)
        return queue

    # 4. Add generic type to parameter
    async def unsubscribe(self, queue: asyncio.Queue[AgentStatusNotification]) -> None:
        """Unsubscribe from agent status notifications."""
        async with self._lock:
            if queue in self._subscribers:
                self._subscribers.remove(queue)

    def get_recent_notifications(self, limit: int = 100) -> list[AgentStatusNotification]:
        """Get recent agent status notifications."""
        return self.notifications[-limit:]


# Global task notification manager
_task_notification_manager = TaskNotificationManager()


async def notify_agent_status(
    agent_id: str,
    session_id: str,
    role: str,
    status: str,
    task_id: str | None = None,
    progress: float = 0.0,
    message: str = "",
    metadata: dict[str, Any] | None = None,
) -> None:
    """Send agent status notification (T574)."""
    notification = AgentStatusNotification(
        agent_id=agent_id,
        session_id=session_id,
        role=role,
        status=status,
        task_id=task_id,
        progress=progress,
        message=message,
        metadata=metadata or {},
    )

    await _task_notification_manager.notify_agent_status(notification)

    logger.info(
        "Agent status notification: %s (%s) - %s (task: %s, progress: %.0f%%)",
        agent_id,
        role,
        status,
        task_id,
        progress * 100,
    )
