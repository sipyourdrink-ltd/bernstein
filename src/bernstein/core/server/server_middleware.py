"""HTTP middleware and WebSocket admission for the Bernstein task server.

Bearer auth, read-only mode, crash guard, and IP allowlist middleware.
The parent ``server`` module re-exports every name for backward compatibility.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import os
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import Request
    from starlette.responses import Response as StarletteResponse
    from starlette.types import ASGIApp, Message, Receive, Scope, Send


_WEBSOCKET_ADMISSION_PROBE_KEY = "_bernstein.websocket_admission_probe"


class _WebSocketAdmissionProbe:
    """In-process marker that cannot be supplied through client input."""

    def __init__(self) -> None:
        self.reached = False


class WebSocketAdmissionMiddleware:
    """Admit WebSockets only after a GET probe passes the installed HTTP stack.

    The innermost admission endpoint terminates probes before routing. Shared
    scope state carries gate-provided identity into the WebSocket route.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return

        scope.setdefault("state", {})
        probe = _WebSocketAdmissionProbe()
        probe_scope = dict(scope)
        probe_scope.update(
            type="http",
            method="GET",
            scheme={"ws": "http", "wss": "https"}.get(scope.get("scheme", "ws"), scope.get("scheme", "http")),
        )
        probe_scope.setdefault("http_version", "1.1")
        probe_scope.pop("subprotocols", None)
        probe_scope[_WEBSOCKET_ADMISSION_PROBE_KEY] = probe

        finished = asyncio.Event()
        request_sent = False
        status: int | None = None
        headers: list[tuple[bytes, bytes]] = []
        body = bytearray()

        async def probe_receive() -> Message:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await finished.wait()
            return {"type": "http.disconnect"}

        async def probe_send(message: Message) -> None:
            nonlocal status, headers
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = message.get("headers", [])
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        try:
            await self.app(probe_scope, probe_receive, probe_send)
        finally:
            finished.set()

        if probe.reached and status == 204:
            await self.app(scope, receive, send)
        elif "websocket.http.response" in (scope.get("extensions") or {}):
            await send(
                {
                    "type": "websocket.http.response.start",
                    "status": status if status is not None else 403,
                    "headers": headers,
                }
            )
            await send({"type": "websocket.http.response.body", "body": bytes(body)})
        else:
            await send({"type": "websocket.close", "code": 1008})


