"""Regression tests for MCP URL path containment and authenticated task actor binding."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CancelTaskRequestParams,
    GetTaskPayloadRequestParams,
    GetTaskRequestParams,
)

from bernstein.core.routes.task_artifacts import _caller_identity  # pyright: ignore[reportPrivateUsage]
from bernstein.core.security.audit_chain import (
    EVENT_RUN_ARTIFACT,
    EVENT_RUN_ARTIFACT_REFUSED,
    AuditChainStore,
)
from bernstein.core.security.auth import AuthRole, AuthUser, SSOConfig
from bernstein.core.server.server_app import create_app
from bernstein.core.tasks.models import ClusterConfig
from bernstein.mcp.input_validation import (
    build_contained_server_url,
    extract_mcp_task_id,
    validate_admin_run_id,
    validate_or_error,
    validate_url_path_segment,
)
from bernstein.mcp.remote_transport import RemoteMCPConfig, StreamableHTTPTransport
from bernstein.mcp.server import create_mcp_server

if TYPE_CHECKING:
    from pathlib import Path

_OPERATOR_TOKEN = "op-static-token-test"
_CLUSTER_SECRET = "cluster-shared-secret-test"
_AUDIT_KEY = b"mcp-artifact-identity-audit-key!"


def _unwrap_mcp_text(raw: Any) -> dict[str, Any]:
    text = raw.content[0].text if hasattr(raw, "content") else str(raw)
    parsed: dict[str, Any] = json.loads(text)
    if "_meter" in parsed and isinstance(parsed.get("result"), dict):
        return parsed["result"]
    return parsed


@pytest.fixture()
def authed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.delenv("BERNSTEIN_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    sdd_dir = tmp_path / ".sdd"
    jsonl_path = sdd_dir / "runtime" / "tasks.jsonl"
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    sso_cfg = SSOConfig(enabled=True, jwt_secret="sso-jwt-secret-for-test-32bytes!!")
    with patch("bernstein.core.auth.SSOConfig", return_value=sso_cfg):
        app = create_app(
            jsonl_path=jsonl_path,
            auth_token=_OPERATOR_TOKEN,
            cluster_config=ClusterConfig(enabled=True, auth_token=_CLUSTER_SECRET),
        )
    app.state.audit_chain = AuditChainStore(sdd_dir / "audit", key=_AUDIT_KEY)
    auth_service = app.state.auth_service
    assert auth_service is not None

    sso_user = AuthUser(
        id="sso-alice",
        email="alice@example.com",
        display_name="Alice",
        role=AuthRole.OPERATOR,
        sso_provider="oidc",
        sso_subject="sub-alice",
    )
    auth_service.store.save_user(sso_user)
    sso_token = auth_service._issue_token(sso_user)  # pyright: ignore[reportPrivateUsage]

    return SimpleNamespace(
        app=app,
        sdd_dir=sdd_dir,
        sso_user=sso_user,
        sso_token=sso_token,
    )


class TestMcpUrlPathContainment:
    """Ensure administrative run IDs, MCP Tasks IDs, and tool task IDs stay confined."""

    @pytest.mark.parametrize(
        "bad_run_id",
        [
            "admin-/../../audit",
            "admin-../../../costs/current",
            "admin-%2e%2e/%2e%2e/audit",
            "admin-" + "a" * 31,
            "admin-" + "g" * 32,
            "admin-foo/bar",
            ".",
            "..",
            "../audit",
        ],
    )
    @pytest.mark.anyio()
    async def test_run_status_rejects_traversal_and_malformed_admin_ids_before_http(
        self,
        bad_run_id: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert validate_or_error("bernstein_run_status", {"run_id": bad_run_id}) is not None

        mcp = create_mcp_server(tier="all", server_url="http://127.0.0.1:8052")
        for mode in ("strict", "permissive"):
            monkeypatch.setenv("BERNSTEIN_MCP_VALIDATION", mode)
            with patch("bernstein.mcp.server.httpx.AsyncClient") as mock_http:
                res = await mcp.call_tool("bernstein_run_status", {"run_id": bad_run_id})
                body = _unwrap_mcp_text(res)
                assert "error" in body
                mock_http.assert_not_called()

    @pytest.mark.parametrize(
        "bad_task_id",
        [
            "../audit:x",
            "../costs/current:x",
            "../audit/export:x",
            "../../acp/v0/runs/r1:x",
            ".",
            "..",
            "..:abcd",
            "task-1:..",
            "task/sub:abcd",
            "task%2f..:abcd",
            "task?foo=1:abcd",
            "",
        ],
    )
    @pytest.mark.anyio()
    async def test_mcp_tasks_handlers_reject_unsafe_task_ids_without_http(
        self,
        bad_task_id: str,
    ) -> None:
        mcp = create_mcp_server(server_url="http://127.0.0.1:8052")
        low = mcp._lowlevel_server  # pyright: ignore[reportPrivateUsage]
        get_entry = low.get_request_handler("tasks/get")
        res_entry = low.get_request_handler("tasks/result")
        cancel_entry = low.get_request_handler("tasks/cancel")
        assert get_entry is not None and res_entry is not None and cancel_entry is not None
        fake_ctx: Any = cast("Any", None)

        with patch("bernstein.mcp.server.httpx.AsyncClient") as mock_http:
            with pytest.raises(MCPError) as get_exc:
                await get_entry.handler(fake_ctx, GetTaskRequestParams(task_id=bad_task_id))
            assert get_exc.value.code == INVALID_PARAMS

            with pytest.raises(MCPError) as res_exc:
                await res_entry.handler(fake_ctx, GetTaskPayloadRequestParams(task_id=bad_task_id))
            assert res_exc.value.code == INVALID_PARAMS

            with pytest.raises(MCPError) as cancel_exc:
                await cancel_entry.handler(fake_ctx, CancelTaskRequestParams(task_id=bad_task_id))
            assert cancel_exc.value.code == INVALID_PARAMS

            mock_http.assert_not_called()

    @pytest.mark.parametrize(
        ("tool_name", "args"),
        [
            ("bernstein_post_message", {"task_id": "..", "body": "x", "sender": "w"}),
            (
                "bernstein_post_artifact",
                {"task_id": "..", "key": "k", "artifact_type": "report", "poster": "w", "body": "x"},
            ),
            ("bernstein_cancel", {"task_id": ".."}),
            ("bernstein_approve", {"task_id": ".."}),
            ("bernstein_complete", {"task_id": "..", "result_summary": "done"}),
            ("bernstein_claim", {"claimer_id": ".."}),
        ],
    )
    @pytest.mark.anyio()
    async def test_dot_segments_rejected_across_mcp_tools_strict_and_permissive(
        self,
        tool_name: str,
        args: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert validate_or_error(tool_name, args) is not None
        mcp = create_mcp_server(tier="all", server_url="http://127.0.0.1:8052")
        for mode in ("strict", "permissive"):
            monkeypatch.setenv("BERNSTEIN_MCP_VALIDATION", mode)
            with patch("bernstein.mcp.server.httpx.AsyncClient") as mock_http:
                res = await mcp.call_tool(tool_name, dict(args))
                body = _unwrap_mcp_text(res)
                assert "error" in body
                mock_http.assert_not_called()

    @pytest.mark.anyio()
    async def test_remote_transport_rejects_dot_segment_task_ids(self) -> None:
        handler = StreamableHTTPTransport(server_url="http://127.0.0.1:8052", config=RemoteMCPConfig())
        with patch("bernstein.mcp.remote_transport.httpx.AsyncClient") as mock_http:
            for tool_name, payload in (
                ("bernstein_cancel", {"task_id": ".."}),
                ("bernstein_approve", {"task_id": ".."}),
                ("bernstein_complete", {"task_id": "..", "result_summary": "ok"}),
            ):
                with pytest.raises(ValueError, match="Invalid task_id"):
                    await handler._execute_tool(tool_name, payload)  # pyright: ignore[reportPrivateUsage]
            mock_http.assert_not_called()

    def test_unit_validators_accept_valid_ids_and_reject_escapes(self) -> None:
        valid_admin = "admin-" + "0123456789abcdef" * 2
        assert validate_admin_run_id(valid_admin) == valid_admin
        assert extract_mcp_task_id("task-abc_1.2:deadbeef") == "task-abc_1.2"
        assert validate_url_path_segment("task:1") == "task%3A1"
        assert (
            build_contained_server_url("http://127.0.0.1:8052/api", "tasks", "task%3A1")
            == "http://127.0.0.1:8052/api/tasks/task%3A1"
        )
        with pytest.raises(ValueError, match="Refusing unsafe URL path segments"):
            build_contained_server_url("http://127.0.0.1:8052", "tasks", "..", "audit")


class TestAuthenticatedActorBinding:
    """Ensure artifact, claim-receipt, and mailbox routes bind to authenticated principals."""

    def test_caller_identity_ignores_header_when_authenticated_or_auth_enabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("BERNSTEIN_AUTH_DISABLED", raising=False)

        req_agent = SimpleNamespace(
            state=SimpleNamespace(
                agent_identity=SimpleNamespace(id="authenticated-agent-123"),
                auth_claims={"agent": True, "agent_id": "authenticated-agent-123"},
                user=None,
            ),
            headers={"x-bernstein-agent-id": "spoofed-agent"},
        )
        assert _caller_identity(req_agent) == "authenticated-agent-123"  # type: ignore[arg-type]

        req_sso = SimpleNamespace(
            state=SimpleNamespace(
                agent_identity=None,
                user=SimpleNamespace(id="sso-user-1"),
                auth_claims={"sub": "sso-user-1"},
            ),
            headers={"x-bernstein-agent-id": "spoofed-agent"},
        )
        assert _caller_identity(req_sso) == "sso-user-1"  # type: ignore[arg-type]

        req_legacy = SimpleNamespace(
            state=SimpleNamespace(agent_identity=None, user=None, auth_claims={"legacy": True}),
            headers={"x-bernstein-agent-id": "spoofed-agent"},
        )
        assert _caller_identity(req_legacy) == "operator"  # type: ignore[arg-type]

        req_cluster = SimpleNamespace(
            state=SimpleNamespace(agent_identity=None, user=None, auth_claims={"cluster": True}),
            headers={"x-bernstein-agent-id": "spoofed-agent"},
        )
        assert _caller_identity(req_cluster) == ""  # type: ignore[arg-type]

        req_unauthed = SimpleNamespace(
            state=SimpleNamespace(),
            headers={"x-bernstein-agent-id": "spoofed-agent"},
        )
        assert _caller_identity(req_unauthed) == ""  # type: ignore[arg-type]

    @pytest.mark.anyio()
    async def test_artifact_post_prevents_header_spoofing_and_supports_authenticated_mcp_worker(
        self,
        authed_env: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        app = authed_env.app
        ids = app.state.identity_store
        perms = frozenset({"tasks:write", "tasks:read"})
        _, tok_a = ids.create_identity("agent-A", "manager", task_ids=[], extra_permissions=perms)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8052") as http:
            created = await http.post(
                "/tasks",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                json={"title": "held task", "description": "desc", "role": "backend"},
            )
            assert created.status_code == 201
            task_id = created.json()["id"]
            _, tok_b = ids.create_identity("agent-B", "backend", task_ids=[task_id], extra_permissions=perms)
            app.state.store.get_task(task_id).claimed_by_session = "agent-B"

            # 1. Agent-A cannot spoof x-bernstein-agent-id: agent-B.
            spoof_agent = await http.post(
                f"/tasks/{task_id}/artifacts",
                headers={"Authorization": f"Bearer {tok_a}", "x-bernstein-agent-id": "agent-B"},
                json={"poster": "agent-B", "key": "k", "artifact_type": "report", "body": "forged"},
            )
            assert spoof_agent.status_code == 403
            refusals = app.state.audit_chain.query(event_type=EVENT_RUN_ARTIFACT_REFUSED)
            assert refusals[-1].details["caller"] == "agent-A"

            # 2. SSO operator cannot spoof x-bernstein-agent-id: agent-B.
            spoof_sso = await http.post(
                f"/tasks/{task_id}/artifacts",
                headers={"Authorization": f"Bearer {authed_env.sso_token}", "x-bernstein-agent-id": "agent-B"},
                json={"poster": "agent-B", "key": "k", "artifact_type": "report", "body": "forged"},
            )
            assert spoof_sso.status_code == 403
            refusals = app.state.audit_chain.query(event_type=EVENT_RUN_ARTIFACT_REFUSED)
            assert refusals[-1].details["caller"] == "sso-alice"

            # 3. Legacy operator bearer cannot spoof x-bernstein-agent-id: agent-B.
            spoof_op = await http.post(
                f"/tasks/{task_id}/artifacts",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}", "x-bernstein-agent-id": "agent-B"},
                json={"poster": "agent-B", "key": "k", "artifact_type": "report", "body": "forged"},
            )
            assert spoof_op.status_code == 403
            refusals = app.state.audit_chain.query(event_type=EVENT_RUN_ARTIFACT_REFUSED)
            assert refusals[-1].details["caller"] == "operator"

            # 4. Cluster secret is refused.
            spoof_cluster = await http.post(
                f"/tasks/{task_id}/artifacts",
                headers={"Authorization": f"Bearer {_CLUSTER_SECRET}", "x-bernstein-agent-id": "agent-B"},
                json={"poster": "agent-B", "key": "k", "artifact_type": "report", "body": "forged"},
            )
            assert spoof_cluster.status_code == 403

            # 5. Claim holder agent-B cannot record a mismatched body poster.
            mismatch = await http.post(
                f"/tasks/{task_id}/artifacts",
                headers={"Authorization": f"Bearer {tok_b}"},
                json={"poster": "agent-A", "key": "k", "artifact_type": "report", "body": "mismatch"},
            )
            assert mismatch.status_code == 403

        # 6. MCP bernstein_post_artifact never sends x-bernstein-agent-id and succeeds for rightful JWT holder.
        sent_headers: list[dict[str, str]] = []

        def make_client(**_kw: object) -> AsyncClient:
            async def capture(req: httpx.Request) -> None:
                sent_headers.append(dict(req.headers))

            return AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://127.0.0.1:8052",
                event_hooks={"request": [capture]},
            )

        mcp = create_mcp_server(server_url="http://127.0.0.1:8052")
        monkeypatch.setenv("BERNSTEIN_AUTH_TOKEN", tok_a)
        with patch("bernstein.mcp.server.httpx.AsyncClient", side_effect=make_client):
            denied_mcp = await mcp.call_tool(
                "bernstein_post_artifact",
                {"task_id": task_id, "key": "k", "artifact_type": "report", "poster": "agent-B", "body": "forged"},
            )
            assert "error" in _unwrap_mcp_text(denied_mcp)
            assert "x-bernstein-agent-id" not in sent_headers[-1]

        monkeypatch.setenv("BERNSTEIN_AUTH_TOKEN", tok_b)
        with patch("bernstein.mcp.server.httpx.AsyncClient", side_effect=make_client):
            ok_mcp = await mcp.call_tool(
                "bernstein_post_artifact",
                {"task_id": task_id, "key": "k", "artifact_type": "report", "poster": "agent-B", "body": "authentic"},
            )
            ok_body = _unwrap_mcp_text(ok_mcp)
            assert ok_body["version"] == 1
            assert ok_body["verified"] is True
            assert "x-bernstein-agent-id" not in sent_headers[-1]

        posted_events = app.state.audit_chain.query(event_type=EVENT_RUN_ARTIFACT)
        assert len(posted_events) == 1
        assert posted_events[0].actor == "agent-B"

    @pytest.mark.anyio()
    async def test_claim_receipt_and_mailbox_reject_principal_spoofing(
        self,
        authed_env: SimpleNamespace,
    ) -> None:
        app = authed_env.app
        ids = app.state.identity_store
        perms = frozenset({"tasks:write", "tasks:read"})
        _, tok_a = ids.create_identity("agent-A", "backend", task_ids=[], extra_permissions=perms)
        ids.create_identity("agent-B", "backend", task_ids=[], extra_permissions=perms)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8052") as http:
            created = await http.post(
                "/tasks",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                json={"title": "claimable", "description": "desc", "role": "backend"},
            )
            task_id = created.json()["id"]

            # Agent-A cannot claim under agent-B's session ID.
            spoof_claim = await http.post(
                "/tasks/claim-receipt",
                headers={"Authorization": f"Bearer {tok_a}"},
                json={"claimer_id": "agent-B", "role": "backend"},
            )
            assert spoof_claim.status_code == 404

            # Cluster secret cannot mint claim receipts or post mailbox messages.
            cluster_claim = await http.post(
                "/tasks/claim-receipt",
                headers={"Authorization": f"Bearer {_CLUSTER_SECRET}"},
                json={"claimer_id": "agent-B", "role": "backend"},
            )
            assert cluster_claim.status_code == 403

            cluster_msg = await http.post(
                f"/tasks/{task_id}/messages",
                headers={"Authorization": f"Bearer {_CLUSTER_SECRET}"},
                json={"sender": "agent-B", "kind": "finding", "body": "spoof"},
            )
            assert cluster_msg.status_code == 403

            # SSO user and legacy bearer cannot forge another agent's mailbox sender.
            sso_spoof_msg = await http.post(
                f"/tasks/{task_id}/messages",
                headers={"Authorization": f"Bearer {authed_env.sso_token}"},
                json={"sender": "agent-B", "kind": "finding", "body": "spoof"},
            )
            assert sso_spoof_msg.status_code == 403

            sso_own_msg = await http.post(
                f"/tasks/{task_id}/messages",
                headers={"Authorization": f"Bearer {authed_env.sso_token}"},
                json={"sender": "sso-alice", "kind": "finding", "body": "own note"},
            )
            assert sso_own_msg.status_code == 201
            assert sso_own_msg.json()["sender"] == "sso-alice"

            op_spoof_msg = await http.post(
                f"/tasks/{task_id}/messages",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                json={"sender": "agent-B", "kind": "finding", "body": "spoof"},
            )
            assert op_spoof_msg.status_code == 403

            op_own_msg = await http.post(
                f"/tasks/{task_id}/messages",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                json={"sender": "operator", "kind": "finding", "body": "operator note"},
            )
            assert op_own_msg.status_code == 201
            assert op_own_msg.json()["sender"] == "operator"

            # SSO user and legacy bearer cannot spoof claimer_id on claim-receipt,
            # while claiming under their own bound principal succeeds.
            sso_spoof_claim = await http.post(
                "/tasks/claim-receipt",
                headers={"Authorization": f"Bearer {authed_env.sso_token}"},
                json={"claimer_id": "agent-B", "role": "backend"},
            )
            assert sso_spoof_claim.status_code == 404

            op_spoof_claim = await http.post(
                "/tasks/claim-receipt",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                json={"claimer_id": "agent-B", "role": "backend"},
            )
            assert op_spoof_claim.status_code == 404

            sso_own_claim = await http.post(
                "/tasks/claim-receipt",
                headers={"Authorization": f"Bearer {authed_env.sso_token}"},
                json={"claimer_id": "sso-alice", "role": "backend"},
            )
            assert sso_own_claim.status_code == 200
            assert sso_own_claim.json()["granted"] is True

    @pytest.mark.anyio()
    async def test_auth_disabled_mcp_post_artifact_succeeds_end_to_end(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """B1 regression: local auth-disabled MCP bridge forwards x-bernstein-agent-id and succeeds."""
        from bernstein.core.server import create_app

        monkeypatch.delenv("BERNSTEIN_AUTH_TOKEN", raising=False)
        monkeypatch.setenv("BERNSTEIN_AUTH_DISABLED", "1")
        sdd_dir = tmp_path / ".sdd"
        (sdd_dir / "runtime").mkdir(parents=True)
        dev_app = create_app(
            jsonl_path=sdd_dir / "runtime" / "tasks.jsonl",
        )
        sent_headers: list[dict[str, str]] = []

        def make_client(**_kw: object) -> AsyncClient:
            async def capture(req: httpx.Request) -> None:
                sent_headers.append(dict(req.headers))

            return AsyncClient(
                transport=ASGITransport(app=dev_app),
                base_url="http://127.0.0.1:8052",
                event_hooks={"request": [capture]},
            )

        async with AsyncClient(transport=ASGITransport(app=dev_app), base_url="http://127.0.0.1:8052") as http:
            created = await http.post(
                "/tasks",
                json={"title": "local dev task", "description": "desc", "role": "backend"},
            )
            assert created.status_code == 201
            task_id = created.json()["id"]
            dev_app.state.store.get_task(task_id).claimed_by_session = "local-worker-1"

        mcp = create_mcp_server(server_url="http://127.0.0.1:8052")
        with patch("bernstein.mcp.server.httpx.AsyncClient", side_effect=make_client):
            ok_mcp = await mcp.call_tool(
                "bernstein_post_artifact",
                {
                    "task_id": task_id,
                    "key": "dev-report",
                    "artifact_type": "report",
                    "poster": "local-worker-1",
                    "body": "local artifact",
                },
            )
            ok_body = _unwrap_mcp_text(ok_mcp)
            assert ok_body["version"] == 1
            assert ok_body["verified"] is True
            assert sent_headers[-1].get("x-bernstein-agent-id") == "local-worker-1"

    @pytest.mark.anyio()
    async def test_claims_only_and_unbound_principals_fail_closed_on_claim_receipt_and_mailbox(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """B2/B3 regression: claims-only and unbound request states bind or fail closed."""
        from fastapi import HTTPException

        from bernstein.core.routes.task_claim_receipt import _require_authenticated_claimer
        from bernstein.core.routes.task_mailbox import _worker_mailbox_context, post_task_message
        from bernstein.core.server import TaskMessagePost

        monkeypatch.delenv("BERNSTEIN_AUTH_DISABLED", raising=False)

        claims_req = SimpleNamespace(
            state=SimpleNamespace(
                agent_identity=None,
                user=None,
                auth_claims={"sub": "jwt-worker-9", "task_ids": ["t-allowed"]},
                auth_disabled=False,
            ),
            headers={},
        )
        _require_authenticated_claimer(claims_req, "jwt-worker-9")  # type: ignore[arg-type]
        with pytest.raises(HTTPException) as exc_info:
            _require_authenticated_claimer(claims_req, "spoofed-worker")  # type: ignore[arg-type]
        assert exc_info.value.status_code == 404

        sender_ctx, _ = _worker_mailbox_context(claims_req, "t-allowed")  # type: ignore[arg-type]
        assert sender_ctx == "jwt-worker-9"

        with pytest.raises(HTTPException) as msg_spoof:
            await post_task_message(
                "t-allowed",
                TaskMessagePost(sender="spoofed-worker", kind="finding", body="hi"),
                claims_req,  # type: ignore[arg-type]
            )
        assert msg_spoof.value.status_code == 403

        unbound_req = SimpleNamespace(
            state=SimpleNamespace(agent_identity=None, user=None, auth_claims={"role": "viewer"}, auth_disabled=False),
            headers={},
        )
        with pytest.raises(HTTPException) as unbound_claim:
            _require_authenticated_claimer(unbound_req, "any")  # type: ignore[arg-type]
        assert unbound_claim.value.status_code == 403
        with pytest.raises(HTTPException) as unbound_ctx:
            _worker_mailbox_context(unbound_req, "t-1")  # type: ignore[arg-type]
        assert unbound_ctx.value.status_code == 403
        with pytest.raises(HTTPException) as unbound_post:
            await post_task_message(
                "t-1",
                TaskMessagePost(sender="any", kind="finding", body="hi"),
                unbound_req,  # type: ignore[arg-type]
            )
        assert unbound_post.value.status_code == 403

    def test_schema_and_url_builder_reject_trailing_newlines_and_query_base(self) -> None:
        """S1/N1 regression: schema validation rejects trailing newlines and base URLs with query/fragment."""
        from bernstein.mcp.input_validation import build_contained_server_url, validate_or_error

        assert validate_or_error("bernstein_approve", {"task_id": "..\n"}) is not None
        assert validate_or_error("bernstein_approve", {"task_id": "task-1\n"}) is not None
        assert validate_or_error("bernstein_run_status", {"run_id": f"admin-{'a' * 32}\n"}) is not None
        with pytest.raises(ValueError, match="query or fragment"):
            build_contained_server_url("http://127.0.0.1:8052?foo=1", "tasks", "t-1")
        with pytest.raises(ValueError, match="query or fragment"):
            build_contained_server_url("http://127.0.0.1:8052#frag", "tasks", "t-1")

    @pytest.mark.anyio()
    async def test_permissive_mode_code_validators_and_namespace_disjointness(
        self,
        authed_env: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """S2/S5/S6/N2 regression: permissive-mode sinks, namespace collisions, and audit refusals."""
        monkeypatch.setenv("BERNSTEIN_MCP_VALIDATION", "permissive")
        mcp = create_mcp_server(server_url="http://127.0.0.1:8052", tier="all")

        cap_res = await mcp.call_tool("bernstein_task_capsule", {"task_id": "../escape"})
        assert "error" in _unwrap_mcp_text(cap_res)

        scen_res = await mcp.call_tool("bernstein_scenario", {"action": "run", "scenario_id": "../escape"})
        assert "error" in _unwrap_mcp_text(scen_res)

        orch_res = await mcp.call_tool("bernstein_scenario", {"action": "status", "orchestration_id": "../escape"})
        assert "error" in _unwrap_mcp_text(orch_res)

        run_res = await mcp.call_tool("bernstein_run", {"goal": "g", "parent_task_id": "../escape"})
        assert "error" in _unwrap_mcp_text(run_res)

        skill_res = await mcp.call_tool("load_skill", {"name": "../escape"})
        assert "error" in _unwrap_mcp_text(skill_res)

        # S5 + S6 + N2: audit refusals on claim-receipt, poster_mismatch reason, and SSO collision with agent id.
        app = authed_env.app
        ids = app.state.identity_store
        perms = frozenset({"tasks:write", "tasks:read"})

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8052") as http:
            created = await http.post(
                "/tasks",
                headers={"Authorization": f"Bearer {_OPERATOR_TOKEN}"},
                json={"title": "collision-task", "description": "desc", "role": "backend"},
            )
            tid = created.json()["id"]
            _, tok_collided = ids.create_identity("sso-alice", "backend", task_ids=[tid], extra_permissions=perms)
            app.state.store.get_task(tid).claimed_by_session = "sso-alice"

            # SSO token whose user.id == "sso-alice" MUST be refused once "sso-alice" is a registered agent id (S5).
            sso_art = await http.post(
                f"/tasks/{tid}/artifacts",
                headers={"Authorization": f"Bearer {authed_env.sso_token}"},
                json={"key": "k", "artifact_type": "report", "poster": "sso-alice", "body": "forged"},
            )
            assert sso_art.status_code == 403

            # Authentic agent token with mismatched declared poster records poster_mismatch (N2).
            mismatch_art = await http.post(
                f"/tasks/{tid}/artifacts",
                headers={"Authorization": f"Bearer {tok_collided}"},
                json={"key": "k", "artifact_type": "report", "poster": "wrong-poster", "body": "x"},
            )
            assert mismatch_art.status_code == 403
            refused_arts = app.state.audit_chain.query(event_type=EVENT_RUN_ARTIFACT_REFUSED)
            assert any(ev.details.get("reason") == "poster_mismatch" for ev in refused_arts)

            # Spoofed claim-receipt leaves an audit trail entry (S6).
            spoof_cr = await http.post(
                "/tasks/claim-receipt",
                headers={"Authorization": f"Bearer {tok_collided}"},
                json={"claimer_id": "other-session", "role": "backend"},
            )
            assert spoof_cr.status_code == 404
            refused_claims = app.state.audit_chain.query(event_type="task.claim_receipt.refused")
            assert len(refused_claims) >= 1
            assert any(ev.details.get("reason") == "claimer_mismatch" for ev in refused_claims)
