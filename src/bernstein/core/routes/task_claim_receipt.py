"""Verifiable claim-receipt route for the task server (#2555).

``POST /tasks/claim-receipt`` drives the dependency-gated claim path
(:func:`bernstein.core.tasks.claim.claim_next_entry` plus
:class:`~bernstein.core.tasks.claim.ClaimFilter`) and returns a signed,
content-addressed :class:`~bernstein.core.protocols.mcp.claim_receipt.ClaimReceipt`
instead of the mutable task projection the older claim routes return.

The receipt is the returned projection of the same dependency snapshot the
existing ``task.claim_receipt`` audit event already records
(:func:`record_task_claim_receipt`), so this route reuses that event rather
than adding a new one. It embeds the audit-chain head the event recorded, so
a worker holds an object it can re-verify offline against the audited run. A
filter that matches no eligible row returns a signed *refusal* receipt: a
claim attempt is never a silent skip.

The atomic backlog-lock semantics are unchanged - ``claim_next_entry`` holds
the cross-thread and cross-process backlog lock for the flip - and the
operator force-claim recovery route is left untouched.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, HTTPException, Request

from bernstein.core.log_safe import for_log
from bernstein.core.protocols.mcp.claim_receipt import (
    ClaimReceipt,
    backlog_head,
    filter_digest,
    sign_claim_receipt,
)
from bernstein.core.routes.task_crud import (
    _caller_agent_role,  # pyright: ignore[reportPrivateUsage]
    _checked_claim_session,  # pyright: ignore[reportPrivateUsage]
    _get_sse_bus,  # pyright: ignore[reportPrivateUsage]
    _get_store,  # pyright: ignore[reportPrivateUsage]
    _resolve_request_tenant_scope,  # pyright: ignore[reportPrivateUsage]
)
from bernstein.core.security.audit_chain import AuditChainStore, record_task_claim_receipt
from bernstein.core.security.auth_middleware import agent_task_scope, auth_disabled_via_opt_out
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.server import ClaimReceiptRequest  # noqa: TC001  (FastAPI resolves the body model at runtime)
from bernstein.core.tasks.claim import Backlog, ClaimFilter, claim_next_entry
from bernstein.core.tasks.store_claim import claim_store_entry, task_claim_snapshot

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

router = APIRouter()

#: Claim receipts are signed with a dedicated install identity persisted
#: alongside the mailbox identity. The receipt embeds its own public half, so
#: an offline verifier checks the signature without any key lookup.
_CLAIM_IDENTITY_PRIVATE = "claim_signing.pem"
_CLAIM_IDENTITY_PUBLIC = "claim_signing.pub"

#: The claim path used for the reused ``task.claim_receipt`` audit event.
#:
#: ``mcp_claim`` rows are minted against ``task-backlog.json``, a store
#: :class:`~bernstein.core.tasks.task_store_core.TaskStore` never touches,
#: and the backlog has no surrender transition, so no matching
#: ``task.release_receipt`` is ever recorded for them (#3072). The path is
#: therefore listed in
#: :data:`bernstein.core.security.audit_chain.UNRELEASED_CLAIM_PATHS`, and
#: verifiers folding the chain scope
#: :func:`~bernstein.core.security.audit_chain.reconstruct_claim_holders`
#: with ``claim_paths`` so these acquisition-only rows are not read as
#: outstanding holds.
_MCP_CLAIM_PATH = "mcp_claim"


def _get_claim_backlog_path(request: Request) -> Path:
    """Return the shared JSON backlog the claim path atomically claims from."""
    configured = getattr(request.app.state, "claim_backlog_path", None)
    if configured is not None:
        return configured  # type: ignore[no-any-return]
    runtime_dir: Path = request.app.state.runtime_dir  # type: ignore[attr-defined]
    return runtime_dir / "task-backlog.json"


def _get_claim_identity_dir(request: Request) -> Path:
    """Return the directory holding the install's claim-signing identity."""
    configured = getattr(request.app.state, "claim_identity_dir", None)
    if configured is not None:
        return configured  # type: ignore[no-any-return]
    sdd_dir: Path = request.app.state.sdd_dir  # type: ignore[attr-defined]
    return sdd_dir / "identity"


def _get_audit_chain(request: Request) -> AuditChainStore | None:
    app_state = getattr(getattr(request, "app", None), "state", None)
    return getattr(app_state, "audit_chain", None) if app_state is not None else None


