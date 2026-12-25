"""Hook receiver routes for Claude Code hook events.

Receives HTTP POST callbacks from Claude Code's built-in hook system
(PostToolUse, Stop, PreCompact, SubagentStart, SubagentStop).  The
adapter injects these hooks into ``.claude/settings.local.json`` before
spawning so every tool invocation and lifecycle event is reported in
real time.

Authentication
--------------------------
The endpoint is mounted outside the bearer-auth gate because Claude Code's
hook runner cannot carry Bearer tokens.  Instead, each request is signed
with HMAC-SHA256 using the shared secret configured via
``BERNSTEIN_HOOK_SECRET``. When it is unset, spawned agents sign with a secret
derived from ``BERNSTEIN_AUTH_TOKEN``, and a sender the operator runs may sign
with that token itself. Requests without a matching
``X-Bernstein-Hook-Signature-256`` header are rejected with 401.

Security
--------------------
``session_id`` is strictly validated before any filesystem work.  Values
containing path separators, ``..``, null bytes, or anything outside
``^[A-Za-z0-9_-]{1,128}$`` are rejected with 400.  This blocks URL-encoded
traversal such as ``/hooks/..%2F..%2Fruntime%2Fsignals%2FSHUTDOWN`` from
forging completion markers or clobbering runtime state.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from bernstein.core.hooks_receiver import (
    InvalidSessionIdError,
    parse_hook_event,
    process_hook_event,
    validate_session_id,
)
from bernstein.core.run_auth_token import HOOK_SECRET_ENV, OPERATOR_TOKEN_ENV, derive_hook_secret
from bernstein.core.server.webhook_signatures import verify_hmac_sha256

router = APIRouter()
logger = logging.getLogger(__name__)

_HOOK_SIGNATURE_HEADER = "x-bernstein-hook-signature-256"


def _accepted_hook_secrets() -> tuple[str, ...]:
    """Return the HMAC secrets a hook request may be signed with.

    A configured ``BERNSTEIN_HOOK_SECRET`` is the only one. Without it, agents
    sign with the secret derived from ``BERNSTEIN_AUTH_TOKEN``; the token itself
    stays valid for existing senders, since whoever holds it can already call
    every route.
    """
    secret = os.environ.get(HOOK_SECRET_ENV, "").strip()
    if secret:
        return (secret,)
    operator_token = os.environ.get(OPERATOR_TOKEN_ENV, "").strip()
    return (derive_hook_secret(operator_token), operator_token) if operator_token else ()


def _verify_hook_signature(request: Request, body: bytes) -> JSONResponse | None:
    """Validate the hook HMAC signature.

    Returns a 401 JSONResponse when the secret is missing or when the
    request carries no (or an invalid) signature.  Returns ``None`` when
    validation passes.

    When no secret is configured the endpoint is *disabled* (returns 401) -
    hooks cannot be authenticated and must not be trusted by default.
    Operators who deliberately run without auth set
    ``BERNSTEIN_AUTH_DISABLED=1`` at the app level; in that mode the SSO
    middleware is bypassed and this helper is not invoked because the
    caller never reaches it.
    """
    secrets = _accepted_hook_secrets()
    if not secrets:
        return JSONResponse(
            status_code=401,
            content={
                "detail": (
                    "Hook endpoint is not configured: set "
                    "BERNSTEIN_HOOK_SECRET (or BERNSTEIN_AUTH_TOKEN) "
                    "to the shared secret used by the Claude Code hook "
                    "runner."
                ),
            },
        )
    provided = request.headers.get(_HOOK_SIGNATURE_HEADER, "")
    if not provided or not any(verify_hmac_sha256(body, provided, secret, prefix="sha256=") for secret in secrets):
        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid or missing hook signature"},
        )
    return None


def _get_workdir(request: Request) -> Path:
    """Return the repository root from application state."""
    workdir = getattr(request.app.state, "workdir", None)
    if isinstance(workdir, Path):
        return workdir
    sdd_dir = getattr(request.app.state, "sdd_dir", None)
    if isinstance(sdd_dir, Path) and sdd_dir.name == ".sdd":
        return sdd_dir.parent
    return Path.cwd()


def _reject(detail: str, status_code: int = 400) -> JSONResponse:
    """Return a 400-style rejection with a consistent error envelope."""
    return JSONResponse(
        content={"status": "error", "detail": detail},
        status_code=status_code,
    )


@router.post("/hooks/{session_id}")
async def receive_hook(session_id: str, request: Request) -> JSONResponse:
    """Receive a hook event from Claude Code.

    Claude Code sends structured JSON with at minimum a ``hook_event_name``
    field.  The event is parsed, persisted to a JSONL sidecar, and triggers
    side effects (heartbeat touch, completion markers, etc.).

    The request body is verified against
    ``X-Bernstein-Hook-Signature-256`` (HMAC-SHA256 over the raw body,
    keyed with ``BERNSTEIN_HOOK_SECRET``) *before* any parsing or
    filesystem work - this is the authentication boundary for the
    endpoint. The ``session_id`` is then validated against
    a strict allowlist to prevent path traversal.

    Args:
        session_id: Agent session identifier from the URL path.
        request: The incoming FastAPI request.

    Returns:
        JSON response with status and action taken, 401 if signature
        verification fails, or 400 if ``session_id`` is unsafe / body
        is not valid JSON.
    """
    raw_body = await request.body()
    denied = _verify_hook_signature(request, raw_body)
    if denied is not None:
        return denied

    try:
        validate_session_id(session_id)
    except InvalidSessionIdError as exc:
        logger.warning(
            "Rejected hook POST with unsafe session_id: %s",
            exc,
        )
        return _reject("invalid session_id")

    try:
        body: dict[str, Any] = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _reject("invalid JSON body")

    workdir = _get_workdir(request)
    try:
        event = parse_hook_event(session_id, body)
        result = process_hook_event(event, workdir)
    except InvalidSessionIdError as exc:
        # Defense in depth - primary validation above should have
        # already caught this, but we re-map any downstream rejection
        # from the receiver to a 400 rather than a 500.
        logger.warning("Hook receiver rejected session_id downstream: %s", exc)
        return _reject("invalid session_id")
    return JSONResponse(content=result, status_code=200)