class WebSocketAdmissionEndpoint:
    """Finish marked HTTP probes after every gate, without invoking routes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        probe = scope.get(_WEBSOCKET_ADMISSION_PROBE_KEY)
        if scope["type"] == "http" and isinstance(probe, _WebSocketAdmissionProbe):
            probe.reached = True
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})
        else:
            await self.app(scope, receive, send)


def _extract_host_without_port(raw_host: str) -> str:
    """Return the normalized hostname/IP literal from an HTTP Host header."""
    value = raw_host.strip().lower()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return ""
        rest = value[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        return value[1:end]
    if value.count(":") == 1:
        host_part, port_part = value.split(":", 1)
        return host_part if port_part.isdigit() else ""
    if ":" in value:
        return value
    return value


def _is_allowed_loopback_host_header(raw_host: str, extra_hosts: frozenset[str]) -> bool:
    """Return True when *raw_host* targets loopback or an explicitly allowed host."""
    hostname = _extract_host_without_port(raw_host)
    if not hostname:
        return False
    if hostname in ("localhost", "localhost.localdomain") or hostname in extra_hosts:
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


class LoopbackHostMiddleware:
    """Reject non-loopback HTTP Host headers on loopback binds (DNS-rebinding guard)."""

    def __init__(self, app: ASGIApp, allowed_hosts: tuple[str, ...] = ()) -> None:
        self.app = app
        env_hosts = os.environ.get("BERNSTEIN_ALLOWED_HOSTS", "")
        configured = {item.strip().lower() for item in (*allowed_hosts, *env_hosts.split(",")) if item and item.strip()}
        self._allowed_hosts = frozenset(configured)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        host_headers = [value.decode("latin-1") for name, value in scope.get("headers", ()) if name.lower() == b"host"]
        if len(host_headers) == 1 and _is_allowed_loopback_host_header(host_headers[0], self._allowed_hosts):
            await self.app(scope, receive, send)
            return

        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        response = JSONResponse(
            status_code=403,
            content={
                "detail": (
                    "Invalid Host header for loopback bind; set BERNSTEIN_ALLOWED_HOSTS "
                    "to allow additional hostnames (comma-separated)."
                )
            },
        )
        await response(scope, receive, send)


# ---------------------------------------------------------------------------
# Auth middleware - bearer token validation
# ---------------------------------------------------------------------------

# Paths that are always accessible without auth (health checks, agent card,
# API docs, and auth/discovery endpoints).  Keep this list minimal - anything
# that mutates state or exposes operational data must go through bearer auth
# (or HMAC alternative auth, for webhook-style endpoints whose handlers
# verify their own shared secret).
_PUBLIC_PATHS = frozenset(
    {
        "/health",
        "/health/ready",
        "/health/live",
        "/health/deps",
        "/ready",
        "/alive",
        "/.well-known/agent.json",
        "/.well-known/agent-card.json",
        "/.well-known/agent.json/keys",
        "/.well-known/http-message-signatures-directory",
        "/.well-known/acp.json",
        "/.well-known/mcp-tools",
        "/acp/v0/agents",
        # A2A JSON-RPC surface - handlers enforce their own card-declared auth
        # (#2609). Disabled by default (handler returns 404 when off).
        "/a2a/v1",
        "/a2a/v1/oauth/token",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/openapi.yaml",
        # Static operator GUI shell + PWA assets. The SPA bundle carries no
        # run data and authenticates its own API calls with a Bearer token,
        # so serving the shell anonymously does not expose state. Kept in
        # sync with ``AUTH_PUBLIC_PATHS`` in
        # ``bernstein.core.security.auth_middleware`` (the middleware
        # ``create_app`` actually installs); mirrored here so the re-exported
        # ``BearerAuthMiddleware`` does not dead-end /ui on a bare 401.
        "/ui",
        "/favicon.ico",
        "/manifest.webmanifest",
        "/sw.js",
        "/offline.html",
    }
)

# Public path prefixes: static GUI shell assets under ``/ui/`` (hashed
# bundles, PWA icons, service worker, offline page). Matches ``/ui/...`` but
# not the bare ``/ui`` (an exact ``_PUBLIC_PATHS`` entry) nor siblings like
# ``/uitasks``.
_PUBLIC_PATH_PREFIXES = ("/ui/",)

# HMAC-authenticated paths: handler verifies a shared-secret HMAC and rejects
# unsigned requests with 401.  Listed here so the bearer middleware does not
# reject them before the handler runs.
_HMAC_AUTH_PATHS = frozenset(
    {
        "/webhook",
        "/webhooks/github",
        "/webhooks/gitlab",
        "/webhooks/slack/commands",
        "/webhooks/slack/events",
    }
)

# Path prefixes whose handler verifies an HMAC signature (e.g.
# ``/hooks/{session_id}``).
_HMAC_AUTH_PATH_PREFIXES = ("/hooks/",)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Validate Bearer token on all requests when auth is configured.

    When ``auth_token`` is set, every request must include a matching
    ``Authorization: Bearer <token>`` header. Health and discovery
    endpoints are exempt.
    """

    def __init__(self, app: Any, auth_token: str | None = None) -> None:
        super().__init__(app)
        self._token = auth_token

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Any],
    ) -> StarletteResponse:
        if self._token is None:
            response: StarletteResponse = await call_next(request)
            return response

        path = request.url.path
        if (
            path in _PUBLIC_PATHS
            or path in _HMAC_AUTH_PATHS
            or path.startswith(_HMAC_AUTH_PATH_PREFIXES)
            or path.startswith(_PUBLIC_PATH_PREFIXES)
        ):
            response = await call_next(request)
            return response

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid Authorization header"},
            )
        token = auth_header[7:]  # Strip "Bearer "
        if not hmac.compare_digest(token, self._token):
            return JSONResponse(
                status_code=403,
                content={"detail": "Invalid auth token"},
            )
        response = await call_next(request)
        return response


# Write methods that mutate state
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class ReadOnlyMiddleware(BaseHTTPMiddleware):
    """Block all write operations when the server is in read-only mode.

    Useful for public demo deployments where the dashboard should be
    visible but task mutation must be disabled entirely.  All GET/HEAD/OPTIONS
    requests pass through; any write method returns 405.

    A deployment that runs its own orchestrator against the read-only server
    (the live public demo) sets ``writer_token``: a write that carries exactly
    that bearer token passes, every other write is still refused. Without the
    token nothing changes.
    """

    def __init__(self, app: Any, writer_token: str | None = None) -> None:
        super().__init__(app)
        self._writer_token = writer_token or ""

    def _is_internal_writer(self, request: Request) -> bool:
        if not self._writer_token:
            return False
        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return False
        return hmac.compare_digest(auth_header[7:].encode(), self._writer_token.encode())

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Any],
    ) -> StarletteResponse:
        if request.method in _WRITE_METHODS and not self._is_internal_writer(request):
            return JSONResponse(
                status_code=405,
                content={"detail": "Server is in read-only mode"},
                headers={"Allow": "GET, HEAD, OPTIONS"},
            )
        response: StarletteResponse = await call_next(request)
        return response


def _is_sse_request(request: Request) -> bool:
    """Return True when the request is a Server-Sent Events stream.

    Detection checks both the ``Accept`` header and the request path so
    that SSE endpoints remain detectable even when a client omits the
    content-negotiation header.
    """
    accept = request.headers.get("accept", "")
    if "text/event-stream" in accept.lower():
        return True
    path = request.url.path
    # The SSE routes are served both at the root and under the /api/v1
    # version prefix. Strip the prefix so the versioned aliases
    # (/api/v1/events, /api/v1/events/cost) are detected the same as
    # their unprefixed forms - otherwise the crash guard wraps their
    # never-ending stream and turns a transport-level disconnect into a
    # spurious 500. A non-SSE route that merely ends in "/events" (e.g.
    # /webhooks/slack/events) still returns False.
    if path.startswith("/api/v1/"):
        path = path[len("/api/v1") :]
    return path == "/events" or path.startswith("/events/")