def _is_registered_agent_id(request: Request, candidate: str) -> bool:
    if not candidate:
        return False
    app_state = getattr(getattr(request, "app", None), "state", None)
    store = getattr(app_state, "identity_store", None) if app_state is not None else None
    get_fn = getattr(store, "get", None) if store is not None else None
    if not callable(get_fn):
        return False
    try:
        return get_fn(candidate) is not None
    except Exception:  # intentional-broad-except: defensive store lookup
        return False


def _refuse_claim_binding(
    request: Request,
    *,
    claimer_id: str,
    actor: str,
    reason: str,
    status_code: int,
    detail: str,
) -> None:
    """Audit-record a claim-receipt principal refusal and raise HTTPException."""
    chain = _get_audit_chain(request)
    if chain is not None:
        try:
            chain.log_with_prev_digest(
                event_type="task.claim_receipt.refused",
                actor=actor or "anonymous",
                resource_type="task_claim",
                resource_id=claimer_id[:128],
                details={
                    "claimer_id": claimer_id[:128],
                    "caller": actor,
                    "reason": reason,
                    "status_code": status_code,
                },
            )
        except Exception as exc:  # intentional-broad-except: audit mirror is best-effort
            logger.warning("task.claim_receipt refusal mirror failed: %s", type(exc).__name__)
    logger.warning(
        "task.claim_receipt refused: claimer_id=%s actor=%s reason=%s status=%d",
        sanitize_log(claimer_id[:128]),
        sanitize_log(actor or "<none>"),
        reason,
        status_code,
    )
    raise HTTPException(status_code=status_code, detail=detail)


def _require_authenticated_claimer(request: Request, claimer_id: str) -> str:
    """Bind ``claimer_id`` fail-closed to the authenticated credential and return the audit actor.

    Principal binding rules:
    * Cluster secret: always refused (``403``).
    * Registered ``AgentIdentity`` / ``agent_id`` JWT: ``claimer_id`` must match
      the token's bound ``id`` or ``session_id`` (``404`` non-oracle on mismatch).
    * SSO ``user`` / ``sub``-only JWT: ``claimer_id`` must match the user's own
      principal and is disjoint from ``"operator"`` and registered
      :class:`AgentIdentityStore` ids (``404`` on mismatch/collision).
    * Legacy ``BERNSTEIN_AUTH_TOKEN`` operator bearer: acts as the trusted
      orchestrator dispatcher for unregistered worker session labels (recording
      ``actor="operator"`` in ``task.claim_receipt``), while refusing
      impersonation of any registered :class:`AgentIdentityStore` id (``404``).
    """
    auth_claims: object = getattr(request.state, "auth_claims", None)
    claims = cast("dict[str, object]", auth_claims) if isinstance(auth_claims, dict) else None
    if claims is not None and claims.get("cluster") is True:
        _refuse_claim_binding(
            request,
            claimer_id=claimer_id,
            actor="cluster",
            reason="cluster_credential_forbidden",
            status_code=403,
            detail="Cluster credential cannot claim tasks via claim-receipt",
        )

    agent_identity: object = getattr(request.state, "agent_identity", None)
    if agent_identity is not None:
        allowed_agent = {
            s.strip()
            for s in (getattr(agent_identity, "id", None), getattr(agent_identity, "session_id", None))
            if isinstance(s, str) and s.strip() and s.strip() != "operator"
        }
        actor_id = str(getattr(agent_identity, "id", "") or "").strip()
        if claimer_id not in allowed_agent:
            _refuse_claim_binding(
                request,
                claimer_id=claimer_id,
                actor=actor_id,
                reason="claimer_mismatch",
                status_code=404,
                detail=f"Session '{claimer_id}' not found",
            )
        return actor_id or claimer_id

    user: object = getattr(request.state, "user", None)
    if user is not None:
        actor_user = str(getattr(user, "id", "") or "").strip()
        allowed_user = {
            s.strip()
            for s in (getattr(user, "id", None), getattr(user, "email", None))
            if isinstance(s, str)
            and s.strip()
            and s.strip() != "operator"
            and not _is_registered_agent_id(request, s.strip())
        }
        if claimer_id not in allowed_user:
            _refuse_claim_binding(
                request,
                claimer_id=claimer_id,
                actor=actor_user,
                reason="namespace_collision"
                if _is_registered_agent_id(request, claimer_id) or claimer_id == "operator"
                else "claimer_mismatch",
                status_code=404,
                detail=f"Session '{claimer_id}' not found",
            )
        return actor_user or claimer_id

    if claims is not None:
        if claims.get("legacy") is True:
            if _is_registered_agent_id(request, claimer_id):
                _refuse_claim_binding(
                    request,
                    claimer_id=claimer_id,
                    actor="operator",
                    reason="namespace_collision",
                    status_code=404,
                    detail=f"Session '{claimer_id}' not found",
                )
            return "operator"
        claim_agent = claims.get("agent_id")
        if isinstance(claim_agent, str) and claim_agent.strip():
            resolved_agent = claim_agent.strip()
            if resolved_agent == "operator" or claimer_id != resolved_agent:
                _refuse_claim_binding(
                    request,
                    claimer_id=claimer_id,
                    actor=resolved_agent,
                    reason="claimer_mismatch",
                    status_code=404,
                    detail=f"Session '{claimer_id}' not found",
                )
            return resolved_agent
        claim_sub = claims.get("sub")
        if isinstance(claim_sub, str) and claim_sub.strip():
            resolved_sub = claim_sub.strip()
            if (
                resolved_sub == "operator"
                or _is_registered_agent_id(request, resolved_sub)
                or claimer_id != resolved_sub
            ):
                _refuse_claim_binding(
                    request,
                    claimer_id=claimer_id,
                    actor=resolved_sub,
                    reason="claimer_mismatch",
                    status_code=404,
                    detail=f"Session '{claimer_id}' not found",
                )
            return resolved_sub
        _refuse_claim_binding(
            request,
            claimer_id=claimer_id,
            actor="",
            reason="unbound_credential",
            status_code=403,
            detail="Authenticated credential lacks a bound claimer identity",
        )

    state_principal = getattr(request.state, "agent_id", None) or getattr(request.state, "principal", None)
    if isinstance(state_principal, str) and state_principal.strip():
        if claimer_id != state_principal.strip():
            _refuse_claim_binding(
                request,
                claimer_id=claimer_id,
                actor=state_principal.strip(),
                reason="claimer_mismatch",
                status_code=404,
                detail=f"Session '{claimer_id}' not found",
            )
        return state_principal.strip()

    if bool(getattr(request.state, "auth_disabled", False)) or auth_disabled_via_opt_out():
        return "task_server"
    _refuse_claim_binding(
        request,
        claimer_id=claimer_id,
        actor="",
        reason="unauthenticated",
        status_code=403,
        detail="Authenticated claimer identity is required",
    )
    return "task_server"


