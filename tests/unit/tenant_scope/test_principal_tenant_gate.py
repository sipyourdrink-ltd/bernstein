"""HTTP-layer regression coverage for central principal tenant scoping.

Covers the full task/session/approval/A2A route surface on the real
``create_app`` stack with authentication enabled:

- Principal-bound tenant scoping for ``POST /agents/{session_id}/kill``,
  ``GET /agents/{session_id}/logs``, ``GET /agents/{session_id}/stream``,
  and ``POST /agents/{agent_id}/heartbeat``
- Principal-bound tenant scoping for ``GET /approvals``,
  ``POST /approvals/{task_id}/approve``, ``POST /approvals/{task_id}/reject``,
  ``GET /approvals/queue``, ``POST /approvals/{approval_id}/resolve``, and
  ``GET /approvals/live-fragment``
- Principal-bound tenant scoping for ``GET /a2a/tasks/{a2a_task_id}``,
  ``POST /a2a/tasks/{a2a_task_id}/artifacts``, and ``POST /a2a/tasks/send``
- Sibling route-table coverage for ``/sessions/{session_id}/peek``,
  ``/sessions/{session_id}/send``, ``/dashboard/peek``, ``/review-board``,
  ``/missions``, and ``/api/v1/*`` mirrors
- Constant-time token comparison in re-exported ``BearerAuthMiddleware``
- Controls confirming already-closed surfaces (static-bearer header binding,
  self-create parent scope, dashboard task detail, and dashboard task trace)
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hmac
import json
from typing import TYPE_CHECKING, Any

import pytest
from bernstein.core.auth import AuthRole
from bernstein.core.models import ApprovalSpec
from bernstein.core.tenanting import DEFAULT_TENANT_ID
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bernstein.core.approval.models import PendingApproval as QueuedApproval
from bernstein.core.approval.queue import get_default_queue, reset_default_queue
from bernstein.core.orchestration.approval_gate import write_pending_sentinel
from bernstein.core.server.server_middleware import BearerAuthMiddleware
from tests.unit.tenant_scope.conftest import (
    READ_CREDENTIALS,
    REJECTION_STATUSES,
    TENANT_A,
    TENANT_B,
    Fixture,
    _credential,
    _sso_credential,
    _tenant_task_ids,
)

if TYPE_CHECKING:
    from pathlib import Path

    from httpx import AsyncClient

pytestmark = [pytest.mark.ci, pytest.mark.auth_enabled]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _bind_session(fx: Fixture, session_id: str, task_id: str) -> None:
    """Attach *session_id* to *task_id* in the live task store."""
    store: Any = fx.app.state.store
    await store.claim_by_id(task_id, claimed_by_session=session_id)


def _write_log(sdd_dir: Path, session_id: str, content: str) -> Path:
    runtime = sdd_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / f"{session_id}.log"
    path.write_text(content, encoding="utf-8")
    return path


def _seed_pending_review(sdd_dir: Path, task_id: str, title: str, session_id: str, diff: str) -> Path:
    pending_dir = sdd_dir / "runtime" / "pending_approvals"
    pending_dir.mkdir(parents=True, exist_ok=True)
    path = pending_dir / f"{task_id}.json"
    path.write_text(
        json.dumps(
            {
                "task_id": task_id,
                "task_title": title,
                "session_id": session_id,
                "diff": diff,
                "test_summary": "1 passed",
                "nonce": "deadbeef" * 4,
            }
        ),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Controls: already-closed paths on main
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
async def test_static_bearer_rejects_spoofed_tenant_header(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """Control (F1): static bearer binds to default and refuses spoofed X-Tenant-Id."""
    cred = _credential(fx, "legacy_bearer")

    create_resp = await client.post(
        "/tasks",
        headers=cred.crossing_headers(TENANT_A),
        json={"title": "spoofed", "description": "must fail", "role": "backend"},
    )
    list_resp = await client.get("/tasks", headers=cred.crossing_headers(TENANT_B))

    assert create_resp.status_code == 403
    assert list_resp.status_code == 403


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", READ_CREDENTIALS)
async def test_dashboard_task_detail_rejects_other_tenants_task(
    fx: Fixture,
    client: AsyncClient,
    credential_name: str,
) -> None:
    """Control (R2 task_detail): GET /dashboard/tasks/{id} refuses cross-tenant reads."""
    cred = _credential(fx, credential_name)

    resp = await client.get(f"/dashboard/tasks/{fx.task_b_id}", headers=cred.crossing_headers())

    assert resp.status_code in REJECTION_STATUSES


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", READ_CREDENTIALS)
async def test_dashboard_task_trace_rejects_other_tenants_task(
    fx: Fixture,
    client: AsyncClient,
    credential_name: str,
) -> None:
    """Control (R2 task_trace): GET /dashboard/tasks/{id}/trace refuses cross-tenant reads."""
    cred = _credential(fx, credential_name)

    resp = await client.get(f"/dashboard/tasks/{fx.task_b_id}/trace", headers=cred.crossing_headers())

    assert resp.status_code in REJECTION_STATUSES


# ---------------------------------------------------------------------------
# Agent session routes: kill, logs, stream, heartbeat
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", ["sso_operator", "legacy_bearer"])
async def test_agent_kill_rejects_other_tenants_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    credential_name: str,
) -> None:
    """POST /agents/{session_id}/kill refuses sessions owned by another tenant."""
    await _bind_session(fx, "sess-tenant-b", fx.task_b_id)
    cred = _credential(fx, credential_name)

    resp = await client.post("/agents/sess-tenant-b/kill", headers=cred.headers)

    assert resp.status_code in REJECTION_STATUSES, f"{credential_name} killed tenant-b session: {resp.status_code}"
    assert not (sdd_dir / "runtime" / "sess-tenant-b.kill").exists()


@pytest.mark.anyio()
async def test_agent_kill_rejects_unattributed_session_for_named_tenant(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """A caller bound to a named tenant cannot kill an unattributed session."""
    cred = _credential(fx, "sso_operator")

    resp = await client.post("/agents/unattributed-sess-99/kill", headers=cred.headers)

    assert resp.status_code in REJECTION_STATUSES
    assert not (sdd_dir / "runtime" / "unattributed-sess-99.kill").exists()


@pytest.mark.anyio()
async def test_agent_kill_allows_own_tenant_session_and_admin_override(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Positive control: operator kills own tenant's session; admin selects tenant B."""
    await _bind_session(fx, "sess-tenant-a", fx.task_a_id)
    await _bind_session(fx, "sess-tenant-b", fx.task_b_id)

    op = _credential(fx, "sso_operator")
    own_resp = await client.post("/agents/sess-tenant-a/kill", headers=op.headers)
    assert own_resp.status_code == 200
    assert own_resp.json()["kill_requested"] is True
    assert (sdd_dir / "runtime" / "sess-tenant-a.kill").exists()

    admin = _sso_credential(fx.app, "sso-admin-default", AuthRole.ADMIN, DEFAULT_TENANT_ID)
    admin_resp = await client.post(
        "/agents/sess-tenant-b/kill",
        headers=admin.crossing_headers(TENANT_B),
    )
    assert admin_resp.status_code == 200
    assert (sdd_dir / "runtime" / "sess-tenant-b.kill").exists()


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", ["sso_viewer", "sso_operator", "legacy_bearer"])
async def test_agent_logs_rejects_other_tenants_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    credential_name: str,
) -> None:
    """GET /agents/{session_id}/logs refuses reading another tenant's agent log."""
    await _bind_session(fx, "sess-tenant-b", fx.task_b_id)
    _write_log(sdd_dir, "sess-tenant-b", "TOP-SECRET-TENANT-B-LOG\n")
    cred = _credential(fx, credential_name)

    resp = await client.get("/agents/sess-tenant-b/logs", headers=cred.headers)

    assert resp.status_code in REJECTION_STATUSES, f"{credential_name} read tenant-b logs: {resp.status_code}"
    assert "TOP-SECRET-TENANT-B-LOG" not in resp.text