class CrashGuardMiddleware(BaseHTTPMiddleware):
    """Catch unhandled exceptions so they return 500 instead of crashing uvicorn.

    Without this, a single bad request (e.g. OOM in a route handler,
    unexpected None, missing key) can kill the entire server process.

    Server-Sent Events (SSE) streams are intentionally excluded: wrapping
    a streaming response in JSON 500 produces unparseable output for SSE
    clients that expect ``event:``/``data:`` lines.  For SSE the exception
    is re-raised so Uvicorn closes the connection cleanly.

    In production the traceback is redacted to a one-line summary plus a
    SHA256 digest of the full traceback.  Setting ``BERNSTEIN_DEBUG=1``
    emits the full traceback via ``logger.exception`` for triage.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Any],
    ) -> StarletteResponse:
        # Do not wrap streaming responses - re-raising lets Uvicorn close
        # the SSE connection without corrupting the wire format.
        if _is_sse_request(request):
            return await call_next(request)
        try:
            return await call_next(request)
        except Exception as exc:
            import hashlib
            import logging as _logging
            import os
            import traceback

            logger = _logging.getLogger(__name__)
            user_agent = request.headers.get("user-agent", "-")
            client_ip = request.client.host if request.client else "-"
            debug_enabled = bool(os.environ.get("BERNSTEIN_DEBUG"))
            if debug_enabled:
                logger.exception(
                    "Unhandled exception in %s %s (client=%s ua=%s)",
                    request.method,
                    request.url.path,
                    client_ip,
                    user_agent,
                )
            else:
                tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                tb_hash = hashlib.sha256(tb_text.encode("utf-8", errors="replace")).hexdigest()[:16]
                logger.error(
                    "Unhandled exception in %s %s: %s: %s (client=%s ua=%s tb_sha256=%s)",
                    request.method,
                    request.url.path,
                    type(exc).__name__,
                    str(exc).splitlines()[0] if str(exc) else "",
                    client_ip,
                    user_agent,
                    tb_hash,
                )
                # Stash full traceback in a debug-only sink so operators
                # with shell access can still correlate by hash.
                logger.debug("Full traceback for %s: %s", tb_hash, tb_text)
            return JSONResponse(
                status_code=500,
                content={"detail": "Internal server error (crash guard caught)"},
            )


class IPAllowlistMiddleware(BaseHTTPMiddleware):
    """Restrict task server access to allowed IP ranges.

    When ``allowed_ips`` is set, all requests must originate from
    an allowed IP range (CIDR notation). Localhost (127.0.0.1) is
    always allowed. Health and discovery endpoints are exempt.

    Args:
        app: FastAPI application.
        allowed_ips: List of allowed IP ranges in CIDR notation (e.g., ["10.0.0.0/8"]).
    """

    def __init__(self, app: Any, allowed_ips: list[str] | None = None) -> None:
        super().__init__(app)
        self._allowed_ips = allowed_ips
        self._allowed_networks: list[Any] = []
        if allowed_ips:
            import ipaddress
            from contextlib import suppress

            for ip_range in allowed_ips:
                with suppress(ValueError):
                    self._allowed_networks.append(ipaddress.ip_network(ip_range, strict=False))

    def _get_networks(self, request: Request) -> list[Any]:
        """Resolve allowed networks from constructor or seed_config."""
        if self._allowed_networks:
            return self._allowed_networks
        seed_config = getattr(request.app.state, "seed_config", None)
        network_cfg = getattr(seed_config, "network", None)
        allowed_ips = getattr(network_cfg, "allowed_ips", None)
        if not allowed_ips:
            return []
        import ipaddress
        from contextlib import suppress

        nets: list[Any] = []
        for ip_range in allowed_ips:
            with suppress(ValueError):
                nets.append(ipaddress.ip_network(ip_range, strict=False))
        return nets

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Any],
    ) -> StarletteResponse:
        networks = self._get_networks(request)
        if not networks:
            response: StarletteResponse = await call_next(request)
            return response

        path = request.url.path
        client_ip = request.client.host if request.client else "unknown"

        if client_ip in ("127.0.0.1", "::1", "localhost"):
            response = await call_next(request)
            return response

        if path in _PUBLIC_PATHS:
            response = await call_next(request)
            return response

        with suppress(ValueError):
            import ipaddress

            client_addr = ipaddress.ip_address(client_ip)
            if any(client_addr in network for network in networks):
                response = await call_next(request)
                return response

        return JSONResponse(
            status_code=403,
            content={"detail": f"IP {client_ip} not in allowed list"},
        )
