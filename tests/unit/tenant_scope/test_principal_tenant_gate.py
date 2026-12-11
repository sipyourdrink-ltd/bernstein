"""HTTP-layer regression coverage for central principal tenant scoping.

Verifies principal-bound tenant isolation across task, session, approval, A2A,
identity, SCIM, plan, ACP, and handoff route surfaces on the real ``create_app``
stack with authentication enabled:

- Agent session endpoints (``/agents/{session_id}/kill``, ``/logs``, ``/stream``,
  ``/agents/{agent_id}/heartbeat``), including protection against unowned-session
  rebinding, session-id pre-registration, cross-tenant claim/steer binding, and
  cross-session agent token heartbeats, plus task-derived tenant binding for
  spawner-minted tokens
- Approval endpoints (``/approvals``, ``/approvals/{task_id}/approve``,
  ``/approvals/{task_id}/reject``, ``/approvals/queue``,
  ``/approvals/{approval_id}/resolve``, ``/approvals/live-fragment``)
- A2A endpoints (``/a2a/tasks/{a2a_task_id}``, ``/artifacts``, ``/send``, and
  JSON-RPC ``/a2a/v1`` ``tasks/get``)
- Identity, SCIM, plan, ACP run, and handoff endpoints (``/identities``,
  ``/scim/v2/Users``, ``/plans``, ``/acp/v0/runs``, ``/handoff/{token}``)
- Route-table-derived coverage for ``/sessions/{session_id}/peek``,
  ``/sessions/{session_id}/send``, ``/dashboard/peek``, ``/review-board``,
  ``/missions``, ``/api/v1/*`` mirrors, dynamically registered routes, and an
  exhaustive parameterized-route classification check
- Constant-time bearer comparison in ``BearerAuthMiddleware`` and uniform 404
  responses across foreign and nonexistent session log lookups
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hmac
import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from bernstein.core.auth import AuthRole
from bernstein.core.models import ApprovalSpec, PlanStatus, TaskCostEstimate, TaskPlan
from bernstein.core.tenanting import DEFAULT_TENANT_ID
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bernstein.core.approval.models import PendingApproval as QueuedApproval
from bernstein.core.approval.queue import get_default_queue, reset_default_queue
from bernstein.core.handoff import HandoffTokenStore
from bernstein.core.orchestration.approval_gate import write_pending_sentinel
from bernstein.core.routes.route_table import route_path_templates
from bernstein.core.security.plan_approval import PlanStore
from bernstein.core.server.server_middleware import BearerAuthMiddleware
from tests.unit.tenant_scope.conftest import (
    READ_CREDENTIALS,
    REJECTION_STATUSES,
    TENANT_A,
    TENANT_B,
    Credential,
    Fixture,
    _agent_credential,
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
# Credential header binding and dashboard task detail/trace routes
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
async def test_static_bearer_rejects_spoofed_tenant_header(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """Static bearer credential stays bound to default and refuses mismatched X-Tenant-Id."""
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
    """GET /dashboard/tasks/{task_id} refuses tasks owned by another tenant."""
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
    """GET /dashboard/tasks/{task_id}/trace refuses tasks owned by another tenant."""
    cred = _credential(fx, credential_name)

    resp = await client.get(f"/dashboard/tasks/{fx.task_b_id}/trace", headers=cred.crossing_headers())

    assert resp.status_code in REJECTION_STATUSES


# ---------------------------------------------------------------------------
# Agent session routes: kill, logs, stream, heartbeat, ownership & O(1) index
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
    """Operator kills its own tenant's session; cross-tenant admin selects tenant B explicitly."""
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


def test_task_crud_session_kill_publishes_to_the_bound_tenant(tmp_path: Path) -> None:
    from fastapi import Request

    from bernstein.core.routes.task_crud import agent_kill
    from bernstein.core.security.tenanting import bind_request_tenant
    from bernstein.core.server import SSEBus

    app = FastAPI()
    app.state.runtime_dir = tmp_path
    bus = app.state.sse_bus = SSEBus()
    own_queue = bus.subscribe(tenant_id=TENANT_A)
    other_queue = bus.subscribe(tenant_id=TENANT_B)
    request = Request({"type": "http", "app": app, "headers": []})
    bind_request_tenant(request, TENANT_A)

    assert agent_kill("fixture-session", request).kill_requested
    assert "event: session_kill" in own_queue.get_nowait()
    assert other_queue.empty()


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
    """Viewer reads its own tenant's agent log."""
    await _bind_session(fx, "sess-tenant-a", fx.task_a_id)
    _write_log(sdd_dir, "sess-tenant-a", "TENANT-A-LOG-LINE\n")
    cred = _credential(fx, "sso_viewer")

    resp = await client.get("/agents/sess-tenant-a/logs", headers=cred.headers)

    assert resp.status_code == 200
    assert "TENANT-A-LOG-LINE" in resp.json()["content"]


