"""Independent wire fixtures for the remote MCP 2026-07-28 transport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from bernstein.mcp.remote_transport import RemoteMCPConfig, StreamableHTTPTransport, create_asgi_app

pytestmark = pytest.mark.anyio
VERSION = "2026-07-28"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BERNSTEIN_MCP_TOKEN", "BERNSTEIN_MCP_AUTH_TOKEN", "BERNSTEIN_MCP_REMOTE_HEADER_CHECKS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BERNSTEIN_MCP_COST_METER", "0")


@pytest.fixture
def transport() -> StreamableHTTPTransport:
    return StreamableHTTPTransport(RemoteMCPConfig(auth_type="none"))


def request(method: str, params: dict[str, Any] | None = None) -> tuple[dict[str, str], bytes]:
    values = dict(params or {})
    values["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "wire-fixture", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": VERSION,
        "mcp-method": method,
    }
    name = values.get("name", values.get("uri"))
    if name is not None:
        headers["mcp-name"] = name
    return headers, json.dumps({"jsonrpc": "2.0", "id": 17, "method": method, "params": values}).encode()


async def test_discovery_returns_current_identity_and_cache_contract(transport: StreamableHTTPTransport) -> None:
    headers, body = request("server/discover")
    status, response_headers, data = await transport.handle_request("POST", "/mcp", headers, body)
    assert status == 200
    assert "mcp-session-id" not in response_headers
    result = json.loads(data)["result"]
    assert result["resultType"] == "complete"
    assert VERSION in result["supportedVersions"]
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "bernstein"
    assert result["ttlMs"] >= 0
    assert result["cacheScope"] == "private"
    assert all(key in result["capabilities"] for key in ("tools", "resources", "prompts"))


async def test_resource_reports_the_actual_modern_revision(transport: StreamableHTTPTransport) -> None:
    headers, body = request("resources/read", {"uri": "bernstein://capability"})
    status, _, data = await transport.handle_request("POST", "/mcp", headers, body)
    assert status == 200
    result = json.loads(data)["result"]
    assert result["resultType"] == "complete"
    assert json.loads(result["contents"][0]["text"])["specRevision"] == VERSION


async def test_resource_error_keeps_its_protocol_code_and_request_id(transport: StreamableHTTPTransport) -> None:
    headers, body = request("resources/read", {"uri": "bernstein://missing"})
    _, _, data = await transport.handle_request("POST", "/mcp", headers, body)
    response = json.loads(data)
    assert response["id"] == 17
    assert response["error"]["code"] == -32602


@pytest.mark.parametrize("header", ["mcp-protocol-version", "mcp-method"])
async def test_modern_envelope_requires_matching_http_headers(transport: StreamableHTTPTransport, header: str) -> None:
    headers, body = request("tools/list")
    del headers[header]
    status, _, data = await transport.handle_request("POST", "/mcp", headers, body)
    assert status == 400
    response = json.loads(data)
    assert response["id"] == 17
    assert response["error"]["code"] == -32020  # HEADER_MISMATCH
    assert "result" not in response


async def test_modern_parse_error_omits_an_unrecoverable_id(transport: StreamableHTTPTransport) -> None:
    headers, _ = request("tools/list")
    status, _, data = await transport.handle_request("POST", "/mcp", headers, b"{")
    assert status == 400
    response = json.loads(data)
    assert response["error"]["code"] == -32700
    assert "id" not in response


async def test_unsupported_modern_version_can_fall_back_to_a_supported_version(
    transport: StreamableHTTPTransport,
) -> None:
    headers, body = request("server/discover")
    message = json.loads(body)
    message["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = "2099-01-01"
    headers["mcp-protocol-version"] = "2099-01-01"
    status, _, data = await transport.handle_request("POST", "/mcp", headers, json.dumps(message).encode())
    response = json.loads(data)
    assert status == 400
    assert response["id"] == 17
    assert response["error"]["code"] == -32022
    assert response["error"]["data"] == {"requested": "2099-01-01", "supported": [VERSION]}


@pytest.mark.parametrize("method", ["tools/list", "prompts/list", "resources/list", "resources/templates/list"])
@pytest.mark.parametrize("cursor", ["", "unknown-cursor"])
async def test_single_page_catalogs_reject_unissued_cursors(
    transport: StreamableHTTPTransport, method: str, cursor: str
) -> None:
    headers, body = request(method, {"cursor": cursor})
    status, _, data = await transport.handle_request("POST", "/mcp", headers, body)
    response = json.loads(data)
    assert status == 400
    assert response["id"] == 17
    assert response["error"]["code"] == -32602
    assert "result" not in response


async def test_modern_tool_call_preserves_journal_and_audit_anchoring(tmp_path, monkeypatch) -> None:
    from bernstein.core.replay.journal import EventJournal, load_events
    from bernstein.core.security.audit_chain import EVENT_MCP_STATELESS_CALL, AuditChainStore

    journal = EventJournal("run-modern", tmp_path / "journal")
    chain = AuditChainStore(tmp_path / "audit", key=b"k" * 32)
    transport = StreamableHTTPTransport(RemoteMCPConfig(auth_type="none"), journal=journal, audit_chain=chain)

    async def execute(name: str, arguments: dict[str, Any]) -> str:
        assert name == "bernstein_status"
        assert arguments == {}
        return '{"status":"ok"}'

    monkeypatch.setattr(transport, "_execute_tool", execute)
    headers, body = request("tools/call", {"name": "bernstein_status", "arguments": {}})
    status, _, data = await transport.handle_request("POST", "/mcp", headers, body)
    assert status == 200
    result = json.loads(data)["result"]
    assert result["resultType"] == "complete"
    assert json.loads(result["content"][0]["text"])["status"] == "ok"
    rows = [event for event in load_events(journal.path).events if event["event"] == "mcp.stateless_call"]
    events = chain.query(event_type=EVENT_MCP_STATELESS_CALL)
    assert len(rows) == len(events) == 1
    assert events[0].details["span_id"] == rows[0]["span_id"]
    assert events[0].details["journal_head"] == journal.head()


async def test_modern_path_retains_authentication_and_origin_checks() -> None:
    transport = StreamableHTTPTransport(RemoteMCPConfig(auth_type="bearer", auth_token="fixture-token"))
    headers, body = request("tools/list")
    assert (await transport.handle_request("POST", "/mcp", headers, body))[0] == 401
    headers["authorization"] = "Bearer fixture-token"
    assert (await transport.handle_request("POST", "/mcp", headers, body))[0] == 200
    headers["origin"] = "https://unconfigured.example"
    assert (await transport.handle_request("POST", "/mcp", headers, body))[0] == 403


async def test_browser_preflight_allows_required_modern_headers() -> None:
    app = create_asgi_app(config=RemoteMCPConfig(auth_type="none"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.options("/mcp")
    allowed = {value.strip() for value in response.headers["access-control-allow-headers"].split(",")}
    assert {"mcp-protocol-version", "mcp-method", "mcp-name"} <= allowed


async def test_asgi_retains_routing_headers_for_sdk_validation() -> None:
    app = create_asgi_app(config=RemoteMCPConfig(auth_type="none"))
    headers, body = request("tools/list")
    raw_headers = [*headers.items(), ("mcp-method", "tools/list")]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/mcp", headers=raw_headers, content=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32020
