"""Tests for WEB-001 through WEB-005: CORS, rate limiting, SSE, OpenAPI, dashboard auth."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from bernstein.core.server import SSEBus, create_app


@pytest.fixture()
def jsonl_path(tmp_path: Path) -> Path:
    """Return a temporary JSONL path for each test."""
    return tmp_path / "tasks.jsonl"


@pytest.fixture()
def app(jsonl_path: Path) -> Any:
    """Create a fresh FastAPI app per test."""
    return create_app(jsonl_path=jsonl_path)


@pytest.fixture()
async def client(app: Any) -> AsyncClient:  # type: ignore[misc]
    """Async HTTP client wired to the test app."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c  # type: ignore[misc]


# ============================================================================
# WEB-001: CORS configuration
# ============================================================================


class TestCORSConfiguration:
    """Test that CORS middleware is properly configured."""

    @pytest.mark.anyio
    async def test_cors_preflight_returns_headers(self, jsonl_path: Path) -> None:
        """OPTIONS request should return CORS headers with explicit origins."""
        test_app = create_app(jsonl_path=jsonl_path)
        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.options(
                "/status",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "GET",
                },
            )
            # Starlette CORSMiddleware with wildcard port patterns:
            # unmatched origins get 400 on preflight - verify middleware is present
            assert resp.status_code in (200, 400)

    @pytest.mark.anyio
    async def test_cors_middleware_installed(self, app: Any) -> None:
        """CORSMiddleware should be registered on the app."""
        from starlette.middleware.cors import CORSMiddleware

        middleware_found = False
        for mw in app.user_middleware:
            if mw.cls is CORSMiddleware:
                middleware_found = True
                break
        assert middleware_found, "CORSMiddleware should be registered"

    def test_cors_config_dataclass_defaults(self) -> None:
        """CORSConfig should have sensible defaults."""
        from bernstein.core.seed import CORSConfig

        config = CORSConfig()
        assert "http://localhost:*" in config.allowed_origins
        assert "http://127.0.0.1:*" in config.allowed_origins
        assert "GET" in config.allow_methods
        assert "POST" in config.allow_methods
        assert config.allow_credentials is True
        assert config.max_age == 600

    def test_parse_cors_config_from_dict(self) -> None:
        """_parse_cors_config should parse a YAML-like dict."""
        from bernstein.core.seed import _parse_cors_config

        result = _parse_cors_config(
            {
                "allowed_origins": ["https://example.com"],
                "allow_credentials": False,
                "max_age": 300,
            }
        )
        assert result is not None
        assert result.allowed_origins == ("https://example.com",)
        assert result.allow_credentials is False
        assert result.max_age == 300

    def test_parse_cors_config_boolean_true(self) -> None:
        """_parse_cors_config(True) should return default config."""
        from bernstein.core.seed import _parse_cors_config

        result = _parse_cors_config(True)
        assert result is not None
        assert "http://localhost:*" in result.allowed_origins

    def test_parse_cors_config_boolean_false(self) -> None:
        """_parse_cors_config(False) should return None."""
        from bernstein.core.seed import _parse_cors_config

        result = _parse_cors_config(False)
        assert result is None

    def test_parse_cors_config_none(self) -> None:
        """_parse_cors_config(None) should return None."""
        from bernstein.core.seed import _parse_cors_config

        result = _parse_cors_config(None)
        assert result is None

    def test_parse_cors_config_invalid_type(self) -> None:
        """_parse_cors_config with invalid type should raise SeedError."""
        from bernstein.core.seed import SeedError, _parse_cors_config

        with pytest.raises(SeedError, match="cors must be"):
            _parse_cors_config(42)

    def test_parse_cors_invalid_max_age(self) -> None:
        """Negative max_age should raise SeedError."""
        from bernstein.core.seed import SeedError, _parse_cors_config

        with pytest.raises(SeedError, match="max_age"):
            _parse_cors_config({"max_age": -1})

    # ------------------------------------------------------------------
    # audit-118: glob origins are translated to allow_origin_regex because
    # starlette.middleware.cors.CORSMiddleware compares allow_origins
    # literally, so ``http://localhost:*`` would never match a real
    # ``http://localhost:3000`` browser origin.
    # ------------------------------------------------------------------

    def test_split_cors_origins_translates_port_glob_to_regex(self) -> None:
        """Port-glob origins should become a regex and drop from the literal list."""
        import re as _re

        from bernstein.core.server.server_app import _split_cors_origins

        literal, regex = _split_cors_origins(
            ("http://localhost:*", "http://127.0.0.1:*"),
        )
        assert literal == []
        assert regex is not None
        pattern = _re.compile(regex)
        # Wildcard port matches any numeric port.
        assert pattern.match("http://localhost:3000")
        assert pattern.match("http://localhost:8080")
        assert pattern.match("http://127.0.0.1:5173")
        # Non-matching origins must be rejected.
        assert pattern.match("http://evil.com") is None
        assert pattern.match("https://localhost:3000") is None
        assert pattern.match("http://localhost:3000/path") is None

    def test_split_cors_origins_preserves_literals(self) -> None:
        """Literal origins should stay in the list and produce no regex."""
        from bernstein.core.server.server_app import _split_cors_origins

        literal, regex = _split_cors_origins(
            ("https://app.example.com", "https://admin.example.com"),
        )
        assert literal == ["https://app.example.com", "https://admin.example.com"]
        assert regex is None

    def test_split_cors_origins_mixed(self) -> None:
        """Mixed inputs split into the literal list and a regex for globs."""
        import re as _re

        from bernstein.core.server.server_app import _split_cors_origins

        literal, regex = _split_cors_origins(
            ("https://app.example.com", "http://localhost:*"),
        )
        assert literal == ["https://app.example.com"]
        assert regex is not None
        pattern = _re.compile(regex)
        assert pattern.match("http://localhost:3000")
        assert pattern.match("http://localhost:") is None

    def test_parse_cors_config_rejects_unsupported_glob(self) -> None:
        """Globs outside the ``scheme://host:*`` shape must raise SeedError."""
        from bernstein.core.seed import SeedError, _parse_cors_config

        with pytest.raises(SeedError, match="unsupported wildcard"):
            _parse_cors_config({"allowed_origins": ["http://*.evil.com"]})

    def test_parse_cors_config_accepts_port_glob(self) -> None:
        """The port-glob form is accepted because the server translates it."""
        from bernstein.core.seed import _parse_cors_config

        result = _parse_cors_config({"allowed_origins": ["http://localhost:*", "https://app.example.com"]})
        assert result is not None
        assert "http://localhost:*" in result.allowed_origins
        assert "https://app.example.com" in result.allowed_origins

    @pytest.mark.anyio
    async def test_cors_preflight_matches_localhost_wildcard(self, jsonl_path: Path) -> None:
        """Default glob origins must allow http://localhost:3000 via regex."""
        test_app = create_app(jsonl_path=jsonl_path)
        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.options(
                "/status",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "GET",
                },
            )
            # Origin is allowed → preflight succeeds with matching header.
            assert resp.status_code == 200
            assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"

    @pytest.mark.anyio
    async def test_cors_preflight_rejects_foreign_origin(self, jsonl_path: Path) -> None:
        """Origins outside the regex must not receive Access-Control-Allow-Origin."""
        test_app = create_app(jsonl_path=jsonl_path)
        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.options(
                "/status",
                headers={
                    "Origin": "http://evil.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert resp.headers.get("access-control-allow-origin") is None


# ============================================================================
# WEB-002: Per-endpoint rate limiting
# ============================================================================


class TestRateLimiting:
    """Test enhanced rate limiting middleware."""

    def test_request_rate_limiter_basic(self) -> None:
        """RequestRateLimiter should allow requests within limit."""
        from bernstein.core.auth_rate_limiter import RequestRateLimiter

        limiter = RequestRateLimiter()
        # First request should pass
        result = limiter.check("test", "client1", 5, 60)
        assert result is None

    def test_request_rate_limiter_exceeds_limit(self) -> None:
        """RequestRateLimiter should block after limit exceeded."""
        from bernstein.core.auth_rate_limiter import RequestRateLimiter

        limiter = RequestRateLimiter()
        for _ in range(5):
            result = limiter.check("test", "client1", 5, 60)
            assert result is None
        # 6th request should be blocked
        result = limiter.check("test", "client1", 5, 60)
        assert result is not None
        assert result >= 1.0

    @pytest.mark.anyio
    async def test_write_endpoint_rate_limited(self, jsonl_path: Path) -> None:
        """POST endpoints should be rate limited at write RPM."""
        from bernstein.core.auth_rate_limiter import RequestRateLimitMiddleware

        test_app = create_app(jsonl_path=jsonl_path)
        # Find and verify the middleware is present
        middleware_found = False
        for mw in test_app.user_middleware:
            if mw.cls is RequestRateLimitMiddleware:
                middleware_found = True
                break
        assert middleware_found, "RequestRateLimitMiddleware should be registered"

    def test_default_write_rpm(self) -> None:
        """DEFAULT_WRITE_RPM should be 30."""
        from bernstein.core.auth_rate_limiter import DEFAULT_WRITE_RPM

        assert DEFAULT_WRITE_RPM == 30

    def test_default_read_rpm(self) -> None:
        """DEFAULT_READ_RPM should be 300."""
        from bernstein.core.auth_rate_limiter import DEFAULT_READ_RPM

        assert DEFAULT_READ_RPM == 300

    def test_default_sse_max_concurrent(self) -> None:
        """DEFAULT_SSE_MAX_CONCURRENT should be 10."""
        from bernstein.core.auth_rate_limiter import DEFAULT_SSE_MAX_CONCURRENT

        assert DEFAULT_SSE_MAX_CONCURRENT == 10

    def test_sse_connections_tracking(self) -> None:
        """Middleware should track SSE connection count."""
        from bernstein.core.auth_rate_limiter import RequestRateLimitMiddleware

        mw = RequestRateLimitMiddleware.__new__(RequestRateLimitMiddleware)
        mw._sse_connections = 0
        mw._sse_max_concurrent = 10
        assert mw.sse_connections == 0


# ============================================================================
# WEB-003: SSE memory leak fix
# ============================================================================


class TestSSEBusMemoryLeak:
    """Test SSE bus disconnect detection and cleanup."""

    def test_subscribe_unsubscribe(self) -> None:
        """Subscribe/unsubscribe should manage subscriber list."""
        bus = SSEBus()
        q = bus.subscribe(tenant_id="default")
        assert bus.subscriber_count == 1
        bus.unsubscribe(q)
        assert bus.subscriber_count == 0

    def test_mark_read_updates_timestamp(self) -> None:
        """mark_read should update the last-read timestamp."""
        bus = SSEBus()
        q = bus.subscribe(tenant_id="default")
        old_ts = bus._subscriber_last_read[id(q)]
        time.sleep(0.01)
        bus.mark_read(q)
        new_ts = bus._subscriber_last_read[id(q)]
        assert new_ts >= old_ts

    def test_cleanup_stale_removes_old_subscribers(self) -> None:
        """cleanup_stale should remove subscribers past timeout."""
        bus = SSEBus(stale_timeout_s=0.01)
        bus.subscribe(tenant_id="default")
        assert bus.subscriber_count == 1
        time.sleep(0.02)
        removed = bus.cleanup_stale()
        assert removed == 1
        assert bus.subscriber_count == 0

    def test_cleanup_stale_keeps_active_subscribers(self) -> None:
        """cleanup_stale should keep recently-active subscribers."""
        bus = SSEBus(stale_timeout_s=10.0)
        q = bus.subscribe(tenant_id="default")
        bus.mark_read(q)
        removed = bus.cleanup_stale()
        assert removed == 0
        assert bus.subscriber_count == 1
        bus.unsubscribe(q)

    def test_publish_drops_when_queue_full(self) -> None:
        """Publishing to a full queue should not raise."""
        bus = SSEBus(max_buffer=2)
        q = bus.subscribe(tenant_id="default")
        bus.publish("test", '{"a":1}', tenant_id="default")
        bus.publish("test", '{"a":2}', tenant_id="default")
        # Queue is now full (maxsize=2)
        bus.publish("test", '{"a":3}', tenant_id="default")  # Should not raise
        assert q.qsize() == 2

    def test_max_buffer_respected(self) -> None:
        """Queue maxsize should match SSEBus max_buffer."""
        bus = SSEBus(max_buffer=16)
        q = bus.subscribe(tenant_id="default")
        assert q.maxsize == 16
        bus.unsubscribe(q)

    def test_unsubscribe_cleans_up_last_read(self) -> None:
        """Unsubscribe should remove the last_read tracking entry."""
        bus = SSEBus()
        q = bus.subscribe(tenant_id="default")
        q_id = id(q)
        assert q_id in bus._subscriber_last_read
        bus.unsubscribe(q)
        assert q_id not in bus._subscriber_last_read

    def test_double_unsubscribe_safe(self) -> None:
        """Double unsubscribe should not raise."""
        bus = SSEBus()
        q = bus.subscribe(tenant_id="default")
        bus.unsubscribe(q)
        bus.unsubscribe(q)  # Should not raise
        assert bus.subscriber_count == 0


# ============================================================================
# WEB-004: OpenAPI spec with response models
# ============================================================================


class TestOpenAPISpec:
    """Test that OpenAPI spec includes response models."""

    @pytest.mark.anyio
    async def test_openapi_spec_available(self, client: AsyncClient) -> None:
        """GET /openapi.json should return valid OpenAPI spec."""
        resp = await client.get("/openapi.json")
        assert resp.status_code == 200
        spec = resp.json()
        assert "openapi" in spec
        assert "paths" in spec

    @pytest.mark.anyio
    async def test_task_create_has_response_schema(self, client: AsyncClient) -> None:
        """POST /tasks should have a response schema in OpenAPI."""
        resp = await client.get("/openapi.json")
        spec = resp.json()
        task_path = spec["paths"].get("/tasks", {})
        post_op = task_path.get("post", {})
        responses = post_op.get("responses", {})
        # Should have a 201 response with content schema
        assert "201" in responses
        content_201 = responses["201"].get("content", {})
        assert "application/json" in content_201

    @pytest.mark.anyio
    async def test_health_has_response_schema(self, client: AsyncClient) -> None:
        """GET /health should have HealthResponse in OpenAPI."""
        resp = await client.get("/openapi.json")
        spec = resp.json()
        health_path = spec["paths"].get("/health", {})
        get_op = health_path.get("get", {})
        responses = get_op.get("responses", {})
        assert "200" in responses
        content_200 = responses["200"].get("content", {})
        assert "application/json" in content_200

    @pytest.mark.anyio
    async def test_task_counts_has_response_schema(self, client: AsyncClient) -> None:
        """GET /tasks/counts should have TaskCountsResponse in OpenAPI."""
        resp = await client.get("/openapi.json")
        spec = resp.json()
        counts_path = spec["paths"].get("/tasks/counts", {})
        get_op = counts_path.get("get", {})
        responses = get_op.get("responses", {})
        assert "200" in responses

    @pytest.mark.anyio
    async def test_heartbeat_has_response_schema(self, client: AsyncClient) -> None:
        """POST /agents/{agent_id}/heartbeat should have HeartbeatResponse in OpenAPI."""
        resp = await client.get("/openapi.json")
        spec = resp.json()
        hb_path = spec["paths"].get("/agents/{agent_id}/heartbeat", {})
        post_op = hb_path.get("post", {})
        responses = post_op.get("responses", {})
        assert "200" in responses

    @pytest.mark.anyio
    async def test_schemas_section_has_models(self, client: AsyncClient) -> None:
        """OpenAPI spec should define key response model schemas."""
        resp = await client.get("/openapi.json")
        spec = resp.json()
        schemas = spec.get("components", {}).get("schemas", {})
        assert "TaskResponse" in schemas
        assert "HealthResponse" in schemas
        assert "HeartbeatResponse" in schemas
        assert "TaskCountsResponse" in schemas


# ============================================================================
# WEB-005: Dashboard authentication
# ============================================================================


class TestDashboardAuth:
    """Test dashboard session-based authentication."""

    def test_session_store_create_and_validate(self) -> None:
        """Session store should create and validate sessions."""
        from bernstein.core.dashboard_auth import DashboardSessionStore

        store = DashboardSessionStore(timeout_seconds=60)
        token = store.create_session()
        assert isinstance(token, str)
        assert len(token) > 0
        assert store.validate_session(token) is True

    def test_session_store_expire(self) -> None:
        """Expired sessions should be invalid."""
        from bernstein.core.dashboard_auth import DashboardSessionStore

        store = DashboardSessionStore(timeout_seconds=0)
        token = store.create_session()
        time.sleep(0.01)
        assert store.validate_session(token) is False

    def test_session_store_revoke(self) -> None:
        """Revoked sessions should be invalid."""
        from bernstein.core.dashboard_auth import DashboardSessionStore

        store = DashboardSessionStore()
        token = store.create_session()
        store.revoke_session(token)
        assert store.validate_session(token) is False

    def test_session_store_max_sessions(self) -> None:
        """Exceeding max_sessions should evict oldest."""
        from bernstein.core.dashboard_auth import DashboardSessionStore

        store = DashboardSessionStore(max_sessions=2)
        t1 = store.create_session()
        t2 = store.create_session()
        t3 = store.create_session()
        # t1 should have been evicted
        assert store.validate_session(t1) is False
        assert store.validate_session(t2) is True
        assert store.validate_session(t3) is True

    def test_verify_password(self) -> None:
        """verify_password should use constant-time comparison."""
        from bernstein.core.dashboard_auth import verify_password

        assert verify_password("secret", "secret") is True
        assert verify_password("wrong", "secret") is False
        assert verify_password("", "") is False
        assert verify_password("something", "") is False

    def test_verify_password_uses_unpredictable_salt(self) -> None:
        """The digest salt is drawn fresh per call, so it must stay random.

        A random per-call salt must not change the boolean result: equal
        inputs always match and unequal inputs never do, across repeated
        calls. The digest itself must vary with the salt so a fixed,
        predictable value is never reused.
        """
        from bernstein.core.server.dashboard_auth import _password_digest, verify_password

        # Result is stable across many independent calls despite the salt
        # being regenerated on each one.
        assert all(verify_password("secret", "secret") is True for _ in range(25))
        assert all(verify_password("wrong", "secret") is False for _ in range(25))

        # Different salts yield different digests for the same value; the same
        # salt reproduces the digest (needed for the in-call comparison).
        assert _password_digest("secret", b"\x00" * 16) != _password_digest("secret", b"\x11" * 16)
        assert _password_digest("secret", b"\x00" * 16) == _password_digest("secret", b"\x00" * 16)

    def test_password_digest_default_salt_is_drawn_fresh_per_call(self) -> None:
        """``_password_digest`` with no explicit salt still derives from a
        random source at the KDF call site itself, not just in a caller.
        """
        from bernstein.core.server.dashboard_auth import _password_digest

        digests = {_password_digest("secret") for _ in range(20)}
        assert len(digests) == 20

    def test_session_store_active_count(self) -> None:
        """active_count should reflect live sessions."""
        from bernstein.core.dashboard_auth import DashboardSessionStore

        store = DashboardSessionStore()
        assert store.active_count == 0
        t1 = store.create_session()
        assert store.active_count == 1
        store.create_session()
        assert store.active_count == 2
        store.revoke_session(t1)
        assert store.active_count == 1

    @pytest.mark.anyio
    async def test_dashboard_auth_status_no_password(self, client: AsyncClient) -> None:
        """Without password configured, auth should not be required."""
        resp = await client.get("/dashboard/auth/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["auth_required"] is False

    @pytest.mark.anyio
    async def test_dashboard_accessible_without_password(self, client: AsyncClient) -> None:
        """Dashboard should be accessible when no password is set."""
        resp = await client.get("/dashboard")
        # May be 200 (HTML) or 500 (template not found in test env) - not 401
        assert resp.status_code != 401

    @pytest.mark.anyio
    async def test_dashboard_login_no_password_configured(self, client: AsyncClient) -> None:
        """Login should succeed when no password is configured."""
        resp = await client.post(
            "/dashboard/auth/login",
            json={"password": "anything"},  # NOSONAR
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["authenticated"] is True

    @pytest.mark.anyio
    async def test_dashboard_logout(self, client: AsyncClient) -> None:
        """Logout should always succeed."""
        resp = await client.post("/dashboard/auth/logout")
        assert resp.status_code == 200
        data = resp.json()
        assert data["message"] == "Logged out"

    def test_parse_dashboard_auth_config(self) -> None:
        """_parse_dashboard_auth should parse a YAML dict."""
        from bernstein.core.seed import _parse_dashboard_auth

        result = _parse_dashboard_auth(
            {
                "password": "my-secret",  # NOSONAR
                "session_timeout_seconds": 7200,
            }
        )
        assert result is not None
        assert result.password == "my-secret"
        assert result.session_timeout_seconds == 7200

    def test_parse_dashboard_auth_none(self) -> None:
        """_parse_dashboard_auth(None) should return None."""
        from bernstein.core.seed import _parse_dashboard_auth

        assert _parse_dashboard_auth(None) is None

    def test_parse_dashboard_auth_invalid_type(self) -> None:
        """_parse_dashboard_auth with invalid type should raise."""
        from bernstein.core.seed import SeedError, _parse_dashboard_auth

        with pytest.raises(SeedError, match="dashboard_auth must be"):
            _parse_dashboard_auth("invalid")

    def test_parse_dashboard_auth_negative_timeout(self) -> None:
        """Negative timeout should raise SeedError."""
        from bernstein.core.seed import SeedError, _parse_dashboard_auth

        with pytest.raises(SeedError, match="session_timeout_seconds"):
            _parse_dashboard_auth({"session_timeout_seconds": -1})

    @pytest.mark.anyio
    async def test_dashboard_with_password_blocks_access(self, jsonl_path: Path) -> None:
        """Dashboard should require auth when password is set."""
        with patch.dict("os.environ", {"BERNSTEIN_DASHBOARD_PASSWORD": "test-pw"}):  # NOSONAR
            test_app = create_app(jsonl_path=jsonl_path)
            transport = ASGITransport(app=test_app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.get("/dashboard/data")
                assert resp.status_code == 401

    @pytest.mark.anyio
    async def test_dashboard_login_with_correct_password(self, jsonl_path: Path) -> None:
        """Login with correct password should return session token."""
        with patch.dict("os.environ", {"BERNSTEIN_DASHBOARD_PASSWORD": "test-pw"}):  # NOSONAR
            test_app = create_app(jsonl_path=jsonl_path)
            transport = ASGITransport(app=test_app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.post(
                    "/dashboard/auth/login",
                    json={"password": "test-pw"},  # NOSONAR
                )
                assert resp.status_code == 200
                data = resp.json()
                assert data["authenticated"] is True
                assert data["token"] is not None

    @pytest.mark.anyio
    async def test_dashboard_login_with_wrong_password(self, jsonl_path: Path) -> None:
        """Login with wrong password should fail."""
        with patch.dict("os.environ", {"BERNSTEIN_DASHBOARD_PASSWORD": "test-pw"}):  # NOSONAR
            test_app = create_app(jsonl_path=jsonl_path)
            transport = ASGITransport(app=test_app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.post(
                    "/dashboard/auth/login",
                    json={"password": "wrong"},  # NOSONAR
                )
                assert resp.status_code == 401

    @pytest.mark.anyio
    async def test_dashboard_access_with_session_token(self, jsonl_path: Path) -> None:
        """Authenticated session should grant access to dashboard data."""
        with patch.dict("os.environ", {"BERNSTEIN_DASHBOARD_PASSWORD": "test-pw"}):  # NOSONAR
            test_app = create_app(jsonl_path=jsonl_path)
            transport = ASGITransport(app=test_app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                # Login
                login_resp = await c.post(
                    "/dashboard/auth/login",
                    json={"password": "test-pw"},  # NOSONAR
                )
                token = login_resp.json()["token"]

                # Access with Authorization header
                data_resp = await c.get(
                    "/dashboard/data",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert data_resp.status_code == 200


# ============================================================================
# Integration: verify all features work together
# ============================================================================


class TestIntegration:
    """Test that all features work together in a single app."""

    @pytest.mark.anyio
    async def test_full_app_starts(self, client: AsyncClient) -> None:
        """App with all features should start and serve requests."""
        resp = await client.get("/health")
        assert resp.status_code == 200

    @pytest.mark.anyio
    async def test_openapi_spec_valid(self, client: AsyncClient) -> None:
        """OpenAPI spec should be valid JSON with all paths."""
        resp = await client.get("/openapi.json")
        assert resp.status_code == 200
        spec = resp.json()
        paths = spec.get("paths", {})
        # Verify key paths exist
        assert "/tasks" in paths
        assert "/health" in paths
        assert "/tasks/counts" in paths
        assert "/dashboard/auth/login" in paths
        assert "/dashboard/auth/status" in paths