@pytest.mark.anyio()
async def test_default_principal_sees_identical_404_for_foreign_and_missing_session_logs(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Default-tenant caller receives identical 404 wording for foreign and nonexistent sessions."""
    await _bind_session(fx, "sess-foreign-b", fx.task_b_id)
    _write_log(sdd_dir, "sess-foreign-b", "TENANT-B-ONLY\n")
    legacy = _credential(fx, "legacy_bearer")

    foreign_resp = await client.get("/agents/sess-foreign-b/logs", headers=legacy.headers)
    missing_resp = await client.get("/agents/nope-missing/logs", headers=legacy.headers)

    assert foreign_resp.status_code == 404
    assert missing_resp.status_code == 404
    assert foreign_resp.json() == {"detail": "No log for session 'sess-foreign-b'"}
    assert missing_resp.json() == {"detail": "No log for session 'nope-missing'"}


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
async def test_agent_heartbeat_allows_authoritatively_owned_named_tenant_session(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """A session bound to tenant A via a claimed task accepts tenant-A heartbeats and rejects others."""
    await _bind_session(fx, "claimed-agent-a", fx.task_a_id)
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    ok_resp = await client.post(
        "/agents/claimed-agent-a/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    assert ok_resp.status_code == 200
    assert fx.app.state.store.agents["claimed-agent-a"].tenant_id == TENANT_A

    cross_tenant_resp = await client.post(
        "/agents/claimed-agent-a/heartbeat",
        headers=legacy.headers,
        json={"role": "backend", "status": "dead"},
    )
    assert cross_tenant_resp.status_code in REJECTION_STATUSES
    assert fx.app.state.store.agents["claimed-agent-a"].status == "working"


@pytest.mark.anyio()
async def test_agent_heartbeat_cannot_rebind_existing_unowned_default_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """A named-tenant principal cannot rebind or stop a pre-existing task-less default session."""
    store: Any = fx.app.state.store
    store.heartbeat("orph-1", "backend", "working")
    _write_log(sdd_dir, "orph-1", "DEFAULT-ORPHAN-LOG\n")

    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    rebind_resp = await client.post(
        "/agents/orph-1/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    assert rebind_resp.status_code == 404
    assert store.agents["orph-1"].tenant_id is None

    kill_resp = await client.post("/agents/orph-1/kill", headers=op_a.headers)
    assert kill_resp.status_code == 404
    assert not (sdd_dir / "runtime" / "orph-1.kill").exists()

    default_logs = await client.get("/agents/orph-1/logs", headers=legacy.headers)
    assert default_logs.status_code == 200
    assert "DEFAULT-ORPHAN-LOG" in default_logs.json()["content"]


@pytest.mark.anyio()
async def test_agent_heartbeat_cannot_preregister_unowned_or_foreign_session_id(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Named-tenant and agent-JWT callers cannot pre-register unowned or another session's ID via heartbeat."""
    store: Any = fx.app.state.store
    op_a = _credential(fx, "sso_operator")

    # 1. Named tenant tries to pre-register an unused ID before tenant B uses it.
    prereg_resp = await client.post(
        "/agents/predictable-sess-b/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    assert prereg_resp.status_code == 404
    assert "predictable-sess-b" not in store.agents

    # Tenant B later claims its task with that ID and accesses it cleanly (no {A, B} DoS).
    await _bind_session(fx, "predictable-sess-b", fx.task_b_id)
    _write_log(sdd_dir, "predictable-sess-b", "TENANT-B-OWNED\n")
    op_b = _sso_credential(fx.app, "sso-op-b", AuthRole.OPERATOR, TENANT_B)
    b_hb = await client.post(
        "/agents/predictable-sess-b/heartbeat",
        headers=op_b.headers,
        json={"role": "backend", "status": "working"},
    )
    b_logs = await client.get("/agents/predictable-sess-b/logs", headers=op_b.headers)
    assert b_hb.status_code == 200
    assert b_logs.status_code == 200
    assert "TENANT-B-OWNED" in b_logs.json()["content"]

    # 2. Agent JWT (holding agents:write) for session A1 cannot heartbeat a sibling session ID even in its own tenant.
    await _bind_session(fx, "sess-sibling-a2", fx.task_a_id)
    id_store: Any = fx.app.state.identity_store
    _, tok_a1 = id_store.create_identity(
        "sess-own-a1",
        "manager",
        extra_permissions=frozenset({"agents:write"}),
        metadata={"tenant_id": TENANT_A},
        task_ids=[fx.task_a_id],
    )
    cred_a1 = Credential(name="sess-own-a1", token=tok_a1)
    wrong_id_hb = await client.post(
        "/agents/sess-sibling-a2/heartbeat",
        headers=cred_a1.headers,
        json={"role": "manager", "status": "working"},
    )
    own_id_hb = await client.post(
        "/agents/sess-own-a1/heartbeat",
        headers=cred_a1.headers,
        json={"role": "manager", "status": "working"},
    )
    assert wrong_id_hb.status_code == 404
    assert own_id_hb.status_code == 200


@pytest.mark.anyio()
async def test_named_tenant_spawner_agent_jwt_heartbeats_own_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Spawner-minted agent JWT (task_ids set, default credential.tenant_id) heartbeats in task's tenant."""
    id_store: Any = fx.app.state.identity_store
    _, raw_token = id_store.create_identity(
        "sess-spawner-a",
        "manager",
        extra_permissions=frozenset({"agents:write", "agents:read"}),
        task_ids=[fx.task_a_id],
        metadata={"source": "spawner", "run_id": "run-1"},
    )
    spawner_cred = Credential(name="sess-spawner-a", token=raw_token)
    _write_log(sdd_dir, "sess-spawner-a", "SPAWNER-TENANT-A-LOG\n")

    hb_resp = await client.post(
        "/agents/sess-spawner-a/heartbeat",
        headers=spawner_cred.headers,
        json={"role": "manager", "status": "working"},
    )
    assert hb_resp.status_code == 200
    assert fx.app.state.store.agents["sess-spawner-a"].tenant_id == TENANT_A

    viewer_a = _credential(fx, "sso_viewer")
    legacy = _credential(fx, "legacy_bearer")
    assert (await client.get("/agents/sess-spawner-a/logs", headers=viewer_a.headers)).status_code == 200
    assert (await client.get("/agents/sess-spawner-a/logs", headers=legacy.headers)).status_code == 404


@pytest.mark.anyio()
async def test_session_lookup_uses_o1_index_without_full_task_scan(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session ownership resolution uses TaskStore.session_task_ids without scanning list_tasks()."""
    await _bind_session(fx, "sess-indexed-a", fx.task_a_id)
    _write_log(sdd_dir, "sess-indexed-a", "INDEXED-OK\n")

    def _forbid_full_scan(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise AssertionError("full store.list_tasks() scan must not run on session lookup")

    monkeypatch.setattr(fx.app.state.store, "list_tasks", _forbid_full_scan)

    op_a = _credential(fx, "sso_operator")
    hb = await client.post(
        "/agents/sess-indexed-a/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    logs = await client.get("/agents/sess-indexed-a/logs", headers=op_a.headers)
    assert hb.status_code == 200
    assert logs.status_code == 200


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
    """Default-bound operator approves its own default-tenant task."""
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
# A2A task routes: read, artifact add, send, JSON-RPC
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
    """Tenant-A viewer reads its own tenant's A2A task."""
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
    """Default-bound caller attaches artifact to its own default-tenant A2A task."""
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
# Identities, SCIM, Plans, ACP runs, and Handoff tokens
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
async def test_identities_and_scim_enforce_tenant_scope(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """/identities and /scim/v2/Users enforce tenant scope on list, read, audit, and revoke/delete."""
    id_store: Any = fx.app.state.identity_store
    id_a, _ = id_store.create_identity(
        "id-tenant-a", "backend", metadata={"tenant_id": TENANT_A}, task_ids=[fx.task_a_id]
    )
    id_b, _ = id_store.create_identity(
        "id-tenant-b", "backend", metadata={"tenant_id": TENANT_B}, task_ids=[fx.task_b_id]
    )

    viewer_a = _credential(fx, "sso_viewer")
    op_a = _credential(fx, "sso_operator")
    admin_a = _sso_credential(fx.app, "sso-admin-a", AuthRole.ADMIN, TENANT_A)

    list_resp = await client.get("/identities", headers=viewer_a.headers)
    assert list_resp.status_code == 200
    listed_ids = {row["id"] for row in list_resp.json()["identities"]}
    assert id_a.id in listed_ids
    assert id_b.id not in listed_ids

    assert (await client.get(f"/identities/{id_a.id}", headers=viewer_a.headers)).status_code == 200
    assert (await client.get(f"/identities/{id_b.id}", headers=viewer_a.headers)).status_code == 404
    assert (await client.get(f"/identities/{id_b.id}/audit", headers=viewer_a.headers)).status_code == 404
    assert (await client.post(f"/identities/{id_b.id}/revoke", headers=op_a.headers)).status_code in REJECTION_STATUSES

    scim_list = await client.get("/scim/v2/Users", headers=admin_a.headers)
    assert scim_list.status_code == 200
    scim_ids = {row["id"] for row in scim_list.json()["Resources"]}
    assert id_a.id in scim_ids
    assert id_b.id not in scim_ids

    assert (await client.get(f"/scim/v2/Users/{id_a.id}", headers=admin_a.headers)).status_code == 200
    scim_denied = await client.get(f"/scim/v2/Users/{id_b.id}", headers=admin_a.headers)
    assert scim_denied.status_code == 404
    assert "scim+json" in scim_denied.headers.get("content-type", "")
    assert (await client.delete(f"/scim/v2/Users/{id_b.id}", headers=admin_a.headers)).status_code == 404


@pytest.mark.anyio()
async def test_plans_acp_runs_and_handoff_enforce_tenant_scope(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """/plans, /acp/v0/runs, /acp/v0/agents/bernstein, and /handoff/{token} enforce tenant scope."""
    # 1. Plans
    plan_store = PlanStore(sdd_dir)
    fx.app.state.plan_store = plan_store
    plan_a = TaskPlan(
        id="plan-a",
        goal="Tenant A goal",
        status=PlanStatus.PENDING,
        task_estimates=[TaskCostEstimate(task_id=fx.task_a_id, title="A", role="backend")],
    )
    plan_b = TaskPlan(
        id="plan-b",
        goal="Tenant B secret goal",
        status=PlanStatus.PENDING,
        task_estimates=[TaskCostEstimate(task_id=fx.task_b_id, title="B", role="backend")],
    )
    plan_store.save_plan(plan_a)
    plan_store.save_plan(plan_b)

    viewer_a = _credential(fx, "sso_viewer")
    op_a = _credential(fx, "sso_operator")

    plans_resp = await client.get("/plans", headers=viewer_a.headers)
    assert plans_resp.status_code == 200
    assert [p["id"] for p in plans_resp.json()] == ["plan-a"]
    assert (await client.get("/plans/plan-a", headers=viewer_a.headers)).status_code == 200
    assert (await client.get("/plans/plan-b", headers=viewer_a.headers)).status_code == 404
    assert (await client.post("/plans/plan-b/approve", headers=op_a.headers)).status_code in REJECTION_STATUSES
    assert (await client.post("/plans/plan-b/reject", headers=op_a.headers)).status_code in REJECTION_STATUSES

    # 2. ACP static discovery + run scoping
    acp_agent_resp = await client.get("/acp/v0/agents/bernstein", headers=viewer_a.headers)
    assert acp_agent_resp.status_code == 200

    admin_b = _sso_credential(fx.app, "sso-admin-b-acp", AuthRole.ADMIN, TENANT_B)
    create_run_b = await client.post(
        "/acp/v0/runs",
        headers=admin_b.headers,
        json={"agent_id": "bernstein", "input": "Tenant B secret ACP prompt", "role": "backend"},
    )
    assert create_run_b.status_code == 201
    run_b_id = create_run_b.json()["run_id"]

    assert (await client.get(f"/acp/v0/runs/{run_b_id}", headers=viewer_a.headers)).status_code == 404
    assert (await client.delete(f"/acp/v0/runs/{run_b_id}", headers=op_a.headers)).status_code in REJECTION_STATUSES
    assert (await client.get(f"/acp/v0/runs/{run_b_id}", headers=admin_b.headers)).status_code == 200

    # 3. Handoff token: foreign tenant gets 404 WITHOUT burning the single-use token
    workdir = sdd_dir.parent
    await _bind_session(fx, "sess-handoff-b", fx.task_b_id)
    issued = HandoffTokenStore(workdir).issue(session_id="sess-handoff-b", task_id=fx.task_b_id)

    denied_handoff = await client.get(f"/handoff/{issued.token}", headers=viewer_a.headers)
    assert denied_handoff.status_code == 404
    assert HandoffTokenStore(workdir).get(issued.token) is not None
    assert HandoffTokenStore(workdir).get(issued.token).claimed is False  # type: ignore[union-attr]

    op_b = _sso_credential(fx.app, "sso-op-b-handoff", AuthRole.OPERATOR, TENANT_B)
    allowed_handoff = await client.get(f"/handoff/{issued.token}", headers=op_b.headers)
    assert allowed_handoff.status_code == 200
    assert allowed_handoff.json()["session_id"] == "sess-handoff-b"


# ---------------------------------------------------------------------------
# Central route-table coverage: sibling routes, /api/v1, dynamic routes & allowlist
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


@pytest.mark.anyio()
async def test_late_registered_routes_are_covered_by_tenant_gate(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """Routes registered after the first gated request invalidate cached matchers and enforce scope."""
    await _bind_session(fx, "sess-late-b", fx.task_b_id)
    viewer_a = _credential(fx, "sso_viewer")

    # Warm the route-pattern caches on an existing endpoint first.
    warm = await client.get("/agents/sess-late-b/logs", headers=viewer_a.headers)
    assert warm.status_code == 404

    @fx.app.get("/late/{session_id}/data")
    def _late_session(session_id: str) -> dict[str, str]:
        return {"leaked_session": session_id}

    @fx.app.get("/late-task/{task_id}/data")
    def _late_task(task_id: str) -> dict[str, str]:
        return {"leaked_task": task_id}

    late_sess_resp = await client.get("/late/sess-late-b/data", headers=viewer_a.headers)
    late_task_resp = await client.get(f"/late-task/{fx.task_b_id}/data", headers=viewer_a.headers)

    assert late_sess_resp.status_code == 404
    assert late_task_resp.status_code == 404


@pytest.mark.anyio()
async def test_every_parameterized_route_is_classified_for_tenant_scope(fx: Fixture) -> None:
    """Every parameterized route in create_app() must be covered by tenant_gate or explicitly classified."""
    param_re = re.compile(r"\{(?P<name>[^{}:]+)(?::[^{}]+)?\}")
    gate_covered_params = {
        "task_id",
        "session_id",
        "agent_id",
        "a2a_task_id",
        "approval_id",
        "identity_id",
        "plan_id",
        "query_id",
    }
    gate_covered_templates = {
        "/scim/v2/Users/{user_id}",
        "/acp/v0/runs/{run_id}",
        "/handoff/{token}",
        "/review-board/runs/{run_id}",
        "/missions/{mission_id}",
        "/missions/{mission_id}/digest",
    }
    handler_scoped_templates = {
        "/administrative-runs/{run_id}",
        "/costs/{run_id}",
        "/tasks/next/{role}",
    }
    reviewed_non_tenant_templates = {
        "/acp/v0/agents/{agent_id}",
        "/claim-admission/{action}",
        "/cluster/nodes/{node_id}",
        "/cluster/nodes/{node_id}/cordon",
        "/cluster/nodes/{node_id}/drain",
        "/cluster/nodes/{node_id}/heartbeat",
        "/cluster/nodes/{node_id}/uncordon",
        "/hooks/{session_id}",
        "/observability/incident-timeline/{incident_id}",
        "/orchestrator/holds/{hold_id}",
        "/orchestrator/holds/{hold_id}/renew",
        "/quality/file-health/{file_path:path}",
        "/scim/v2/ResourceTypes/{resource_type_id}",
        "/scim/v2/Schemas/{schema_id}",
        "/sla/receipts/{receipt_id}/verify",
        "/sla/{contract_id}",
        "/sla/{contract_id}/report",
        "/ui/{full_path:path}",
        "/webhooks/trackers/{adapter}",
    }

    unclassified: list[str] = []
    for template in sorted(set(route_path_templates(fx.app))):
        stripped = re.sub(r"^/api/v\d+(?=/|$)", "", template, count=1) or "/"
        params = {m.group("name") for m in param_re.finditer(stripped)}
        if not params:
            continue
        if stripped in reviewed_non_tenant_templates or stripped in handler_scoped_templates:
            continue
        if stripped in gate_covered_templates or (params & gate_covered_params):
            continue
        unclassified.append(stripped)

    assert unclassified == [], f"Unclassified parameterized routes require tenant-scope review: {unclassified}"

    # Every {session_id} / {agent_id} route must declare its backing store, and
    # every backing store must be registered as an owner source in tenant_gate.
    from bernstein.core.security.tenant_gate import SESSION_DATA_STORES

    session_route_data_sources: dict[str, str] = {
        "/acp/v0/agents/{agent_id}": "static_discovery",
        "/agents/{agent_id}/heartbeat": "runtime_heartbeat",
        "/agents/{session_id}/kill": "runtime_log",
        "/agents/{session_id}/logs": "runtime_log",
        "/agents/{session_id}/stream": "runtime_log",
        "/dashboard/peek/{session_id}": "stream_tail_buffer",
        "/graduation/{session_id}": "graduation_store",
        "/graduation/{session_id}/promote": "graduation_store",
        "/graduation/{session_id}/record-event": "graduation_store",
        "/hooks/{session_id}": "hook_sidecar",
        "/sessions/{session_id}/peek": "stream_tail_buffer",
        "/sessions/{session_id}/send": "agent_ipc_stdin",
        "/team/{agent_id}": "team_state",
    }
    registered_owner_sources = {"static_discovery", *SESSION_DATA_STORES.keys()}
    session_templates = {
        re.sub(r"^/api/v\d+(?=/|$)", "", t, count=1) or "/"
        for t in route_path_templates(fx.app)
        if "{session_id}" in t or "{agent_id}" in t
    }
    missing_session_routes = sorted(session_templates - set(session_route_data_sources.keys()))
    assert missing_session_routes == [], f"Session routes missing data-source mapping: {missing_session_routes}"
    unregistered_stores = sorted(set(session_route_data_sources.values()) - registered_owner_sources)
    assert unregistered_stores == [], f"Session route data sources not in SESSION_DATA_STORES: {unregistered_stores}"

    # Every route accepting a session/agent/claimer/run query parameter must also be classified.
    from fastapi.routing import APIRoute

    from bernstein.core.routes.route_table import iter_route_paths

    reviewed_query_param_routes: dict[tuple[str, str], str] = {
        ("/approvals/live-fragment", "session_id"): "approval_queue_tenant_filter",
        ("/approvals/queue", "session_id"): "approval_queue_tenant_filter",
        ("/channel/queries", "agent_id"): "direct_channel_tenant_filter",
        ("/costs/token-breakdown", "session_id"): "cost_tracker_and_session_gate",
        ("/events/thread", "run"): "workspace_default_only",
        ("/tasks", "claimed_by_session"): "task_store_tenant_filter",
        ("/tasks", "parent_session_id"): "task_store_tenant_filter",
        ("/tasks/next/{role}", "claimed_by_session"): "session_binding_gate_and_task_filter",
        ("/tasks/next/{role}", "parent_session_id"): "task_store_tenant_filter",
        ("/tasks/search", "assigned_agent"): "task_store_tenant_filter",
        ("/tasks/{task_id}/claim", "claimed_by_session"): "session_binding_gate_and_task_gate",
    }
    unclassified_query_params: list[tuple[str, str]] = []
    for full_path, route in iter_route_paths(fx.app):
        if not isinstance(route, APIRoute):
            continue
        canonical = re.sub(r"^/api/v\d+(?=/|$)", "", full_path, count=1) or "/"
        for qp in route.dependant.query_params:
            pname = qp.alias or qp.name
            is_sensitive = pname in {"run", "run_id"} or any(tok in pname for tok in ("session", "agent", "claimer"))
            if is_sensitive and (canonical, pname) not in reviewed_query_param_routes:
                unclassified_query_params.append((canonical, pname))
    assert unclassified_query_params == [], (
        f"Unclassified routes with session/agent/claimer/run query params: {sorted(set(unclassified_query_params))}"
    )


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


# ---------------------------------------------------------------------------
# Session-binding scope on claim, next, claim-receipt, steer, channel, and cache
# ---------------------------------------------------------------------------


async def _create_tenant_a_task(fx: Fixture) -> str:
    from bernstein.core.server.server_models import TaskCreate

    task = await fx.app.state.store.create(
        TaskCreate(title="tenant-a work", description="scoped task", role="backend", tenant_id=TENANT_A)
    )
    return str(task.id)


@pytest.mark.anyio()
async def test_claim_refuses_preexisting_unattributed_agent_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """POST /tasks/{id}/claim refuses binding a pre-existing task-less default session."""
    store: Any = fx.app.state.store
    store.heartbeat("orph-claim-1", "backend", "working")
    _write_log(sdd_dir, "orph-claim-1", "DEFAULT-LOG-BODY\n")
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")
    tid = await _create_tenant_a_task(fx)

    claim = await client.post(
        f"/tasks/{tid}/claim",
        params={"claimed_by_session": "orph-claim-1"},
        headers=op_a.headers,
    )
    assert claim.status_code == 404
    assert (await client.get("/agents/orph-claim-1/logs", headers=op_a.headers)).status_code == 404
    assert (await client.post("/agents/orph-claim-1/kill", headers=op_a.headers)).status_code == 404
    assert not (sdd_dir / "runtime" / "orph-claim-1.kill").exists()
    default_logs = await client.get("/agents/orph-claim-1/logs", headers=legacy.headers)
    assert default_logs.status_code == 200
    assert "DEFAULT-LOG-BODY" in default_logs.json()["content"]


@pytest.mark.anyio()
async def test_claim_refuses_log_only_default_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """POST /tasks/{id}/claim refuses binding a session known only from a runtime log file."""
    _write_log(sdd_dir, "backend-1a2b3c4d", "DEFAULT-RESTART-LOG\n")
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")
    tid = await _create_tenant_a_task(fx)

    claim = await client.post(
        f"/tasks/{tid}/claim",
        params={"claimed_by_session": "backend-1a2b3c4d"},
        headers=op_a.headers,
    )
    assert claim.status_code == 404
    assert (await client.get("/agents/backend-1a2b3c4d/logs", headers=op_a.headers)).status_code == 404
    assert (await client.post("/agents/backend-1a2b3c4d/kill", headers=op_a.headers)).status_code == 404
    assert (await client.get("/agents/backend-1a2b3c4d/logs", headers=legacy.headers)).status_code == 200


@pytest.mark.anyio()
async def test_claim_refuses_foreign_tenant_and_default_owned_sessions(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Claiming with another tenant's or default's session id is refused without disrupting the owner."""
    await _bind_session(fx, "sess-b-owned", fx.task_b_id)
    _write_log(sdd_dir, "sess-b-owned", "B-LOG\n")
    op_b = _sso_credential(fx.app, "sso-op-b-claim", AuthRole.OPERATOR, TENANT_B)
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    assert (await client.get("/agents/sess-b-owned/logs", headers=op_b.headers)).status_code == 200
    tid = await _create_tenant_a_task(fx)
    claim_b = await client.post(
        f"/tasks/{tid}/claim",
        params={"claimed_by_session": "sess-b-owned"},
        headers=op_a.headers,
    )
    assert claim_b.status_code == 404
    assert (await client.get("/agents/sess-b-owned/logs", headers=op_b.headers)).status_code == 200
    assert (
        await client.post(
            "/agents/sess-b-owned/heartbeat",
            headers=op_b.headers,
            json={"role": "backend", "status": "working"},
        )
    ).status_code == 200

    # Default-created session also stays protected from named-tenant claims.
    hb_d = await client.post(
        "/agents/fresh-d-owned/heartbeat",
        headers=legacy.headers,
        json={"role": "backend", "status": "working"},
    )
    assert hb_d.status_code == 200
    claim_d = await client.post(
        f"/tasks/{tid}/claim",
        params={"claimed_by_session": "fresh-d-owned"},
        headers=op_a.headers,
    )
    assert claim_d.status_code == 404
    assert (
        await client.post(
            "/agents/fresh-d-owned/heartbeat",
            headers=legacy.headers,
            json={"role": "backend", "status": "working"},
        )
    ).status_code == 200


@pytest.mark.anyio()
async def test_claim_batch_and_sibling_bind_routes_refuse_foreign_sessions(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """claim-batch, next, claim-receipt, agent-JWT claim, and steer refuse cross-tenant session ids."""
    store: Any = fx.app.state.store
    store.heartbeat("orph-batch-2", "backend", "working")
    _write_log(sdd_dir, "orph-batch-2", "DEFAULT-BATCH-LOG\n")
    op_a = _credential(fx, "sso_operator")
    tid = await _create_tenant_a_task(fx)
    ag_own = _agent_credential(fx.app, "agent-a-own", TENANT_A, [tid])

    # claim-batch with unowned default agent_id
    batch_resp = await client.post(
        "/tasks/claim-batch",
        headers=op_a.headers,
        json={"task_ids": [tid], "agent_id": "orph-batch-2", "claimed_by_session": "fresh-batch-sess"},
    )
    assert batch_resp.status_code == 404
    assert (await client.get("/agents/orph-batch-2/logs", headers=op_a.headers)).status_code == 404

    # claim-batch with unowned default claimed_by_session
    batch_resp2 = await client.post(
        "/tasks/claim-batch",
        headers=op_a.headers,
        json={"task_ids": [tid], "agent_id": "fresh-batch-agent", "claimed_by_session": "orph-batch-2"},
    )
    assert batch_resp2.status_code == 404

    # Agent JWT claiming its own task with a pre-existing default session or sibling session id
    ag_claim_default = await client.post(
        f"/tasks/{tid}/claim",
        params={"claimed_by_session": "orph-batch-2"},
        headers=ag_own.headers,
    )
    assert ag_claim_default.status_code == 404

    await _bind_session(fx, "sess-a-sibling", fx.task_a_id)
    ag_claim_sibling = await client.post(
        f"/tasks/{tid}/claim",
        params={"claimed_by_session": "sess-a-sibling"},
        headers=ag_own.headers,
    )
    assert ag_claim_sibling.status_code == 404

    # GET /tasks/next/{role}?claimed_by_session=...
    next_resp = await client.get(
        "/tasks/next/backend",
        params={"claimed_by_session": "orph-batch-2"},
        headers=op_a.headers,
    )
    assert next_resp.status_code == 404

    # POST /tasks/claim-receipt with foreign claimer_id
    receipt_resp = await client.post(
        "/tasks/claim-receipt",
        headers=op_a.headers,
        json={"claimer_id": "orph-batch-2", "role": "backend"},
    )
    assert receipt_resp.status_code == 404

    # POST /tasks/{id}/steer with foreign session_id
    steer_resp = await client.post(
        f"/tasks/{tid}/steer",
        headers=op_a.headers,
        json={"kind": "pause", "session_id": "orph-batch-2", "reason": "check"},
    )
    assert steer_resp.status_code == 404


@pytest.mark.anyio()
async def test_claim_refuses_session_with_pending_approval_in_queue(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """A session present only in the approval queue cannot be bound via a named-tenant claim."""
    from bernstein.core.approval.models import PendingApproval as QueueApproval
    from bernstein.core.approval.queue import get_default_queue, reset_default_queue

    reset_default_queue()
    queue = get_default_queue(base_dir=sdd_dir / "runtime" / "queue_approvals")
    try:
        ap = QueueApproval(
            session_id="mgr-dflt-01",
            agent_role="manager",
            tool_name="bash",
            tool_args={"cmd": "DEFAULT-QUEUE-CMD"},
        )
        queue.push(ap)
        op_a = _credential(fx, "sso_operator")
        admin_a = _sso_credential(fx.app, "sso-admin-a-q", AuthRole.ADMIN, TENANT_A)
        tid = await _create_tenant_a_task(fx)

        claim = await client.post(
            f"/tasks/{tid}/claim",
            params={"claimed_by_session": "mgr-dflt-01"},
            headers=op_a.headers,
        )
        assert claim.status_code == 404

        queue_resp = await client.get("/approvals/queue", headers=op_a.headers)
        assert queue_resp.status_code == 200
        assert "DEFAULT-QUEUE-CMD" not in queue_resp.text
        assert ap.nonce_hex not in queue_resp.text

        resolve_resp = await client.post(
            f"/approvals/{ap.id}/resolve",
            headers=admin_a.headers,
            json={"decision": "allow", "nonce": ap.nonce_hex, "reason": "test"},
        )
        assert resolve_resp.status_code == 404
        assert queue.get(ap.id) is not None
    finally:
        reset_default_queue()


@pytest.mark.anyio()
async def test_channel_queries_and_responses_enforce_tenant_scope(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """DirectChannel queries and responses are isolated per tenant."""
    legacy = _credential(fx, "legacy_bearer")
    viewer_a = _credential(fx, "sso_viewer")
    admin_a = _sso_credential(fx.app, "sso-admin-a-ch", AuthRole.ADMIN, TENANT_A)

    posted = await client.post(
        "/channel/query",
        headers=legacy.headers,
        json={"sender_agent": "sess-default", "topic": "coord", "content": "DEFAULT-ONLY-QUESTION"},
    )
    assert posted.status_code == 201
    qid = posted.json()["id"]

    listed_a = await client.get("/channel/queries", headers=viewer_a.headers)
    assert listed_a.status_code == 200
    assert "DEFAULT-ONLY-QUESTION" not in listed_a.text

    respond_a = await client.post(
        f"/channel/{qid}/respond",
        headers=admin_a.headers,
        json={"responder_agent": "agent-a", "content": "CROSS-TENANT-REPLY"},
    )
    assert respond_a.status_code == 404

    responses_a = await client.get(f"/channel/{qid}/responses", headers=viewer_a.headers)
    assert responses_a.status_code == 404

    listed_default = await client.get("/channel/queries", headers=legacy.headers)
    assert listed_default.status_code == 200
    assert "DEFAULT-ONLY-QUESTION" in listed_default.text


@pytest.mark.anyio()
async def test_identity_audit_uniform_404_and_inplace_route_swap_and_force_claim_index(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """Identity audit returns uniform 404, in-place route swaps refresh matchers, and force_claim prunes index."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    # 1. Uniform 404 on /identities/{id}/audit for foreign vs missing identity (named tenant)
    id_store: Any = fx.app.state.identity_store
    id_store.create_identity("ident-b-audit", "backend", metadata={"tenant_id": TENANT_B}, task_ids=[fx.task_b_id])
    viewer_a = _credential(fx, "sso_viewer")
    foreign_audit = await client.get("/identities/ident-b-audit/audit", headers=viewer_a.headers)
    missing_audit = await client.get("/identities/ident-missing/audit", headers=viewer_a.headers)
    assert foreign_audit.status_code == 404
    assert missing_audit.status_code == 404

    # 2. In-place route replacement refreshes route-table signature
    await _bind_session(fx, "sess-swap-b", fx.task_b_id)
    assert (await client.get("/agents/sess-swap-b/logs", headers=viewer_a.headers)).status_code == 404

    async def _swap_handler(request: Any) -> JSONResponse:
        return JSONResponse({"sid": request.path_params["session_id"]})

    fx.app.router.routes[6] = Route("/swap/{session_id}/data", _swap_handler)
    swap_resp = await client.get("/swap/sess-swap-b/data", headers=viewer_a.headers)
    assert swap_resp.status_code == 404

    # 3. force_claim prunes stale _by_session bucket
    store: Any = fx.app.state.store
    assert fx.task_b_id in store.session_task_ids("sess-swap-b")
    await store.force_claim(fx.task_b_id)
    assert store._by_session.get("sess-swap-b") is None
    assert store.session_task_ids("sess-swap-b") == ()


# ---------------------------------------------------------------------------
# Session-keyed stores (graduation, team, peek, stdin pipe, hooks), /events,
# /team roster, /review-board, /missions, /graduation/status, and agent first-bind
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
async def test_claim_refuses_graduation_team_peek_stdin_and_hook_sessions(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Named tenants cannot bind a session id present in any registered session-keyed store."""
    import io

    from bernstein.core.agents.agent_ipc import register_stdin_pipe, unregister_stdin_pipe
    from bernstein.core.handoff import StreamTailBuffer
    from bernstein.core.persistence.team_state import TeamStateStore
    from bernstein.core.quality.graduation import GraduationRecord, GraduationStore

    viewer_a = _credential(fx, "sso_viewer")
    op_a = _credential(fx, "sso_operator")
    admin_a = _sso_credential(fx.app, "sso-admin-a-stores", AuthRole.ADMIN, TENANT_A)
    legacy = _credential(fx, "legacy_bearer")

    # 1. GraduationStore (Q1)
    GraduationStore(sdd_dir).save(GraduationRecord(session_id="grad-dflt-01"))
    tid1 = await _create_tenant_a_task(fx)
    assert (
        await client.post(f"/tasks/{tid1}/claim", params={"claimed_by_session": "grad-dflt-01"}, headers=op_a.headers)
    ).status_code == 404
    assert (await client.get("/graduation/grad-dflt-01", headers=viewer_a.headers)).status_code == 404
    assert (
        await client.post("/graduation/grad-dflt-01/promote", headers=admin_a.headers, json={"reason": "test"})
    ).status_code == 404
    rec = GraduationStore(sdd_dir).load("grad-dflt-01")
    assert rec is not None and rec.current_stage.value == "sandbox"
    assert (await client.get("/graduation/grad-dflt-01", headers=legacy.headers)).status_code == 200

    # 2. TeamStateStore + /team & /team/active rosters (Q2, N-G)
    TeamStateStore(sdd_dir).on_spawn("team-dflt-01", "backend", model="DEFAULT-MODEL")
    TeamStateStore(sdd_dir).on_spawn("backend-b0b0b0b0", "backend", model="TENANT-B-MODEL")
    tid2 = await _create_tenant_a_task(fx)
    assert (
        await client.post(f"/tasks/{tid2}/claim", params={"claimed_by_session": "team-dflt-01"}, headers=op_a.headers)
    ).status_code == 404
    assert (await client.get("/team/team-dflt-01", headers=viewer_a.headers)).status_code == 404
    assert (await client.get("/team/team-dflt-01", headers=legacy.headers)).status_code == 200
    roster_a = await client.get("/team", headers=viewer_a.headers)
    active_a = await client.get("/team/active", headers=viewer_a.headers)
    assert roster_a.status_code == 200 and "team-dflt-01" not in roster_a.text and "TENANT-B-MODEL" not in roster_a.text
    assert active_a.status_code == 200 and "team-dflt-01" not in active_a.text and "TENANT-B-MODEL" not in active_a.text

    # 3. StreamTailBuffer (Q3)
    StreamTailBuffer(sdd_dir.parent, "peek-dflt-01").append("stdout", "DEFAULT-PEEK-SECRET")
    tid3 = await _create_tenant_a_task(fx)
    assert (
        await client.post(f"/tasks/{tid3}/claim", params={"claimed_by_session": "peek-dflt-01"}, headers=op_a.headers)
    ).status_code == 404
    assert (await client.get("/sessions/peek-dflt-01/peek", headers=viewer_a.headers)).status_code == 404
    d_peek = await client.get("/sessions/peek-dflt-01/peek", headers=legacy.headers)
    assert d_peek.status_code == 200 and "DEFAULT-PEEK-SECRET" in d_peek.text

    # 4. In-process stdin pipe registry (/sessions/{sid}/send)
    fake_pipe = io.BytesIO()
    register_stdin_pipe("pipe-dflt-01", fake_pipe)
    try:
        tid4 = await _create_tenant_a_task(fx)
        assert (
            await client.post(
                f"/tasks/{tid4}/claim", params={"claimed_by_session": "pipe-dflt-01"}, headers=op_a.headers
            )
        ).status_code == 404
        assert (
            await client.post("/sessions/pipe-dflt-01/send", headers=admin_a.headers, json={"text": "hello"})
        ).status_code == 404
        assert fake_pipe.getvalue() == b""
    finally:
        unregister_stdin_pipe("pipe-dflt-01")

    # 5. Hook sidecar (.sdd/runtime/hooks/{sid}.jsonl)
    hooks_dir = sdd_dir / "runtime" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hook-dflt-01.jsonl").write_text('{"event":"PreToolUse"}\n', encoding="utf-8")
    tid5 = await _create_tenant_a_task(fx)
    assert (
        await client.post(f"/tasks/{tid5}/claim", params={"claimed_by_session": "hook-dflt-01"}, headers=op_a.headers)
    ).status_code == 404


@pytest.mark.anyio()
async def test_events_sse_isolates_tenant_progress_and_agent_updates(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """GET /events delivers tenant B progress/agent events only to tenant B, never tenant A (Q5)."""
    import asyncio

    viewer_a = _credential(fx, "sso_viewer")
    op_b = _sso_credential(fx.app, "sso-op-b-sse", AuthRole.OPERATOR, TENANT_B)
    store: Any = fx.app.state.store

    async def _collect_sse(headers: dict[str, str], action: Any) -> tuple[int, str]:
        sent: list[dict[str, Any]] = []
        disconnect = asyncio.Event()
        first = True

        async def _receive() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/events",
            "raw_path": b"/events",
            "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()] + [(b"host", b"test")],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
            "state": {},
        }
        task = asyncio.create_task(fx.app(scope, _receive, _send))
        await asyncio.sleep(0.15)
        await action()
        await asyncio.sleep(0.15)
        disconnect.set()
        try:
            await asyncio.wait_for(task, timeout=3)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
        status = next((int(m.get("status", 0)) for m in sent if m["type"] == "http.response.start"), 0)
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode(errors="replace")
        return status, body

    await store.claim_by_id(fx.task_b_id, claimed_by_session="sess-b-sse")

    async def _tenant_b_activity() -> None:
        await client.post(
            f"/tasks/{fx.task_b_id}/progress",
            headers=op_b.headers,
            json={"message": "TENANT-B-PROGRESS-SECRET", "percent": 40},
        )
        await client.post(
            "/agents/sess-b-sse/heartbeat",
            headers=op_b.headers,
            json={"role": "backend", "status": "working"},
        )

    status_a, body_a = await _collect_sse(viewer_a.headers, _tenant_b_activity)
    assert status_a == 200
    assert "TENANT-B-PROGRESS-SECRET" not in body_a
    assert "sess-b-sse" not in body_a
    assert fx.task_b_id not in body_a

    status_b, body_b = await _collect_sse(op_b.headers, _tenant_b_activity)
    assert status_b == 200
    assert "TENANT-B-PROGRESS-SECRET" in body_b
    assert "sess-b-sse" in body_b


@pytest.mark.anyio()
async def test_agent_jwt_first_bind_and_graduation_status_and_workspace_projections(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Agent JWT rejects foreign claimed_by_session on first bind; /graduation/status & projections enforce scope."""
    from bernstein.core.quality.graduation import GraduationRecord, GraduationStore
    from bernstein.core.replay.journal import EventJournal

    viewer_a = _credential(fx, "sso_viewer")
    legacy = _credential(fx, "legacy_bearer")

    # 1. Agent JWT first bind with fresh foreign session id (Q6c) -> 404
    ta2 = await _create_tenant_a_task(fx)
    ag = _agent_credential(fx.app, "backend-self-01", TENANT_A, [fx.task_a_id, ta2])
    assert (
        await client.post(
            f"/tasks/{fx.task_a_id}/claim", params={"claimed_by_session": "backend-self-01"}, headers=ag.headers
        )
    ).status_code == 200
    assert (
        await client.post(f"/tasks/{ta2}/claim", params={"claimed_by_session": "other-fresh-sess"}, headers=ag.headers)
    ).status_code == 404

    # 2. /graduation/status returns 200 filtered to caller's tenant (N-I / Q13)
    await _bind_session(fx, "sess-b-grad", fx.task_b_id)
    GraduationStore(sdd_dir).save(GraduationRecord(session_id="sess-b-grad"))
    GraduationStore(sdd_dir).save(GraduationRecord(session_id="grad-dflt-02"))
    GraduationStore(sdd_dir).save(GraduationRecord(session_id="backend-self-01"))
    st_a = await client.get("/graduation/status", headers=viewer_a.headers)
    assert st_a.status_code == 200
    assert "backend-self-01" in st_a.text
    assert "sess-b-grad" not in st_a.text
    assert "grad-dflt-02" not in st_a.text

    # 3. /review-board/runs* and /missions* restricted to DEFAULT (Q11)
    j = EventJournal("run-dflt-1", sdd_dir)
    j.record("run_started", run_id="run-dflt-1", git_branch="main", git_sha="abc1234", config_hash="cfg")
    rb_list_a = await client.get("/review-board/runs", headers=viewer_a.headers)
    assert rb_list_a.status_code == 200 and rb_list_a.json() == {"runs": []}
    assert (await client.get("/review-board/runs/run-dflt-1", headers=viewer_a.headers)).status_code == 404
    assert (await client.get("/review-board/runs/run-dflt-1", headers=legacy.headers)).status_code == 200
    m_list_a = await client.get("/missions", headers=viewer_a.headers)
    assert m_list_a.status_code == 200 and m_list_a.json() == {"missions": []}
    assert (await client.get("/missions/mission-dflt-1", headers=viewer_a.headers)).status_code == 404


# ---------------------------------------------------------------------------
# Round 5 structural gates & regressions: SSEBus single gate, stream endpoint
# enumeration, publish-site enforcement, /ws, /events/cost, /events/thread,
# /costs/token-breakdown, and agent-JWT upfront refusal on claim-receipt/batch
# ---------------------------------------------------------------------------


@pytest.mark.anyio()
async def test_every_stream_endpoint_is_tenant_gated(fx: Fixture) -> None:
    """Every SSE and WebSocket endpoint in create_app() must be classified and use the single gate."""
    import ast
    import inspect
    import textwrap
    from pathlib import Path

    from fastapi.routing import APIRoute
    from starlette.responses import StreamingResponse
    from starlette.routing import WebSocketRoute

    from bernstein.core.routes.route_table import iter_route_paths

    classified_streams: dict[tuple[str, str], str] = {
        ("WS", "/ws"): "sse_bus_connection_gate",
        ("GET", "/events"): "sse_bus_connection_gate",
        ("GET", "/events/cost"): "sse_bus_connection_gate",
        ("GET", "/events/tasks"): "sse_bus_connection_gate",
        ("GET", "/events/thread"): "workspace_default_only",
        ("GET", "/agents/{session_id}/stream"): "tenant_gate_session",
        ("GET", "/dashboard/tasks/{task_id}/logs/stream"): "tenant_gate_task",
    }

    discovered: dict[tuple[str, str], Any] = {}
    for full_path, route in iter_route_paths(fx.app):
        canonical = re.sub(r"^/api/v\d+(?=/|$)", "", full_path, count=1) or "/"
        if isinstance(route, WebSocketRoute):
            discovered[("WS", canonical)] = route.endpoint
            continue
        if not isinstance(route, APIRoute):
            continue
        is_stream = False
        rc = getattr(route, "response_class", None)
        if (isinstance(rc, type) and issubclass(rc, StreamingResponse)) or any(
            isinstance(resp, dict) and "text/event-stream" in str(resp)
            for resp in (getattr(route, "responses", None) or {}).values()
        ):
            is_stream = True
        else:
            try:
                src = inspect.getsource(route.endpoint)
            except (OSError, TypeError):
                src = ""
            if "StreamingResponse(" in src or "text/event-stream" in src:
                is_stream = True
        if is_stream:
            for method in sorted(route.methods or set()):
                discovered[(method, canonical)] = route.endpoint

    unclassified = sorted(set(discovered.keys()) - set(classified_streams.keys()))
    assert unclassified == [], f"Unclassified stream endpoints require tenant-gate review: {unclassified}"
    stale = sorted(set(classified_streams.keys()) - set(discovered.keys()))
    assert stale == [], f"Stale stream classifications: {stale}"

    # Every SSEBus-backed stream endpoint must subscribe via subscribe_for_connection, never bare subscribe().
    for key, gate_kind in classified_streams.items():
        if gate_kind != "sse_bus_connection_gate":
            continue
        endpoint = discovered[key]
        tree = ast.parse(textwrap.dedent(inspect.getsource(endpoint)))
        attrs = [
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        assert "subscribe_for_connection" in attrs, f"{key} must use SSEBus.subscribe_for_connection"
        assert "subscribe" not in attrs, f"{key} must not bypass subscribe_for_connection via bare subscribe()"

    # No route module under src/bernstein/core/routes may call bare .subscribe().
    routes_root = Path(__file__).resolve().parents[3] / "src" / "bernstein" / "core" / "routes"
    direct_route_subscribes: list[str] = []
    for path in sorted(routes_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "subscribe":
                direct_route_subscribes.append(f"{path.name}:{node.lineno}")
    assert direct_route_subscribes == [], (
        f"Route handlers must use subscribe_for_connection instead of bare subscribe(): {direct_route_subscribes}"
    )


def test_every_sse_publish_site_carries_tenant_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every SSEBus.publish() call in src/bernstein must pass an explicit tenant_id, and runtime fails closed."""
    import ast
    from pathlib import Path

    from bernstein.core.server import SSEBus

    src_root = Path(__file__).resolve().parents[3] / "src" / "bernstein"
    non_sse_publish_allowlist: set[tuple[str, int]] = {
        ("src/bernstein/cli/commands/memory_cmd.py", 161),
        ("src/bernstein/core/volunteer/hub_app.py", 331),
    }
    non_sse_bound_alias_allowlist: set[tuple[str, int]] = {
        ("src/bernstein/core/memory/cross_task_kb.py", 108),
        ("src/bernstein/core/memory/cross_task_kb.py", 109),
        ("src/bernstein/core/memory/cross_task_kb.py", 114),
        ("src/bernstein/core/memory/cross_task_kb.py", 118),
        ("src/bernstein/core/memory/cross_task_kb.py", 123),
    }

    missing_tenant: list[str] = []
    bound_method_aliases: list[str] = []
    matched_allowlist: set[tuple[str, int]] = set()
    sse_publish_sites = 0
    for path in sorted(src_root.rglob("*.py")):
        rel = str(path.relative_to(src_root.parent.parent))
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parent_map = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("publish", "subscribe"):
                parent = parent_map.get(node)
                if not (isinstance(parent, ast.Call) and parent.func is node) and (
                    (rel, node.lineno) not in non_sse_bound_alias_allowlist
                ):
                    bound_method_aliases.append(f"{rel}:{node.lineno} (bound-method .{node.attr} alias)")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "publish":
                if (rel, node.lineno) in non_sse_publish_allowlist:
                    matched_allowlist.add((rel, node.lineno))
                    continue
                sse_publish_sites += 1
                kw = next((k for k in node.keywords if k.arg == "tenant_id"), None)
                if kw is None:
                    missing_tenant.append(f"{rel}:{node.lineno} (missing tenant_id)")
                elif isinstance(kw.value, ast.Constant) and (
                    kw.value.value is None or (isinstance(kw.value.value, str) and not kw.value.value.strip())
                ):
                    missing_tenant.append(f"{rel}:{node.lineno} (empty/None tenant_id)")

    stale_allowlist = sorted(non_sse_publish_allowlist - matched_allowlist)
    assert stale_allowlist == [], f"Stale non-SSE publish allowlist entries: {stale_allowlist}"
    assert bound_method_aliases == [], f"Disallowed bound-method .publish/.subscribe aliases: {bound_method_aliases}"
    assert sse_publish_sites >= 30, f"Expected >=30 SSE publish sites, found {sse_publish_sites}"
    assert missing_tenant == [], f"SSEBus.publish() sites missing tenant_id: {missing_tenant}"

    # Runtime enforcement on SSEBus.subscribe and SSEBus.publish
    bus = SSEBus()
    with pytest.raises(TypeError):
        bus.subscribe()  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="tenant_id"):
        bus.subscribe(tenant_id="")
    with pytest.raises(ValueError, match="tenant_id"):
        bus.subscribe(tenant_id="   ")

    q_default = bus.subscribe(tenant_id="default")
    q_a = bus.subscribe(tenant_id=TENANT_A)
    q_b = bus.subscribe(tenant_id=TENANT_B)

    # Missing keyword argument is a TypeError everywhere.
    with pytest.raises(TypeError):
        bus.publish("task_update", "{}")  # type: ignore[call-arg]

    # Blank/None tenant_id raises ValueError in test mode.
    with pytest.raises(ValueError, match="tenant_id"):
        bus.publish("task_update", "{}", tenant_id="")
    with pytest.raises(ValueError, match="tenant_id"):
        bus.publish("task_update", "{}", tenant_id=None)  # type: ignore[arg-type]

    # Production mode (outside pytest) fails closed: delivers to zero subscribers.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    bus.publish("task_update", '{"secret":"drop-none"}', tenant_id=None)  # type: ignore[arg-type]
    bus.publish("task_update", '{"secret":"drop-empty"}', tenant_id="")
    bus.publish("task_update", '{"secret":"drop-bad"}', tenant_id="../evil")
    assert q_default.empty() and q_a.empty() and q_b.empty()

    # Heartbeat broadcast reaches every tenant.
    bus.publish_heartbeat('{"ts": 1}')
    assert "heartbeat" in q_default.get_nowait()
    assert "heartbeat" in q_a.get_nowait()
    assert "heartbeat" in q_b.get_nowait()


@pytest.mark.anyio()
async def test_r1b_r2_r3_ws_cost_and_events_streams_isolate_tenants(
    fx: Fixture,
    client: AsyncClient,
) -> None:
    """/ws, /events/cost, and /events isolate tenants; tenant B receives all its own events (R1b, R2, R3)."""
    import asyncio

    viewer_a = _credential(fx, "sso_viewer")
    op_a = _credential(fx, "sso_operator")
    op_b = _sso_credential(fx.app, "sso-op-b-r5", AuthRole.OPERATOR, TENANT_B)
    legacy = _credential(fx, "legacy_bearer")
    store: Any = fx.app.state.store

    # Create fresh tasks across default, tenant A, and tenant B.
    from bernstein.core.server.server_models import TaskCreate

    task_d = await store.create(TaskCreate(title="dflt-r5", description="d", role="backend", tenant_id="default"))
    task_b_cancel = await store.create(
        TaskCreate(title="b-cancel", description="b", role="backend", tenant_id=TENANT_B)
    )
    task_b_block = await store.create(TaskCreate(title="b-block", description="b", role="backend", tenant_id=TENANT_B))
    task_a_own = await store.create(TaskCreate(title="a-own", description="a", role="backend", tenant_id=TENANT_A))
    await store.claim_by_id(task_d.id, claimed_by_session="sess-d-r5")
    await store.claim_by_id(task_a_own.id, claimed_by_session="sess-a-r5")
    await store.claim_by_id(task_b_block.id, claimed_by_session="sess-b-r5")

    async def _collect_sse_path(path: str, headers: dict[str, str], action: Any) -> tuple[int, str]:
        sent: list[dict[str, Any]] = []
        disconnect = asyncio.Event()
        first = True

        async def _receive() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()] + [(b"host", b"test")],
            "client": ("127.0.0.1", 50001),
            "server": ("test", 80),
            "state": {},
        }
        task = asyncio.create_task(fx.app(scope, _receive, _send))
        await asyncio.sleep(0.12)
        await action()
        await asyncio.sleep(0.12)
        disconnect.set()
        try:
            await asyncio.wait_for(task, timeout=3)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
        status = next((int(m.get("status", 0)) for m in sent if m["type"] == "http.response.start"), 0)
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode(errors="replace")
        return status, body

    async def _collect_ws(headers: dict[str, str], action: Any, query: str = "") -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        disconnect = asyncio.Event()
        connected = False

        async def _receive() -> dict[str, Any]:
            nonlocal connected
            if not connected:
                connected = True
                return {"type": "websocket.connect"}
            await disconnect.wait()
            return {"type": "websocket.disconnect", "code": 1000}

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/ws",
            "raw_path": b"/ws",
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()] + [(b"host", b"test")],
            "client": ("127.0.0.1", 50002),
            "server": ("test", 80),
            "subprotocols": [],
            "state": {},
        }
        task = asyncio.create_task(fx.app(scope, _receive, _send))
        await asyncio.sleep(0.12)
        if action is not None:
            await action()
            await asyncio.sleep(0.12)
        disconnect.set()
        try:
            await asyncio.wait_for(task, timeout=3)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
        return sent

    # R2: Tenant A on /ws must receive ZERO default or tenant-B events, and MUST receive tenant-A events.
    async def _ws_events() -> None:
        await client.post(
            f"/tasks/{task_d.id}/progress",
            headers=legacy.headers,
            json={"message": "DEFAULT-WS-SECRET", "percent": 20},
        )
        await client.post(
            "/bulletin",
            headers=op_b.headers,
            json={"agent_id": "sess-b-bul", "type": "status", "content": "TENANT-B-BULLETIN-SECRET"},
        )
        await client.post(
            f"/tasks/{task_b_cancel.id}/cancel",
            headers=op_b.headers,
            json={"reason": "cancel-b"},
        )
        await client.post(
            f"/tasks/{task_a_own.id}/progress",
            headers=op_a.headers,
            json={"message": "TENANT-A-OWN-WS", "percent": 50},
        )

    ws_frames = await _collect_ws(viewer_a.headers, _ws_events)
    ws_text = "\n".join(str(m.get("text", "")) for m in ws_frames if m["type"] == "websocket.send")
    assert any(m["type"] == "websocket.accept" for m in ws_frames)
    assert "DEFAULT-WS-SECRET" not in ws_text
    assert "TENANT-B-BULLETIN-SECRET" not in ws_text
    assert "sess-b-bul" not in ws_text
    assert task_b_cancel.id not in ws_text
    assert task_d.id not in ws_text
    assert "TENANT-A-OWN-WS" in ws_text

    # Cross-tenant query override on /ws is refused before accept.
    ws_denied = await _collect_ws(viewer_a.headers, None, query=f"tenant={TENANT_B}")
    assert not any(m["type"] == "websocket.accept" for m in ws_denied)
    assert any(m["type"] == "websocket.close" for m in ws_denied)

    # R1b: Tenant B on /events receives its own block, bulletin, and cancel events.
    async def _b_own_events() -> None:
        r_block = await client.post(
            f"/tasks/{task_b_block.id}/block",
            headers=op_b.headers,
            json={"reason": "block-b"},
        )
        assert r_block.status_code == 200
        r_bul = await client.post(
            "/bulletin",
            headers=op_b.headers,
            json={"agent_id": "sess-b-own", "type": "status", "content": "TENANT-B-OWN-BULLETIN"},
        )
        assert r_bul.status_code == 201

    st_b, body_b = await _collect_sse_path("/events", op_b.headers, _b_own_events)
    assert st_b == 200
    assert task_b_block.id in body_b
    assert "TENANT-B-OWN-BULLETIN" in body_b

    # R3: /events/cost isolates default live_cost_update from tenant A, while delivering tenant A's own cost updates.
    async def _cost_bulletins() -> None:
        await client.post(
            "/bulletin",
            headers=legacy.headers,
            json={"agent_id": "cost-dflt", "type": "status", "content": "live_cost_update DEFAULT-COST-99.99"},
        )
        await client.post(
            "/bulletin",
            headers=op_a.headers,
            json={"agent_id": "cost-a", "type": "status", "content": "live_cost_update TENANT-A-COST-1.23"},
        )

    st_cost_a, body_cost_a = await _collect_sse_path("/events/cost", viewer_a.headers, _cost_bulletins)
    assert st_cost_a == 200
    assert "DEFAULT-COST-99.99" not in body_cost_a
    assert "TENANT-A-COST-1.23" in body_cost_a


@pytest.mark.anyio()
async def test_r4_r5_r8_thread_stream_token_breakdown_and_agent_claim_upfront_refusal(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """Regressions for R4 (/events/thread), R5 (/costs/token-breakdown), and R8 (claim-receipt/batch)."""
    from bernstein.core.cost.cost_tracker import CostTracker
    from bernstein.core.replay.journal import EventJournal

    viewer_a = _credential(fx, "sso_viewer")
    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    # R4: /events/thread?run= denies named tenants with 404 (matching /review-board/runs/{id}).
    journal = EventJournal("run-dflt-r4", sdd_dir)
    journal.record("run_started", run_id="run-dflt-r4", git_branch="main", git_sha="abc1234", config_hash="cfg")
    journal.record("task_claimed", task_id="t-r4", agent_id="agent-r4", model="DEFAULT-THREAD-SECRET")
    for path in ("/events/thread", "/api/v1/events/thread"):
        denied = await client.get(path, params={"run": "run-dflt-r4"}, headers=viewer_a.headers)
        assert denied.status_code == 404
        assert "DEFAULT-THREAD-SECRET" not in denied.text

    # R5: /costs/token-breakdown scopes list + single-session fallback, and cost-only default ids cannot be bound.
    tr = CostTracker(run_id="run-cost-r5", budget_usd=0.0)
    tr.record(
        agent_id="tok-dflt-01",
        task_id="t-d",
        model="DEFAULT-MODEL-TOK",
        input_tokens=111,
        output_tokens=7,
        tenant_id="default",
    )
    tr.record(
        agent_id="tok-a-01",
        task_id=fx.task_a_id,
        model="TENANT-A-MODEL-TOK",
        input_tokens=222,
        output_tokens=9,
        tenant_id=TENANT_A,
    )
    tr.save(sdd_dir)

    a_all = await client.get("/costs/token-breakdown", headers=viewer_a.headers)
    assert a_all.status_code == 200
    assert "tok-dflt-01" not in a_all.text
    assert "tok-a-01" in a_all.text

    a_foreign_one = await client.get(
        "/costs/token-breakdown", params={"session_id": "tok-dflt-01"}, headers=viewer_a.headers
    )
    assert a_foreign_one.status_code == 404
    a_own_one = await client.get("/costs/token-breakdown", params={"session_id": "tok-a-01"}, headers=viewer_a.headers)
    assert a_own_one.status_code == 200 and "tok-a-01" in a_own_one.text

    d_all = await client.get("/costs/token-breakdown", headers=legacy.headers)
    assert d_all.status_code == 200
    assert "tok-dflt-01" in d_all.text and "tok-a-01" not in d_all.text

    tid_bind = await _create_tenant_a_task(fx)
    bind_cost_only = await client.post(
        f"/tasks/{tid_bind}/claim", params={"claimed_by_session": "tok-dflt-01"}, headers=op_a.headers
    )
    assert bind_cost_only.status_code == 404

    # R8: Agent JWT must refuse a foreign fresh label UP FRONT (404 on first bind) on claim-receipt and claim-batch.
    t1 = await _create_tenant_a_task(fx)
    t2 = await _create_tenant_a_task(fx)
    agent = _agent_credential(fx.app, "agent-own-r8", TENANT_A, [t1, t2])

    receipt_foreign = await client.post(
        "/tasks/claim-receipt",
        headers=agent.headers,
        json={"claimer_id": "foreign-fresh-r8", "role": "backend"},
    )
    assert receipt_foreign.status_code == 404

    batch_foreign = await client.post(
        "/tasks/claim-batch",
        headers=agent.headers,
        json={"task_ids": [t1], "agent_id": "foreign-fresh-batch-r8"},
    )
    assert batch_foreign.status_code == 404

    # Own agent id still succeeds on both endpoints.
    receipt_own = await client.post(
        "/tasks/claim-receipt",
        headers=agent.headers,
        json={"claimer_id": "agent-own-r8", "role": "backend"},
    )
    assert receipt_own.status_code == 200 and receipt_own.json()["granted"] is True
    claimed_id = receipt_own.json()["taskId"]
    remaining_id = t2 if claimed_id == t1 else t1
    batch_own = await client.post(
        "/tasks/claim-batch",
        headers=agent.headers,
        json={"task_ids": [remaining_id], "agent_id": "agent-own-r8"},
    )
    assert batch_own.status_code == 200 and batch_own.json()["claimed"] == [remaining_id]
