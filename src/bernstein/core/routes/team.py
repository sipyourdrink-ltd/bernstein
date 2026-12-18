"""Team state read API - expose current team roster to CLI/TUI consumers."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from bernstein.core.team_state import TeamStateStore

router = APIRouter()


def _get_sdd_dir(request: Request) -> Path:
    sdd_dir = getattr(request.app.state, "sdd_dir", None)
    if isinstance(sdd_dir, Path):
        return sdd_dir
    workdir = getattr(request.app.state, "workdir", None)
    if isinstance(workdir, Path):
        return workdir / ".sdd"
    return Path.cwd() / ".sdd"


# ---------------------------------------------------------------------------
# GET /team - full team summary
# ---------------------------------------------------------------------------


@router.get("/team")
def team_summary(request: Request) -> JSONResponse:
    """Return a summary of the current team state scoped to the caller's tenant.

    Includes total members, active/finished counts, role distribution,
    and full per-member metadata.
    """
    from bernstein.core.security.tenant_gate import resolve_request_effective_tenant, session_accessible_in_tenant

    app = request.scope.get("app") or getattr(request, "app", None)
    effective_tenant = resolve_request_effective_tenant(request)
    store = TeamStateStore(_get_sdd_dir(request))
    members = [
        m
        for m in store.list_members()
        if session_accessible_in_tenant(app, m.agent_id, effective_tenant, request=request)
    ]
    active = [m for m in members if m.is_active]
    dead = [m for m in members if not m.is_active]
    roles: dict[str, int] = {}
    for m in active:
        roles[m.role] = roles.get(m.role, 0) + 1
    return JSONResponse(
        {
            "total_members": len(members),
            "active_count": len(active),
            "finished_count": len(dead),
            "roles": roles,
            "members": [m.to_dict() for m in members],
        }
    )


# ---------------------------------------------------------------------------
# GET /team/active - active members only
# ---------------------------------------------------------------------------


@router.get("/team/active")
def team_active(request: Request) -> JSONResponse:
    """Return only active team members scoped to the caller's tenant."""
    from bernstein.core.security.tenant_gate import resolve_request_effective_tenant, session_accessible_in_tenant

    app = request.scope.get("app") or getattr(request, "app", None)
    effective_tenant = resolve_request_effective_tenant(request)
    members = [
        m
        for m in TeamStateStore(_get_sdd_dir(request)).list_members(active_only=True)
        if session_accessible_in_tenant(app, m.agent_id, effective_tenant, request=request)
    ]
    return JSONResponse({"members": [m.to_dict() for m in members]})


# ---------------------------------------------------------------------------
# GET /team/{agent_id} - single member lookup
# ---------------------------------------------------------------------------


@router.get("/team/{agent_id}")
def team_member(request: Request, agent_id: str) -> JSONResponse:
    """Return metadata for a single team member.

    Returns 404 if the agent is not in the team roster.
    """
    member = TeamStateStore(_get_sdd_dir(request)).get_member(agent_id)
    if member is None:
        return JSONResponse({"error": f"Agent {agent_id!r} not found in team"}, status_code=404)
    return JSONResponse(member.to_dict())
