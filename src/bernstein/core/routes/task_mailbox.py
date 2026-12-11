"""Worker mailbox routes for the task server (#2357).

``POST /tasks/{task_id}/messages`` appends one typed, size-capped message
to the HMAC-chained mailbox journal and mirrors it into the audit chain;
``GET /tasks/{task_id}/messages`` is the poll channel that delivers
pending messages in chain append order - a total, replay-stable order.
A worker that finds a cross-cutting problem hands it to the tasks still
in flight without waiting for a scheduler re-dispatch.
"""

from __future__ import annotations

import json
import logging
from typing import cast

from fastapi import APIRouter, HTTPException, Request

from bernstein.core.communication.rendezvous import RENDEZVOUS_CLOSED_KIND, RENDEZVOUS_OPEN_KIND
from bernstein.core.communication.task_mailbox import (
    MailboxAuthorizationError,
    MailboxError,
    MailboxFull,
    MailboxMessage,
    TaskMailbox,
)
from bernstein.core.log_safe import for_log
from bernstein.core.routes.task_crud import (
    _get_sse_bus,
    _get_store,
    _require_task_access,
)
from bernstein.core.security.audit_chain import AuditChainStore, record_task_mailbox_message
from bernstein.core.security.auth_middleware import auth_disabled_via_opt_out
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.server import (
    TaskAskRequest,
    TaskAskResponse,
    TaskMessagePost,
    TaskMessageResponse,
    TaskRendezvousReplyRequest,
    TaskRendezvousReplyResponse,
)
from bernstein.core.tasks.suspension import RendezvousRefusedError, blocking_ask, post_rendezvous_reply

logger = logging.getLogger(__name__)

router = APIRouter()

_MAILBOX_RESPONSES: dict[int | str, dict[str, str]] = {
    404: {"description": "Task not found"},
    422: {"description": "Unknown message kind or body over the byte cap"},
    429: {"description": "Recipient task mailbox is full"},
}


def _get_mailbox(request: Request) -> TaskMailbox:
    mailbox = getattr(request.app.state, "task_mailbox", None)
    if mailbox is None:
        raise HTTPException(status_code=503, detail="Task mailbox is not configured")
    return mailbox


def _get_audit_chain(request: Request) -> AuditChainStore | None:
    return getattr(request.app.state, "audit_chain", None)


def _message_to_response(message: MailboxMessage) -> TaskMessageResponse:
    return TaskMessageResponse(
        seq=message.seq,
        task_id=message.task_id,
        sender=message.sender,
        sender_card_fingerprint=message.sender_card_fingerprint,
        kind=message.kind,
        body=message.body,
        body_hash=message.body_hash,
        redaction_count=message.redaction_count,
        timestamp=message.timestamp,
        prev_entry_hash=message.prev_entry_hash,
        entry_hash=message.entry_hash,
        signature=message.signature,
        signer_public_key_pem=message.signer_public_key_pem,
    )


def _record_message_effects(request: Request, message: MailboxMessage, *, tenant_id: str) -> None:
    """Mirror and publish an already-appended mailbox entry."""
    chain = _get_audit_chain(request)
    if chain is not None:
        try:
            record_task_mailbox_message(
                chain=chain,
                task_id=message.task_id,
                seq=message.seq,
                kind=message.kind,
                sender=message.sender,
                sender_card_fingerprint=message.sender_card_fingerprint,
                body_hash=message.body_hash,
                entry_hash=message.entry_hash,
                redaction_count=message.redaction_count,
            )
        except Exception as exc:  # intentional-broad-except: audit mirror is best-effort, never blocks the post
            logger.warning("task_mailbox: audit chain mirror failed: %s", type(exc).__name__)
    _get_sse_bus(request).publish(
        "task_message",
        json.dumps({"task_id": message.task_id, "seq": message.seq}),
        tenant_id=tenant_id,
    )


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


