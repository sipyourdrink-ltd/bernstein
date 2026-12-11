"""Approval routes - list, approve, and reject pending approval requests.

Provides a TUI-friendly API over the file-based approval gate handshake:
- Lists pending approvals from ``.sdd/runtime/pending_approvals/``
- Approves or rejects by writing signed decision records to
  ``.sdd/runtime/approvals/``, attributed to the ``web`` decision path and
  the principal the request authenticated as, and bound to the nonce of the
  open approval request

op-002 adds the interactive tool-call endpoints:
- ``GET /approvals?session_id=...`` - list pending tool-call approvals.
- ``POST /approvals/{id}/resolve`` - record an ``allow|reject|always``
  decision for a specific approval id.
- ``GET /approvals/live-fragment?session_id=...`` - HTML fragment that
  the live-session page embeds so operators can resolve approvals from
  the web UI.
"""

from __future__ import annotations

import html
import json
import logging
import re
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from bernstein.core.approval.models import (
    ApprovalDecision,
    ApprovalNonceExpired,
    ApprovalNonceMismatch,
    ApprovalPrincipal,
)
from bernstein.core.approval.models import PendingApproval as QueuedApproval
from bernstein.core.approval.queue import get_default_queue, promote_to_always_allow
from bernstein.core.security.approval_decision import (
    build_decision_record,
    read_request_nonce,
    write_decision_record,
)
from bernstein.core.security.path_containment import (
    PathContainmentError,
    contained_path,
)
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.security.tenant_gate import (
    resolve_request_effective_tenant,
    session_accessible_in_tenant,
    task_or_session_accessible_in_tenant,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])

#: Principal recorded when the server runs without scoped tokens, matching the
#: loopback operator the dashboard issues at startup.
_LOOPBACK_APPROVAL_PRINCIPAL = "dashboard-operator"


def _bearer_token(request: Request) -> str:
    """Return the bearer credential on *request*, or an empty string."""
    header = request.headers.get("authorization", "")
    prefix = "bearer "
    if header.lower().startswith(prefix):
        return header[len(prefix) :].strip()
    return ""


def _resolve_approval_principal(request: Request) -> ApprovalPrincipal:
    """Return the principal a resolution over HTTP is attributed to.

    A validated scoped token is authoritative, so a client cannot declare its
    own attribution. When scoped tokens are configured but the request carries
    none, the resolution is refused rather than recorded against an unnamed
    caller: an approval gate exists to record that a *person* decided, so the
    cheapest way past it must not be to arrive without a name. When no tokens
    are configured at all the server is in its loopback posture and the
    decision is attributed to the loopback operator, which is stated as such
    by its authentication method.

    Raises:
        HTTPException: ``401`` when scoped tokens are configured and the
            request presents no valid one.
    """
    auth_state = getattr(request.app.state, "dashboard_auth_state", None)
    registry = getattr(auth_state, "token_registry", None) if auth_state is not None else None
    if registry is not None and registry.has_tokens():
        token = _bearer_token(request)
        record = registry.validate(token) if token else None
        if record is None:
            raise HTTPException(status_code=401, detail="An approval resolution must name an authenticated principal")
        return ApprovalPrincipal(
            identifier=record.principal,
            auth_method="scoped-token",
            grant=record.token_id,
        )
    return ApprovalPrincipal(identifier=_LOOPBACK_APPROVAL_PRINCIPAL, auth_method="loopback")


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class PendingApproval(BaseModel):
    """A single pending approval request (task-level or pre-spawn)."""

    task_id: str
    task_title: str
    session_id: str
    diff: str = ""
    test_summary: str = ""
    mechanism: str = "task_review"
    prompt: str = ""
    default_action: str = ""
    timeout_at_iso: str = ""
    created_iso: str = ""
    timeout_seconds: int | None = None
    unblocks: str = "task completion and merge"
    resolution_endpoint: str = ""


class ListApprovalsResponse(BaseModel):
    """Response for GET /approvals."""

    pending: list[PendingApproval]


class ApprovalDecisionRequest(BaseModel):
    """Body for POST /approvals/{task_id}/approve or /reject."""

    reason: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_DEFAULT_PENDING_DIR = Path(".sdd/runtime/pending_approvals")
_DEFAULT_APPROVALS_DIR = Path(".sdd/runtime/approvals")
_PENDING_DIR = _DEFAULT_PENDING_DIR
_APPROVALS_DIR = _DEFAULT_APPROVALS_DIR

_TASK_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")

#: Error detail returned when a task_id fails validation.
_INVALID_TASK_ID_MSG = "Invalid task_id format"


