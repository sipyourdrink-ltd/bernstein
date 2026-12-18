"""Central principal-bound tenant scope enforcement for HTTP routes.

Every authenticated request carries a tenant binding established by
:mod:`bernstein.core.security.auth_middleware` via
:func:`bernstein.core.security.tenanting.bind_request_tenant`.  This module
enforces that binding centrally against the application's registered route
table before handlers run, and provides the shared ownership predicates used
by collection endpoints that filter returned records.

Covered path-addressed surfaces (derived from the registered route table,
including ``/api/v<n>`` mirrors, and automatically rebuilt if routes change):

* Per-task routes declaring ``{task_id}`` (and ``/tasks/{id}/...``)
* Per-session and per-agent routes declaring ``{session_id}`` or ``{agent_id}``
  (excluding static capability discovery ``/acp/v0/agents/{agent_id}``)
* Per-A2A-task routes declaring ``{a2a_task_id}``
* Per-approval queue routes declaring ``{approval_id}``
* Per-agent-identity routes declaring ``{identity_id}`` and SCIM
  ``/scim/v2/Users/{user_id}``
* Per-plan routes declaring ``{plan_id}``
* Per-ACP-run routes ``/acp/v0/runs/{run_id}``
* Per-handoff-token route ``/handoff/{token}``
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from bernstein.core.agents.agent_ipc import has_stdin_pipe
from bernstein.core.approval.queue import get_default_queue
from bernstein.core.handoff import HandoffTokenStore, StreamTailBuffer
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
    from collections.abc import Callable, Sequence

    from fastapi import Request
    from starlette.requests import HTTPConnection

logger = logging.getLogger(__name__)

_TEMPLATE_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"\{(?P<name>[^{}:]+)(?::(?P<convertor>[^{}]+))?\}")
_SYNTHETIC_PREFIX: Final[str] = "synthetic-"
_SESSION_EXCLUDED_PREFIXES: Final[tuple[str, ...]] = ("/hooks/", "/acp/v0/agents/")
_SESSION_EXCLUDED_EXACT: Final[frozenset[str]] = frozenset({"/graduation/status", "/team/active"})
_API_VERSION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^/api/v\d+(?=/|$)")

_SESSION_PATTERNS_ATTR: Final[str] = "_tenant_gate_session_route_patterns"
_A2A_TASK_PATTERNS_ATTR: Final[str] = "_tenant_gate_a2a_task_route_patterns"
_APPROVAL_PATTERNS_ATTR: Final[str] = "_tenant_gate_approval_route_patterns"
_IDENTITY_PATTERNS_ATTR: Final[str] = "_tenant_gate_identity_route_patterns"
_SCIM_USER_PATTERNS_ATTR: Final[str] = "_tenant_gate_scim_user_route_patterns"
_PLAN_PATTERNS_ATTR: Final[str] = "_tenant_gate_plan_route_patterns"
_ACP_RUN_PATTERNS_ATTR: Final[str] = "_tenant_gate_acp_run_route_patterns"
_HANDOFF_PATTERNS_ATTR: Final[str] = "_tenant_gate_handoff_route_patterns"
_CHANNEL_QUERY_PATTERNS_ATTR: Final[str] = "_tenant_gate_channel_query_route_patterns"
_REVIEW_BOARD_RUN_PATTERNS_ATTR: Final[str] = "_tenant_gate_review_board_run_route_patterns"
_MISSION_PATTERNS_ATTR: Final[str] = "_tenant_gate_mission_route_patterns"

_SNAPSHOT_CACHE_ATTR: Final[str] = "_tenant_gate_agents_snapshot_cache"
_TEAM_CACHE_ATTR: Final[str] = "_tenant_gate_team_ids_cache"
_COST_CACHE_ATTR: Final[str] = "_tenant_gate_cost_ids_cache"
_REQ_SESSION_OWNERS_ATTR: Final[str] = "_tenant_gate_session_owners"
_REQ_ADDRESSED_TASK_ATTR: Final[str] = "_tenant_gate_addressed_task"

_SCIM_ERROR_SCHEMA: Final[str] = "urn:ietf:params:scim:api:messages:2.0:Error"
_SCIM_MEDIA_TYPE: Final[str] = "application/scim+json"


def _route_table_signature(app: Any) -> tuple[int, ...]:
    """Return a structural signature of *app*'s top-level route list."""
    router = getattr(app, "router", None)
    routes = getattr(router, "routes", None)
    if not isinstance(routes, list):
        return ()
    typed_routes = cast("list[object]", routes)
    return tuple(id(route) for route in typed_routes)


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
    excluded_prefixes: tuple[str, ...] = (),
    required_prefixes: tuple[str, ...] = (),
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compile and cache anchored route matchers keyed on route-table shape."""
    if app is None:
        return ()
    sig = _route_table_signature(app)
    state = getattr(app, "state", None)
    cached: Any = getattr(state, attr, None) if state is not None else None
    if isinstance(cached, tuple):
        cached_pair = cast("tuple[object, ...]", cached)
        if len(cached_pair) == 2 and cached_pair[0] == sig:
            return cast("tuple[tuple[re.Pattern[str], str], ...]", cached_pair[1])
    built: list[tuple[re.Pattern[str], str]] = []
    for template in route_path_templates(app):
        stripped = _API_VERSION_PREFIX_RE.sub("", template, count=1) or "/"
        if excluded_prefixes and stripped.startswith(excluded_prefixes):
            continue
        if required_prefixes and not stripped.startswith(required_prefixes):
            continue
        compiled = _compile_param_pattern(template, param_names)
        if compiled is not None:
            built.append(compiled)
    result = tuple(built)
    if state is not None:
        setattr(state, attr, (sig, result))
    return result


def _match_param(path: str, patterns: Sequence[tuple[re.Pattern[str], str]]) -> str | None:
    """Return the first captured path parameter value matching *path*, or None."""
    for pattern, group_name in patterns:
        match = pattern.match(path)
        if match is not None:
            return match.group(group_name)
    return None


def resolve_request_effective_tenant(request: HTTPConnection, requested_tenant: str | None = None) -> str:
    """Resolve the authorized effective tenant for an HTTP or WebSocket connection."""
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
        resolve_tenant_scope(bound, header_override, registry=registry, allow_cross_tenant=False)

    return resolve_tenant_scope(
        bound,
        override,
        registry=registry,
        allow_cross_tenant=cross_tenant,
    )


def _resolve_runtime_dir(state: Any) -> Path | None:
    runtime_dir = getattr(state, "runtime_dir", None)
    if isinstance(runtime_dir, Path):
        return runtime_dir
    sdd_dir = getattr(state, "sdd_dir", None)
    if isinstance(sdd_dir, Path):
        return sdd_dir / "runtime"
    return None


def _snapshot_entries_by_session(state: Any) -> dict[str, list[dict[str, object]]]:
    """Return ``session_id -> entries`` from ``runtime/agents.json`` memoised by stat."""
    runtime_dir = _resolve_runtime_dir(state)
    if runtime_dir is None:
        return {}
    snapshot_path = runtime_dir / "agents.json"
    try:
        st = snapshot_path.stat()
    except OSError:
        return {}
    stat_key = (st.st_mtime_ns, st.st_size)
    cached: Any = getattr(state, _SNAPSHOT_CACHE_ATTR, None)
    if isinstance(cached, tuple):
        cached_pair = cast("tuple[object, ...]", cached)
        if len(cached_pair) == 2 and cached_pair[0] == stat_key:
            return cast("dict[str, list[dict[str, object]]]", cached_pair[1])
    try:
        raw_obj: object = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw_obj, dict):
        return {}
    entries_obj = cast("dict[str, object]", raw_obj).get("agents", [])
    if not isinstance(entries_obj, list):
        return {}
    index: dict[str, list[dict[str, object]]] = {}
    for entry_obj in cast("list[object]", entries_obj):
        if not isinstance(entry_obj, dict):
            continue
        entry = cast("dict[str, object]", entry_obj)
        for key_field in ("id", "session_id"):
            sid = entry.get(key_field)
            if isinstance(sid, str) and sid:
                index.setdefault(sid, []).append(entry)
    setattr(state, _SNAPSHOT_CACHE_ATTR, (stat_key, index))
    return index


def _owners_from_runtime_snapshot(state: Any, store: Any, session_id: str) -> set[str]:
    """Extract owning tenant ids for *session_id* from ``runtime/agents.json``."""
    matched = _snapshot_entries_by_session(state).get(session_id)
    if not matched:
        return set()
    owners: set[str] = set()
    for entry in matched:
        entry_owners: set[str] = set()
        raw_explicit = entry.get("tenant_id")
        if isinstance(raw_explicit, str) and raw_explicit.strip():
            explicit = try_normalize_tenant_id(raw_explicit)
            if explicit is not None:
                entry_owners.add(explicit)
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
                    entry_owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
        # Pre-existing unattributed snapshot entries belong to the default tenant,
        # never left open for rebinding by a named tenant.
        owners.update(entry_owners or {DEFAULT_TENANT_ID})
    return owners


def identity_owner_tenants(store: Any | None, identity: Any) -> set[str]:
    """Return owning tenant(s) for an ``AgentIdentity`` record."""
    cred = getattr(identity, "credential", None)
    raw_cred_tid = getattr(cred, "tenant_id", None)
    cred_tenant = normalize_tenant_id(raw_cred_tid) if isinstance(raw_cred_tid, str) and raw_cred_tid.strip() else None

    metadata = getattr(identity, "metadata", None)
    raw_meta_tid = cast("dict[str, object]", metadata).get("tenant_id") if isinstance(metadata, dict) else None
    meta_tenant = normalize_tenant_id(raw_meta_tid) if isinstance(raw_meta_tid, str) and raw_meta_tid.strip() else None

    task_tenants: set[str] = set()
    raw_task_ids = getattr(identity, "task_ids", None)
    if store is not None and hasattr(store, "get_task") and isinstance(raw_task_ids, list):
        for tid in cast("list[object]", raw_task_ids):
            if tid and (task := store.get_task(str(tid))) is not None:
                task_tenants.add(normalize_tenant_id(getattr(task, "tenant_id", None)))

    owners: set[str] = set()
    if cred_tenant is not None and cred_tenant != DEFAULT_TENANT_ID:
        owners.add(cred_tenant)
    if meta_tenant is not None and meta_tenant != DEFAULT_TENANT_ID:
        owners.add(meta_tenant)
    owners.update(task_tenants)
    if owners:
        return owners
    if cred_tenant is not None:
        return {cred_tenant}
    if meta_tenant is not None:
        return {meta_tenant}
    return {DEFAULT_TENANT_ID}


def identity_accessible_in_tenant(app: Any | None, identity: Any, effective_tenant: str) -> bool:
    """Return True when *identity* belongs exclusively to *effective_tenant*."""
    state = getattr(app, "state", None) if app is not None else None
    store = getattr(state, "store", None) if state is not None else None
    return identity_owner_tenants(store, identity) == {effective_tenant}


def _identity_store_for_state(state: Any) -> Any | None:
    identity_store = getattr(state, "identity_store", None)
    if identity_store is not None:
        return identity_store
    runtime_dir = _resolve_runtime_dir(state)
    if runtime_dir is None:
        return None
    auth_dir = runtime_dir.parent / "auth"
    if not auth_dir.is_dir():
        return None
    from bernstein.core.identity.agent_jwt import AgentIdentityStore

    store = AgentIdentityStore(auth_dir)
    state.identity_store = store
    return store


def _is_safe_session_filename(session_id: str) -> bool:
    return bool(session_id) and "/" not in session_id and "\\" not in session_id and ".." not in session_id


def _resolve_sdd_dir(state: Any) -> Path | None:
    sdd_dir = getattr(state, "sdd_dir", None)
    if isinstance(sdd_dir, Path):
        return sdd_dir
    runtime_dir = _resolve_runtime_dir(state)
    if runtime_dir is not None:
        return runtime_dir.parent
    workdir = getattr(state, "workdir", None)
    if isinstance(workdir, Path):
        return workdir / ".sdd"
    return None


def _team_member_ids(state: Any) -> frozenset[str]:
    """Return all member agent_ids from ``.sdd/runtime/team.json`` memoised by stat."""
    runtime_dir = _resolve_runtime_dir(state)
    if runtime_dir is None:
        return frozenset()
    team_path = runtime_dir / "team.json"
    try:
        st = team_path.stat()
    except OSError:
        return frozenset()
    stat_key = (st.st_mtime_ns, st.st_size)
    cached: Any = getattr(state, _TEAM_CACHE_ATTR, None)
    if isinstance(cached, tuple):
        cached_pair = cast("tuple[object, ...]", cached)
        if len(cached_pair) == 2 and cached_pair[0] == stat_key:
            return cast("frozenset[str]", cached_pair[1])
    try:
        raw_obj: object = json.loads(team_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return frozenset()
    if not isinstance(raw_obj, dict):
        return frozenset()
    members_obj = cast("dict[str, object]", raw_obj).get("members", [])
    if not isinstance(members_obj, list):
        return frozenset()
    ids: set[str] = set()
    for entry in cast("list[object]", members_obj):
        if isinstance(entry, dict):
            aid = cast("dict[str, object]", entry).get("agent_id")
            if isinstance(aid, str) and aid:
                ids.add(aid)
    result = frozenset(ids)
    setattr(state, _TEAM_CACHE_ATTR, (stat_key, result))
    return result


def _has_runtime_log(state: Any, session_id: str) -> bool:
    runtime_dir = _resolve_runtime_dir(state)
    return (
        runtime_dir is not None
        and _is_safe_session_filename(session_id)
        and (runtime_dir / f"{session_id}.log").is_file()
    )


def _has_runtime_heartbeat(state: Any, session_id: str) -> bool:
    runtime_dir = _resolve_runtime_dir(state)
    return (
        runtime_dir is not None
        and _is_safe_session_filename(session_id)
        and (runtime_dir / "heartbeats" / f"{session_id}.json").is_file()
    )


def _has_pending_approval(_state: Any, session_id: str) -> bool:
    try:
        return bool(get_default_queue().list_pending(session_id=session_id))
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("tenant_gate: approval queue lookup failed (%s)", type(exc).__name__)
        return False


def _has_graduation_record(state: Any, session_id: str) -> bool:
    sdd_dir = _resolve_sdd_dir(state)
    return (
        sdd_dir is not None
        and _is_safe_session_filename(session_id)
        and (sdd_dir / "graduation" / f"{session_id}.json").is_file()
    )


def _has_team_member(state: Any, session_id: str) -> bool:
    return session_id in _team_member_ids(state)


def _has_stream_tail_buffer(state: Any, session_id: str) -> bool:
    workdir = _resolve_handoff_workdir(state)
    if workdir is None or not _is_safe_session_filename(session_id):
        return False
    try:
        return StreamTailBuffer(workdir, session_id).path.is_file()
    except (OSError, ValueError):
        return False


def _has_stdin_pipe_entry(_state: Any, session_id: str) -> bool:
    return has_stdin_pipe(session_id)


def _has_hook_sidecar(state: Any, session_id: str) -> bool:
    runtime_dir = _resolve_runtime_dir(state)
    return (
        runtime_dir is not None
        and _is_safe_session_filename(session_id)
        and (runtime_dir / "hooks" / f"{session_id}.jsonl").is_file()
    )


def _default_cost_agent_ids(state: Any) -> frozenset[str]:
    """Return agent ids present in ``default``-tenant cost files, stat-memoised."""
    runtime_dir = _resolve_runtime_dir(state)
    if runtime_dir is None:
        return frozenset()
    costs_dir = runtime_dir / "costs"
    if not costs_dir.is_dir():
        return frozenset()
    stat_entries: list[tuple[str, int, int]] = []
    files: list[Path] = []
    for path in sorted(costs_dir.glob("*.json")):
        try:
            st = path.stat()
        except OSError:
            continue
        stat_entries.append((path.name, st.st_mtime_ns, st.st_size))
        files.append(path)
    stat_key = tuple(stat_entries)
    cached: Any = getattr(state, _COST_CACHE_ATTR, None)
    if isinstance(cached, tuple):
        cached_pair = cast("tuple[object, ...]", cached)
        if len(cached_pair) == 2 and cached_pair[0] == stat_key:
            return cast("frozenset[str]", cached_pair[1])
    ids: set[str] = set()
    for path in files:
        try:
            raw_obj: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw_obj, dict):
            continue
        usages = cast("dict[str, object]", raw_obj).get("usages", [])
        if not isinstance(usages, list):
            continue
        for entry in cast("list[object]", usages):
            if not isinstance(entry, dict):
                continue
            usage_dict = cast("dict[str, object]", entry)
            raw_tenant = usage_dict.get("tenant_id")
            if isinstance(raw_tenant, str) and raw_tenant.strip():
                usage_tenant = normalize_tenant_id(raw_tenant)
            else:
                usage_tenant = DEFAULT_TENANT_ID
            if usage_tenant != DEFAULT_TENANT_ID:
                continue
            aid = usage_dict.get("agent_id")
            if isinstance(aid, str) and aid:
                ids.add(aid)
    result = frozenset(ids)
    setattr(state, _COST_CACHE_ATTR, (stat_key, result))
    return result


def _has_default_cost_usage(state: Any, session_id: str) -> bool:
    return session_id in _default_cost_agent_ids(state)


#: Exhaustive registry of session-keyed data stores whose existing records
#: attribute an otherwise unowned session id to ``DEFAULT_TENANT_ID``.
#: Every ``{session_id}`` / ``{agent_id}`` route's backing store must be
#: registered here (enforced by CI classification tests).
SESSION_DATA_STORES: Final[dict[str, Callable[[Any, str], bool]]] = {
    "runtime_log": _has_runtime_log,
    "runtime_heartbeat": _has_runtime_heartbeat,
    "approval_queue": _has_pending_approval,
    "graduation_store": _has_graduation_record,
    "team_state": _has_team_member,
    "stream_tail_buffer": _has_stream_tail_buffer,
    "agent_ipc_stdin": _has_stdin_pipe_entry,
    "hook_sidecar": _has_hook_sidecar,
    "cost_tracker": _has_default_cost_usage,
}


def session_owner_tenants(
    app: Any | None,
    session_id: str,
    *,
    request: Request | None = None,
) -> set[str]:
    """Return the set of tenants known to own *session_id* in O(1) steady state."""
    if app is None or not session_id:
        return set()
    req_cache: dict[str, frozenset[str]] | None = None
    if request is not None:
        req_state = getattr(request, "state", None)
        if req_state is not None:
            existing_cache = getattr(req_state, _REQ_SESSION_OWNERS_ATTR, None)
            if isinstance(existing_cache, dict):
                req_cache = cast("dict[str, frozenset[str]]", existing_cache)
                if session_id in req_cache:
                    return set(req_cache[session_id])
            else:
                req_cache = {}
                setattr(req_state, _REQ_SESSION_OWNERS_ATTR, req_cache)

    state = getattr(app, "state", None)
    if state is None:
        return set()

    owners: set[str] = set()
    store = getattr(state, "store", None)

    if store is not None:
        # 1. Indexed task associations (O(1) on TaskStore; fallback scan on custom mocks).
        if hasattr(store, "session_task_ids"):
            for tid in store.session_task_ids(session_id):
                task = store.get_task(tid)
                if task is not None:
                    owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
        elif hasattr(store, "list_tasks"):
            is_synthetic = session_id.startswith(_SYNTHETIC_PREFIX)
            for task in store.list_tasks():
                claimed = getattr(task, "claimed_by_session", None)
                assigned = getattr(task, "assigned_agent", None)
                if claimed == session_id or assigned == session_id:
                    owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
                elif is_synthetic:
                    role = getattr(task, "role", "") or "agent"
                    short = str(getattr(task, "id", "")).replace("-", "")[:8]
                    if short and f"{_SYNTHETIC_PREFIX}{role}-{short}" == session_id:
                        owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))

        # 2. Live store.agents entry (O(1)). An existing entry with tenant_id=None
        # and no task owner belongs to DEFAULT_TENANT_ID; claim/bind routes
        # refuse binding foreign or pre-existing default-owned sessions.
        agents_map = getattr(store, "agents", None)
        if isinstance(agents_map, dict):
            agent: Any = cast("dict[str, Any]", agents_map).get(session_id)
            if agent is not None:
                agent_owners: set[str] = set()
                raw_agent_tenant = getattr(agent, "tenant_id", None)
                if isinstance(raw_agent_tenant, str) and raw_agent_tenant.strip():
                    agent_owners.add(normalize_tenant_id(raw_agent_tenant))
                if hasattr(store, "get_task"):
                    for tid in getattr(agent, "task_ids", None) or ():
                        task = store.get_task(str(tid))
                        if task is not None:
                            agent_owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
                if agent_owners:
                    owners.update(agent_owners)
                elif not owners:
                    owners.add(DEFAULT_TENANT_ID)

    # 3. Identity store lookup (O(1) via .get since identity.id == session_id).
    identity_store = getattr(state, "identity_store", None)
    if identity_store is not None:
        try:
            matched_identities: list[Any] = []
            if hasattr(identity_store, "get"):
                direct = identity_store.get(session_id)
                if direct is not None:
                    matched_identities.append(direct)
            elif hasattr(identity_store, "list_identities"):
                for item in identity_store.list_identities():
                    if getattr(item, "session_id", None) == session_id or getattr(item, "id", None) == session_id:
                        matched_identities.append(item)
            for identity in matched_identities:
                owners.update(identity_owner_tenants(store, identity))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.debug("tenant_gate: identity lookup failed (%s)", type(exc).__name__)

    # 4. Stat-memoised runtime/agents.json snapshot + every registered session-keyed store.
    owners.update(_owners_from_runtime_snapshot(state, store, session_id))
    if not owners:
        for store_probe in SESSION_DATA_STORES.values():
            if store_probe(state, session_id):
                owners.add(DEFAULT_TENANT_ID)
                break

    if req_cache is not None:
        req_cache[session_id] = frozenset(owners)
    return owners


def session_accessible_in_tenant(
    app: Any | None,
    session_id: str,
    effective_tenant: str,
    *,
    request: Request | None = None,
) -> bool:
    """Return True when *session_id* is accessible within *effective_tenant*.

    Named tenants can access a session only when an authoritative record
    (task claim/assignment, agent identity, or prior default-safe session bind)
    attributes *session_id* exclusively to *effective_tenant*.  Unattributed or
    unknown session ids are reachable only in ``DEFAULT_TENANT_ID``, preventing
    cross-tenant rebinding and unowned session-id pre-registration.
    """
    owners = session_owner_tenants(app, session_id, request=request)
    if owners:
        return owners == {effective_tenant}
    return effective_tenant == DEFAULT_TENANT_ID


def enforce_session_binding_for_request(
    request: Request,
    session_id: str | None,
) -> None:
    """Refuse binding *session_id* when owned by another tenant or mismatched for an agent JWT.

    Raises ``HTTPException(404)`` if:
    * The caller authenticated with an agent JWT whose own id/session_id differs
      (immediately on first bind across every claim/bind route), or
    * *session_id* already has an owning tenant set (including any existing
      record in :data:`SESSION_DATA_STORES` attributed to ``DEFAULT_TENANT_ID``)
      that does not equal ``{caller effective tenant}``.
    """
    if not session_id:
        return
    agent_identity = getattr(getattr(request, "state", None), "agent_identity", None)
    if agent_identity is not None and session_id not in {
        getattr(agent_identity, "id", None),
        getattr(agent_identity, "session_id", None),
    }:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
    app = request.scope.get("app") or getattr(request, "app", None)
    effective_tenant = resolve_request_effective_tenant(request)
    owners = session_owner_tenants(app, session_id, request=request)
    if not owners:
        return
    if owners != {effective_tenant}:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")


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


def acp_run_accessible_in_tenant(app: Any | None, acp_run: Any, effective_tenant: str) -> bool:
    """Return True when *acp_run* belongs to *effective_tenant*."""
    state = getattr(app, "state", None) if app is not None else None
    store = getattr(state, "store", None) if state is not None else None
    bt_id = getattr(acp_run, "bernstein_task_id", None)
    if bt_id and store is not None and hasattr(store, "get_task"):
        bt = store.get_task(bt_id)
        if bt is not None:
            return normalize_tenant_id(getattr(bt, "tenant_id", None)) == effective_tenant
    explicit = getattr(acp_run, "tenant_id", None)
    if isinstance(explicit, str) and explicit.strip():
        return normalize_tenant_id(explicit) == effective_tenant
    return effective_tenant == DEFAULT_TENANT_ID


def plan_accessible_in_tenant(app: Any | None, plan: Any, effective_tenant: str) -> bool:
    """Return True when every task in *plan* sits inside *effective_tenant*."""
    state = getattr(app, "state", None) if app is not None else None
    store = getattr(state, "store", None) if state is not None else None
    estimates = getattr(plan, "task_estimates", None) or ()
    owners: set[str] = set()
    if store is not None and hasattr(store, "get_task"):
        for est in estimates:
            tid = getattr(est, "task_id", None)
            if tid and (task := store.get_task(str(tid))) is not None:
                owners.add(normalize_tenant_id(getattr(task, "tenant_id", None)))
    if owners:
        return owners == {effective_tenant}
    return effective_tenant == DEFAULT_TENANT_ID


def task_or_session_accessible_in_tenant(
    app: Any | None,
    *,
    task_id: str | None = None,
    session_id: str | None = None,
    explicit_tenant_id: str | None = None,
    effective_tenant: str,
    request: Request | None = None,
) -> bool:
    """Return True when a task/approval/handoff record belongs to *effective_tenant*."""
    state = getattr(app, "state", None) if app is not None else None
    store = getattr(state, "store", None) if state is not None else None
    if task_id and store is not None and hasattr(store, "get_task"):
        task = store.get_task(task_id)
        if task is not None:
            return normalize_tenant_id(getattr(task, "tenant_id", None)) == effective_tenant
    if explicit_tenant_id:
        return normalize_tenant_id(explicit_tenant_id) == effective_tenant
    if session_id:
        return session_accessible_in_tenant(app, session_id, effective_tenant, request=request)
    return effective_tenant == DEFAULT_TENANT_ID


def _resolve_or_error(request: Request) -> str | JSONResponse:
    """Resolve effective tenant or translate refusal into a JSONResponse."""
    try:
        return resolve_request_effective_tenant(request)
    except PermissionError:
        return JSONResponse(status_code=403, content={"detail": "Tenant access denied"})
    except LookupError:
        return JSONResponse(status_code=404, content={"detail": "Tenant not found"})


def _session_not_found_response(path: str, session_id: str) -> JSONResponse:
    """Return handler-identical 404 bodies so foreign and missing ids match."""
    stripped = _API_VERSION_PREFIX_RE.sub("", path, count=1).rstrip("/")
    if stripped == f"/agents/{session_id}/logs":
        return JSONResponse(status_code=404, content={"detail": f"No log for session {session_id!r}"})
    if stripped == f"/team/{session_id}":
        return JSONResponse(status_code=404, content={"error": f"Agent {session_id!r} not found in team"})
    return JSONResponse(status_code=404, content={"detail": f"Session '{session_id}' not found"})


def _resolve_handoff_workdir(state: Any) -> Path | None:
    workdir = getattr(state, "workdir", None)
    if isinstance(workdir, Path):
        return workdir
    runtime_dir = _resolve_runtime_dir(state)
    if runtime_dir is not None:
        return runtime_dir.parent.parent
    return None


def enforce_principal_tenant_scope(
    request: Request,
    path: str,
    *,
    addressed_task_id: str | None,
) -> JSONResponse | None:
    """Enforce the authenticated principal's tenant scope on addressed resources."""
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
            req_state = getattr(request, "state", None)
            if req_state is not None:
                setattr(req_state, _REQ_ADDRESSED_TASK_ATTR, (addressed_task_id, task))
            if task is not None and normalize_tenant_id(getattr(task, "tenant_id", None)) != resolved:
                return JSONResponse(status_code=404, content={"detail": f"Task '{addressed_task_id}' not found"})

    # 2. Session- / agent-addressed routes ({session_id} or {agent_id})
    stripped_path = _API_VERSION_PREFIX_RE.sub("", path, count=1).rstrip("/") or "/"
    session_patterns = _memoise_patterns(
        app,
        _SESSION_PATTERNS_ATTR,
        ("session_id", "agent_id"),
        excluded_prefixes=_SESSION_EXCLUDED_PREFIXES,
    )
    session_id = None if stripped_path in _SESSION_EXCLUDED_EXACT else _match_param(path, session_patterns)
    if session_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        is_heartbeat = request.method == "POST" and path.rstrip("/").endswith("/heartbeat")
        if is_heartbeat:
            agent_identity = getattr(getattr(request, "state", None), "agent_identity", None)
            if agent_identity is not None and session_id not in {
                getattr(agent_identity, "id", None),
                getattr(agent_identity, "session_id", None),
            }:
                return _session_not_found_response(path, session_id)
        if not session_accessible_in_tenant(app, session_id, resolved, request=request):
            return _session_not_found_response(path, session_id)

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
        if approval is not None and not session_accessible_in_tenant(
            app, approval.session_id, resolved, request=request
        ):
            return JSONResponse(status_code=404, content={"detail": f"No pending approval {approval_id}"})

    # 5. Agent-identity-addressed routes ({identity_id})
    identity_patterns = _memoise_patterns(app, _IDENTITY_PATTERNS_ATTR, ("identity_id",))
    identity_id = _match_param(path, identity_patterns)
    if identity_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        id_store = _identity_store_for_state(state)
        if id_store is not None and hasattr(id_store, "get"):
            identity = id_store.get(identity_id)
            if identity is not None and not identity_accessible_in_tenant(app, identity, resolved):
                return JSONResponse(status_code=404, content={"detail": f"Identity {identity_id!r} not found"})
            if identity is None and resolved != DEFAULT_TENANT_ID and path.rstrip("/").endswith("/audit"):
                return JSONResponse(status_code=404, content={"detail": f"Identity {identity_id!r} not found"})

    # 6. SCIM principal routes (/scim/v2/Users/{user_id})
    scim_patterns = _memoise_patterns(
        app,
        _SCIM_USER_PATTERNS_ATTR,
        ("user_id",),
        required_prefixes=("/scim/v2/Users/",),
    )
    scim_user_id = _match_param(path, scim_patterns)
    if scim_user_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return JSONResponse(
                status_code=resolved.status_code,
                media_type=_SCIM_MEDIA_TYPE,
                content={
                    "schemas": [_SCIM_ERROR_SCHEMA],
                    "status": str(resolved.status_code),
                    "detail": json.loads(bytes(resolved.body).decode("utf-8")).get("detail", "Access denied"),
                },
            )
        id_store = _identity_store_for_state(state)
        if id_store is not None and hasattr(id_store, "get"):
            identity = id_store.get(scim_user_id)
            if identity is not None and not identity_accessible_in_tenant(app, identity, resolved):
                return JSONResponse(
                    status_code=404,
                    media_type=_SCIM_MEDIA_TYPE,
                    content={
                        "schemas": [_SCIM_ERROR_SCHEMA],
                        "status": "404",
                        "detail": f"Principal {scim_user_id} not found",
                        "scimType": "invalidValue",
                    },
                )

    # 7. Plan-addressed routes ({plan_id})
    plan_patterns = _memoise_patterns(app, _PLAN_PATTERNS_ATTR, ("plan_id",))
    plan_id = _match_param(path, plan_patterns)
    if plan_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        plan_store = getattr(state, "plan_store", None)
        if plan_store is not None and hasattr(plan_store, "get_plan"):
            plan = plan_store.get_plan(plan_id)
            if plan is not None and not plan_accessible_in_tenant(app, plan, resolved):
                return JSONResponse(status_code=404, content={"detail": f"Plan {plan_id} not found"})

    # 8. ACP-run-addressed routes (/acp/v0/runs/{run_id})
    acp_patterns = _memoise_patterns(
        app,
        _ACP_RUN_PATTERNS_ATTR,
        ("run_id",),
        required_prefixes=("/acp/v0/runs/",),
    )
    acp_run_id = _match_param(path, acp_patterns)
    if acp_run_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        acp_handler = getattr(state, "acp_handler", None)
        if acp_handler is not None and hasattr(acp_handler, "get_run"):
            acp_run = acp_handler.get_run(acp_run_id)
            if acp_run is not None and not acp_run_accessible_in_tenant(app, acp_run, resolved):
                return JSONResponse(status_code=404, content={"detail": f"ACP run '{acp_run_id}' not found"})

    # 9. Session-handoff token route (/handoff/{token}) - peek before single-use claim
    handoff_patterns = _memoise_patterns(
        app,
        _HANDOFF_PATTERNS_ATTR,
        ("token",),
        required_prefixes=("/handoff/",),
    )
    handoff_token = _match_param(path, handoff_patterns)
    if handoff_token is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        workdir = _resolve_handoff_workdir(state)
        if workdir is not None:
            record = HandoffTokenStore(workdir).get(handoff_token)
            if record is not None and not task_or_session_accessible_in_tenant(
                app,
                task_id=record.task_id or None,
                session_id=record.session_id or None,
                effective_tenant=resolved,
                request=request,
            ):
                return JSONResponse(status_code=404, content={"detail": "unknown handoff token"})

    # 10. Direct-channel query routes (/channel/{query_id}/...)
    channel_patterns = _memoise_patterns(
        app,
        _CHANNEL_QUERY_PATTERNS_ATTR,
        ("query_id",),
        required_prefixes=("/channel/",),
    )
    channel_query_id = _match_param(path, channel_patterns)
    if channel_query_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        direct_channel = getattr(state, "direct_channel", None)
        if direct_channel is not None and hasattr(direct_channel, "get_query"):
            channel_query = direct_channel.get_query(channel_query_id)
            if channel_query is not None and normalize_tenant_id(getattr(channel_query, "tenant_id", None)) != resolved:
                return JSONResponse(status_code=404, content={"detail": f"Query '{channel_query_id}' not found"})

    # 11. Workspace-level review-board run routes (/review-board/runs/{run_id})
    rb_patterns = _memoise_patterns(
        app,
        _REVIEW_BOARD_RUN_PATTERNS_ATTR,
        ("run_id",),
        required_prefixes=("/review-board/runs/",),
    )
    rb_run_id = _match_param(path, rb_patterns)
    if rb_run_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        if resolved != DEFAULT_TENANT_ID:
            return JSONResponse(status_code=404, content={"detail": f"no journal for run: {rb_run_id}"})

    # 12. Workspace-level mission routes (/missions/{mission_id}...)
    mission_patterns = _memoise_patterns(
        app,
        _MISSION_PATTERNS_ATTR,
        ("mission_id",),
        required_prefixes=("/missions/",),
    )
    mission_id = _match_param(path, mission_patterns)
    if mission_id is not None:
        resolved = _resolve_or_error(request)
        if isinstance(resolved, JSONResponse):
            return resolved
        if resolved != DEFAULT_TENANT_ID:
            return JSONResponse(status_code=404, content={"detail": f"unknown mission: {mission_id}"})

    return None