def _worker_mailbox_context(request: Request, task_id: str) -> tuple[str, list[str] | None]:
    """Return trusted sender and task scope for a worker-facing mailbox call."""
    auth_claims: object = getattr(request.state, "auth_claims", None)
    claims = cast("dict[str, object]", auth_claims) if isinstance(auth_claims, dict) else None
    if claims is not None and claims.get("cluster") is True:
        raise HTTPException(status_code=403, detail="Cluster credential cannot access task mailbox")
    identity = getattr(request.state, "agent_identity", None)
    if identity is not None:
        if str(identity.id) == "operator":
            raise HTTPException(status_code=403, detail="Reserved principal cannot act as agent identity")
        authorized_task_ids = list(identity.task_ids)
        if authorized_task_ids and task_id not in authorized_task_ids:
            raise HTTPException(status_code=403, detail="acting task is not in this agent's task scope")
        return str(identity.id), authorized_task_ids

    user = getattr(request.state, "user", None)
    if user is not None:
        uid = str(user.id).strip()
        if not uid or uid == "operator" or _is_registered_agent_id(request, uid):
            raise HTTPException(status_code=403, detail="SSO principal collides with reserved or agent identity")
        return uid, None

    if claims is not None:
        if claims.get("legacy") is True:
            return "operator", None
        claim_agent = claims.get("agent_id")
        if isinstance(claim_agent, str) and claim_agent.strip():
            resolved_agent = claim_agent.strip()
            if resolved_agent == "operator":
                raise HTTPException(status_code=403, detail="Reserved principal cannot act as agent identity")
            raw_tids = claims.get("task_ids")
            tids = [str(t) for t in raw_tids] if isinstance(raw_tids, list) else None
            if tids and task_id not in tids:
                raise HTTPException(status_code=403, detail="acting task is not in this agent's task scope")
            return resolved_agent, tids
        claim_sub = claims.get("sub")
        if isinstance(claim_sub, str) and claim_sub.strip():
            resolved_sub = claim_sub.strip()
            if resolved_sub == "operator" or _is_registered_agent_id(request, resolved_sub):
                raise HTTPException(status_code=403, detail="JWT subject collides with reserved or agent identity")
            return resolved_sub, None
        raise HTTPException(status_code=403, detail="Authenticated credential lacks a bound mailbox identity")

    state_principal = getattr(request.state, "agent_id", None) or getattr(request.state, "principal", None)
    if isinstance(state_principal, str) and state_principal.strip():
        return state_principal.strip(), None

    if bool(getattr(request.state, "auth_disabled", False)) or auth_disabled_via_opt_out():
        return "operator", None
    raise HTTPException(status_code=403, detail="Authenticated mailbox identity is required")


@router.post(
    "/tasks/{task_id}/messages",
    status_code=201,
    responses=_MAILBOX_RESPONSES,
)
async def post_task_message(task_id: str, body: TaskMessagePost, request: Request) -> TaskMessageResponse:
    """Append one typed message to the recipient task's mailbox.

    The message is DLP-redacted, HMAC-chained onto the mailbox journal,
    Ed25519-signed, and mirrored into the audit chain before the response
    is returned - the response IS the signed journal entry.
    """
    auth_claims: object = getattr(request.state, "auth_claims", None)
    claims = cast("dict[str, object]", auth_claims) if isinstance(auth_claims, dict) else None
    if claims is not None and claims.get("cluster") is True:
        raise HTTPException(status_code=403, detail="Cluster credential cannot post task mailbox messages")
    agent_identity = getattr(request.state, "agent_identity", None)
    authorized_task_ids: list[str] | None = None
    if agent_identity is not None:
        sender = str(agent_identity.id)
        if body.sender != sender:
            raise HTTPException(status_code=403, detail="mailbox sender must match the authenticated agent identity")
        authorized_task_ids = list(agent_identity.task_ids)
        if (
            authorized_task_ids
            and task_id not in authorized_task_ids
            and body.kind
            not in {
                RENDEZVOUS_OPEN_KIND,
                RENDEZVOUS_CLOSED_KIND,
            }
        ):
            raise HTTPException(status_code=403, detail=f"cross-task message kind {body.kind!r} is not permitted")
    elif (user := getattr(request.state, "user", None)) is not None:
        allowed_user_senders = {
            s.strip()
            for s in (str(user.id), str(getattr(user, "email", "") or ""))
            if s.strip() and s.strip() != "operator" and not _is_registered_agent_id(request, s.strip())
        }
        uid = str(user.id).strip()
        if (
            not uid
            or uid == "operator"
            or _is_registered_agent_id(request, uid)
            or body.sender not in allowed_user_senders
        ):
            raise HTTPException(status_code=403, detail="mailbox sender must match the authenticated principal")
        sender = uid
    elif claims is not None:
        if claims.get("legacy") is True:
            if body.sender != "operator":
                raise HTTPException(status_code=403, detail="mailbox sender must match the authenticated principal")
            sender = "operator"
        else:
            claim_agent = claims.get("agent_id")
            claim_sub = claims.get("sub")
            if isinstance(claim_agent, str) and claim_agent.strip():
                resolved_agent = claim_agent.strip()
                if resolved_agent == "operator" or body.sender != resolved_agent:
                    raise HTTPException(status_code=403, detail="mailbox sender must match the authenticated principal")
                sender = resolved_agent
            elif isinstance(claim_sub, str) and claim_sub.strip():
                resolved_sub = claim_sub.strip()
                if (
                    resolved_sub == "operator"
                    or _is_registered_agent_id(request, resolved_sub)
                    or body.sender != resolved_sub
                ):
                    raise HTTPException(status_code=403, detail="mailbox sender must match the authenticated principal")
                sender = resolved_sub
            else:
                raise HTTPException(status_code=403, detail="Authenticated credential lacks a bound mailbox identity")
            raw_tids = claims.get("task_ids")
            if isinstance(raw_tids, list):
                authorized_task_ids = [str(t) for t in raw_tids]
                if (
                    authorized_task_ids
                    and task_id not in authorized_task_ids
                    and body.kind
                    not in {
                        RENDEZVOUS_OPEN_KIND,
                        RENDEZVOUS_CLOSED_KIND,
                    }
                ):
                    raise HTTPException(
                        status_code=403, detail=f"cross-task message kind {body.kind!r} is not permitted"
                    )
    elif (
        isinstance(
            state_principal := (getattr(request.state, "agent_id", None) or getattr(request.state, "principal", None)),
            str,
        )
        and state_principal.strip()
    ):
        resolved_principal = state_principal.strip()
        if body.sender != resolved_principal:
            raise HTTPException(status_code=403, detail="mailbox sender must match the authenticated principal")
        sender = resolved_principal
    elif bool(getattr(request.state, "auth_disabled", False)) or auth_disabled_via_opt_out():
        sender = body.sender
    else:
        raise HTTPException(status_code=403, detail="Authenticated mailbox identity is required")

    task = _get_store(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)

    mailbox = _get_mailbox(request)
    try:
        message = mailbox.post(
            task_id=task_id,
            sender=sender,
            kind=body.kind,
            body=body.body,
            sender_card_fingerprint=body.sender_card_fingerprint or "unregistered",
            acting_task_id=body.acting_task_id,
            authorized_task_ids=authorized_task_ids,
        )
    except MailboxAuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except MailboxFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except MailboxError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    _record_message_effects(request, message, tenant_id=task.tenant_id)
    logger.info(
        "task.message posted: task_id=%s seq=%d kind=%s sender=%s redactions=%d",
        for_log(task_id),
        message.seq,
        sanitize_log(message.kind),
        sanitize_log(message.sender),
        message.redaction_count,
    )
    return _message_to_response(message)