def _resolve_tenant(request: Request) -> str:
    """Resolve the authorized effective tenant for *request*."""
    try:
        return resolve_request_effective_tenant(request)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _validate_task_id(task_id: str) -> None:
    """Raise 400 if task_id contains unexpected characters."""
    if not _TASK_ID_RE.fullmatch(task_id):
        raise HTTPException(status_code=400, detail=_INVALID_TASK_ID_MSG)


def _pending_dir(request: Request | None = None) -> Path:
    """Return the pending approvals directory, honoring runtime_dir when unpatched."""
    if _PENDING_DIR != _DEFAULT_PENDING_DIR:
        return _PENDING_DIR
    if request is not None:
        runtime_dir = getattr(request.app.state, "runtime_dir", None)
        if isinstance(runtime_dir, Path):
            return runtime_dir / "pending_approvals"
    return _PENDING_DIR


def _approvals_dir(request: Request | None = None) -> Path:
    """Return the approvals (decision) directory, creating it if needed."""
    if _APPROVALS_DIR != _DEFAULT_APPROVALS_DIR:
        target = _APPROVALS_DIR
    elif request is not None and isinstance(getattr(request.app.state, "runtime_dir", None), Path):
        target = request.app.state.runtime_dir / "approvals"
    else:
        target = _APPROVALS_DIR
    target.mkdir(parents=True, exist_ok=True)
    return target


def _safe_child(base: Path, filename: str) -> Path:
    """Resolve *filename* under *base* and verify it stays within *base*.

    Raises HTTPException(400) if the resolved path escapes the directory.
    """
    try:
        return contained_path(base, filename, label="task_id")
    except PathContainmentError as exc:
        # The API's own wording is kept so the response shape is unchanged;
        # the barrier's message omits the base, and so must this one.
        raise HTTPException(status_code=400, detail="Invalid task_id") from exc


def _load_pending(filepath: Path) -> PendingApproval | None:
    """Parse a pending approval JSON file.

    Args:
        filepath: Path to a .json file in the pending directory.

    Returns:
        Parsed PendingApproval, or None on failure.
    """
    try:
        data = json.loads(filepath.read_text())
        return PendingApproval(**data)
    # bot-ack: pre-existing-1723 (pydantic + json may raise diverse errors)
    except Exception as exc:
        logger.warning("Failed to parse pending approval %s: %s", filepath.name, exc)
        return None


def _read_pending_scope_hints(paths: list[Path]) -> tuple[str | None, str | None]:
    """Extract optional ``(session_id, tenant_id)`` hints from pending JSON files."""
    session_id: str | None = None
    tenant_id: str | None = None
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw_obj: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw_obj, dict):
            continue
        raw = cast("dict[str, object]", raw_obj)
        raw_sid = raw.get("session_id")
        if session_id is None and isinstance(raw_sid, str) and raw_sid.strip():
            session_id = raw_sid.strip()
        raw_tid = raw.get("tenant_id")
        if tenant_id is None and isinstance(raw_tid, str) and raw_tid.strip():
            tenant_id = raw_tid.strip()
    return session_id, tenant_id


def _write_web_decision(
    request: Request,
    task_id: str,
    outcome: Literal["approved", "rejected"],
    reason: str,
) -> None:
    """Resolve the open request for *task_id* with a signed ``web`` decision record.

    Raises:
        HTTPException: ``400`` for an invalid id, ``401`` when no principal
            can be named, ``403`` on a mismatched tenant selector, ``404``
            when no approval is pending in the caller's tenant scope, ``503``
            when the decision key cannot be loaded.
    """
    _validate_task_id(task_id)
    if ".." in task_id or "/" in task_id or "\\" in task_id:
        raise HTTPException(status_code=400, detail=_INVALID_TASK_ID_MSG)
    effective_tenant = _resolve_tenant(request)
    safe_id = Path(task_id).name  # Strip any directory components
    approvals_dir = _approvals_dir(request)
    pending_path = _safe_child(_pending_dir(request), f"{safe_id}.json")
    pre_spawn_pending = _safe_child(approvals_dir, f"{safe_id}.pending")
    decision_path = _safe_child(approvals_dir, f"{safe_id}.{outcome}")

    if not pending_path.exists() and not pre_spawn_pending.exists():
        raise HTTPException(status_code=404, detail=f"No pending approval for task {task_id}")

    hint_session, hint_tenant = _read_pending_scope_hints([pending_path, pre_spawn_pending])
    if not task_or_session_accessible_in_tenant(
        request.scope.get("app") or getattr(request, "app", None),
        task_id=safe_id,
        session_id=hint_session,
        explicit_tenant_id=hint_tenant,
        effective_tenant=effective_tenant,
    ):
        raise HTTPException(status_code=404, detail=f"No pending approval for task {task_id}")

    principal = _resolve_approval_principal(request)
    nonce = read_request_nonce([pre_spawn_pending, pending_path])
    try:
        record = build_decision_record(
            task_id=safe_id,
            outcome=outcome,
            source="web",
            principal=principal.to_dict(),
            nonce=nonce,
            reason=reason,
        )
    # RuntimeError: AuditKeyPermissionError (key readable by others); OSError:
    # the key file cannot be read or created; ValueError: unnamed principal.
    except (OSError, RuntimeError, ValueError) as exc:
        logger.error("Approval routes: cannot sign decision record: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Decision key unavailable") from exc
    write_decision_record(decision_path, record)

    # Remove pending files
    pending_path.unlink(missing_ok=True)
    pre_spawn_pending.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("")