@pytest.mark.anyio()
async def test_agent_logs_allows_own_tenant_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Positive control: viewer reads its own tenant's agent log."""
    await _bind_session(fx, "sess-tenant-a", fx.task_a_id)
    _write_log(sdd_dir, "sess-tenant-a", "TENANT-A-LOG-LINE\n")
    cred = _credential(fx, "sso_viewer")

    resp = await client.get("/agents/sess-tenant-a/logs", headers=cred.headers)

    assert resp.status_code == 200
    assert "TENANT-A-LOG-LINE" in resp.json()["content"]


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", ["sso_viewer", "sso_operator", "legacy_bearer"])
async def test_agent_stream_rejects_other_tenants_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    credential_name: str,
) -> None:
    """GET /agents/{session_id}/stream refuses opening another tenant's SSE stream."""
    from bernstein.core.routes import agents as agents_routes

    monkeypatch.setattr(agents_routes, "_MAX_IDLE_TICKS", 1)
    monkeypatch.setattr(agents_routes, "_POLL_INTERVAL", 0.01)
    await _bind_session(fx, "sess-tenant-b", fx.task_b_id)
    _write_log(sdd_dir, "sess-tenant-b", "TENANT-B-STREAM-SECRET\n")
    cred = _credential(fx, credential_name)

    resp = await client.get("/agents/sess-tenant-b/stream", headers=cred.headers)

    assert resp.status_code in REJECTION_STATUSES, f"{credential_name} opened tenant-b stream: {resp.status_code}"
    assert "TENANT-B-STREAM-SECRET" not in resp.text


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", ["sso_operator", "legacy_bearer"])
async def test_agent_heartbeat_rejects_other_tenants_agent(
    fx: Fixture,
    client: AsyncClient,
    credential_name: str,
) -> None:
    """POST /agents/{agent_id}/heartbeat refuses mutating another tenant's session."""
    store: Any = fx.app.state.store
    await _bind_session(fx, "agent-tenant-b", fx.task_b_id)
    store.heartbeat("agent-tenant-b", "backend", "working")
    cred = _credential(fx, credential_name)

    resp = await client.post(
        "/agents/agent-tenant-b/heartbeat",
        headers=cred.headers,
        json={"role": "backend", "status": "dead"},
    )

    assert resp.status_code in REJECTION_STATUSES, f"{credential_name} mutated tenant-b heartbeat: {resp.status_code}"
    assert store.agents["agent-tenant-b"].status == "working"