@router.post(
    "/tasks/{task_id}/ask",
    responses={403: {"description": "Task scope mismatch"}, 404: {"description": "Task not found"}},
)
async def ask_task(task_id: str, body: TaskAskRequest, request: Request) -> TaskAskResponse:
    """Block ``task_id`` cooperatively until its mailbox rendezvous closes."""
    store = _get_store(request)
    waiter = store.get_task(task_id)
    awaited = store.get_task(body.awaited_task_id)
    if waiter is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    if awaited is None:
        raise HTTPException(status_code=404, detail=f"Task '{body.awaited_task_id}' not found")
    _require_task_access(waiter, request)
    _require_task_access(awaited, request)
    sender, authorized_task_ids = _worker_mailbox_context(request, task_id)
    try:
        answer = await blocking_ask(
            task_store=store,
            task_id=task_id,
            awaited_task_id=body.awaited_task_id,
            question=body.question.encode("utf-8"),
            mailbox=_get_mailbox(request),
            sender=sender,
            authorized_task_ids=authorized_task_ids or [],
            timeout_s=body.timeout_s,
            on_post=lambda message: _record_message_effects(request, message, tenant_id=waiter.tenant_id),
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=408, detail=str(exc)) from None
    except RendezvousRefusedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (MailboxError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return TaskAskResponse(answer=answer.decode("utf-8"))


@router.post(
    "/tasks/{task_id}/rendezvous/reply",
    status_code=201,
    responses={403: {"description": "Task scope mismatch"}, 404: {"description": "Task not found"}},
)
async def reply_to_rendezvous(
    task_id: str,
    body: TaskRendezvousReplyRequest,
    request: Request,
) -> TaskRendezvousReplyResponse:
    """Append the answer and close for a rendezvous awaited by ``task_id``."""
    task = _get_store(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)
    sender, authorized_task_ids = _worker_mailbox_context(request, task_id)
    try:
        reply, close = post_rendezvous_reply(
            mailbox=_get_mailbox(request),
            open_entry_hash=body.open_entry_hash,
            answer=body.answer.encode("utf-8"),
            sender=sender,
            acting_task_id=task_id,
            authorized_task_ids=authorized_task_ids or [],
        )
    except MailboxAuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except (MailboxError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    _record_message_effects(request, reply, tenant_id=task.tenant_id)
    _record_message_effects(request, close, tenant_id=task.tenant_id)
    return TaskRendezvousReplyResponse(reply=_message_to_response(reply), close=_message_to_response(close))


@router.get(
    "/tasks/{task_id}/messages",
    responses={404: {"description": "Task not found"}},
)
def get_task_messages(task_id: str, request: Request, since_seq: int = -1) -> list[TaskMessageResponse]:
    """Deliver pending messages for a task, in chain append order.

    ``since_seq`` is a deterministic cursor: pass the highest ``seq``
    already processed to receive only newer messages. Replaying the same
    journal always reproduces the same delivery order.
    """
    task = _get_store(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)
    mailbox = _get_mailbox(request)
    return [_message_to_response(m) for m in mailbox.pending(task_id, since_seq=since_seq)]