def list_approvals(request: Request) -> ListApprovalsResponse:
    """List pending approval requests visible in the caller's tenant scope."""
    effective_tenant = _resolve_tenant(request)
    app = request.scope.get("app") or getattr(request, "app", None)
    results: list[PendingApproval] = []

    # 1. Task-level review pending entries (.sdd/runtime/pending_approvals/*.json)
    pending_dir = _pending_dir(request)
    if pending_dir.exists():
        for fpath in sorted(pending_dir.glob("*.json")):
            approval = _load_pending(fpath)
            if approval is None:
                continue
            _, explicit_tenant = _read_pending_scope_hints([fpath])
            if not task_or_session_accessible_in_tenant(
                app,
                task_id=approval.task_id,
                session_id=approval.session_id or None,
                explicit_tenant_id=explicit_tenant,
                effective_tenant=effective_tenant,
            ):
                continue
            approval.mechanism = "task_review"
            approval.unblocks = "task completion and merge"
            approval.resolution_endpoint = f"/approvals/{approval.task_id}/approve"
            results.append(approval)

    # 2. Pre-spawn gate pending entries (.sdd/runtime/approvals/*.pending)
    approvals_dir = _approvals_dir(request)
    if approvals_dir.exists():
        for sentinel in sorted(approvals_dir.glob("*.pending")):
            try:
                data_obj: object = json.loads(sentinel.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.debug("approval routes: skipping unreadable sentinel %s: %s", sentinel.name, exc)
                continue
            if not isinstance(data_obj, dict):
                continue
            data = cast("dict[str, object]", data_obj)
            task_id = str(data.get("task_id") or sentinel.stem)
            session_id = str(data.get("session_id", ""))
            raw_tenant = data.get("tenant_id")
            explicit_tenant = str(raw_tenant).strip() if isinstance(raw_tenant, str) and raw_tenant.strip() else None
            if not task_or_session_accessible_in_tenant(
                app,
                task_id=task_id,
                session_id=session_id or None,
                explicit_tenant_id=explicit_tenant,
                effective_tenant=effective_tenant,
            ):
                continue
            prompt = str(data.get("prompt", ""))
            timeout_seconds_raw = data.get("timeout_seconds")
            timeout_seconds = int(timeout_seconds_raw) if isinstance(timeout_seconds_raw, (int, float)) else None
            pre_spawn_approval = PendingApproval(
                task_id=task_id,
                task_title=prompt or task_id,
                session_id=session_id,
                diff="",
                test_summary="",
                mechanism="pre_spawn",
                prompt=prompt,
                default_action=str(data.get("default_action", "reject")),
                timeout_at_iso=str(data.get("timeout_at_iso", "")),
                created_iso=str(data.get("created_iso", "")),
                timeout_seconds=timeout_seconds,
                unblocks="agent spawn and task execution",
                resolution_endpoint=f"/approvals/{task_id}/approve",
            )
            results.append(pre_spawn_approval)

    return ListApprovalsResponse(pending=results)


_DECISION_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": _INVALID_TASK_ID_MSG},
    401: {"description": "No authenticated principal to attribute the decision to"},
    404: {"description": "No pending approval for task"},
    503: {"description": "Decision key unavailable"},
}


