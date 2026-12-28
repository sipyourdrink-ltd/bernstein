"""Agent identity lifecycle routes - create, list, revoke, audit."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

# Runtime import (not type-only): FastAPI resolves this annotation at
# route-registration time to build the query-param validator.
from bernstein.core.identity.agent_jwt import AgentIdentityStatus  # noqa: TC001

if TYPE_CHECKING:
    from pathlib import Path

router = APIRouter(tags=["identities"])


def identity_store_for_request(request: Request) -> Any:
    """Lazily create or retrieve the identity store from app state.

    Shared with :mod:`bernstein.core.routes.scim`: the SCIM surface projects the
    same principals this router serves, so both must read one store.
    """
    from bernstein.core.identity.agent_jwt import AgentIdentityStore

    store = getattr(request.app.state, "identity_store", None)
    if store is None:
        runtime_dir: Path = request.app.state.runtime_dir  # type: ignore[assignment]
        auth_dir = runtime_dir.parent / "auth"
        store = AgentIdentityStore(auth_dir)
        request.app.state.identity_store = store  # type: ignore[attr-defined]
    return store


# ---------------------------------------------------------------------------
# GET /identities - list all agent identities
# ---------------------------------------------------------------------------


@router.get("/identities")
def list_identities(
    request: Request,
    status: AgentIdentityStatus | None = None,
    role: str | None = None,
) -> JSONResponse:
    """List agent identities with optional status/role filters.

    ``status`` is validated against the :class:`AgentIdentityStatus`
    enum by FastAPI, so an unknown value yields a ``422`` rather than
    reaching the handler and raising an unhandled ``ValueError``.
    """
    from bernstein.core.security.tenant_gate import (
        identity_accessible_in_tenant,
        resolve_request_effective_tenant,
    )

    try:
        effective_tenant = resolve_request_effective_tenant(request)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None

    app = request.scope.get("app") or getattr(request, "app", None)
    store = identity_store_for_request(request)
    identities = [
        i
        for i in store.list_identities(status=status, role=role)
        if identity_accessible_in_tenant(app, i, effective_tenant)
    ]

    return JSONResponse(
        {
            "identities": [
                {
                    "id": i.id,
                    "role": i.role,
                    "session_id": i.session_id,
                    "status": i.status.value,
                    "permissions": sorted(i.permissions),
                    "created_at": i.created_at,
                    "parent_identity_id": i.parent_identity_id,
                }
                for i in identities
            ],
            "total": len(identities),
        }
    )


# ---------------------------------------------------------------------------
# GET /identities/{identity_id} - get single identity
# ---------------------------------------------------------------------------


@router.get("/identities/{identity_id}", responses={404: {"description": "Identity not found"}})
def get_identity(request: Request, identity_id: str) -> JSONResponse:
    """Get details for a single agent identity."""
    identity = identity_store_for_request(request).get(identity_id)
    if identity is None:
        raise HTTPException(status_code=404, detail=f"Identity {identity_id!r} not found")

    result = identity.to_dict()
    # Never expose credential hashes via the API.
    result.pop("credential", None)
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# POST /identities/{identity_id}/revoke - revoke an identity
# ---------------------------------------------------------------------------


@router.post("/identities/{identity_id}/revoke", responses={404: {"description": "Identity not found"}})
async def revoke_identity(request: Request, identity_id: str) -> JSONResponse:
    """Revoke an agent identity."""
    body: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        body = await request.json()

    store = identity_store_for_request(request)
    reason = str(body.get("reason", ""))
    ok = store.revoke(identity_id, reason=reason, actor="api")
    if not ok:
        raise HTTPException(status_code=404, detail=f"Identity {identity_id!r} not found")
    return JSONResponse({"identity_id": identity_id, "status": "revoked"})


# ---------------------------------------------------------------------------
# GET /identities/{identity_id}/audit - audit trail for an identity
# ---------------------------------------------------------------------------


@router.get("/identities/{identity_id}/audit")
def identity_audit(request: Request, identity_id: str, limit: int = 100) -> JSONResponse:
    """Return the audit trail for an agent identity."""
    events = identity_store_for_request(request).get_audit_trail(identity_id, limit=limit)
    return JSONResponse(
        {
            "identity_id": identity_id,
            "events": [e.to_dict() for e in events],
            "total": len(events),
        }
    )
