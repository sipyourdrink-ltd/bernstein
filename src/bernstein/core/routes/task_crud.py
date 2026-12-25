"""Task CRUD routes, agent heartbeats, bulletin board, and direct channel."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from bernstein.core.administrative_runs import AdministrativeRunStatus
from bernstein.core.bulletin import BulletinBoard, BulletinMessage, DirectChannel, SignalActionFailure
from bernstein.core.difficulty_estimator import estimate_difficulty, minutes_for_level
from bernstein.core.eu_ai_act import (
    TaskRiskAssessment,
    append_assessment_log,
    assess_task,
    build_log_record,
    merge_bernstein_risk,
    merge_eu_ai_act_risk,
)
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.lifecycle import IllegalTransitionError
from bernstein.core.log_safe import for_log
from bernstein.core.persistence.store import RoleMismatchError
from bernstein.core.role_classifier import classify_role
from bernstein.core.routes._rate_limit_headers import rate_limit_exception
from bernstein.core.security.auth_middleware import agent_task_scope, enforce_agent_task_scope_for_ids
from bernstein.core.security.path_containment import (
    PathContainmentError,
    contained_subpath,
    validate_path_segment,
)
from bernstein.core.security.sanitize import sanitize_log

# Import Pydantic models from server - this works because server.py's
# __getattr__ defers the `app` creation, so the module body (class defs)
# loads without triggering create_app().
from bernstein.core.server import (
    BatchClaimRequest,
    BatchClaimResponse,
    BatchCreateRequest,
    BatchCreateResponse,
    BulletinMessageResponse,
    BulletinPostRequest,
    ChannelQueryRequest,
    ChannelQueryResponse,
    ChannelResponseRequest,
    ChannelResponseResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    PaginatedTasksResponse,
    PartialMergeRequest,
    PartialMergeResponse,
    SSEBus,
    TaskBlockRequest,
    TaskCancelRequest,
    TaskCompleteRequest,
    TaskCountsResponse,
    TaskCreate,
    TaskFailRequest,
    TaskPatchRequest,
    TaskProgressRequest,
    TaskReleaseRequest,
    TaskReopenRequest,
    TaskResponse,
    TaskSelfCreate,
    TaskStore,
    TaskWaitForSubtasksRequest,
    task_to_response,
)
from bernstein.core.task_store import ArchiveRecord, EmptyCompletionError, SnapshotEntry
from bernstein.core.tasks.contracts import (
    WORKER_CONTRACT_VERSION as _CONTRACT_VERSION,
)
from bernstein.core.tasks.contracts import (
    ContractViolation,
    RefusalKind,
    WorkerCompletion,
    WorkerRefusal,
    looks_like_contract_payload,
    parse_terminal_payload,
    parse_terminal_payload_text,
)
from bernstein.core.telemetry import start_span
from bernstein.core.tenanting import (
    request_tenant_cross_scope,
    request_tenant_id,
    requested_tenant_override,
    resolve_tenant_scope,
)
from bernstein.plugins.manager import HookBlockingError, PluginQuarantineUnavailable, get_plugin_manager

logger = logging.getLogger(__name__)

_DRAINING_DETAIL = "Server is draining -- no new claims accepted"

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from pathlib import Path

    from bernstein.core.models import NodeInfo
    from bernstein.core.tasks.models import Task
    from bernstein.core.tenanting import TenantRegistry

router = APIRouter()

_TENANT_RESPONSES: dict[int | str, dict[str, str]] = {
    403: {"description": "Tenant scope access denied"},
    404: {"description": "Resource not found or tenant mismatch"},
}


def _get_store(request: Request) -> TaskStore:
    return request.app.state.store  # type: ignore[no-any-return]


def _get_sse_bus(request: Request) -> SSEBus:
    return request.app.state.sse_bus  # type: ignore[no-any-return]


def _get_bulletin(request: Request) -> BulletinBoard:
    return request.app.state.bulletin  # type: ignore[no-any-return]


def _get_direct_channel(request: Request) -> DirectChannel:
    return request.app.state.direct_channel  # type: ignore[no-any-return]


def _get_runtime_dir(request: Request) -> Path:
    return request.app.state.runtime_dir  # type: ignore[no-any-return]


def _record_claim_receipt(request: Request, task: Task, claim_path: str) -> None:
    """Mirror a granted claim into the audit chain (#2357).

    Claims become journal entries: the receipt carries the dependency
    snapshot the claim was granted under, so claim eligibility is
    reconstructable from the chain alone. Best-effort - a chain append
    failure never blocks the claim that already happened.
    """
    chain = getattr(request.app.state, "audit_chain", None)
    if chain is None:
        return
    from bernstein.core.security.audit_chain import record_task_claim_receipt

    try:
        record_task_claim_receipt(
            chain=chain,
            task_id=task.id,
            role=task.role,
            claimed_by=task.claimed_by_session or task.assigned_agent or "",
            depends_on=list(task.depends_on),
            task_version=task.version,
            claim_path=claim_path,
        )
    except Exception as exc:  # intentional-broad-except: receipt mirror is best-effort, never blocks the claim
        logger.warning("task.claim receipt append failed: %s", type(exc).__name__)


def _get_workdir(request: Request) -> Path:
    """Return the repository root from application state."""
    return request.app.state.workdir  # type: ignore[no-any-return]


@contextmanager
def _task_plugin_notification() -> Iterator[None]:
    try:
        yield
    except PluginQuarantineUnavailable:
        logger.warning("Task plugin notification skipped because declaration quarantine is unavailable")


def _checked_claim_session(claimed_by_session: str | None) -> str | None:
    """Return *claimed_by_session* once it is a usable opaque identifier.

    A claim records this value on the task, and later stages name a
    directory with it (``.sdd/worktrees/<session id>``).  Checking the
    shape here means a malformed value is refused at the boundary that
    accepts it, with the request's own 422, rather than being stored and
    then declined by a downstream consumer that can only log.

    An absent or empty value means "no owning session" and is passed
    through unchanged - the consumers already branch on that.

    Args:
        claimed_by_session: The raw query/body value, if any.

    Returns:
        The value, unchanged.

    Raises:
        HTTPException: 422 if the value is not a single safe identifier.
    """
    if not claimed_by_session:
        return claimed_by_session
    try:
        return validate_path_segment(claimed_by_session, label="claimed_by_session")
    except PathContainmentError as exc:
        logger.warning(
            "claim rejected: claimed_by_session=%s reason=%s",
            for_log(str(claimed_by_session)),
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _checked_node_id(node_id: str | None) -> str | None:
    """Return *node_id* once it is a usable opaque identifier.

    Same boundary rule as :func:`_checked_claim_session`: the value only
    keys a registry lookup, but a malformed one is refused with the
    request's own 422 rather than silently matching nothing.

    Args:
        node_id: The raw query value, if any.

    Returns:
        The value, unchanged.

    Raises:
        HTTPException: 422 if the value is not a single safe identifier.
    """
    if not node_id:
        return node_id
    try:
        return validate_path_segment(node_id, label="node_id")
    except PathContainmentError as exc:
        logger.warning(
            "claim rejected: node_id=%s reason=%s",
            for_log(str(node_id)),
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _resolve_claiming_node(
    request: Request,
    *,
    claimed_by_session: str | None,
    node_id: str | None,
) -> NodeInfo | None:
    """Find the registered cluster node behind a claim, if this server knows it.

    The cluster registry assigns each node an ID at registration, and that
    ID is not the parent orchestrator session a claim records as its owner.
    A claiming client therefore names its registered node explicitly via
    the ``node_id`` parameter; older clients that only send
    ``claimed_by_session`` are matched on that value (the ``bernstein
    worker`` loop passes its node ID there). The lookup keys on the
    presented identifiers, never on the URL the request arrived on, so a
    deployment serving the registry and the task server under separate
    URLs resolves the same node (#7853).

    A claimant this server's registry does not know - an older client, a
    single-host run with no registration, or a node registered with a
    separate registry deployment - resolves to ``None`` and the claim
    proceeds unchecked: the health gate can only judge a node the server
    can see.
    """
    registry = getattr(request.app.state, "node_registry", None)
    if registry is None:
        return None
    if node_id:
        node = registry.get(node_id)
        if node is not None:
            return node
    if claimed_by_session:
        return registry.get(claimed_by_session)
    return None


def _claim_owner_node(request: Request, claimed_by_session: str | None) -> str | None:
    """Return the registered cluster node that owns a claim, or None (#6611).

    A ``bernstein worker`` records its node id as the claim owner
    (``claimed_by_session``). An orchestrator records its own session id
    there and may name its registered node only through ``node_id`` for the
    health gate, so ``node_id`` alone never makes a claim remote. The answer
    is stored on the task with the claim, so the janitor can tell a remote
    completion from a local one without asking the registry later, after a
    cleanly exiting worker has already unregistered.
    """
    owner = _resolve_claiming_node(request, claimed_by_session=claimed_by_session, node_id=None)
    return owner.id if owner is not None else None


def _get_gate_report_path(request: Request, task_id: str) -> Path:
    return _get_runtime_dir(request) / "gates" / f"{task_id}.json"


def _persist_lines_changed(request: Request, agent_id: str, lines_changed: int) -> None:
    """Persist (accumulate) lines_changed for an agent session.

    Written to ``{runtime_dir}/lines_changed/{agent_id}.json`` so the
    ``GET /costs/efficiency`` endpoint can compute cost-per-line metrics.

    Args:
        request: FastAPI request (used to resolve runtime_dir).
        agent_id: Agent session identifier.
        lines_changed: Number of lines changed to add to the running total.
    """
    import logging as _logging

    runtime_dir = _get_runtime_dir(request)
    lc_dir = runtime_dir / "lines_changed"
    try:
        lc_dir.mkdir(parents=True, exist_ok=True)
        path = lc_dir / f"{agent_id}.json"
        current = 0
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                current = int(data.get("lines_changed", 0))
            except ValueError:
                current = 0
        path.write_text(
            json.dumps({"agent_id": agent_id, "lines_changed": current + lines_changed}),
            encoding="utf-8",
        )
    except OSError as exc:
        _logging.getLogger(__name__).debug("Failed to persist lines_changed for %s: %s", agent_id, exc)


def _get_tenant_registry(request: Request) -> TenantRegistry | None:
    registry = getattr(request.app.state, "tenant_registry", None)
    return registry if registry is not None else None


def _resolve_request_tenant_scope(request: Request, requested_tenant: str | None = None) -> str:
    """Resolve the tenant scope for the current request.

    The bound tenant comes from the authenticated principal.  A selector -
    the ``?tenant=`` query parameter where a route offers one, otherwise the
    ``X-Tenant-Id`` header - is treated as a *request* for a scope and only
    takes effect when the principal carries the operator scope that permits
    it; otherwise it is a 403 rather than a silent widening.
    """

    override = requested_tenant if requested_tenant is not None else requested_tenant_override(request)
    try:
        return resolve_tenant_scope(
            request_tenant_id(request),
            override,
            registry=_get_tenant_registry(request),
            allow_cross_tenant=request_tenant_cross_scope(request),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _caller_agent_role(request: Request) -> str | None:
    """Return the role an authenticated agent token was issued for.

    ``None`` for every credential that is not an agent identity (operator
    bearer, SSO users, the cluster secret, auth disabled): those keep full
    control over task roles.  An agent identity with no role yields ``""``,
    which matches no task, so a malformed identity fails closed.
    """
    identity = getattr(request.state, "agent_identity", None)
    if identity is None:
        return None
    role = getattr(identity, "role", "")
    return role if isinstance(role, str) else ""


def _require_task_access(task: Task, request: Request, requested_tenant: str | None = None) -> None:
    """Reject access to a task outside the current tenant scope."""

    effective_tenant = _resolve_request_tenant_scope(request, requested_tenant)
    if task.tenant_id != effective_tenant:
        raise HTTPException(status_code=404, detail=f"Task '{task.id}' not found")


def _enforce_parent_task_scope(request: Request, parent_task_ids: Sequence[str | None]) -> None:
    """Bind a create request's ``parent_task_id`` values to the agent's scope.

    The created task is new and unconstrained, but the parent it names is an
    EXISTING task, and grafting a child onto it writes into the subtree that
    parent's completion logic reads: an ancestor sitting in
    ``waiting_for_subtasks`` is promoted only once every direct child is
    ``done``, so a new child changes whether and when it completes.  The id
    arrives in the request body, where the middleware's path gate cannot see
    it, so the same rule is applied here.

    ``depends_on`` is deliberately NOT checked: a dependency edge is stored
    on the new row and the referenced task is neither mutated nor made
    unreachable by it.

    Args:
        request: The active request, carrying the resolved agent identity.
        parent_task_ids: Parent ids from the body; ``None`` entries (no
            parent) are dropped.
    """
    named = [task_id for task_id in parent_task_ids if task_id]
    if named:
        enforce_agent_task_scope_for_ids(request, named)
        _require_parent_tenant_scope(request, named)


def require_tenant_scope_for_ids(request: Request, task_ids: Sequence[str]) -> None:
    """Reject any of *task_ids* that resolves outside the caller's tenant scope.

    The by-id counterpart to :func:`_require_task_access`, for the routes that
    take a list of ids rather than one in the path.  It is deliberately an
    all-or-nothing gate over the whole list: checking the ids together, before
    anything acts on them, is what stops a caller smuggling one row past the
    boundary by burying it among ids it does hold.

    An id that does not resolve at all is left to the caller's existing
    behaviour - this guard narrows scope, it does not add an existence check.
    """
    store = _get_store(request)
    effective_tenant = _resolve_request_tenant_scope(request)
    for task_id in task_ids:
        task = store.get_task(task_id)
        if task is not None and task.tenant_id != effective_tenant:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")


def task_ids_outside_tenant_scope(request: Request, task_ids: Iterable[str]) -> set[str]:
    """Return the members of *task_ids* that resolve outside the caller's scope.

    The reading counterpart to :func:`require_tenant_scope_for_ids`.  The
    routes that render *runtime records* - an agent session, a token sidecar -
    do not hold a tenant of their own; what places such a record is the task
    it names.  Resolving that task is therefore how those readers narrow, and
    this returns the ids they have to drop.

    An id that does not resolve at all is NOT reported: it has no tenant to
    compare against, so refusing it would be an existence check rather than a
    scope narrowing, and would hide records whose task has since been
    archived out of the store.
    """
    store = _get_store(request)
    effective_tenant = _resolve_request_tenant_scope(request)
    outside: set[str] = set()
    for task_id in task_ids:
        if not task_id:
            continue
        task = store.get_task(task_id)
        if task is not None and task.tenant_id != effective_tenant:
            outside.add(task_id)
    return outside


def _require_parent_tenant_scope(request: Request, parent_task_ids: Sequence[str]) -> None:
    """Reject a parent association that reaches outside the caller's scope.

    ``enforce_agent_task_scope_for_ids`` pins an *agent* credential to its own
    task ids and says nothing about any other credential type, so on its own it
    leaves the association open for the rest.  The child row is written into
    the scope :func:`_resolve_request_tenant_scope` returns, and grafting it
    onto a parent resolved outside that scope would let one scope's write
    drive another's subtree lifecycle.  The parent has to sit where the child
    lands.
    """
    require_tenant_scope_for_ids(request, parent_task_ids)


# ---------------------------------------------------------------------------
# Real-time behavior monitor helper
# ---------------------------------------------------------------------------


def _get_realtime_monitor(request: Request) -> object | None:
    """Return the ``RealtimeBehaviorMonitor`` from app state, if present."""
    return getattr(request.app.state, "realtime_behavior_monitor", None)


def _evict_realtime_session(request: Request, session_id: str | None) -> None:
    """Remove session state from the real-time monitor after task completion."""
    if not session_id:
        return
    monitor = _get_realtime_monitor(request)
    if monitor is None:
        return
    with suppress(Exception):
        from bernstein.core.behavior_anomaly import RealtimeBehaviorMonitor

        if isinstance(monitor, RealtimeBehaviorMonitor):
            monitor.evict_session(session_id)


# ---------------------------------------------------------------------------
# Auto-commit pre-/complete hook (defect 33)
# ---------------------------------------------------------------------------
#
# Workers were previously expected to ``git commit`` before POSTing
# /complete (the prompt contract landed in 59fdc178/88611aab).  This hook
# moves the obligation from "remember to commit" to "the route commits for
# you" so a worker that forgets still has its work delivered.  Failures are
# swallowed: the orchestrator's janitor still observes a 0-diff task on
# /complete's branch and can FAIL it, which the bounded-reopen path
# (test_janitor_reopen) handles.  See defect 33 in the scoreboard.

_AUTO_COMMIT_DENY_DIR_PREFIXES: tuple[str, ...] = (
    ".sdd/",
    "attestations/",
    "auth/",
)
_AUTO_COMMIT_DENY_EXACT: tuple[str, ...] = (
    "bernstein.yaml",
    ".claude/mcp.json",
)
_AUTO_COMMIT_DENY_GLOBS: tuple[str, ...] = (".env", ".env.*")


def _is_auto_commit_denied(path: str) -> bool:
    """Return True when *path* matches the auto-commit deny list.

    Rules:
      * Path starts with any prefix in ``_AUTO_COMMIT_DENY_DIR_PREFIXES``
        (matched against forward-slash separators).
      * Path equals any exact entry in ``_AUTO_COMMIT_DENY_EXACT``.
      * Path matches any glob in ``_AUTO_COMMIT_DENY_GLOBS`` (.env,
        .env.<anything>).
    """
    p = path.replace("\\", "/")
    if p in _AUTO_COMMIT_DENY_EXACT:
        return True
    for prefix in _AUTO_COMMIT_DENY_DIR_PREFIXES:
        if p.startswith(prefix):
            return True
    base = os.path.basename(p)
    for glob in _AUTO_COMMIT_DENY_GLOBS:
        if glob.endswith(".*"):
            stem = glob[:-2]
            # Match against the basename as well as the full path so a
            # nested dotenv variant (e.g. ``config/.env.local``) stays
            # denied -- the full-path checks alone only cover repo-root
            # ``.env.*`` files.
            if p == stem or p.startswith(stem + ".") or base == stem or base.startswith(stem + "."):
                return True
        # Exact basename/path match rather than substring containment --
        # substring containment (``glob in p``) would also match unrelated
        # paths that merely contain ".env" somewhere, e.g. ".envrc" or
        # "config.envelope.json", silently excluding legitimate files from
        # auto-commit.
        elif glob in (p, base):
            return True
    return False


def _is_salvage_branch(branch_name: str | None) -> bool:
    """Return True when *branch_name* is a salvage/graveyard branch.

    The existing convention (bernstein.core.git.salvage) uses
    ``salvage/<session-id>`` branches.  We also defend against any branch
    containing ``bernstein-salvage`` as a backstop in case future tooling
    changes the prefix.
    """
    if not branch_name:
        return False
    if branch_name.startswith("salvage/"):
        return True
    return "bernstein-salvage" in branch_name


def _fetch_remote_agent_branch(
    request: Request,
    agent_branch: str,
    agent_sha: str,
) -> None:
    """Fetch a remote worker's agent branch so the local merge pipeline sees it.

    A remote worker node pushes ``agent/{session_id}`` to the shared remote
    after a clean exit and includes the branch name and HEAD SHA in the
    ``/complete`` body (#6538).  This function fetches that ref into the
    local checkout so ``_run_auto_commit_pre_complete`` and the downstream
    merge (``spawner_merge``) can operate on it as if the agent ran locally.

    Failures are swallowed (fail-open, logged at WARNING): the auto-commit
    hook will find no worktree and skip, and the janitor will catch the
    0-diff task on its pass.
    """
    import subprocess

    workdir = _get_workdir(request)
    if not agent_branch.startswith("agent/"):
        logger.warning(
            "fetch_remote_agent_branch: refusing non-agent branch %s",
            for_log(agent_branch),
        )
        return
    try:
        result = subprocess.run(
            ["git", "fetch", "origin", f"{agent_branch}:{agent_branch}"],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            logger.warning(
                "fetch_remote_agent_branch: fetch failed for %s: exit %d",
                for_log(agent_branch),
                result.returncode,
            )
            return
        local_sha = subprocess.run(
            ["git", "rev-parse", agent_branch],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=10,
        )
        local = local_sha.stdout.strip() if local_sha.returncode == 0 else "?"
        if local != agent_sha:
            logger.warning(
                "fetch_remote_agent_branch: SHA mismatch for %s: expected %s, got %s",
                for_log(agent_branch),
                for_log(agent_sha[:12]),
                for_log(local[:12]),
            )
        else:
            logger.info(
                "fetch_remote_agent_branch: fetched %s (%s)",
                for_log(agent_branch),
                for_log(agent_sha[:12]),
            )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("fetch_remote_agent_branch: %s: %s", for_log(agent_branch), type(exc).__name__)


def _compute_repo_root_commit(workdir: Path) -> str | None:
    """Compute a workspace's true git root commit off the event loop.

    Shallow clones report their shallow boundary rather than the true root,
    so return ``None`` when the checkout is shallow rather than advertising
    an unstable boundary SHA.
    """
    from bernstein.core.git.git_basic import run_git

    with suppress(Exception):
        shallow = run_git(["rev-parse", "--is-shallow-repository"], workdir)
        if shallow.ok and shallow.stdout.strip().lower() == "true":
            return None
        result = run_git(["rev-list", "--max-parents=0", "HEAD"], workdir)
        if result.ok:
            roots = sorted(line.strip() for line in result.stdout.splitlines() if line.strip())
            return roots[0] if roots else None
    return None


async def _repo_root_commit(request: Request) -> str | None:
    """Return the central workspace's repository identity (its root commit).

    Stamped on claim responses (``GET /tasks/next/{role}``) so a worker node
    can refuse a claim addressed to a repository its workspace does not hold
    (#6538). Computed once in a worker thread and cached on ``app.state`` so
    git traversal never blocks the async event loop. A repository with
    several roots (merged unrelated histories) yields the sorted-first, the
    same rule the worker applies, so both sides agree.

    Returns ``None`` when the central workspace has no resolvable full git
    history (or is a shallow clone); the worker treats a missing identity as
    "not advertised" and skips the check.
    """
    state = request.app.state
    if not hasattr(state, "repo_root_commit"):
        workdir = _get_workdir(request)
        state.repo_root_commit = await asyncio.to_thread(_compute_repo_root_commit, workdir)
    return state.repo_root_commit  # type: ignore[no-any-return]


def _run_auto_commit_pre_complete(
    request: Request,
    task: Task,
) -> None:
    """Auto-commit any uncommitted changes in the worker's worktree.

    Runs AFTER the worker reports done via /complete, BEFORE the task
    transitions to done in the store.  Operates only on the worker's
    primary worktree (``.sdd/worktrees/<session-id>``) and on the
    worker's ``agent/<session-id>`` branch.  Salvage / graveyard
    branches are skipped.

    Logging contract (house rule 2 - full logging, never silent):

      * ``auto_commit_pre_complete: task=<id> session=<s> reason=already_committed``
      * ``auto_commit_pre_complete: task=<id> session=<s> reason=skipped_salvage_branch branch=<name>``
      * ``auto_commit_pre_complete: task=<id> session=<s> reason=nothing_to_commit``
      * ``auto_commit_pre_complete: task=<id> session=<s> files=<list> reason=uncommitted_changes_at_complete``
      * ``auto_commit_pre_complete_failed: task=<id> session=<s> error=<msg> files=<list>`` (WARN)

    All errors are swallowed (fail-open) so the orchestrator's lifecycle
    machinery still observes a /complete - see spec step 6.
    """
    session_id = task.claimed_by_session
    if not session_id:
        logger.info(
            "auto_commit_pre_complete: task=%s session=None reason=no_session",
            sanitize_log(str(task.id)),
        )
        return

    workdir = _get_workdir(request)
    # The session id is a stored, caller-supplied string and the joined path
    # becomes a ``subprocess.run`` cwd below, so it is asserted to name a
    # directory under the worktree root rather than assumed to.  A refusal is
    # treated like a missing worktree: log and leave, matching this hook's
    # fail-open contract.
    try:
        worktree_path = contained_subpath(
            workdir / ".sdd" / "worktrees",
            session_id,
            label="session id",
        )
    except PathContainmentError:
        logger.warning(
            "auto_commit_pre_complete: task=%s session=%s reason=unsafe_session_path",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
        )
        return

    if not worktree_path.exists() or not worktree_path.is_dir():
        logger.info(
            "auto_commit_pre_complete: task=%s session=%s reason=no_worktree path=%s",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(str(worktree_path)),
        )
        return

    branch_name: str | None = None
    try:
        git_args, git_env = agent_git(["rev-parse", "--abbrev-ref", "HEAD"], worktree_path)
        branch_proc = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **git_env,
        )
        if branch_proc.returncode == 0:
            branch_name = branch_proc.stdout.strip() or None
    except Exception as exc:  # pragma: no cover  # intentional-broad-except: branch lookup is best-effort
        logger.debug(
            "auto_commit_pre_complete: task=%s session=%s branch_lookup_error=%s",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(str(exc)),
        )

    if _is_salvage_branch(branch_name):
        logger.info(
            "auto_commit_pre_complete: task=%s session=%s reason=skipped_salvage_branch branch=%s",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(branch_name or ""),
        )
        return

    try:
        git_args, git_env = agent_git(["log", "-50", f"--grep={task.id}", "--fixed-strings"], worktree_path)
        already = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **git_env,
        )
        if already.returncode == 0 and already.stdout.strip():
            logger.info(
                "auto_commit_pre_complete: task=%s session=%s reason=already_committed",
                sanitize_log(str(task.id)),
                sanitize_log(str(session_id)),
            )
            return
    except Exception as exc:  # intentional-broad-except: already-committed check is best-effort
        logger.warning(
            "auto_commit_pre_complete_failed: task=%s session=%s error=%s stage=already_committed_check",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(str(exc)),
        )

    files_to_commit: list[str] = []
    try:
        git_args, git_env = agent_git(["merge-base", "HEAD", "origin/main"], worktree_path)
        merge_base_proc = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **git_env,
        )
        if merge_base_proc.returncode == 0 and merge_base_proc.stdout.strip():
            base = merge_base_proc.stdout.strip().splitlines()[0]
            git_args, git_env = agent_git(["diff", "--name-only", f"{base}..HEAD"], worktree_path)
            diff_proc = subprocess.run(
                ["git", *git_args],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                **git_env,
            )
            if diff_proc.returncode == 0:
                files_to_commit.extend(line.strip() for line in diff_proc.stdout.splitlines() if line.strip())

        git_args, git_env = agent_git(["status", "--porcelain", "--untracked-files=all"], worktree_path)
        status_proc = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **git_env,
        )
        if status_proc.returncode == 0:
            for line in status_proc.stdout.splitlines():
                if len(line) < 4:
                    continue
                path = line[3:].strip()
                if " -> " in path:
                    path = path.split(" -> ", 1)[1].strip()
                if path and not _is_auto_commit_denied(path):
                    files_to_commit.append(path)
    except Exception as exc:  # intentional-broad-except: file enumeration is best-effort
        logger.warning(
            "auto_commit_pre_complete_failed: task=%s session=%s error=%s stage=file_enumeration",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(str(exc)),
        )
        return

    seen: set[str] = set()
    deduped: list[str] = []
    for p in files_to_commit:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    files_to_commit = deduped

    if not files_to_commit:
        logger.info(
            "auto_commit_pre_complete: task=%s session=%s reason=nothing_to_commit",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
        )
        return

    try:
        commit_set = [p for p in files_to_commit if not _is_auto_commit_denied(p)]
        if not commit_set:
            logger.info(
                "auto_commit_pre_complete: task=%s session=%s reason=nothing_to_commit (deny-list excluded all)",
                sanitize_log(str(task.id)),
                sanitize_log(str(session_id)),
            )
            return

        git_args, git_env = agent_git(["add", "--", *commit_set], worktree_path)
        add_proc = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **git_env,
        )
        if add_proc.returncode != 0:
            logger.warning(
                "auto_commit_pre_complete_failed: task=%s session=%s error=%s files=%s stage=git_add",
                sanitize_log(str(task.id)),
                sanitize_log(str(session_id)),
                sanitize_log((add_proc.stderr or add_proc.stdout or "").strip()[:500]),
                sanitize_log(str(commit_set)),
            )
            return

        commit_message = f"auto: {task.id} pre-/complete"
        git_args, git_env = agent_git(["commit", "-m", commit_message], worktree_path)
        commit_proc = subprocess.run(
            ["git", *git_args],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            **git_env,
        )
        if commit_proc.returncode != 0:
            stderr = (commit_proc.stderr or commit_proc.stdout or "").strip()
            if "nothing to commit" in stderr or "no changes added" in stderr:
                logger.info(
                    "auto_commit_pre_complete: task=%s session=%s reason=already_committed (raced-during-stage)",
                    sanitize_log(str(task.id)),
                    sanitize_log(str(session_id)),
                )
                return
            logger.warning(
                "auto_commit_pre_complete_failed: task=%s session=%s error=%s files=%s stage=git_commit",
                sanitize_log(str(task.id)),
                sanitize_log(str(session_id)),
                sanitize_log(stderr[:500]),
                sanitize_log(str(commit_set)),
            )
            return

        logger.info(
            "auto_commit_pre_complete: task=%s session=%s files=%s reason=uncommitted_changes_at_complete",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(str(commit_set)),
        )
    except Exception as exc:  # intentional-broad-except: auto-commit is best-effort, never blocks completion
        logger.warning(
            "auto_commit_pre_complete_failed: task=%s session=%s error=%s files=%s",
            sanitize_log(str(task.id)),
            sanitize_log(str(session_id)),
            sanitize_log(str(exc)),
            sanitize_log(str(files_to_commit)),
        )


def _try_check_realtime_anomaly(
    request: Request,
    task_id: str,
    session_id: str | None,
    *,
    files_changed: int,
    last_file: str,
    last_command: str,
    message: str,
) -> None:
    """Run real-time anomaly detection on a progress update (best-effort).

    Writes a kill-signal file automatically when KILL_AGENT severity is
    detected; logs warnings for lower-severity signals.  Non-blocking -
    any exception is caught and logged so the progress route always succeeds.
    """
    if not session_id:
        return
    monitor = _get_realtime_monitor(request)
    if monitor is None:
        return
    try:
        from bernstein.core.behavior_anomaly import RealtimeBehaviorMonitor

        if not isinstance(monitor, RealtimeBehaviorMonitor):
            return
        signals = monitor.record_progress(
            session_id,
            task_id,
            files_changed=files_changed,
            last_file=last_file,
            last_command=last_command,
            message=message,
        )
        for signal in signals:
            logger.warning(
                "Realtime anomaly [%s] agent=%s task=%s: %s",
                sanitize_log(str(signal.rule)),
                sanitize_log(str(signal.agent_id)),
                sanitize_log(str(signal.task_id)),
                sanitize_log(str(signal.message)),
            )
    # intentional-broad-except: best-effort anomaly probe must never break the
    # progress route; surface modes include AttributeError on partial wiring.
    except Exception:
        logger.debug("Realtime behavior check failed for task %s", for_log(task_id), exc_info=True)


# ---------------------------------------------------------------------------
# Sigstore attestation helper
# ---------------------------------------------------------------------------


def _try_attest_task_completion(
    request: Request,
    task_id: str,
    agent_id: str,
    result_summary: str,
) -> None:
    """Best-effort Sigstore/Ed25519 attestation for a completed task.

    Non-blocking - logs a warning and continues if attestation fails.
    """
    import hashlib

    sdd_dir: Path | None = getattr(request.app.state, "sdd_dir", None)
    if sdd_dir is None:
        return

    try:
        from bernstein.core.sigstore_attestation import (
            AttestationConfig,
            attest_task_completion,
        )

        diff_sha256 = hashlib.sha256(result_summary.encode()).hexdigest()
        attestation_dir = sdd_dir / "attestations"
        config = AttestationConfig(attestation_dir=attestation_dir)
        record = attest_task_completion(
            task_id=task_id,
            agent_id=agent_id,
            diff_sha256=diff_sha256,
            event_hmac="",
            config=config,
        )
        method = "Ed25519 fallback" if record.fallback_used else "Sigstore/Rekor"
        logger.info(
            "Task %s attested via %s: bundle=%s",
            sanitize_log(task_id),
            sanitize_log(method),
            sanitize_log(str(record.bundle_path)),
        )
    # intentional-broad-except: attestation is opt-in telemetry (Sigstore HTTP,
    # Ed25519 key IO, Rekor rate limits); must never break the task route.
    except Exception:
        logger.warning("Attestation failed for task %s (non-fatal)", sanitize_log(task_id), exc_info=True)


def _try_generate_sbom(request: Request) -> None:
    """Best-effort SBOM generation triggered after task completion.

    Runs only when ``BERNSTEIN_SBOM_ON_COMPLETE=1`` is set in the environment
    or when ``request.app.state.sbom_on_complete`` is truthy.  Non-blocking -
    any exception is caught and logged so the task completion route always
    succeeds.

    Artifacts are written to ``<workdir>/.sdd/artifacts/sbom/``.
    """
    import os

    sbom_enabled = os.environ.get("BERNSTEIN_SBOM_ON_COMPLETE", "").strip() in ("1", "true", "yes")
    if not sbom_enabled:
        sbom_enabled = bool(getattr(request.app.state, "sbom_on_complete", False))
    if not sbom_enabled:
        return

    workdir: Path | None = getattr(request.app.state, "workdir", None)
    if workdir is None:
        return

    try:
        from bernstein.core.sbom import SBOMGenerator

        generator = SBOMGenerator(workdir)
        sbom = generator.generate(source="pip")
        artifact_path = generator.save(sbom)
        logger.info(
            "SBOM generated on task completion: %s (%d components)",
            artifact_path,
            len(sbom.components),
        )
    # intentional-broad-except: SBOM generation shells out to pip/syft and must
    # never block task completion.
    except Exception:
        logger.warning("SBOM generation failed (non-fatal)", exc_info=True)


def _record_agent_trust(request: Request, role: str, *, success: bool) -> None:
    """Record a task outcome against the acting role's trust tier.

    Trust tiers live in ``.sdd/trust/<agent_id>.json`` and map onto an
    ``AgentPermissions`` profile (see
    :mod:`bernstein.core.agents.agent_trust`); ``bernstein agents trust``
    reads them back.  Fires synchronously but swallows all exceptions so a
    trust-store problem can never fail a task route.

    Args:
        request: FastAPI request (for ``sdd_dir`` access).
        role: Role of the agent that finished the task.
        success: Whether the task completed successfully.
    """
    if not role:
        return
    sdd_dir: Path | None = getattr(request.app.state, "sdd_dir", None)
    if sdd_dir is None:
        return
    try:
        from bernstein.core.agents.agent_trust import AgentTrustStore

        AgentTrustStore(sdd_dir).record_task_outcome(role, success=success)
    # intentional-broad-except: trust accounting is advisory and must not
    # propagate to the route.
    except Exception:
        logger.warning("agent_trust: update failed (non-fatal)", exc_info=True)


def _update_file_health(
    request: Request,
    task_id: str,
    owned_files: list[str],
    outcome: str,
) -> None:
    """Update per-file health scores after a task completes or fails.

    Fires synchronously but swallows all exceptions so task routes always
    succeed even if health tracking has an issue.

    Args:
        request: FastAPI request (for sdd_dir access).
        task_id: ID of the task that just finished.
        owned_files: Files the task claimed ownership of.
        outcome: ``"success"`` or ``"failure"``.
    """
    if not owned_files:
        return
    sdd_dir: Path | None = getattr(request.app.state, "sdd_dir", None)
    if sdd_dir is None:
        return
    try:
        from bernstein.core.file_health import FileHealthTracker

        tracker = FileHealthTracker(sdd_dir=sdd_dir)
        tracker.record_task_outcome(task_id, owned_files, outcome)
    # intentional-broad-except: per-file health is optional analytics and must
    # not propagate to the route.
    except Exception:
        logger.warning("file_health: update failed (non-fatal)", exc_info=True)


# ---------------------------------------------------------------------------
# Task CRUD
# ---------------------------------------------------------------------------


@router.post(
    "/tasks",
    status_code=201,
    responses={
        400: {"description": "Blocked by pre-create hook"},
        403: {"description": "Tenant access denied"},
        404: {"description": "Tenant not found"},
        429: {"description": "Tenant task quota exceeded"},
    },
)
async def create_task(body: TaskCreate, request: Request) -> TaskResponse:
    """Create a new task."""
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    _enforce_parent_task_scope(request, [body.parent_task_id])
    # The row is written into the caller's authorized scope, never into a
    # tenant the request names.  ``body.tenant_id`` is ignored (it always was);
    # a header selector is authorized before it can take effect, so a request
    # naming a tenant the caller cannot reach is refused rather than quietly
    # landing a row somewhere else.
    effective_tenant = _resolve_request_tenant_scope(request)
    effective_body = body.model_copy(update={"tenant_id": effective_tenant})
    if effective_body.metadata is None:
        effective_body.metadata = {}
    if "administrative_run_id" in effective_body.metadata:
        raise HTTPException(status_code=422, detail="Use run_id for administrative membership")
    if body.run_id is not None:
        if agent_task_scope(request) is not None:
            raise HTTPException(status_code=403, detail="Task-scoped tokens cannot add run members")
        try:
            request.app.state.administrative_runs.require_open(body.run_id, effective_tenant)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        effective_body.metadata["administrative_run_id"] = body.run_id
    traceparent = request.headers.get("traceparent")
    tracestate = request.headers.get("tracestate")
    baggage = request.headers.get("baggage")
    if traceparent:
        effective_body.metadata["traceparent"] = traceparent
    if tracestate:
        effective_body.metadata["tracestate"] = tracestate
    if baggage:
        effective_body.metadata["baggage"] = baggage

    # Auto-classify role if not specified
    if effective_body.role == "auto":
        effective_body.role = classify_role(effective_body.description)

    # Auto-estimate difficulty if minutes not provided
    if effective_body.estimated_minutes is None:
        score = estimate_difficulty(effective_body.description)
        effective_body.estimated_minutes = minutes_for_level(score.level)

    assessment = assess_task(effective_body)
    effective_body = effective_body.model_copy(
        update={
            "eu_ai_act_risk": merge_eu_ai_act_risk(effective_body.eu_ai_act_risk, assessment.risk_level).value,
            "approval_required": bool(effective_body.approval_required or assessment.approval_required),
            "risk_level": merge_bernstein_risk(effective_body.risk_level, assessment.bernstein_risk_level),
        }
    )

    with start_span("task.create", {"task.role": effective_body.role, "task.title": effective_body.title}):
        # Tenant quota enforcement
        from bernstein.core.tenant_isolation import TenantIsolationManager  # noqa: TC001

        tenant_mgr: TenantIsolationManager | None = getattr(
            request.app.state,
            "tenant_isolation_manager",
            None,
        )
        if tenant_mgr is not None:
            current_count = store.count_by_status(tenant_id=effective_tenant).get("total", 0)
            allowed, reason = tenant_mgr.check_quota(effective_tenant, current_count)
            if not allowed:
                # The tenant quota is a hard cap, not a rolling window.  We
                # cannot promise a reset epoch, but we can advertise the
                # bucket capacity (max_tasks) and a remaining budget of zero
                # so the client back-off is informed.
                limit_value: int | None = None
                with suppress(Exception):
                    ctx = tenant_mgr.get_context(effective_tenant)
                    limit_value = int(ctx.quota.max_tasks)
                raise rate_limit_exception(
                    reason,
                    limit=limit_value,
                    remaining=0,
                )

        # Pre-create hook: may block via HookBlockingError (T719)
        try:
            pm = get_plugin_manager(_get_workdir(request), record_declaration_failures=True)
            pm.fire_pre_task_create(
                task_id="",  # ID not yet assigned - use empty string
                role=effective_body.role,
                title=effective_body.title,
                description=effective_body.description,
            )
        except PluginQuarantineUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HookBlockingError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Validate the requested role against the operator's configured
        # role_model_policy, when one is configured for this run. This is a
        # hard 400 (not just a log line) so the calling LLM gets an
        # immediate, actionable error instead of silently falling back to a
        # default provider/model at spawn time (see spawner_core.py's
        # _resolve_role_policy, which is exact-match only against
        # role_model_policy keys plus the "default" catch-all).
        #
        # "auto" is exempted because it is resolved to a concrete role via
        # classify_role() above, before this check ever runs -- but we still
        # guard it defensively in case that resolution is ever bypassed.
        raw_role = effective_body.role
        seed_config = getattr(request.app.state, "seed_config", None)
        role_model_policy: dict[str, Any] | None = getattr(seed_config, "role_model_policy", None)
        if role_model_policy:
            policy_keys = list(role_model_policy.keys())
            # "default" is a catch-all config entry, not an assignable role --
            # never advertise it as a valid choice to the calling LLM.
            valid_roles = [k for k in policy_keys if k != "default"]
            if raw_role != "auto" and raw_role not in role_model_policy:
                logger.warning(
                    "Rejecting task create: title=%r attempted role=%r is not a valid role. Valid roles=%s",
                    sanitize_log(str(effective_body.title)),
                    sanitize_log(str(raw_role)),
                    valid_roles,
                )
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Invalid role '{raw_role}'. Valid roles: "
                        f"[{', '.join(valid_roles)}]. Use one of these exact strings."
                    ),
                )
            logger.info(
                "Task created with role=%r matched against role_model_policy keys=%s",
                sanitize_log(str(raw_role)),
                policy_keys,
            )
        else:
            logger.info(
                "Task created with role=%r; no role_model_policy configured on this run "
                "(seed_config=%s) -- skipping role validation",
                sanitize_log(str(raw_role)),
                "present but empty" if seed_config is not None else "absent",
            )

        # Validate dependency graph: reject cycle-forming edges before persistence (#4298)
        if effective_body.depends_on:
            from bernstein.core.models import Complexity, Scope, Task
            from bernstein.core.quality.dep_validator import DependencyValidator

            existing_tasks = store.list_tasks(tenant_id=effective_tenant)
            candidate_id = effective_body.id or "__candidate__"
            candidate_task = Task(
                id=candidate_id,
                title=effective_body.title,
                description=effective_body.description,
                role=effective_body.role,
                priority=effective_body.priority,
                scope=Scope(effective_body.scope),
                complexity=Complexity(effective_body.complexity),
                depends_on=list(effective_body.depends_on),
                tenant_id=effective_tenant,
            )
            tasks_for_validation = [t for t in existing_tasks if t.id != candidate_id] + [candidate_task]
            val_result = DependencyValidator().validate(tasks_for_validation)
            if val_result.cycles:
                cycle_str = "; ".join(" -> ".join(c) for c in val_result.cycles)
                logger.warning(
                    "Rejecting task create: dependency cycle detected: %s",
                    cycle_str,
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"Task dependency cycle detected: {cycle_str}",
                )

        task = await store.create(effective_body)
        # The server owns an install-local HMAC chain even when no orchestrator
        # has wired the optional process-global lifecycle audit listener.
        chain = getattr(request.app.state, "audit_chain", None)
        if chain is not None:
            chain.log_with_prev_digest(
                event_type="task.created",
                actor="task_server",
                resource_type="task",
                resource_id=task.id,
                details={
                    "task_id": task.id,
                    "title": task.title,
                    "description": task.description,
                    "role": task.role,
                    "priority": task.priority,
                    "scope": task.scope.value,
                    "depends_on": list(task.depends_on),
                    "tenant_id": task.tenant_id,
                },
            )
        append_assessment_log(
            request.app.state.sdd_dir,
            build_log_record(task.id, task, assessment),
        )
        sse_bus.publish(
            "task_update",
            json.dumps({"id": task.id, "status": task.status.value}),
            tenant_id=task.tenant_id,
        )
        with _task_plugin_notification():
            get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_created(
                task_id=task.id, role=task.role, title=task.title
            )
        return task_to_response(task)


@router.post(
    "/tasks/batch",
    status_code=201,
    responses={503: {"description": "Server is draining"}},
)
async def create_tasks_batch(body: BatchCreateRequest, request: Request) -> BatchCreateResponse:
    """Create multiple tasks atomically with title dedup."""
    if request.app.state.draining:  # type: ignore[attr-defined]
        raise HTTPException(
            status_code=503,
            detail=_DRAINING_DETAIL,
        )
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)

    _enforce_parent_task_scope(request, [entry.parent_task_id for entry in body.tasks])

    prepared: list[TaskCreate] = []
    assessments: list[TaskRiskAssessment] = []
    batch_tenant = _resolve_request_tenant_scope(request)
    for task_body in body.tasks:
        if task_body.run_id is not None or "administrative_run_id" in task_body.metadata:
            raise HTTPException(status_code=422, detail="Add administrative members individually via POST /tasks")
        effective = task_body.model_copy(update={"tenant_id": batch_tenant})

        # Auto-classify role if not specified
        if effective.role == "auto":
            effective.role = classify_role(effective.description)

        # Auto-estimate difficulty if minutes not provided
        if effective.estimated_minutes is None:
            score = estimate_difficulty(effective.description)
            effective.estimated_minutes = minutes_for_level(score.level)

        assessment = assess_task(effective)
        effective = effective.model_copy(
            update={
                "eu_ai_act_risk": merge_eu_ai_act_risk(effective.eu_ai_act_risk, assessment.risk_level).value,
                "approval_required": bool(effective.approval_required or assessment.approval_required),
                "risk_level": merge_bernstein_risk(effective.risk_level, assessment.bernstein_risk_level),
            }
        )

        # Pre-create hook: skip individual task if blocked (don't fail entire batch)
        try:
            pm = get_plugin_manager(_get_workdir(request), record_declaration_failures=True)
            pm.fire_pre_task_create(
                task_id="",
                role=effective.role,
                title=effective.title,
                description=effective.description,
            )
        except PluginQuarantineUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except HookBlockingError:
            logger.warning("Pre-create hook blocked task '%s' - skipping", sanitize_log(str(effective.title)))
            continue

        prepared.append(effective)
        assessments.append(assessment)

    created_tasks, skipped_titles = await store.create_batch(prepared, dedup_by_title=True)

    # Build a title->assessment lookup for created tasks (dedup may have dropped some)
    assessment_by_title = dict(zip([t.title for t in prepared], assessments, strict=False))
    for task in created_tasks:
        task_assessment = assessment_by_title.get(task.title)
        if task_assessment is not None:
            append_assessment_log(
                request.app.state.sdd_dir,
                build_log_record(task.id, task, task_assessment),
            )
        sse_bus.publish(
            "task_update",
            json.dumps({"id": task.id, "status": task.status.value}),
            tenant_id=task.tenant_id,
        )
        with _task_plugin_notification():
            get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_created(
                task_id=task.id, role=task.role, title=task.title
            )

    return BatchCreateResponse(
        created=[task_to_response(t) for t in created_tasks],
        skipped_titles=skipped_titles,
    )


class TaskSelfCreateResponse(TaskResponse):
    """Created subtask, with a warning only if the parent wait could not be confirmed."""

    parent_wait_status: Literal["unconfirmed"] | None = Field(default=None, exclude_if=lambda value: value is None)
    parent_wait_message: str | None = Field(default=None, exclude_if=lambda value: value is None)


def _publish_subtask_update(bus: SSEBus, task: Task) -> None:
    # A notification failure must not hide an existing child or prevent the parent transition.
    try:
        bus.publish("task_update", json.dumps({"id": task.id, "status": task.status.value}), tenant_id=task.tenant_id)
    except Exception:  # intentional-broad-except: SSE is best effort after the child has been created
        logger.warning("Subtask update notification unavailable")


@router.post(
    "/tasks/self-create",
    status_code=201,
    responses={
        404: {"description": "Parent task not found"},
        409: {"description": "Key already used for another request or parent cannot wait"},
        503: {"description": "Could not publish the keyed split. Retry with the same key and body."},
    },
)
async def self_create_subtask(body: TaskSelfCreate, request: Request) -> TaskSelfCreateResponse:
    """Create a subtask linked to a parent task.

    With ``idempotency_key``, publish the child and parent wait together.
    Repeating the same request returns the existing child, including after
    restart. A different body with that key in the same tenant returns 409.

    Without a key, the first subtask initiates a separate transition to
    ``WAITING_FOR_SUBTASKS``. If ``parent_wait_status`` is ``unconfirmed``,
    the child exists. Check the parent before taking further action.
    Do not repeat the creation request.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)

    # The new subtask is unconstrained, but ``parent_task_id`` names an
    # EXISTING task that this route transitions to ``waiting_for_subtasks``
    # below - the same mutation ``POST /tasks/{parent}/wait-for-subtasks``
    # performs, and that route is path-scoped. The id arrives in the body, so
    # the middleware gate cannot see it: without this call a token scoped to
    # task A could park task B in ``waiting_for_subtasks`` one path over.
    enforce_agent_task_scope_for_ids(request, [body.parent_task_id])

    # Validate parent exists
    parent = store.get_task(body.parent_task_id)
    if parent is None:
        raise HTTPException(status_code=404, detail=f"Parent task '{body.parent_task_id}' not found")

    # The parent is transitioned to ``waiting_for_subtasks`` below, so it has
    # to sit in the scope this request resolves to - the same rule the other
    # create paths apply to a body-supplied ``parent_task_id``.
    _require_parent_tenant_scope(request, [body.parent_task_id])

    # Build a full TaskCreate from the self-create payload
    full_body = TaskCreate(
        title=body.title,
        description=body.description,
        role=body.role if body.role != "auto" else classify_role(body.description),
        priority=body.priority,
        scope=body.scope,
        complexity=body.complexity,
        estimated_minutes=body.estimated_minutes,
        depends_on=body.depends_on,
        parent_task_id=body.parent_task_id,
        owned_files=body.owned_files,
        tenant_id=_resolve_request_tenant_scope(request),
    )

    # Auto-estimate difficulty if minutes not provided
    if full_body.estimated_minutes is None:
        score = estimate_difficulty(full_body.description)
        full_body.estimated_minutes = minutes_for_level(score.level)

    with start_span("task.self_create", {"parent_task_id": body.parent_task_id}):
        wait_unconfirmed = False
        waiting = None
        if body.idempotency_key is not None:
            payload = body.model_dump_json(exclude={"idempotency_key"})
            task, waiting, created = await store.create_subtask_once(
                full_body,
                key_digest=hashlib.sha256(body.idempotency_key.encode()).hexdigest(),
                request_digest=hashlib.sha256(payload.encode()).hexdigest(),
            )
            if not created:
                return TaskSelfCreateResponse.model_validate(task_to_response(task), from_attributes=True)
            _publish_subtask_update(sse_bus, task)
        else:
            task = await store.create(full_body)
            _publish_subtask_update(sse_bus, task)
            # Legacy callers can already see the child even if the parent update fails.
            if parent.status.value not in ("waiting_for_subtasks", "done", "failed", "closed"):
                try:
                    subtask_count = store.count_subtasks(body.parent_task_id)
                    waiting = await store.wait_for_subtasks(body.parent_task_id, subtask_count)
                except Exception:  # intentional-broad-except: report an uncertain parent wait with the child ID
                    wait_unconfirmed = True

        if waiting is not None:
            _publish_subtask_update(sse_bus, waiting)
        with _task_plugin_notification():
            get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_created(
                task_id=task.id, role=task.role, title=task.title
            )
        response = TaskSelfCreateResponse.model_validate(task_to_response(task), from_attributes=True)
        if wait_unconfirmed:
            response.parent_wait_status = "unconfirmed"
            response.parent_wait_message = "Subtask created. Check the parent task. Do not create this subtask again."
        return response


@router.get(
    "/tasks/next/{role}",
    responses=_TENANT_RESPONSES | {503: {"description": "Server is draining"}},
)
async def next_task(
    role: str,
    request: Request,
    claimed_by_session: str | None = None,
    parent_session_id: str | None = None,
    node_id: str | None = None,
) -> TaskResponse:
    """Claim the next available task for *role*.

    Pass ``claimed_by_session`` as a query param to record which parent
    orchestrator session owns the claim.

    Pass ``parent_session_id`` to restrict claiming to tasks that were
    created under that coordinator session.  Workers belonging to a
    coordinator should always pass their coordinator's session ID here
    to avoid stealing tasks from other namespaces.

    Pass ``node_id`` to name the cluster node the claim is made for, so
    the health gate judges the registered node even when the recorded
    owner is a parent session ID (see :func:`_resolve_claiming_node`).
    """
    if request.app.state.draining:  # type: ignore[attr-defined]
        raise HTTPException(
            status_code=503,
            detail=_DRAINING_DETAIL,
        )
    claimed_by_session = _checked_claim_session(claimed_by_session)
    node_id = _checked_node_id(node_id)
    agent_role = _caller_agent_role(request)
    if agent_role is not None and role != agent_role:
        raise HTTPException(
            status_code=403,
            detail=f"role mismatch: token is issued for role '{agent_role}', not '{role}'",
        )
    from bernstein.core.security.tenant_gate import enforce_session_binding_for_request

    enforce_session_binding_for_request(request, claimed_by_session)
    store = _get_store(request)
    # The caller names no task, so the path gate has nothing to check; a
    # task-scoped agent token is instead limited to its own tasks in the
    # candidate query, so a task outside its scope is never chosen.
    tenant_scope = _resolve_request_tenant_scope(request)
    allowed_tasks = agent_task_scope(request)
    # A pull reports a slot that may have opened since the last heartbeat.
    worker = _resolve_claiming_node(request, claimed_by_session=claimed_by_session, node_id=node_id)
    if worker is not None and not worker.can_accept_work:
        raise HTTPException(status_code=404, detail=f"No open tasks for role '{role}'")
    task = await store.claim_next(
        role,
        tenant_id=tenant_scope,
        claimed_by_session=claimed_by_session,
        parent_session_id=parent_session_id,
        task_ids=allowed_tasks,
        claimed_by_node=_claim_owner_node(request, claimed_by_session),
    )
    if task is None:
        logger.info(
            "task.next 404: role=%s claimed_by_session=%s parent_session_id=%s no open tasks",
            for_log(role),
            for_log(str(claimed_by_session)),
            for_log(str(parent_session_id)),
        )
        raise HTTPException(status_code=404, detail=f"No open tasks for role '{role}'")
    _record_claim_receipt(request, task, "next")
    response = task_to_response(task)
    # Remote execution (#6538): stamp the run's repository identity so the
    # claiming worker can refuse the task when its own workspace is a
    # checkout of a different repository.
    response.repo_root_commit = await _repo_root_commit(request)
    return response


@router.post("/tasks/claim-batch", responses={503: {"description": "Server is draining"}})
async def claim_batch(body: BatchClaimRequest, request: Request) -> BatchClaimResponse:
    """Atomically claim multiple tasks by ID for an agent."""
    if request.app.state.draining:  # type: ignore[attr-defined]
        raise HTTPException(
            status_code=503,
            detail=_DRAINING_DETAIL,
        )
    with start_span("task.claim_batch", {"agent_id": body.agent_id, "task_count": len(body.task_ids)}):
        # The ids arrive in the body, so the path-level agent task-scope gate
        # in the middleware cannot see them: a token scoped to task A would
        # otherwise claim task B here after being denied on
        # ``POST /tasks/B/claim``.
        enforce_agent_task_scope_for_ids(request, body.task_ids)
        claim_session = _checked_claim_session(body.claimed_by_session)
        from bernstein.core.security.tenant_gate import enforce_session_binding_for_request

        enforce_session_binding_for_request(request, body.agent_id)
        enforce_session_binding_for_request(request, claim_session)
        store = _get_store(request)
        tenant_id = _resolve_request_tenant_scope(request)
        # Tenant authorization is enforced inside store.claim_batch under
        # the same lock that performs the claim, so the check cannot be
        # invalidated by a concurrent delete or tenant rewrite (TOCTOU).
        claimed, failed = await store.claim_batch(
            list(body.task_ids),
            body.agent_id,
            agent_role=_caller_agent_role(request),
            claimed_by_session=claim_session,
            tenant_id=tenant_id,
            claimed_by_node=_claim_owner_node(request, claim_session),
        )
        if failed:
            logger.warning(
                "task.claim_batch partial failure: agent_id=%s requested=%d claimed=%d failed=%s",
                for_log(body.agent_id),
                len(body.task_ids),
                len(claimed),
                sanitize_log(str(failed)),
            )
        for claimed_id in claimed:
            claimed_task = store.get_task(claimed_id)
            if claimed_task is not None:
                _record_claim_receipt(request, claimed_task, "batch")
        return BatchClaimResponse(claimed=claimed, failed=failed)


@router.post(
    "/tasks/{task_id}/claim",
    responses={
        404: {"description": "Task not found"},
        409: {"description": "Version conflict, invalid state, or claiming node not accepting work"},
        503: {"description": "Server is draining"},
    },
)
async def claim_task(
    task_id: str,
    request: Request,
    expected_version: int | None = None,
    claimed_by_session: str | None = None,
    node_id: str | None = None,
) -> TaskResponse:
    """Claim a specific task by ID.

    Pass ``expected_version`` as a query param for optimistic locking
    (CAS). If the task's version doesn't match, returns 409 Conflict.

    Pass ``claimed_by_session`` to record which parent orchestrator
    session owns this claim.

    Pass ``node_id`` to name the registered cluster node the claim is
    made for. A node the registry knows but that cannot accept work
    (unhealthy telemetry, cordoned, draining, offline) is refused with
    409 until it recovers; the parent session stays the recorded claim
    owner either way (#7853).
    """
    if request.app.state.draining:  # type: ignore[attr-defined]
        raise HTTPException(
            status_code=503,
            detail=_DRAINING_DETAIL,
        )
    claimed_by_session = _checked_claim_session(claimed_by_session)
    from bernstein.core.security.tenant_gate import enforce_session_binding_for_request

    enforce_session_binding_for_request(request, claimed_by_session)
    node_id = _checked_node_id(node_id)
    # The by-ID path must not be a way around the pull path's health
    # gate: a claimant the registry knows is refused while it cannot
    # accept work, and claims again once it reports recovery. An unknown
    # claimant (older client, single-host run) is not gated - see
    # _resolve_claiming_node. 409 is the endpoint's "invalid state"
    # answer and the one refusal the orchestrator's claim retry loop
    # already treats as "leave the task open and retry later".
    claiming_node = _resolve_claiming_node(request, claimed_by_session=claimed_by_session, node_id=node_id)
    if claiming_node is not None and not claiming_node.can_accept_work:
        logger.info(
            "task.claim 409: node not accepting work: node=%s status=%s health=%s claimed_by_session=%s",
            for_log(claiming_node.id),
            claiming_node.status.value,
            for_log(claiming_node.health),
            for_log(str(claimed_by_session)),
        )
        raise HTTPException(
            status_code=409,
            detail=(
                f"Node '{claiming_node.id}' is not accepting work "
                f"(status={claiming_node.status.value}, health={claiming_node.health}); "
                "claim refused until the node recovers"
            ),
        )
    with start_span("task.claim", {"task.id": task_id}):
        store = _get_store(request)
        sse_bus = _get_sse_bus(request)
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError
            _require_task_access(task, request)
            pre_claim_status = task.status.value
            pre_claim_version = task.version
            task = await store.claim_by_id(
                task_id,
                expected_version=expected_version,
                agent_role=_caller_agent_role(request),
                claimed_by_session=claimed_by_session,
                claimed_by_node=_claim_owner_node(request, claimed_by_session),
            )
        except KeyError:
            logger.warning(
                "task.claim 404: task_id=%s not found (claimed_by_session=%s)",
                for_log(task_id),
                for_log(str(claimed_by_session)),
            )
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
        except RoleMismatchError as exc:
            # The role comes from the caller's token, so retrying cannot help:
            # answer 403 rather than the 409 a version conflict gets.
            logger.warning(
                "task.claim 403: task_id=%s claimed_by_session=%s reason=%s",
                for_log(task_id),
                for_log(str(claimed_by_session)),
                sanitize_log(str(exc)),
            )
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except ValueError as exc:
            # This is the single most important line for diagnosing claim-conflict
            # churn: log expected vs. actual version/status so a retry storm is
            # visible from the server log alone, without needing client-side traces.
            logger.warning(
                "task.claim 409: task_id=%s expected_version=%s actual_version=%s "
                "pre_claim_status=%s claimed_by_session=%s reason=%s",
                for_log(task_id),
                for_log(str(expected_version)),
                pre_claim_version,
                pre_claim_status,
                for_log(str(claimed_by_session)),
                sanitize_log(str(exc)),
            )
            raise HTTPException(status_code=409, detail=str(exc)) from None
        sse_bus.publish(
            "task_update",
            json.dumps({"id": task.id, "status": "claimed"}),
            tenant_id=task.tenant_id,
        )
        logger.info(
            "task.claim ok: task_id=%s new_version=%s claimed_by_session=%s",
            sanitize_log(task.id),
            task.version,
            for_log(str(claimed_by_session)),
        )
        _record_claim_receipt(request, task, "by_id")
        return task_to_response(task)


def _parse_terminal_body(body: TaskCompleteRequest) -> WorkerCompletion | WorkerRefusal | None:
    """Extract and validate a structured terminal payload from the body.

    Returns ``None`` for legacy prose summaries, which stay accepted
    unchanged. An explicit ``payload`` object, or a ``result_summary``
    that is itself a JSON object, is validated against the worker
    completion contract.

    Raises:
        ContractViolation: When the structured payload fails validation.
    """
    if body.payload is not None:
        return parse_terminal_payload(body.payload)
    if looks_like_contract_payload(body.result_summary):
        return parse_terminal_payload_text(body.result_summary)
    return None


async def _handle_contract_violation(
    request: Request,
    task_id: str,
    violation: ContractViolation,
    store: TaskStore,
    sse_bus: SSEBus,
) -> HTTPException:
    """Fail a task whose terminal payload violated the contract.

    The task is auto-failed with ``terminal_reason='contract_violation'``
    so the worker slot is released atomically, mirroring the empty-summary
    path. Returns the HTTPException for the caller to raise (422 with the
    schema error path, or 409 when the task is already terminal).
    """
    try:
        failed_task = await store.fail_contract_violation(task_id, violation)
    except IllegalTransitionError as exc:
        return HTTPException(status_code=409, detail=str(exc))
    logger.warning(
        "task.complete contract_violation: task_id=%s path=%s",
        for_log(task_id),
        sanitize_log(violation.path),
    )
    sse_bus.publish(
        "task_update",
        json.dumps({"id": failed_task.id, "status": failed_task.status.value}),
        tenant_id=failed_task.tenant_id,
    )
    with _task_plugin_notification():
        get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_failed(
            task_id=failed_task.id,
            role=failed_task.role,
            error=f"contract_violation: {violation.path}",
        )
    _update_file_health(request, failed_task.id, list(failed_task.owned_files), "failure")
    return HTTPException(
        status_code=422,
        detail={
            "error": "contract_violation",
            "message": violation.message,
            "schema_error_path": violation.path,
            "contract_version": _CONTRACT_VERSION,
            "task_id": task_id,
            "status": failed_task.status.value,
        },
    )


def _write_refusal_approval_item(request: Request, task: Task, refusal: WorkerRefusal) -> None:
    """Surface an ``awaiting_operator`` refusal as a pending approval item.

    Writes the same file shape the approvals routes list from
    ``.sdd/runtime/pending_approvals/``, so the operator sees the question
    in the existing approvals surface. Best-effort: an unwritable runtime
    directory must not fail the refusal that already landed.
    """
    pending_dir = _get_workdir(request) / ".sdd" / "runtime" / "pending_approvals"
    item = {
        "task_id": task.id,
        "task_title": task.title,
        "session_id": task.claimed_by_session or "",
        "diff": "",
        "test_summary": f"Operator input requested: {refusal.question}",
    }
    try:
        pending_dir.mkdir(parents=True, exist_ok=True)
        (pending_dir / f"{task.id}.json").write_text(json.dumps(item, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "Could not write pending approval item for refused task %s: %s",
            sanitize_log(task.id),
            exc,
        )


async def _finalize_refusal(
    request: Request,
    task: Task,
    refusal: WorkerRefusal,
    store: TaskStore,
    sse_bus: SSEBus,
) -> TaskResponse:
    """Post-process a refusal that already landed in the store.

    Routes the refusal kind deterministically: ``scope_exceeded`` feeds
    the follow-up task machinery (content-addressed ids, so redelivery
    cannot duplicate the split) and ``awaiting_operator`` surfaces as an
    operator approval item.
    """
    sse_bus.publish(
        "task_update",
        json.dumps({"id": task.id, "status": task.status.value}),
        tenant_id=task.tenant_id,
    )
    if refusal.kind is RefusalKind.SCOPE_EXCEEDED:
        created = await store.create_refusal_follow_ups(task, refusal)
        for follow_up in created:
            sse_bus.publish(
                "task_update",
                json.dumps({"id": follow_up.id, "status": "open"}),
                tenant_id=follow_up.tenant_id,
            )
    elif refusal.kind is RefusalKind.AWAITING_OPERATOR:
        _write_refusal_approval_item(request, task, refusal)
    # Evict session from the real-time monitor to free memory
    _evict_realtime_session(request, task.claimed_by_session)
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/complete",
    responses={
        404: {"description": "Task not found"},
        409: {"description": "Invalid state transition"},
        422: {"description": "Empty result_summary or contract violation - task auto-failed"},
    },
)
async def complete_task(task_id: str, body: TaskCompleteRequest, request: Request) -> TaskResponse:
    """Mark a task as done (or refused) from a worker terminal payload.

    Structured payloads (``body.payload`` or a JSON object embedded in
    ``result_summary``) are validated against the worker completion
    contract (#2244): an invalid payload is a typed ``contract_violation``
    failure carrying the schema error path, and a validated refusal lands
    the task in the terminal REFUSED state instead of DONE. Legacy prose
    summaries are accepted unchanged.

    If ``result_summary`` is empty the task is auto-transitioned to
    ``FAILED`` with ``reason='completion missing summary'`` and
    a 422 is returned with the failed task payload so the client knows the
    slot was released.
    """
    with start_span("task.complete", {"task.id": task_id}):
        store = _get_store(request)
        sse_bus = _get_sse_bus(request)
        refusal: WorkerRefusal | None = None
        result_summary = body.result_summary
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError
            _require_task_access(task, request)
            # Auto-claim if task reverted to "open" (e.g. after orchestrator
            # restart reconciliation).  Prevents agents from looping on 409.
            if task.status.value == "open":
                logger.info(
                    "task.complete auto-claim: task_id=%s reverted to open, re-claiming before complete",
                    for_log(task_id),
                )
                await store.claim_by_id(task_id, agent_role=_caller_agent_role(request))
            structured = _parse_terminal_body(body)
            if isinstance(structured, WorkerRefusal):
                refusal = structured
                task = await store.refuse(task_id, refusal)
            else:
                if structured is not None:
                    result_summary = structured.summary
                # Remote delivery (#6538): when a worker node pushed its
                # agent branch to the shared remote, fetch it so the local
                # merge pipeline can operate on it.
                if body.agent_branch and body.agent_sha:
                    _fetch_remote_agent_branch(request, body.agent_branch, body.agent_sha)
                # Defect 33: auto-commit the worker's uncommitted work BEFORE
                # the store transitions the task to done, so the commit message
                # is visible to the janitor (which reads ``git log`` after
                # /complete lands).  Failures are swallowed - the orchestrator
                # will catch a 0-diff task on /complete's branch and trigger
                # the bounded-reopen path.  Logging contract in
                # ``_run_auto_commit_pre_complete``.
                _run_auto_commit_pre_complete(request, task)
                task = await store.complete(task_id, result_summary, completion=structured)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
        except RoleMismatchError as exc:
            # Only the auto-claim above raises this: an agent token may not
            # claim (and so finish) an open task of another role.
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except ContractViolation as exc:
            raise await _handle_contract_violation(request, task_id, exc, store, sse_bus) from None
        except EmptyCompletionError as exc:
            # empty summary is handled inside ``complete()``
            # (task is auto-failed under the lock).  Surface a structured
            # 422 so the client knows the slot was released.
            failed_task = exc.task
            detail: dict[str, Any] = {
                "error": "empty_result_summary",
                "message": str(exc),
                "task_id": task_id,
                "reason": "completion missing summary",
                "status": failed_task.status.value if failed_task is not None else "failed",
            }
            if failed_task is not None:
                sse_bus.publish(
                    "task_update",
                    json.dumps({"id": failed_task.id, "status": failed_task.status.value}),
                    tenant_id=failed_task.tenant_id,
                )
                with _task_plugin_notification():
                    get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_failed(
                        task_id=failed_task.id,
                        role=failed_task.role,
                        error="completion missing summary",
                    )
                _update_file_health(
                    request,
                    failed_task.id,
                    list(failed_task.owned_files),
                    "failure",
                )
                _record_agent_trust(request, failed_task.role, success=False)
            raise HTTPException(status_code=422, detail=detail) from None
        except IllegalTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if refusal is not None:
            return await _finalize_refusal(request, task, refusal, store, sse_bus)
        sse_bus.publish("task_update", json.dumps({"id": task.id, "status": "done"}), tenant_id=task.tenant_id)
        with _task_plugin_notification():
            get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_completed(
                task_id=task.id, role=task.role, result_summary=result_summary
            )

        # Sigstore/Ed25519 attestation for the task completion (fire-and-forget)
        _try_attest_task_completion(request, task.id, task.role, result_summary)

        # SBOM generation on task completion (fire-and-forget, opt-in via env/state)
        _try_generate_sbom(request)

        # Evict session from the real-time monitor to free memory
        _evict_realtime_session(request, task.claimed_by_session)

        # Update per-file health scores (fire-and-forget)
        _update_file_health(request, task.id, list(task.owned_files), "success")
        _record_agent_trust(request, task.role, success=True)

        return task_to_response(task)


@router.post(
    "/tasks/{task_id}/wait-for-subtasks",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def wait_for_subtasks(task_id: str, body: TaskWaitForSubtasksRequest, request: Request) -> TaskResponse:
    """Mark a parent task as waiting until its generated subtasks complete."""
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.wait_for_subtasks(task_id, body.subtask_count)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except IllegalTransitionError as exc:
        logger.warning(
            "task.wait_for_subtasks 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    sse_bus.publish(
        "task_update",
        json.dumps({"id": task.id, "status": task.status.value}),
        tenant_id=task.tenant_id,
    )
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/fail",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def fail_task(task_id: str, body: TaskFailRequest, request: Request) -> TaskResponse:
    """Mark a task as failed."""
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        # Auto-claim if task reverted to "open" (same rationale as /complete).
        if existing_task.status.value == "open":
            logger.info(
                "task.fail auto-claim: task_id=%s reverted to open, re-claiming before fail",
                for_log(task_id),
            )
            await store.claim_by_id(task_id, agent_role=_caller_agent_role(request))
        task = await store.fail(task_id, body.reason)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except RoleMismatchError as exc:
        # Raised by the auto-claim above, as in ``complete_task``.
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except IllegalTransitionError as exc:
        logger.warning(
            "task.fail 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from None
    sse_bus.publish("task_update", json.dumps({"id": task.id, "status": "failed"}), tenant_id=task.tenant_id)
    with _task_plugin_notification():
        get_plugin_manager(_get_workdir(request), record_declaration_failures=True).fire_task_failed(
            task_id=task.id, role=task.role, error=body.reason
        )

    # Update per-file health scores with failure outcome (fire-and-forget)
    _update_file_health(request, task.id, list(task.owned_files), "failure")
    _record_agent_trust(request, task.role, success=False)

    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/release",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def release_task(task_id: str, body: TaskReleaseRequest, request: Request) -> TaskResponse:
    """Release a claimed task back to the open pool without failing it.

    A cluster worker that claims a task but cannot start its agent (e.g. the
    workspace is not a usable git checkout, or the adapter spawn fails) must
    return the task to the pool so another node can pick it up, rather than
    stranding it in ``claimed`` with no live agent (#3018). Distinct from
    ``/fail`` (terminal FAILED) and ``/reopen`` (DONE -> OPEN): the task
    transitions CLAIMED/IN_PROGRESS -> OPEN and is immediately claimable again.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.release(task_id, body.reason)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except IllegalTransitionError as exc:
        logger.warning(
            "task.release 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from None
    sse_bus.publish(
        "task_update",
        json.dumps({"id": task.id, "status": task.status.value}),
        tenant_id=task.tenant_id,
    )
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/reopen",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def reopen_task(task_id: str, body: TaskReopenRequest, request: Request) -> TaskResponse:
    """Reopen a done task that failed janitor verification (same task id).

    Transitions DONE -> OPEN and increments
    ``metadata['janitor_reopen_count']``. The orchestrator enforces the
    reopen budget; this endpoint only performs the state transition.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        if body.dispatch_tier is None:
            task = await store.reopen(task_id, body.reason)
        else:
            task = await store.reopen(task_id, body.reason, dispatch_tier=body.dispatch_tier)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except IllegalTransitionError as exc:
        logger.warning(
            "task.reopen 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from None
    logger.info(
        "task.reopen: task_id=%s reopen_count=%s reason=%s",
        for_log(task_id),
        task.metadata.get("janitor_reopen_count"),
        for_log(str(body.reason)),
    )
    sse_bus.publish("task_update", json.dumps({"id": task.id, "status": "open"}), tenant_id=task.tenant_id)
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/close",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def close_task(task_id: str, request: Request) -> TaskResponse:
    """Mark a verified task as closed (terminal success state)."""
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.close(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except IllegalTransitionError as exc:
        logger.warning(
            "task.close 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from None
    sse_bus.publish("task_update", json.dumps({"id": task.id, "status": "closed"}), tenant_id=task.tenant_id)
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/cancel",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def cancel_task(
    task_id: str,
    body: TaskCancelRequest,
    request: Request,
    *,
    stop_mode: Literal["immediate", "request", "confirm"] = "immediate",
) -> TaskResponse:
    """Cancel a task and cascade to all of its descendant subtasks.

    Walks the subtask tree (``parent_task_id`` references) via
    ``TaskStore.cancel_cascade`` so that children are not left running
    after the parent is aborted.  Returns the root task.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        if stop_mode == "confirm":
            if existing_task.status.value != "stop_req":
                raise ValueError(
                    f"Task '{task_id}' cannot confirm stop from status '{existing_task.status.value}'",
                )
            confirmed_task = await store.confirm_stop(task_id, body.reason)
            sse_bus.publish(
                "task_update",
                json.dumps({"id": confirmed_task.id, "status": confirmed_task.status.value}),
                tenant_id=confirmed_task.tenant_id,
            )
            return task_to_response(confirmed_task)
        # Preserve the legacy 409 for a root task that is already terminal -
        # ``cancel_cascade`` silently skips terminal tasks, so we check here.
        cancellable = {
            "open",
            "claimed",
            "in_progress",
            "blocked",
            "waiting_for_subtasks",
            "planned",
            "suspended",
        }
        if existing_task.status.value not in cancellable:
            raise ValueError(
                f"Task '{task_id}' cannot be cancelled from status '{existing_task.status.value}'",
            )
        if stop_mode == "request":
            cancelled_tasks = await store.cancel_cascade(task_id, body.reason, cooperative=True)
        else:
            cancelled_tasks = await store.cancel_cascade(task_id, body.reason)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except ValueError as exc:
        logger.warning(
            "task.cancel 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from None

    # Publish an SSE event for every cancelled task (root + descendants) so
    # the dashboard and any waiting watchers can react immediately.
    root_task = next((t for t in cancelled_tasks if t.id == task_id), cancelled_tasks[0])
    for cancelled in cancelled_tasks:
        sse_bus.publish(
            "task_update",
            json.dumps({"id": cancelled.id, "status": cancelled.status.value}),
            tenant_id=cancelled.tenant_id,
        )
    return task_to_response(root_task)


@router.post(
    "/tasks/{task_id}/block",
    responses={404: {"description": "Task not found"}, 409: {"description": "Invalid state transition"}},
)
async def block_task(task_id: str, body: TaskBlockRequest, request: Request) -> TaskResponse:
    """Mark a task as blocked -- requires human intervention to unblock."""
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.block(task_id, body.reason)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except IllegalTransitionError as exc:
        logger.warning(
            "task.block 409: task_id=%s current_status=%s reason=%s",
            for_log(task_id),
            existing_task.status.value if existing_task is not None else "unknown",
            sanitize_log(str(exc)),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from None
    sse_bus.publish("task_update", json.dumps({"id": task.id, "status": "blocked"}), tenant_id=task.tenant_id)
    return task_to_response(task)


def _store_progress_snapshot(store: Any, task_id: str, body: Any) -> None:
    """Store structured snapshot for stall detection when snapshot fields are present."""
    if body.files_changed is body.tests_passing is None:
        return
    store.add_snapshot(
        task_id,
        files_changed=body.files_changed if body.files_changed is not None else 0,
        tests_passing=body.tests_passing if body.tests_passing is not None else -1,
        errors=body.errors if body.errors is not None else 0,
        last_file=body.last_file,
    )


def _persist_lines_if_present(request: Request, task: Any, body: Any) -> None:
    """Persist lines_changed for the cost-efficiency metric endpoint."""
    if body.lines_changed is None or body.lines_changed <= 0:
        return
    agent_id = task.claimed_by_session or ""
    if agent_id:
        _persist_lines_changed(request, agent_id, body.lines_changed)


@router.post("/tasks/{task_id}/progress", responses={404: {"description": "Task not found"}})
async def progress_task(task_id: str, body: TaskProgressRequest, request: Request) -> TaskResponse:
    """Append an intermediate progress update to a task.

    Also stores a progress snapshot for stall detection when snapshot
    fields (files_changed, tests_passing, errors) are provided.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.add_progress(task_id, body.message, body.percent)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    _store_progress_snapshot(store, task_id, body)
    _persist_lines_if_present(request, task, body)

    # Real-time behavior anomaly detection - checks file access, commands,
    # network endpoints, output size, and file-change velocity against learned
    # baselines.  Kill signals are written automatically for KILL_AGENT severity.
    _try_check_realtime_anomaly(
        request,
        task_id,
        task.claimed_by_session,
        files_changed=body.files_changed or 0,
        last_file=body.last_file,
        last_command=body.last_command,
        message=body.message or "",
    )

    sse_bus.publish(
        "task_progress",
        json.dumps({"id": task.id, "message": body.message, "percent": body.percent}),
        tenant_id=task.tenant_id,
    )
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/partial-merge",
    responses={
        404: {"description": "Task not found"},
        409: {"description": "Task not in progress or has no active session"},
    },
)
async def partial_merge_task(
    task_id: str,
    body: PartialMergeRequest,
    request: Request,
) -> PartialMergeResponse:
    """Incrementally merge specific committed files from the agent's branch into main.

    Allows a long-running agent to push a completed subset of its work (e.g.
    the first 5 of 10 test files) while still writing the rest.  Reduces
    wall-clock time by making partial results available downstream earlier.

    Only files that are already **committed** in the agent's worktree branch
    (``agent/<session_id>``) are merged.  Uncommitted files are returned in
    ``uncommitted_files`` so the caller knows to commit them in the worktree
    first.  Files that were already merged by a prior call are skipped and
    returned in ``skipped_already_merged``.

    Requires the task to be ``in_progress`` with a ``claimed_by_session`` set.
    """
    from bernstein.core.incremental_merge import incremental_merge_files

    store = _get_store(request)
    sse_bus = _get_sse_bus(request)

    task = store.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)

    if task.status != "in_progress":  # pyright: ignore[reportUnnecessaryComparison]
        raise HTTPException(
            status_code=409,
            detail=f"Task '{task_id}' is not in_progress (status={task.status})",
        )
    session_id = task.claimed_by_session or ""
    if not session_id:
        raise HTTPException(
            status_code=409,
            detail=f"Task '{task_id}' has no active session (claimed_by_session is empty)",
        )

    workdir: Path = request.app.state.workdir
    runtime_dir = _get_runtime_dir(request)

    result = incremental_merge_files(
        workdir=workdir,
        runtime_dir=runtime_dir,
        session_id=session_id,
        files=body.files,
        message=body.message,
    )

    # Publish SSE event so the dashboard can show incremental progress
    if result.success and result.merged_files:
        sse_bus.publish(
            "task_partial_merge",
            json.dumps(
                {
                    "id": task_id,
                    "session_id": session_id,
                    "merged_files": result.merged_files,
                    "commit_sha": result.commit_sha,
                }
            ),
            tenant_id=task.tenant_id,
        )

    return PartialMergeResponse(
        success=result.success,
        merged_files=result.merged_files,
        skipped_already_merged=result.skipped_already_merged,
        uncommitted_files=result.uncommitted_files,
        conflicting_files=result.conflicting_files,
        commit_sha=result.commit_sha,
        error=result.error,
    )


@router.get("/tasks/{task_id}/partial-merge", responses={404: {"description": "Task not found"}})
def get_partial_merge_state(task_id: str, request: Request) -> PartialMergeResponse:
    """Return the cumulative incremental-merge state for a task's active session.

    Useful for monitoring how much of an in-progress task's output has already
    been merged into the main branch.
    """
    from bernstein.core.incremental_merge import get_incremental_merge_state

    task = _get_store(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)

    session_id = task.claimed_by_session or ""
    if not session_id:
        return PartialMergeResponse(
            success=True,
            merged_files=[],
            skipped_already_merged=[],
            uncommitted_files=[],
            conflicting_files=[],
            commit_sha="",
            error="",
        )

    runtime_dir = _get_runtime_dir(request)
    state = get_incremental_merge_state(runtime_dir, session_id)

    return PartialMergeResponse(
        success=True,
        merged_files=state.merged_files,
        skipped_already_merged=[],
        uncommitted_files=[],
        conflicting_files=[],
        commit_sha=state.merge_commits[-1] if state.merge_commits else "",
        error="",
    )


@router.get("/tasks/{task_id}/snapshots", responses={404: {"description": "Task not found"}})
def get_task_snapshots(task_id: str, request: Request) -> list[SnapshotEntry]:
    """Return stored progress snapshots for a task (oldest-first, up to 10)."""
    store = _get_store(request)
    task = store.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)
    snapshots = store.get_snapshots(task_id)
    return [
        SnapshotEntry(
            timestamp=s.timestamp,
            files_changed=s.files_changed,
            tests_passing=s.tests_passing,
            errors=s.errors,
            last_file=s.last_file,
        )
        for s in snapshots
    ]


# Maximum number of tasks returned in a single GET /tasks response.
# Applies to both the paginated envelope and the legacy flat-list shape:
# the legacy path silently truncates to this cap and emits a deprecation
# header so callers can migrate to explicit pagination without an outage.
_LIST_TASKS_HARD_CAP = 500


@router.get("/tasks", response_model=None, responses=_TENANT_RESPONSES)
def list_tasks(
    request: Request,
    status: str | None = None,
    cell_id: str | None = None,
    tenant: str | None = None,
    claimed_by_session: str | None = None,
    parent_session_id: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> PaginatedTasksResponse | JSONResponse:
    """List tasks, optionally filtered by status, cell_id, and/or claim owner.

    When ``limit`` or ``offset`` query params are provided the response is a
    paginated envelope (``{tasks, total, limit, offset}``).  Without them,
    the legacy flat list is returned for backward compatibility, capped at
    ``_LIST_TASKS_HARD_CAP`` items and accompanied by a ``Deprecation``
    header asking callers to pass explicit pagination.

    Args:
        request: FastAPI request.
        status: If provided, only tasks with this status are returned.
        cell_id: If provided, only tasks in this cell are returned.
        tenant: Tenant scope override.
        claimed_by_session: If provided, only tasks claimed by this parent
            orchestrator session are returned.
        limit: Maximum number of tasks to return (max 500).  Triggers
            paginated response when present.
        offset: Number of tasks to skip.  Triggers paginated response
            when present.

    Returns:
        Paginated response **or** plain list of TaskResponse dicts (capped
        at ``_LIST_TASKS_HARD_CAP``).
    """
    store = _get_store(request)
    effective_tenant = _resolve_request_tenant_scope(request, tenant)
    all_tasks = store.list_tasks(
        status,
        cell_id,
        tenant_id=effective_tenant,
        claimed_by_session=claimed_by_session,
        parent_session_id=parent_session_id,
    )

    paginate = limit is not None or offset is not None
    if paginate:
        effective_limit = max(1, min(limit or 100, _LIST_TASKS_HARD_CAP))
        effective_offset = max(0, offset or 0)
        total = len(all_tasks)
        page = all_tasks[effective_offset : effective_offset + effective_limit]
        return PaginatedTasksResponse(
            tasks=[task_to_response(t) for t in page],
            total=total,
            limit=effective_limit,
            offset=effective_offset,
        )

    # Legacy: return a flat list capped at _LIST_TASKS_HARD_CAP for callers
    # that have not yet migrated to explicit pagination.  We always emit a
    # Deprecation header; when truncation occurs we also expose the true
    # total via X-Total-Count so clients can detect the cap and page.
    total = len(all_tasks)
    page = all_tasks[:_LIST_TASKS_HARD_CAP]
    body = [task_to_response(t).model_dump(mode="json") for t in page]
    headers = {
        "Deprecation": "true",
        "Link": '</tasks?limit=500&offset=0>; rel="successor-version"',
        "X-Total-Count": str(total),
    }
    if total > _LIST_TASKS_HARD_CAP:
        headers["Warning"] = (
            f'299 - "GET /tasks without limit/offset is capped at '
            f"{_LIST_TASKS_HARD_CAP}; pass limit/offset to page through "
            f'{total} tasks"'
        )
    return JSONResponse(content=body, headers=headers)


@router.get("/tasks/counts", responses=_TENANT_RESPONSES)
def task_counts(
    request: Request,
    tenant: str | None = None,
) -> TaskCountsResponse:
    """Return task counts per status without serialising task bodies.

    This is the lightweight alternative to GET /tasks for orchestrator
    tick summaries and dashboard polling.
    """
    store = _get_store(request)
    effective_tenant = _resolve_request_tenant_scope(request, tenant)
    counts = store.count_by_status(tenant_id=effective_tenant)
    # Expose every TaskStatus value so the GUI can render real numbers for
    # closed / in_progress / planned / pending_approval / waiting_for_subtasks
    # / orphaned instead of falling back to ``-``.  Missing keys default to 0
    # - back-compat for the six original buckets is preserved.
    return TaskCountsResponse(
        open=counts.get("open", 0),
        claimed=counts.get("claimed", 0),
        in_progress=counts.get("in_progress", 0),
        done=counts.get("done", 0),
        closed=counts.get("closed", 0),
        failed=counts.get("failed", 0),
        blocked=counts.get("blocked", 0),
        cancelled=counts.get("cancelled", 0),
        planned=counts.get("planned", 0),
        pending_approval=counts.get("pending_approval", 0),
        waiting_for_subtasks=counts.get("waiting_for_subtasks", 0),
        orphaned=counts.get("orphaned", 0),
        abandoned=counts.get("abandoned", 0),
        blocked_by_abandon=counts.get("blocked_by_abandon", 0),
        refused=counts.get("refused", 0),
        suspended=counts.get("suspended", 0),
        stop_req=counts.get("stop_req", 0),
        total=counts.get("total", 0),
    )


@router.get("/tasks/archive", responses=_TENANT_RESPONSES)
def get_archive(request: Request, limit: int = 50, tenant: str | None = None) -> list[ArchiveRecord]:
    """Return the last N archived (done/failed) task records."""
    return _get_store(request).read_archive(limit=limit, tenant_id=_resolve_request_tenant_scope(request, tenant))


@router.get("/tasks/graph", responses=_TENANT_RESPONSES)
def get_task_graph(request: Request) -> JSONResponse:
    """Return the task dependency graph as JSON (nodes + edges + critical path).

    Builds a DAG from all current tasks and returns:
    - ``nodes``: list of {id, role, status, estimated_minutes, title}
    - ``edges``: list of {from, to, type, semantic_type}
    - ``critical_path``: ordered list of task IDs on the longest chain
    - ``critical_path_minutes``: total estimated minutes on the critical path
    - ``parallel_width``: max tasks that can run concurrently
    - ``bottlenecks``: task IDs that block the most downstream work
    """
    from bernstein.core.knowledge.task_graph import TaskGraph

    tasks = _get_store(request).list_tasks(tenant_id=_resolve_request_tenant_scope(request))
    data = TaskGraph(tasks).to_dict()
    # Enrich nodes with title for CLI rendering
    task_map = {t.id: t for t in tasks}
    for node in data["nodes"]:
        node["title"] = task_map[node["id"]].title if node["id"] in task_map else ""
    return JSONResponse(content=data)


@router.get("/tasks/{task_id}", responses={404: {"description": "Task not found"}})
def get_task(task_id: str, request: Request) -> TaskResponse:
    """Get a single task by ID."""
    task = _get_store(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)
    return task_to_response(task)


@router.get(
    "/tasks/{task_id}/graph-neighbors",
    responses={404: {"description": "Task not found"}},
)
def get_task_graph_neighbors(task_id: str, request: Request) -> dict[str, Any]:
    """Return immediate dependency neighbours for a single task.

    Powers the dashboard Deps tab: upstream tasks the requested one waits
    on (its ``depends_on`` list) and downstream tasks that declare it as a
    dependency.  Depth is intentionally fixed at 1 - the panel renders two
    flat lists, not a transitive graph.
    """
    store = _get_store(request)
    task = store.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)

    # Neighbours are materialised from the caller's scope, not from the whole
    # store: an edge that crosses a tenant boundary would otherwise surface
    # the other side's title, status and role through this panel.
    all_tasks = store.list_tasks(tenant_id=_resolve_request_tenant_scope(request))
    by_id = {t.id: t for t in all_tasks}

    def _neighbor(other: Task) -> dict[str, Any]:
        return {
            "id": other.id,
            "title": other.title,
            "status": other.status.value if hasattr(other.status, "value") else str(other.status),
            "role": other.role,
        }

    upstream: list[dict[str, Any]] = []
    seen_up: set[str] = set()
    for dep_id in task.depends_on:
        if dep_id in seen_up:
            continue
        seen_up.add(dep_id)
        dep = by_id.get(dep_id)
        if dep is None:
            # Missing dep - surface the ID so the operator can see the gap
            # without a hard 404.
            upstream.append({"id": dep_id, "title": None, "status": "missing", "role": None})
        else:
            upstream.append(_neighbor(dep))

    downstream: list[dict[str, Any]] = []
    seen_down: set[str] = set()
    for other in all_tasks:
        if other.id == task.id or other.id in seen_down:
            continue
        if task.id in other.depends_on:
            seen_down.add(other.id)
            downstream.append(_neighbor(other))

    return {
        "task_id": task.id,
        "depth": 1,
        "upstream": upstream,
        "downstream": downstream,
    }


@router.get(
    "/tasks/{task_id}/gates",
    responses={404: {"description": "Task or gate report not found"}, 500: {"description": "Gate report unreadable"}},
)
def get_task_gates(task_id: str, request: Request) -> JSONResponse:
    """Return the persisted quality-gate report for a task."""
    task = _get_store(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    _require_task_access(task, request)

    report_path = _get_gate_report_path(request, task_id)
    if not report_path.exists():
        raise HTTPException(status_code=404, detail=f"Gate report for task '{task_id}' not found")
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"Gate report for task '{task_id}' is unreadable") from exc

    # Annotate the response with a `generated_at` ISO-8601 UTC timestamp derived
    # from the report file mtime. The on-disk GateReport dataclass does not carry
    # its own timestamp, so the UI needs the file mtime to render "last run" /
    # relative-time strings. We only inject the field when missing to preserve
    # any future server-side overrides. Also surface the current task lifecycle
    # status so the client can stop polling for terminal tasks.
    if isinstance(payload, dict) and "generated_at" not in payload:
        with suppress(OSError):
            mtime = report_path.stat().st_mtime
            payload["generated_at"] = datetime.fromtimestamp(mtime, tz=UTC).isoformat().replace("+00:00", "Z")
    if isinstance(payload, dict) and "task_status" not in payload:
        payload["task_status"] = task.status.value
    return JSONResponse(content=payload)


@router.patch("/tasks/{task_id}", responses={404: {"description": "Task not found"}})
async def patch_task(task_id: str, body: TaskPatchRequest, request: Request) -> TaskResponse:
    """Update mutable task fields (role, priority, model) - manager corrections.

    Used by the operator, the orchestrator or the dashboard to correct
    mis-assigned tasks, adjust priority, or change model without
    interrupting the orchestrator.

    An agent token may not move a task between roles: a ``role`` in the
    body must equal the token's role *and* the task's current role, so a
    worker cannot re-label a task into its own role and then claim it.
    Role reassignment stays with operator credentials. Task-scoped agents
    cannot set ``cli`` or the ladder-position fields; those changes require
    operator credentials or an unscoped run-root identity.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        agent_role = _caller_agent_role(request)
        if (
            agent_role is not None
            and body.role is not None
            and (body.role != agent_role or existing_task.role != agent_role)
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"role mismatch: token is issued for role '{agent_role}'; agent tokens cannot reassign task roles"
                ),
            )
        ladder_fields = body.model_fields_set & {"cli", "escalation_ladder_step", "escalation_ladder_attempts"}
        if ladder_fields and agent_task_scope(request) is not None:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"task-scoped agent tokens cannot update {', '.join(sorted(ladder_fields))}; "
                    "escalation ladder changes require operator or run-root credentials"
                ),
            )
        task = await store.update(
            task_id,
            role=body.role,
            priority=body.priority,
            model=body.model,
            cli=body.cli,
            meta_messages=body.meta_messages,
            escalation_ladder_step=body.escalation_ladder_step,
            escalation_ladder_attempts=body.escalation_ladder_attempts,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    sse_bus.publish(
        "task_update",
        json.dumps({"id": task.id, "status": task.status.value}),
        tenant_id=task.tenant_id,
    )
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/prioritize",
    responses={404: {"description": "Task not found"}},
)
async def prioritize_task(task_id: str, request: Request) -> TaskResponse:
    """Bump a task to priority 0 so the orchestrator picks it up next."""
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.prioritize(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    sse_bus.publish(
        "task_update",
        json.dumps({"id": task.id, "status": task.status.value}),
        tenant_id=task.tenant_id,
    )
    return task_to_response(task)


@router.post(
    "/tasks/{task_id}/force-claim",
    responses={404: {"description": "Task not found"}, 409: {"description": "Cannot force-claim terminal task"}},
)
async def force_claim_task(task_id: str, request: Request) -> TaskResponse:
    """Force a task back to open with priority 0 for immediate pickup.

    Resets claimed/in_progress tasks back to open so the orchestrator's
    next tick will spawn a fresh agent for them.  Terminal tasks
    (done/failed/cancelled) are rejected with 409.
    """
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    try:
        existing_task = store.get_task(task_id)
        if existing_task is None:
            raise KeyError
        _require_task_access(existing_task, request)
        task = await store.force_claim(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    sse_bus.publish("task_update", json.dumps({"id": task.id, "status": "open"}), tenant_id=task.tenant_id)
    return task_to_response(task)


# ---------------------------------------------------------------------------
# Agent heartbeats and session management
# ---------------------------------------------------------------------------


@router.post("/agents/{agent_id}/heartbeat")
def agent_heartbeat(agent_id: str, body: HeartbeatRequest, request: Request) -> HeartbeatResponse:
    """Register an agent heartbeat."""
    from bernstein.core.security.tenant_gate import session_accessible_in_tenant

    effective_tenant = _resolve_request_tenant_scope(request)
    agent_identity = getattr(getattr(request, "state", None), "agent_identity", None)
    if agent_identity is not None and agent_id not in {
        getattr(agent_identity, "id", None),
        getattr(agent_identity, "session_id", None),
    }:
        raise HTTPException(status_code=404, detail=f"Session '{agent_id}' not found")
    if not session_accessible_in_tenant(
        request.scope.get("app") or getattr(request, "app", None),
        agent_id,
        effective_tenant,
        request=request,
    ):
        raise HTTPException(status_code=404, detail=f"Session '{agent_id}' not found")
    store = _get_store(request)
    sse_bus = _get_sse_bus(request)
    ts = store.heartbeat(agent_id, body.role, body.status, tenant_id=effective_tenant)
    sse_bus.publish(
        "agent_update",
        json.dumps({"agent_id": agent_id, "status": body.status}),
        tenant_id=effective_tenant,
    )
    return HeartbeatResponse(agent_id=agent_id, acknowledged=True, server_ts=ts)


# ---------------------------------------------------------------------------
# Bulletin board
# ---------------------------------------------------------------------------


@router.post("/bulletin", status_code=201)
def post_bulletin(body: BulletinPostRequest, request: Request, response: Response) -> BulletinMessageResponse:
    """Append a message to the bulletin board.

    Returns 201 when the message is stored and any registered signal action
    ran. When a signal action hook fails (for example a ``blocker`` whose
    clearance gate did not materialize), the message is still on the
    append-only board and queued in the board's retry outbox, but the action is
    not complete: the response is 202 rather than 201 so the caller can tell
    "stored and acted on" from "stored, action pending retry" (#2648).
    """
    bulletin = _get_bulletin(request)
    tenant_id = _resolve_request_tenant_scope(request)
    msg = BulletinMessage(
        agent_id=body.agent_id,
        type=body.type,
        content=body.content,
        cell_id=body.cell_id,
    )
    try:
        stored = bulletin.post(msg)
    except SignalActionFailure as exc:
        logger.warning(
            "bulletin signal action pending retry for %s from %s",
            for_log(str(body.type)),
            for_log(body.agent_id),
        )
        stored = exc.message
        response.status_code = 202

    # Broadcast to SSE bus
    _get_sse_bus(request).publish(
        "bulletin",
        json.dumps(
            {
                "agent_id": stored.agent_id,
                "type": stored.type,
                "content": stored.content,
                "timestamp": stored.timestamp,
                "cell_id": stored.cell_id,
            }
        ),
        tenant_id=tenant_id,
    )

    return BulletinMessageResponse(
        agent_id=stored.agent_id,
        type=stored.type,
        content=stored.content,
        timestamp=stored.timestamp,
        cell_id=stored.cell_id,
    )


@router.get("/bulletin")
def get_bulletin(request: Request, since: float = 0.0) -> list[BulletinMessageResponse]:
    """Get bulletin messages since a given timestamp."""
    messages = _get_bulletin(request).read_since(since)
    return [
        BulletinMessageResponse(
            agent_id=m.agent_id,
            type=m.type,
            content=m.content,
            timestamp=m.timestamp,
            cell_id=m.cell_id,
        )
        for m in messages
    ]


# ---------------------------------------------------------------------------
# Direct channel (agent-to-agent queries)
# ---------------------------------------------------------------------------


@router.post("/channel/query", status_code=201)
def post_channel_query(body: ChannelQueryRequest, request: Request) -> ChannelQueryResponse:
    """Post a coordination query targeted at an agent or role."""
    tenant_id = _resolve_request_tenant_scope(request)
    q = _get_direct_channel(request).post_query(
        sender_agent=body.sender_agent,
        topic=body.topic,
        content=body.content,
        target_agent=body.target_agent,
        target_role=body.target_role,
        ttl_seconds=body.ttl_seconds,
        tenant_id=tenant_id,
    )
    return ChannelQueryResponse(
        id=q.id,
        sender_agent=q.sender_agent,
        topic=q.topic,
        content=q.content,
        target_agent=q.target_agent,
        target_role=q.target_role,
        timestamp=q.timestamp,
        expires_at=q.expires_at,
        resolved=q.resolved,
    )


@router.post(
    "/channel/{query_id}/respond",
    status_code=201,
    responses={404: {"description": "Query not found"}},
)
def post_channel_response(query_id: str, body: ChannelResponseRequest, request: Request) -> ChannelResponseResponse:
    """Respond to a channel query."""
    tenant_id = _resolve_request_tenant_scope(request)
    r = _get_direct_channel(request).post_response(
        query_id=query_id,
        responder_agent=body.responder_agent,
        content=body.content,
        tenant_id=tenant_id,
    )
    if r is None:
        raise HTTPException(status_code=404, detail=f"Query '{query_id}' not found")
    return ChannelResponseResponse(
        id=r.id,
        query_id=r.query_id,
        responder_agent=r.responder_agent,
        content=r.content,
        timestamp=r.timestamp,
    )


@router.get("/channel/queries")
def get_channel_queries(
    request: Request, agent_id: str | None = None, role: str | None = None
) -> list[ChannelQueryResponse]:
    """Get pending queries, optionally filtered by agent_id or role."""
    tenant_id = _resolve_request_tenant_scope(request)
    queries = _get_direct_channel(request).get_pending_queries(agent_id=agent_id, role=role, tenant_id=tenant_id)
    return [
        ChannelQueryResponse(
            id=q.id,
            sender_agent=q.sender_agent,
            topic=q.topic,
            content=q.content,
            target_agent=q.target_agent,
            target_role=q.target_role,
            timestamp=q.timestamp,
            expires_at=q.expires_at,
            resolved=q.resolved,
        )
        for q in queries
    ]


@router.get(
    "/channel/{query_id}/responses",
)
def get_channel_responses(query_id: str, request: Request) -> list[ChannelResponseResponse]:
    """Get all responses for a channel query."""
    tenant_id = _resolve_request_tenant_scope(request)
    responses = _get_direct_channel(request).get_responses(query_id, tenant_id=tenant_id)
    return [
        ChannelResponseResponse(
            id=r.id,
            query_id=r.query_id,
            responder_agent=r.responder_agent,
            content=r.content,
            timestamp=r.timestamp,
        )
        for r in responses
    ]


class AdministrativeRunCreate(BaseModel):
    """Create a manual container without planning or spawning agents."""

    goal: str = Field(min_length=1, max_length=8192)


@router.post("/administrative-runs", status_code=201, response_model=AdministrativeRunStatus)
def create_administrative_run(body: AdministrativeRunCreate, request: Request) -> dict[str, Any]:
    if agent_task_scope(request) is not None:
        raise HTTPException(status_code=403, detail="Task-scoped tokens cannot create run containers")
    return request.app.state.administrative_runs.create(body.goal, _resolve_request_tenant_scope(request))


@router.get("/administrative-runs/{run_id}", response_model=AdministrativeRunStatus)
def administrative_run_status(run_id: str, request: Request) -> dict[str, Any]:
    try:
        result = request.app.state.administrative_runs.status(run_id, _resolve_request_tenant_scope(request))
        enforce_agent_task_scope_for_ids(request, [task["id"] for task in result["tasks"]])
        return result
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