@pytest.mark.anyio()
async def test_agent_heartbeat_binds_new_agent_to_callers_tenant(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """A new agent registered via heartbeat is bound to the caller's tenant."""
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    create_resp = await client.post(
        "/agents/fresh-agent-a/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    assert create_resp.status_code == 200

    hijack_resp = await client.post(
        "/agents/fresh-agent-a/heartbeat",
        headers=legacy.headers,
        json={"role": "backend", "status": "dead"},
    )
    assert hijack_resp.status_code in REJECTION_STATUSES
    assert fx.app.state.store.agents["fresh-agent-a"].status == "working"


# ---------------------------------------------------------------------------
# Approvals routes: list, approve, reject, queue, resolve, live-fragment
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", ["sso_viewer", "legacy_bearer"])
async def test_approvals_list_hides_other_tenants_pending(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    credential_name: str,
) -> None:
    """GET /approvals returns only pending approvals within the caller's tenant."""
    workdir = sdd_dir.parent
    monkeypatch.chdir(workdir)
    _seed_pending_review(sdd_dir, fx.task_a_id, "Tenant A review", "sess-a", "+tenant-a-diff")
    _seed_pending_review(sdd_dir, fx.task_b_id, "Tenant B review", "sess-b", "+tenant-b-secret-diff")
    _seed_pending_review(sdd_dir, fx.task_default_id, "Default review", "sess-def", "+default-diff")
    write_pending_sentinel(workdir, fx.task_b_id, ApprovalSpec(prompt="Secret tenant B deploy?"))

    cred = _credential(fx, credential_name)
    resp = await client.get("/approvals", headers=cred.headers)

    assert resp.status_code == 200
    body = resp.text
    assert fx.task_b_id not in body
    assert "tenant-b-secret-diff" not in body
    assert "Secret tenant B deploy?" not in body
    returned_ids = {item["task_id"] for item in resp.json()["pending"]}
    expected_own = fx.task_a_id if credential_name == "sso_viewer" else fx.task_default_id
    assert expected_own in returned_ids


@pytest.mark.anyio()
@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_approvals_decision_refuses_other_tenants_task(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """POST /approvals/{task_id}/approve|reject refuses tasks outside the caller's tenant."""
    monkeypatch.chdir(sdd_dir.parent)
    pending_path = _seed_pending_review(sdd_dir, fx.task_b_id, "Tenant B review", "sess-b", "+diff")
    cred = _credential(fx, "legacy_bearer")

    resp = await client.post(
        f"/approvals/{fx.task_b_id}/{action}",
        headers=cred.headers,
        json={"reason": "cross-tenant attempt"},
    )

    assert resp.status_code in REJECTION_STATUSES
    assert pending_path.exists(), "refused decision must not delete the pending file"
    assert not (sdd_dir / "runtime" / "approvals" / f"{fx.task_b_id}.approved").exists()
    assert not (sdd_dir / "runtime" / "approvals" / f"{fx.task_b_id}.rejected").exists()


@pytest.mark.anyio()
async def test_approvals_decision_allows_own_tenant_task(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control: default-bound operator can approve its own default-tenant task."""
    monkeypatch.chdir(sdd_dir.parent)
    _seed_pending_review(sdd_dir, fx.task_default_id, "Default review", "sess-def", "+diff")
    cred = _credential(fx, "legacy_bearer")

    resp = await client.post(
        f"/approvals/{fx.task_default_id}/approve",
        headers=cred.headers,
        json={"reason": "verified"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"
    assert (sdd_dir / "runtime" / "approvals" / f"{fx.task_default_id}.approved").exists()


@pytest.mark.anyio()
async def test_approvals_queue_and_resolve_enforce_tenant_scope(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """GET /approvals/queue, /live-fragment, and POST /{id}/resolve respect tenant scope."""
    await _bind_session(fx, "sess-q-a", fx.task_a_id)
    await _bind_session(fx, "sess-q-b", fx.task_b_id)
    reset_default_queue()
    queue = get_default_queue(base_dir=sdd_dir / "runtime" / "queue_approvals")
    try:
        ap_a = QueuedApproval(session_id="sess-q-a", agent_role="backend", tool_name="bash", tool_args={"cmd": "ls"})
        ap_b = QueuedApproval(
            session_id="sess-q-b",
            agent_role="security",
            tool_name="bash",
            tool_args={"cmd": "secret-tenant-b-cmd"},
        )
        queue.push(ap_a)
        queue.push(ap_b)

        viewer_a = _credential(fx, "sso_viewer")
        q_resp = await client.get("/approvals/queue", headers=viewer_a.headers)
        assert q_resp.status_code == 200
        assert ap_b.id not in q_resp.text
        assert ap_b.nonce_hex not in q_resp.text
        assert "secret-tenant-b-cmd" not in q_resp.text
        assert [row["id"] for row in q_resp.json()["pending"]] == [ap_a.id]

        frag_resp = await client.get("/approvals/live-fragment", headers=viewer_a.headers)
        assert frag_resp.status_code == 200
        assert ap_b.id not in frag_resp.text
        assert ap_b.nonce_hex not in frag_resp.text
        assert ap_a.id in frag_resp.text

        legacy = _credential(fx, "legacy_bearer")
        res_resp = await client.post(
            f"/approvals/{ap_b.id}/resolve",
            headers=legacy.headers,
            json={"decision": "allow", "nonce": ap_b.nonce_hex, "reason": "cross-tenant"},
        )
        assert res_resp.status_code in REJECTION_STATUSES
        assert queue.get(ap_b.id) is not None
    finally:
        reset_default_queue()


# ---------------------------------------------------------------------------
# A2A task routes: read, artifact add, send
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
@pytest.mark.parametrize("credential_name", READ_CREDENTIALS)
async def test_a2a_get_task_rejects_other_tenants_task(
    fx: Fixture,
    client: AsyncClient,
    credential_name: str,
) -> None:
    """GET /a2a/tasks/{id} refuses reading an A2A task linked to another tenant."""
    handler: Any = fx.app.state.a2a_handler
    a2a_b = handler.create_task(sender="peer-b", message="tenant B secret prompt", role="backend")
    handler.link_bernstein_task(a2a_b.id, fx.task_b_id)
    cred = _credential(fx, credential_name)

    resp = await client.get(f"/a2a/tasks/{a2a_b.id}", headers=cred.headers)

    assert resp.status_code in REJECTION_STATUSES, f"{credential_name} read tenant-b A2A task: {resp.status_code}"
    assert "tenant B secret prompt" not in resp.text


@pytest.mark.anyio()
async def test_a2a_get_task_allows_own_tenant_task(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """Positive control: tenant-a viewer reads tenant-a A2A task."""
    handler: Any = fx.app.state.a2a_handler
    a2a_a = handler.create_task(sender="peer-a", message="tenant A prompt", role="backend")
    handler.link_bernstein_task(a2a_a.id, fx.task_a_id)
    cred = _credential(fx, "sso_viewer")

    resp = await client.get(f"/a2a/tasks/{a2a_a.id}", headers=cred.headers)

    assert resp.status_code == 200
    assert resp.json()["id"] == a2a_a.id


@pytest.mark.anyio()
async def test_a2a_add_artifact_rejects_other_tenants_task(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """POST /a2a/tasks/{id}/artifacts refuses attaching artifacts to another tenant's task."""
    handler: Any = fx.app.state.a2a_handler
    a2a_b = handler.create_task(sender="peer-b", message="tenant B prompt", role="backend")
    handler.link_bernstein_task(a2a_b.id, fx.task_b_id)
    cred = _credential(fx, "legacy_bearer")

    resp = await client.post(
        f"/a2a/tasks/{a2a_b.id}/artifacts",
        headers=cred.headers,
        json={"name": "injected.txt", "data": "poisoned", "content_type": "text/plain"},
    )

    assert resp.status_code in REJECTION_STATUSES
    assert handler.get_task(a2a_b.id).artifacts == []


@pytest.mark.anyio()
async def test_a2a_add_artifact_allows_own_tenant_task(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """Positive control: default-bound caller attaches artifact to own default-tenant A2A task."""
    handler: Any = fx.app.state.a2a_handler
    a2a_def = handler.create_task(sender="peer-def", message="default prompt", role="backend")
    handler.link_bernstein_task(a2a_def.id, fx.task_default_id)
    cred = _credential(fx, "legacy_bearer")

    resp = await client.post(
        f"/a2a/tasks/{a2a_def.id}/artifacts",
        headers=cred.headers,
        json={"name": "ok.txt", "data": "clean", "content_type": "text/plain"},
    )

    assert resp.status_code == 201
    assert len(handler.get_task(a2a_def.id).artifacts) == 1


@pytest.mark.anyio()
async def test_a2a_send_task_rejects_mismatched_tenant_header(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """POST /a2a/tasks/send refuses a mismatched X-Tenant-Id header."""
    cred = _credential(fx, "legacy_bearer")
    before = _tenant_task_ids(fx, TENANT_B)

    resp = await client.post(
        "/a2a/tasks/send",
        headers=cred.crossing_headers(TENANT_B),
        json={"sender": "peer", "message": "spoofed tenant", "role": "backend"},
    )

    assert resp.status_code in REJECTION_STATUSES
    assert _tenant_task_ids(fx, TENANT_B) == before


@pytest.mark.anyio()
async def test_a2a_jsonrpc_tasks_get_rejects_other_tenants_task(
    fx: Fixture,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """JSON-RPC POST /a2a/v1 tasks/get refuses another tenant's A2A task and allows own."""
    monkeypatch.setenv("BERNSTEIN_A2A_SERVER_ENABLED", "1")
    monkeypatch.setenv("BERNSTEIN_A2A_API_KEYS", "peer=key-peer")
    fx.app.state.a2a_server_auth = None
    handler: Any = fx.app.state.a2a_handler
    a2a_def = handler.create_task(sender="peer-def", message="rpc default ok", role="backend")
    handler.link_bernstein_task(a2a_def.id, fx.task_default_id)
    a2a_b = handler.create_task(sender="peer-b", message="rpc tenant-b secret", role="backend", tenant_id=TENANT_B)
    handler.link_bernstein_task(a2a_b.id, fx.task_b_id)
    cred = _credential(fx, "legacy_bearer")
    headers = {**cred.headers, "X-API-Key": "key-peer"}

    denied = await client.post(
        "/a2a/v1",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": a2a_b.id}},
    )
    allowed = await client.post(
        "/a2a/v1",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": a2a_def.id}},
    )

    assert denied.status_code == 200
    payload = denied.json()
    assert "error" in payload
    assert payload["error"]["code"] == -32001
    assert "rpc tenant-b secret" not in denied.text

    assert allowed.status_code == 200
    allowed_payload = allowed.json()
    assert "result" in allowed_payload
    assert allowed_payload["result"]["id"] == a2a_def.id


# ---------------------------------------------------------------------------
# Central route-table coverage: sibling routes & /api/v1 mirrors
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
async def test_sibling_session_and_task_routes_enforced_centrally(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Central principal gate covers session peek/send, review-board, missions, and /api/v1."""
    await _bind_session(fx, "sess-sib-b", fx.task_b_id)
    _write_log(sdd_dir, "sess-sib-b", "SIBLING-SECRET\n")
    handler: Any = fx.app.state.a2a_handler
    a2a_b = handler.create_task(sender="peer-b", message="v1 secret", role="backend")
    handler.link_bernstein_task(a2a_b.id, fx.task_b_id)

    viewer_a = _credential(fx, "sso_viewer")
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    assert (await client.get("/sessions/sess-sib-b/peek", headers=viewer_a.headers)).status_code in REJECTION_STATUSES
    assert (await client.get("/dashboard/peek/sess-sib-b", headers=viewer_a.headers)).status_code in REJECTION_STATUSES
    assert (
        await client.get("/dashboard/peek?s1=sess-sib-b", headers=viewer_a.headers)
    ).status_code in REJECTION_STATUSES
    assert (
        await client.post("/sessions/sess-sib-b/send", headers=legacy.headers, json={"text": "hi"})
    ).status_code in REJECTION_STATUSES
    assert (
        await client.get(f"/review-board/runs/run-1/evidence/{fx.task_b_id}", headers=viewer_a.headers)
    ).status_code in REJECTION_STATUSES
    assert (
        await client.get(f"/missions/m-1/evidence/{fx.task_b_id}", headers=viewer_a.headers)
    ).status_code in REJECTION_STATUSES
    # /api/v1 parity
    assert (
        await client.get("/api/v1/agents/sess-sib-b/logs", headers=viewer_a.headers)
    ).status_code in REJECTION_STATUSES
    assert (await client.post("/api/v1/agents/sess-sib-b/kill", headers=op_a.headers)).status_code in REJECTION_STATUSES
    assert (
        await client.get(f"/api/v1/a2a/tasks/{a2a_b.id}", headers=viewer_a.headers)
    ).status_code in REJECTION_STATUSES
    assert (
        await client.post(
            f"/api/v1/approvals/{fx.task_b_id}/approve",
            headers=legacy.headers,
            json={"reason": "v1"},
        )
    ).status_code in REJECTION_STATUSES


# ---------------------------------------------------------------------------
# Constant-time compare in re-exported BearerAuthMiddleware
# ---------------------------------------------------------------------------


def test_bearer_auth_middleware_uses_constant_time_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-exported BearerAuthMiddleware compares bearer tokens with hmac.compare_digest."""
    calls: list[tuple[str, str]] = []
    real_compare = hmac.compare_digest

    def _spy(a: Any, b: Any) -> bool:
        calls.append((str(a), str(b)))
        return bool(real_compare(a, b))

    monkeypatch.setattr(hmac, "compare_digest", _spy)

    app = FastAPI()
    app.add_middleware(BearerAuthMiddleware, auth_token="expected-secret")

    @app.get("/tasks")
    async def tasks() -> dict[str, str]:
        return {"ok": "yes"}

    client = TestClient(app)
    bad = client.get("/tasks", headers={"Authorization": "Bearer wrong-secret"})
    good = client.get("/tasks", headers={"Authorization": "Bearer expected-secret"})

    assert bad.status_code == 403
    assert good.status_code == 200
    assert ("wrong-secret", "expected-secret") in calls
    assert ("expected-secret", "expected-secret") in calls