@router.post("/{task_id}/approve", responses=_DECISION_RESPONSES)
def approve_task(request: Request, task_id: str, body: ApprovalDecisionRequest) -> dict[str, str]:
    """Approve a pending approval request.

    Writes a signed ``.approved`` decision record (source ``web``, attributed
    to the authenticated principal, bound to the open request's nonce) so the
    orchestrator poll loop unblocks. The pending file is then removed.

    Args:
        request: The HTTP request; its credentials name the principal.
        task_id: Task ID to approve.
        body: Optional reason metadata.

    Returns:
        Success message.
    """
    _write_web_decision(request, task_id, "approved", body.reason)
    logger.info("Approval routes: task %r approved via TUI/API", task_id.replace("\n", "\\n").replace("\r", "\\r"))
    return {"status": "approved", "task_id": task_id}


@router.post("/{task_id}/reject", responses=_DECISION_RESPONSES)
def reject_task(request: Request, task_id: str, body: ApprovalDecisionRequest) -> dict[str, str]:
    """Reject a pending approval request.

    Writes a signed ``.rejected`` decision record (source ``web``) so the
    orchestrator poll loop unblocks. The pending file is then removed.

    Args:
        request: The HTTP request; its credentials name the principal.
        task_id: Task ID to reject.
        body: Optional reason metadata.

    Returns:
        Success message.
    """
    _write_web_decision(request, task_id, "rejected", body.reason)
    logger.info("Approval routes: task %r rejected via TUI/API", task_id.replace("\n", "\\n").replace("\r", "\\r"))
    return {"status": "rejected", "task_id": task_id}


# ---------------------------------------------------------------------------
# op-002: interactive tool-call approval queue endpoints
# ---------------------------------------------------------------------------


class QueuedApprovalResponse(BaseModel):
    """One queued tool-call approval from the op-002 approval queue.

    The ``nonce`` field is the hex-encoded single-use token the reply
    must echo. It travels only over the human-channel surface (TUI,
    dashboard, chat bridge) and never reaches agent stdin or any
    rendered prompt template.
    """

    id: str
    session_id: str
    agent_role: str
    tool_name: str
    tool_args: dict[str, object]
    created_at: float
    ttl_seconds: int
    nonce: str


class QueuedApprovalsResponse(BaseModel):
    """Response envelope for ``GET /approvals/queue``."""

    pending: list[QueuedApprovalResponse]


class ResolveRequest(BaseModel):
    """Body for ``POST /approvals/{id}/resolve``.

    The reply must echo the exact ``nonce`` hex string issued when the
    approval was queued. ``nonce`` defaults to an empty string at the
    schema layer so a missing field flows through the handler as a
    nonce mismatch (``409 NONCE_MISMATCH``) rather than a Pydantic 422
    validation error, matching the documented contract.
    """

    decision: Literal["allow", "reject", "always"]
    nonce: str = ""
    reason: str = ""


def _to_response(approval: QueuedApproval) -> QueuedApprovalResponse:
    """Map a :class:`QueuedApproval` to its serialisable response form."""
    return QueuedApprovalResponse(
        id=approval.id,
        session_id=approval.session_id,
        agent_role=approval.agent_role,
        tool_name=approval.tool_name,
        tool_args=dict(approval.tool_args),
        created_at=approval.created_at,
        ttl_seconds=approval.ttl_seconds,
        nonce=approval.nonce_hex,
    )


@router.get("/queue")
def list_queued_approvals(request: Request, session_id: str | None = None) -> QueuedApprovalsResponse:
    """List pending tool-call approvals (op-002) visible in the caller's tenant scope.

    Args:
        request: Active HTTP request carrying the authenticated tenant scope.
        session_id: Optional filter; when given only approvals for that
            session are returned.
    """
    effective_tenant = _resolve_tenant(request)
    app = request.scope.get("app") or getattr(request, "app", None)
    queue = get_default_queue()
    scoped = [
        _to_response(a)
        for a in queue.list_pending(session_id=session_id)
        if session_accessible_in_tenant(app, a.session_id, effective_tenant)
    ]
    return QueuedApprovalsResponse(pending=scoped)


