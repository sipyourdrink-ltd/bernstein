"""Central principal-bound tenant scope enforcement for HTTP routes.

Every authenticated request carries a tenant binding established by
:mod:`bernstein.core.security.auth_middleware` via
:func:`bernstein.core.security.tenanting.bind_request_tenant`.  This module
enforces that binding centrally against the application's registered route
table before handlers run, and provides the shared ownership predicates used
by collection endpoints that filter returned records.

Covered path-addressed surfaces (derived from the registered route table,
including ``/api/v<n>`` mirrors):

* Per-task routes declaring ``{task_id}`` (and ``/tasks/{id}/...``)
* Per-session and per-agent routes declaring ``{session_id}`` or ``{agent_id}``
* Per-A2A-task routes declaring ``{a2a_task_id}``
* Per-approval queue routes declaring ``{approval_id}``
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from fastapi.responses import JSONResponse

from bernstein.core.approval.queue import get_default_queue
from bernstein.core.routes.route_table import route_path_templates
from bernstein.core.security.tenanting import (
    DEFAULT_TENANT_ID,
    normalize_tenant_id,
    request_tenant_cross_scope,
    request_tenant_id,
    requested_tenant_override,
    resolve_tenant_scope,
    try_normalize_tenant_id,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi import Request

_TEMPLATE_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"\{(?P<name>[^{}:]+)(?::(?P<convertor>[^{}]+))?\}")
_SYNTHETIC_PREFIX: Final[str] = "synthetic-"
_HMAC_EXCLUDED_PREFIXES: Final[tuple[str, ...]] = ("/hooks/",)
_API_VERSION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^/api/v\d+(?=/|$)")

_SESSION_PATTERNS_ATTR: Final[str] = "_tenant_gate_session_route_patterns"
_A2A_TASK_PATTERNS_ATTR: Final[str] = "_tenant_gate_a2a_task_route_patterns"
_APPROVAL_PATTERNS_ATTR: Final[str] = "_tenant_gate_approval_route_patterns"


def _compile_param_pattern(template: str, param_names: tuple[str, ...]) -> tuple[re.Pattern[str], str] | None:
    """Compile *template* capturing the first matching parameter in *param_names*."""
    captured: str | None = None
    for name in param_names:
        if f"{{{name}}}" in template:
            captured = name
            break
    if captured is None:
        return None
    parts: list[str] = []
    cursor = 0
    for match in _TEMPLATE_PARAM_RE.finditer(template):
        parts.append(re.escape(template[cursor : match.start()]))
        if match.group("name") == captured:
            parts.append(f"(?P<{captured}>[^/]+)")
        elif match.group("convertor") == "path":
            parts.append(".+")
        else:
            parts.append("[^/]+")
        cursor = match.end()
    parts.append(re.escape(template[cursor:]))
    return re.compile("^" + "".join(parts) + "$"), captured


def _memoise_patterns(
    app: Any | None,
    attr: str,
    param_names: tuple[str, ...],
    *,
    exclude_hmac_prefixes: bool = False,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compile and cache anchored route matchers for *param_names* on ``app.state``."""
    if app is None:
        return ()
    state = getattr(app, "state", None)
    cached: Any = getattr(state, attr, None) if state is not None else None
    if cached is not None:
        return cast("tuple[tuple[re.Pattern[str], str], ...]", cached)
    built: list[tuple[re.Pattern[str], str]] = []
    for template in route_path_templates(app):
        stripped = _API_VERSION_PREFIX_RE.sub("", template, count=1) or "/"
        if exclude_hmac_prefixes and stripped.startswith(_HMAC_EXCLUDED_PREFIXES):
            continue
        compiled = _compile_param_pattern(template, param_names)
        if compiled is not None:
            built.append(compiled)
    result = tuple(built)
    if state is not None:
        setattr(state, attr, result)
    return result