@router.post(
    "/tasks/claim-receipt",
    responses={
        503: {"description": "Server is draining -- no new claims accepted"},
    },
)
async def claim_receipt(body: ClaimReceiptRequest, request: Request) -> dict[str, object]:
    """Claim the next eligible backlog row and return a signed claim receipt.

    The dependency gate is enforced by :class:`ClaimFilter`: a row is offered
    only when its ``depends_on`` are all in ``completed_ids``. The granted
    claim is mirrored into the audit chain via the existing
    ``record_task_claim_receipt`` (no new event type), and the returned
    receipt embeds that event's chain head so the claim verifies offline. A
    filter matching no eligible row returns a signed refusal receipt.

    Legacy backlog rows retain precedence in the default tenant. Otherwise
    this route acquires the original tenant-scoped TaskStore row atomically.
    TaskStore receipts include backlogSource="task_store" and a hash-bound,
    caller-scoped backlogSnapshot for independent offline verification.
    """
    if request.app.state.draining:  # type: ignore[attr-defined]
        raise HTTPException(status_code=503, detail="Server is draining -- no new claims accepted")

    store = _get_store(request)
    if store.claim_admission_controlled:
        # This endpoint's legacy JSON backlog mutates outside the TaskStore
        # lock. Until that consumer is enrolled, refuse the complete endpoint
        # in controlled mode rather than advertise a bypassable controller.
        raise HTTPException(status_code=503, detail="Claim receipts are not supported in controlled claim mode")
    claim_actor = _require_authenticated_claimer(request, body.claimer_id)

    tenant_id = _resolve_request_tenant_scope(request)
    claimer_id = _checked_claim_session(body.claimer_id)
    assert claimer_id is not None
    agent_role = _caller_agent_role(request)
    if agent_role is not None and body.role is not None and body.role != agent_role:
        raise HTTPException(status_code=403, detail="role mismatch: claim role differs from token role")
    from bernstein.core.security.tenant_gate import enforce_session_binding_for_request

    enforce_session_binding_for_request(request, claimer_id)
    backlog_path = _get_claim_backlog_path(request)
    # The server picks the row, so there is no id for the path gate to check:
    # a task-scoped agent token is limited to its own ids in the claim filter
    # instead, and a row outside its scope is never chosen.  The scope is part
    # of the filter digest, so the receipt records what it was granted under.
    claim_filter = ClaimFilter(
        project=body.project,
        role=agent_role if agent_role is not None else body.role,
        capability=body.capability,
        completed_ids=frozenset(body.completed_ids),
        max_attempts=body.max_attempts,
        task_ids=agent_task_scope(request),
    )
    fingerprint = body.claimer_card_fingerprint or "unregistered"

    entry = (
        claim_next_entry(backlog_path, claimer_id=claimer_id, filter=claim_filter) if tenant_id == "default" else None
    )
    source = "task-backlog.json"
    if entry is None:
        entry = await claim_store_entry(_get_store(request), tenant_id, claim_filter, claimer_id)
        if (
            entry is not None
            or tenant_id != "default"
            or task_claim_snapshot(_get_store(request), tenant_id, agent_task_scope(request))
        ):
            source = "task_store"

    # Reproject the post-claim backlog head from disk: wall-clock is stripped
    # inside backlog_head, so the head matches on a later offline reprojection.
    rows = (
        task_claim_snapshot(_get_store(request), tenant_id, agent_task_scope(request))
        if source == "task_store"
        else [e.to_dict() for e in Backlog.load(backlog_path).entries]
    )
    fd = filter_digest(claim_filter)
    bh = backlog_head(rows)

    chain = _get_audit_chain(request)
    if entry is None:
        chain_head = chain.prev_chain_digest if chain is not None else ""
        receipt = ClaimReceipt.refusal(
            claimer_card_fingerprint=fingerprint,
            backlog_head=bh,
            filter_digest=fd,
            chain_head=chain_head,
        )
        logger.info(
            "task.claim_receipt refused: claimer=%s role=%s (no eligible row)",
            for_log(body.claimer_id),
            for_log(str(body.role)),
        )
    else:
        chain_head = ""
        if chain is not None:
            task_version = entry.attempts
            if source == "task_store":
                task = _get_store(request).get_task(entry.id)
                assert task is not None
                task_version = task.version
            try:
                event = record_task_claim_receipt(
                    chain=chain,
                    task_id=entry.id,
                    role=entry.role or "",
                    claimed_by=body.claimer_id,
                    depends_on=list(entry.depends_on),
                    task_version=task_version,
                    claim_path="by_id" if source == "task_store" else _MCP_CLAIM_PATH,
                    actor=claim_actor,
                )
                chain_head = str(event.details.get("prev_chain_digest", ""))
            except Exception as exc:  # intentional-broad-except: audit mirror is best-effort, never blocks the claim
                logger.warning("task.claim_receipt audit mirror failed: %s", type(exc).__name__)
        receipt = ClaimReceipt.granted_receipt(
            task_id=entry.id,
            claimer_card_fingerprint=fingerprint,
            backlog_head=bh,
            filter_digest=fd,
            chain_head=chain_head,
        )
        _get_sse_bus(request).publish(
            "task_claimed",
            json.dumps({"task_id": entry.id, "claimer": body.claimer_id, "receipt_hash": receipt.receipt_hash}),
            tenant_id=tenant_id,
        )
        logger.info(
            "task.claim_receipt granted: task_id=%s claimer=%s",
            sanitize_log(entry.id),
            for_log(body.claimer_id),
        )

    from bernstein.core.lineage.identity import load_or_create_signing_identity

    private_pem, public_pem = load_or_create_signing_identity(
        _get_claim_identity_dir(request),
        private_name=_CLAIM_IDENTITY_PRIVATE,
        public_name=_CLAIM_IDENTITY_PUBLIC,
    )
    signed = sign_claim_receipt(receipt, private_key_pem=private_pem, public_key_pem=public_pem)
    wire = signed.to_wire()
    if source == "task_store":
        wire["backlogSource"] = source
        wire["backlogSnapshot"] = rows
    return wire
