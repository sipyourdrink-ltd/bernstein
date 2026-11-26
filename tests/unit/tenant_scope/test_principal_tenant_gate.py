"""HTTP-layer regression coverage for central principal tenant scoping.

Verifies principal-bound tenant isolation across task, session, approval, A2A,
identity, SCIM, plan, ACP, and handoff route surfaces on the real ``create_app``
stack with authentication enabled:

- Agent session endpoints (``/agents/{session_id}/kill``, ``/logs``, ``/stream``,
  ``/agents/{agent_id}/heartbeat``), including protection against orphan-session
  adoption, predictable session-id pre-registration, and cross-session agent
  token heartbeats, plus task-derived tenant binding for spawner-minted tokens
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

    hijack_resp = await client.post(
        "/agents/claimed-agent-a/heartbeat",
        headers=legacy.headers,
        json={"role": "backend", "status": "dead"},
    )
    assert hijack_resp.status_code in REJECTION_STATUSES
    assert fx.app.state.store.agents["claimed-agent-a"].status == "working"


@pytest.mark.anyio()
async def test_agent_heartbeat_cannot_adopt_existing_unowned_default_session(
    fx: Fixture,
    client: AsyncClient,
    sdd_dir: Path,
) -> None:
    """A named-tenant principal cannot adopt or kill a pre-existing task-less default session."""
    store: Any = fx.app.state.store
    store.heartbeat("orph-1", "backend", "working")
    _write_log(sdd_dir, "orph-1", "DEFAULT-ORPHAN-LOG\n")

    op_a = _credential(fx, "sso_operator")
    legacy = _credential(fx, "legacy_bearer")

    adopt_resp = await client.post(
        "/agents/orph-1/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    assert adopt_resp.status_code == 404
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
    """Named-tenant and agent-JWT callers cannot squat unowned or another session's ID via heartbeat."""
    store: Any = fx.app.state.store
    op_a = _credential(fx, "sso_operator")

    # 1. Named tenant tries to pre-register a predictable ID before tenant B uses it.
    squat_resp = await client.post(
        "/agents/predictable-sess-b/heartbeat",
        headers=op_a.headers,
        json={"role": "backend", "status": "working"},
    )
    assert squat_resp.status_code == 404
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
    }
    gate_covered_templates = {
        "/scim/v2/Users/{user_id}",
        "/acp/v0/runs/{run_id}",
        "/handoff/{token}",
    }
    handler_scoped_templates = {
        "/administrative-runs/{run_id}",
        "/costs/{run_id}",
        "/tasks/next/{role}",
    }
    reviewed_non_tenant_templates = {
        "/acp/v0/agents/{agent_id}",
        "/channel/{query_id}/respond",
        "/channel/{query_id}/responses",
        "/claim-admission/{action}",
        "/cluster/nodes/{node_id}",
        "/cluster/nodes/{node_id}/cordon",
        "/cluster/nodes/{node_id}/drain",
        "/cluster/nodes/{node_id}/heartbeat",
        "/cluster/nodes/{node_id}/uncordon",
        "/hooks/{session_id}",
        "/missions/{mission_id}",
        "/missions/{mission_id}/digest",
        "/observability/incident-timeline/{incident_id}",
        "/orchestrator/holds/{hold_id}",
        "/orchestrator/holds/{hold_id}/renew",
        "/quality/file-health/{file_path:path}",
        "/review-board/runs/{run_id}",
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