def _match_param(path: str, patterns: Sequence[tuple[re.Pattern[str], str]]) -> str | None:
    """Return the first captured path parameter value matching *path*, or None."""
    for pattern, group_name in patterns:
        match = pattern.match(path)
        if match is not None:
            return match.group(group_name)
    return None


def resolve_request_effective_tenant(request: Request, requested_tenant: str | None = None) -> str:
    """Resolve the authorized effective tenant for *request*.

    Combines the authentication-bound tenant with any explicit selector
    (``requested_tenant`` argument, ``?tenant=`` query parameter, or
    ``X-Tenant-Id`` header).  A mismatched selector raises
    :class:`PermissionError` unless the principal carries cross-tenant
    operator authority; an unknown tenant in a configured registry raises
    :class:`LookupError`.
    """
    app = request.scope.get("app") or getattr(request, "app", None)
    state = getattr(app, "state", None)
    registry = getattr(state, "tenant_registry", None)
    bound = request_tenant_id(request)
    cross_tenant = request_tenant_cross_scope(request)
    header_override = requested_tenant_override(request)

    raw_query = request.query_params.get("tenant")
    query_override = raw_query.strip() if isinstance(raw_query, str) and raw_query.strip() else None

    if requested_tenant is not None:
        override: str | None = requested_tenant
    elif query_override is not None:
        override = query_override
    else:
        override = header_override

    if header_override is not None and override != header_override and not cross_tenant:
        # Ensure a non-operator caller cannot mask a mismatched X-Tenant-Id
        # header behind a matching ?tenant= selector.
        resolve_tenant_scope(bound, header_override, registry=registry, allow_cross_tenant=False)

    return resolve_tenant_scope(
        bound,
        override,
        registry=registry,
        allow_cross_tenant=cross_tenant,
    )


def _owners_from_runtime_snapshot(state: Any, store: Any, session_id: str) -> set[str]:
    """Extract owning tenant ids for *session_id* from ``runtime/agents.json``."""
    runtime_dir = getattr(state, "runtime_dir", None)
    if not isinstance(runtime_dir, Path):
        sdd_dir = getattr(state, "sdd_dir", None)
        runtime_dir = sdd_dir / "runtime" if isinstance(sdd_dir, Path) else None
    if runtime_dir is None:
        return set()
    snapshot_path = runtime_dir / "agents.json"
    if not snapshot_path.is_file():
        return set()
    try:
        raw_obj: object = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(raw_obj, dict):
        return set()
    raw_dict = cast("dict[str, object]", raw_obj)
    entries_obj = raw_dict.get("agents", [])
    if not isinstance(entries_obj, list):
        return set()
    owners: set[str] = set()
    for entry_obj in cast("list[object]", entries_obj):
        if not isinstance(entry_obj, dict):
            continue
        entry = cast("dict[str, object]", entry_obj)
        if entry.get("id") != session_id and entry.get("session_id") != session_id:
            continue
        raw_explicit = entry.get("tenant_id")
        if isinstance(raw_explicit, str) and raw_explicit.strip():
            explicit = try_normalize_tenant_id(raw_explicit)
            if explicit is not None:
                owners.add(explicit)
        task_ids: list[str] = []
        raw_tids = entry.get("task_ids")
        if isinstance(raw_tids, list):
            task_ids.extend(str(tid) for tid in cast("list[object]", raw_tids) if tid)
        single_tid = entry.get("task_id")
        if isinstance(single_tid, str) and single_tid:
            task_ids.append(single_tid)
        if store is not None and hasattr(store, "get_task"):
            for tid in task_ids:
                task = store.get_task(tid)
                if task is not None:
                    owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
    return owners