@router.post(
    "/{approval_id}/resolve",
    responses={
        400: {"description": "Invalid approval id or decision"},
        401: {"description": "No authenticated principal to attribute the decision to"},
        404: {"description": "No pending approval with that id"},
        409: {"description": "NONCE_MISMATCH"},
        410: {"description": "NONCE_EXPIRED"},
    },
)
def resolve_queued_approval(request: Request, approval_id: str, body: ResolveRequest) -> dict[str, str]:
    """Resolve a queued approval with ``allow``, ``reject``, or ``always``.

    The request body must echo the ``nonce`` the gate issued when the
    approval was queued. Mismatches return ``409 NONCE_MISMATCH``; a
    nonce replayed against an already-resolved or evicted approval
    returns ``410 NONCE_EXPIRED``. The resolution is attributed to the
    principal the request authenticated as. When scoped tokens are
    configured and the request presents none, the call is refused with
    ``401`` rather than recorded against an unnamed caller; when no scoped
    tokens are configured the server is in its loopback posture and the
    decision is attributed to the loopback operator.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", approval_id):
        raise HTTPException(status_code=400, detail="Invalid approval id format")
    effective_tenant = _resolve_tenant(request)
    app = request.scope.get("app") or getattr(request, "app", None)
    principal = _resolve_approval_principal(request)
    queue = get_default_queue()
    approval = queue.get(approval_id)
    if approval is None:
        # An already-resolved approval with a supplied nonce is reported
        # as gone rather than missing so replay attempts are visible.
        if queue.get_resolution(approval_id) is not None:
            raise HTTPException(status_code=410, detail="NONCE_EXPIRED")
        raise HTTPException(status_code=404, detail=f"No pending approval {approval_id}")
    if not session_accessible_in_tenant(app, approval.session_id, effective_tenant):
        raise HTTPException(status_code=404, detail=f"No pending approval {approval_id}")
    try:
        decision = ApprovalDecision(body.decision)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid decision: {body.decision}") from exc
    try:
        resolution = queue.resolve(
            approval_id,
            decision,
            principal=principal,
            reason=body.reason,
            nonce=body.nonce,
        )
    except ApprovalNonceMismatch as exc:
        raise HTTPException(status_code=409, detail="NONCE_MISMATCH") from exc
    except ApprovalNonceExpired as exc:
        raise HTTPException(status_code=410, detail="NONCE_EXPIRED") from exc
    if decision is ApprovalDecision.ALWAYS:
        try:
            promote_to_always_allow(approval)
        except OSError as exc:
            logger.warning("Could not promote approval %s: %s", sanitize_log(approval_id), exc)
    return {"status": "resolved", "id": approval_id, "decision": resolution.decision.value}


@router.get("/live-fragment", response_class=HTMLResponse)
def approvals_live_fragment(request: Request, session_id: str | None = None) -> HTMLResponse:
    """Return an HTML fragment the live-session page embeds.

    Each pending approval becomes a row with three buttons that POST the
    resolution back to ``/approvals/{id}/resolve``. The fragment is
    intentionally minimal so it can be inlined into the existing live
    dashboard without pulling a new framework.
    """
    effective_tenant = _resolve_tenant(request)
    app = request.scope.get("app") or getattr(request, "app", None)
    pending = [
        a
        for a in get_default_queue().list_pending(session_id=session_id)
        if session_accessible_in_tenant(app, a.session_id, effective_tenant)
    ]
    if not pending:
        return HTMLResponse(
            '<div class="approvals-empty">No pending approvals</div>',
            media_type="text/html",
        )
    rows: list[str] = []
    for approval in pending:
        args_json = html.escape(json.dumps(approval.tool_args))
        nonce_attr = html.escape(approval.nonce_hex)
        rows.append(
            f'<div class="approval-row" data-id="{html.escape(approval.id)}" data-nonce="{nonce_attr}">'
            f'<div class="approval-meta">'
            f'<span class="approval-tool">{html.escape(approval.tool_name)}</span> '
            f'<span class="approval-role">{html.escape(approval.agent_role)}</span> '
            f'<span class="approval-session">{html.escape(approval.session_id)}</span>'
            f"</div>"
            f'<pre class="approval-args">{args_json}</pre>'
            f'<div class="approval-actions">'
            f"<button onclick=\"resolveApproval('{html.escape(approval.id)}', 'allow')\">Approve</button>"
            f"<button onclick=\"resolveApproval('{html.escape(approval.id)}', 'reject')\">Reject</button>"
            f"<button onclick=\"resolveApproval('{html.escape(approval.id)}', 'always')\">Always</button>"
            f"</div></div>"
        )
    script = (
        "<script>"
        "function resolveApproval(id, decision){"
        "var el=document.querySelector('[data-id=\"'+id+'\"]');"
        "var nonce=el?el.getAttribute('data-nonce'):'';"
        "fetch('/approvals/'+encodeURIComponent(id)+'/resolve',"
        "{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({decision:decision,nonce:nonce})})"
        ".then(function(r){if(r.ok && el){el.remove();}});}"
        "</script>"
    )
    body = f'<section id="approvals-panel"><h3>Pending approvals</h3>{"".join(rows)}{script}</section>'
    return HTMLResponse(body, media_type="text/html")