def session_owner_tenants(app: Any | None, session_id: str) -> set[str]:
    """Return the set of tenants known to own *session_id*.

    Resolves ownership from all authoritative in-process and runtime sources:
    live ``store.agents`` records, tasks claimed by or assigned to the session,
    synthetic session identifiers derived from tasks, agent identity records,
    and the ``runtime/agents.json`` snapshot.
    """
    if app is None or not session_id:
        return set()
    state = getattr(app, "state", None)
    if state is None:
        return set()

    owners: set[str] = set()
    store = getattr(state, "store", None)

    if store is not None:
        agents_map = getattr(store, "agents", None)
        if isinstance(agents_map, dict):
            agent: Any = cast("dict[str, Any]", agents_map).get(session_id)
            if agent is not None:
                raw_agent_tenant = getattr(agent, "tenant_id", None)
                if isinstance(raw_agent_tenant, str) and raw_agent_tenant.strip():
                    owners.add(normalize_tenant_id(raw_agent_tenant))
                for tid in getattr(agent, "task_ids", None) or ():
                    task = store.get_task(str(tid))
                    if task is not None:
                        owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))

        if hasattr(store, "list_tasks"):
            is_synthetic = session_id.startswith(_SYNTHETIC_PREFIX)
            for task in store.list_tasks():
                claimed = getattr(task, "claimed_by_session", None)
                assigned = getattr(task, "assigned_agent", None)
                if claimed == session_id or assigned == session_id:
                    owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
                    continue
                if is_synthetic:
                    role = getattr(task, "role", "") or "agent"
                    short = str(getattr(task, "id", "")).replace("-", "")[:8]
                    if short and f"{_SYNTHETIC_PREFIX}{role}-{short}" == session_id:
                        owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))

    identity_store = getattr(state, "identity_store", None)
    if identity_store is not None and hasattr(identity_store, "list_identities"):
        try:
            for identity in identity_store.list_identities():
                if getattr(identity, "session_id", None) == session_id or getattr(identity, "id", None) == session_id:
                    cred = getattr(identity, "credential", None)
                    raw_tid = getattr(cred, "tenant_id", None)
                    if isinstance(raw_tid, str) and raw_tid.strip():
                        owners.add(normalize_tenant_id(raw_tid))
        except Exception:
            # Identity store lookup is advisory when directories are deferred.
            pass

    owners.update(_owners_from_runtime_snapshot(state, store, session_id))
    return owners


def session_accessible_in_tenant(
    app: Any | None,
    session_id: str,
    effective_tenant: str,
    *,
    allow_unattributed_create: bool = False,
) -> bool:
    """Return True when *session_id* is accessible within *effective_tenant*."""
    owners = session_owner_tenants(app, session_id)
    if owners:
        return owners == {effective_tenant}
    if allow_unattributed_create:
        return True
    return effective_tenant == DEFAULT_TENANT_ID


def a2a_task_owner_tenant(app: Any | None, a2a_task: Any) -> str | None:
    """Return the owning tenant of *a2a_task*, or None if unattributed."""
    state = getattr(app, "state", None) if app is not None else None
    store = getattr(state, "store", None) if state is not None else None
    bt_id = getattr(a2a_task, "bernstein_task_id", None)
    if bt_id and store is not None and hasattr(store, "get_task"):
        bt = store.get_task(bt_id)
        if bt is not None:
            return normalize_tenant_id(getattr(bt, "tenant_id", None))
    explicit = getattr(a2a_task, "tenant_id", None)
    if isinstance(explicit, str) and explicit.strip():
        return normalize_tenant_id(explicit)
    return None


def a2a_task_accessible_in_tenant(app: Any | None, a2a_task: Any, effective_tenant: str) -> bool:
    """Return True when *a2a_task* belongs to *effective_tenant*."""
    owner = a2a_task_owner_tenant(app, a2a_task)
    if owner is not None:
        return owner == effective_tenant
    return effective_tenant == DEFAULT_TENANT_ID


def task_or_session_accessible_in_tenant(
    app: Any | None,
    *,
    task_id: str | None = None,
    session_id: str | None = None,
    explicit_tenant_id: str | None = None,
    effective_tenant: str,
) -> bool:
    """Return True when a task/approval record belongs to *effective_tenant*."""
    state = getattr(app, "state", None) if app is not None else None
    store = getattr(state, "store", None) if state is not None else None
    if task_id and store is not None and hasattr(store, "get_task"):
        task = store.get_task(task_id)
        if task is not None:
            return normalize_tenant_id(getattr(task, "tenant_id", None)) == effective_tenant
    if explicit_tenant_id:
        return normalize_tenant_id(explicit_tenant_id) == effective_tenant
    if session_id:
        return session_accessible_in_tenant(app, session_id, effective_tenant)
    return effective_tenant == DEFAULT_TENANT_ID


def _resolve_or_error(request: Request) -> str | JSONResponse:
    """Resolve effective tenant or translate refusal into a JSONResponse."""
    try:
        return resolve_request_effective_tenant(request)
    except PermissionError as exc:
        return JSONResponse(status_code=403, content={"detail": str(exc)})
    except LookupError as exc:
        return JSONResponse(status_code=404, content={"detail": str(exc)})


def enforce_principal_tenant_scope(
    request: Request,
    path: str,
    *,
    addressed_task_id: str | None,
) -> JSONResponse | None:
    """Enforce the authenticated principal's tenant scope on addressed resources.

    Returns a 403/404 :class:`JSONResponse` when the requested resource sits
    outside the principal's authorized tenant scope, or ``None`` to proceed.
    """
    app = request.scope.get("app")
    if app is None:
        return None
    state = getattr(app, "state", None)
    if state is None:
        return None

    # 1. Task-addressed routes ({task_id} on any router or /tasks/{id}/...)
    if addressed_task_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        store = getattr(state, "store", None)
        if store is not None and hasattr(store, "get_task"):
            task = store.get_task(addressed_task_id)
            if task is not None and normalize_tenant_id(getattr(task, "tenant_id", None)) != resolved:
                return JSONResponse(status_code=404, content={"detail": f"Task '{addressed_task_id}' not found"})

    # 2. Session- / agent-addressed routes ({session_id} or {agent_id})
    session_patterns = _memoise_patterns(
        app,
        _SESSION_PATTERNS_ATTR,
        ("session_id", "agent_id"),
        exclude_hmac_prefixes=True,
    )
    session_id = _match_param(path, session_patterns)
    if session_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        is_heartbeat = request.method == "POST" and path.rstrip("/").endswith("/heartbeat")
        if not session_accessible_in_tenant(
            app,
            session_id,
            resolved,
            allow_unattributed_create=is_heartbeat,
        ):
            return JSONResponse(status_code=404, content={"detail": f"Session '{session_id}' not found"})

    # 3. A2A-task-addressed routes ({a2a_task_id})
    a2a_patterns = _memoise_patterns(app, _A2A_TASK_PATTERNS_ATTR, ("a2a_task_id",))
    a2a_task_id = _match_param(path, a2a_patterns)
    if a2a_task_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        a2a_handler = getattr(state, "a2a_handler", None)
        if a2a_handler is not None and hasattr(a2a_handler, "get_task"):
            a2a_task = a2a_handler.get_task(a2a_task_id)
            if a2a_task is not None and not a2a_task_accessible_in_tenant(app, a2a_task, resolved):
                return JSONResponse(status_code=404, content={"detail": f"A2A task '{a2a_task_id}' not found"})

    # 4. Queued-approval-addressed routes ({approval_id})
    approval_patterns = _memoise_patterns(app, _APPROVAL_PATTERNS_ATTR, ("approval_id",))
    approval_id = _match_param(path, approval_patterns)
    if approval_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        approval = get_default_queue().get(approval_id)
        if approval is not None and not session_accessible_in_tenant(app, approval.session_id, resolved):
            return JSONResponse(status_code=404, content={"detail": f"No pending approval {approval_id}"})

    return None
