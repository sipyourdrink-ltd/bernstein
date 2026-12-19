"""CRUD operations and the TaskStore class - core task mutations.

All task mutations go through this class so the JSONL log stays consistent.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import json
import logging
import os
import shutil
import stat
import tempfile
import time
import uuid
from collections import deque
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NotRequired, Protocol, TypedDict, cast

from fastapi import HTTPException

from bernstein.core.defaults import TASK as _TASK_DEFAULTS
from bernstein.core.hook_events import HookEvent
from bernstein.core.log_safe import for_log
from bernstein.core.persistence.anchored_write import anchored_append
from bernstein.core.persistence.atomic_write import promote_atomic
from bernstein.core.persistence.durable_write import fsynced_write
from bernstein.core.persistence.runtime_state import rotate_log_file
from bernstein.core.persistence.store import role_mismatch_error
from bernstein.core.security.sanitize import sanitize_log
from bernstein.core.tasks.artifacts import ArtifactSpec
from bernstein.core.tasks.claim_admission import (
    ClaimAction,
    ClaimAdmissionController,
    ClaimAdmissionStatus,
    ClaimControlError,
)
from bernstein.core.tasks.errors import TaskDomainError
from bernstein.core.tasks.lifecycle import (
    UNSUCCESSFUL_TERMINAL_STATUSES,
    IllegalTransitionError,
    _validate_task_transition,
    check_claim_fence,
    transition_agent,
    transition_task,
)
from bernstein.core.tasks.models import (
    AgentSession,
    ApprovalSpec,
    CompletionSignal,
    DispatchTier,
    ProgressSnapshot,
    RiskAssessment,
    RollbackPlan,
    Task,
    TaskStatus,
    TaskStoreUnavailable,
    TaskType,
    UpgradeProposalDetails,
)
from bernstein.core.tasks.unreachable import (
    blocking_dependency,
    satisfied_dependency_ids,
    unreachable_tasks,
)
from bernstein.core.tenanting import ensure_tenant_layout, normalize_tenant_id, try_normalize_tenant_id

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from typing import IO

    from bernstein.core.admission.models import PoolSpec
    from bernstein.core.security.audit_chain import AuditChainStore
    from bernstein.core.tasks.contracts import ContractViolation, WorkerCompletion, WorkerRefusal

logger = logging.getLogger(__name__)

#: Statuses a worker can be sitting in while it still owns the task (#3037).
#: A task moving out of one of these is either going back to the pool or
#: terminating without delivering, so the transition has to be paired with a
#: ``task.release_receipt`` unless it is a delivery (``DONE`` / ``CLOSED``, see
#: :data:`CLAIM_DELIVERED_STATUSES`). ``OPEN`` and ``PLANNED`` are excluded
#: because nothing owns those. This set is not the test for "was a claim
#: actually held" -- that is claim evidence on the task itself, see
#: :meth:`TaskStore._claim_snapshot` -- it is the set the release guard in
#: ``tests/unit/test_task_release_receipt.py`` reads to decide which
#: transitions need a receipt.
CLAIM_HELD_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.CLAIMED,
        TaskStatus.IN_PROGRESS,
        TaskStatus.WAITING_FOR_SUBTASKS,
        TaskStatus.BLOCKED,
        TaskStatus.ORPHANED,
        TaskStatus.STOP_REQ,
        # Cooperative mailbox waits retain the worker, process, sandbox and
        # claim; SUSPENDED is not a surrender in this path.
        TaskStatus.SUSPENDED,
    }
)

#: Statuses a task reaches by delivering its result (#3037). Reaching one of
#: these is not a surrender: the worker finished the job it claimed, and the
#: claim only ends when the task later goes back to the pool (``reopen``, which
#: does mint a receipt) or stays terminal. Release receipts are deliberately
#: not minted here, so a fold of the chain reports a delivered task under the
#: worker that delivered it rather than as unowned. See
#: :func:`bernstein.core.security.audit_chain.reconstruct_claim_holders`.
CLAIM_DELIVERED_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.DONE,
        TaskStatus.CLOSED,
    }
)


class ClaimSnapshot(NamedTuple):
    """Claim state read off a task before a transition that may end it (#3037).

    Attributes:
        status: Status the task was in.
        holder: Claim owner, matching the claim receipt's ``claimed_by``.
        held: Whether the task carried evidence of an actual claim. Status
            membership is deliberately not part of this: a task can reach
            ``WAITING_FOR_SUBTASKS`` or ``BLOCKED`` without ever having been
            claimed, and minting a surrender for a claim that never existed
            writes a false record onto a signed chain.
    """

    status: TaskStatus
    holder: str
    held: bool


# ---------------------------------------------------------------------------
# TypedDicts for file-based state records
# ---------------------------------------------------------------------------


class TaskRecord(TypedDict):
    """JSONL record format for persisted tasks."""

    id: str
    title: str
    description: str
    role: str
    priority: int
    dispatch_tier: NotRequired[str]
    model: NotRequired[str | None]
    effort: NotRequired[str | None]
    cli: NotRequired[str | None]
    requires: NotRequired[list[str]]
    scope: str
    complexity: str
    estimated_minutes: int | None
    status: str
    task_type: str
    upgrade_details: dict[str, Any] | None
    depends_on: list[str]
    parent_task_id: str | None
    depends_on_repo: str | None
    owned_files: list[str]
    assigned_agent: str | None
    result_summary: str | None
    tenant_id: str
    cell_id: str | None
    repo: str | None
    batch_eligible: bool
    eu_ai_act_risk: str
    approval_required: bool
    approval_spec: NotRequired[dict[str, Any] | None]
    risk_level: str
    slack_context: dict[str, Any] | None
    version: int
    claimed_at: float | None
    completed_at: float | None
    closed_at: float | None
    claimed_by_session: str | None
    # Part of the persisted record, not just in-memory state: a reloaded task
    # that came back without its token would disarm the terminal-report fence
    # for every task the server reloads.
    claim_token: str | None
    parent_session_id: str | None
    subtask_wait_started_at: float | None
    # Server-only fields on the initial child record. These are not user metadata.
    split_key_digest: NotRequired[str]
    split_request_digest: NotRequired[str]
    parent_context: str | None
    # typed retry bookkeeping (optional for backward compat).
    retry_count: NotRequired[int]
    max_retries: NotRequired[int]
    retry_delay_s: NotRequired[float]
    terminal_reason: NotRequired[str | None]
    max_output_tokens: NotRequired[int | None]
    meta_messages: NotRequired[list[str]]
    metadata: NotRequired[dict[str, Any]]
    # Explicit compute_max_turns() override (see claude_max_turns.py). Optional
    # for backward compat with records written before this field existed.
    max_turns: NotRequired[int | None]


class ArchiveRecord(TypedDict):
    """Archive JSONL entry written when a task reaches a terminal state."""

    task_id: str
    title: str
    role: str
    tenant_id: str
    status: str
    created_at: float
    completed_at: float
    duration_seconds: float
    result_summary: str | None
    cost_usd: float | None
    assigned_agent: str | None
    owned_files: list[str]
    claimed_by_session: str | None


class ProgressEntry(TypedDict):
    """Single entry in a task's progress_log."""

    timestamp: float
    message: str
    percent: int


class SnapshotEntry(TypedDict):
    """A single machine-readable progress snapshot for stall detection."""

    timestamp: float
    files_changed: int
    tests_passing: int
    errors: int
    last_file: str


class _CompletionSignalRequest(Protocol):
    @property
    def type(self) -> str: ...

    @property
    def value(self) -> str: ...


class TaskCreateRequest(Protocol):
    """Protocol for validated task-create request objects."""

    title: str
    description: str
    role: str
    priority: int
    dispatch_tier: DispatchTier
    scope: str
    complexity: str
    estimated_minutes: int | None

    @property
    def depends_on(self) -> Sequence[str]: ...

    parent_task_id: str | None
    depends_on_repo: str | None

    @property
    def owned_files(self) -> Sequence[str]: ...

    tenant_id: str
    cell_id: str | None
    repo: str | None
    task_type: str

    @property
    def upgrade_details(self) -> Mapping[str, Any] | None: ...

    model: str | None
    effort: str | None
    cli: str | None

    @property
    def requires(self) -> Sequence[str]: ...

    batch_eligible: bool
    approval_required: bool
    eu_ai_act_risk: str
    risk_level: str

    @property
    def completion_signals(self) -> Sequence[_CompletionSignalRequest]: ...

    @property
    def slack_context(self) -> Mapping[str, Any] | None: ...

    parent_session_id: str | None
    parent_context: str | None

    # Retry bookkeeping: typed retry fields are the single source
    # of truth.  When orchestrator clones a task for retry, it passes
    # ``retry_count=previous+1`` in the request.  These fields are optional on
    # the wire (``None`` / missing => fall back to the Task dataclass default).
    retry_count: int | None
    max_retries: int | None
    retry_delay_s: float | None
    terminal_reason: str | None
    max_output_tokens: int | None
    max_turns: int | None

    @property
    def meta_messages(self) -> Sequence[str] | None: ...

    # Issue #3110: the declared artifact contract, as the validated
    # ``ArtifactSpec.to_dict()`` payload. ``None`` = default code_diff.
    @property
    def artifact_spec(self) -> Mapping[str, Any] | None: ...


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_upgrade_dict(raw: Mapping[str, Any] | None) -> UpgradeProposalDetails | None:
    if not raw:
        return None
    risk = RiskAssessment(**raw.get("risk_assessment", {}))
    rollback = RollbackPlan(**raw.get("rollback_plan", {}))
    return UpgradeProposalDetails(
        current_state=raw.get("current_state", ""),
        proposed_change=raw.get("proposed_change", ""),
        benefits=raw.get("benefits", []),
        risk_assessment=risk,
        rollback_plan=rollback,
        cost_estimate_usd=raw.get("cost_estimate_usd", 0.0),
        performance_impact=raw.get("performance_impact", ""),
    )


def _artifact_spec_from_request(raw: Mapping[str, Any] | None) -> ArtifactSpec:
    """Parse a request's declared artifact contract into an :class:`ArtifactSpec`.

    Defense in depth for issue #3110: the ``TaskCreate`` schema already
    validates the block at the API boundary, but the store is also driven by
    other :class:`TaskCreateRequest` implementers. Re-running the one shared
    strict parser here means a malformed declaration can never reach a stored
    task, whatever the caller. Raises
    :class:`bernstein.core.tasks.artifacts.ArtifactSpecError` (a
    ``ValueError``) naming the offending field.
    """
    if not raw:
        return ArtifactSpec()
    from bernstein.core.tasks.artifacts import parse_artifact_spec

    return parse_artifact_spec(dict(raw))


#: Mirrors :attr:`bernstein.core.tasks.models.CompletionSignal.type`. Request-layer
#: schemas (e.g. ``CompletionSignalSchema``) already validate incoming signal types
#: against a Literal, but the ``TaskCreateRequest`` protocol widens ``type`` to
#: ``str`` so any implementer can satisfy it - this re-narrows before constructing
#: the dataclass instead of widening the dataclass's own Literal.
type CompletionSignalType = Literal[
    "path_exists",
    "glob_exists",
    "test_passes",
    "file_contains",
    "llm_review",
    "llm_judge",
    "schema_valid",
    "criteria_match",
    "hash_stable",
    "figures_grounded",
    "absence_verified",
]

_COMPLETION_SIGNAL_TYPES: tuple[CompletionSignalType, ...] = (
    "path_exists",
    "glob_exists",
    "test_passes",
    "file_contains",
    "llm_review",
    "llm_judge",
    "schema_valid",
    "criteria_match",
    "hash_stable",
    "figures_grounded",
    "absence_verified",
)


def _narrow_signal_type(raw: str) -> CompletionSignalType:
    """Validate and narrow a completion-signal type string.

    Raises ValueError outside the closed set instead of widening
    ``CompletionSignal.type``'s Literal to accept bare ``str``.
    """
    if raw not in _COMPLETION_SIGNAL_TYPES:
        raise ValueError(f"Unsupported completion signal type: {raw!r}")
    return raw


#: Mirrors the ``Task.estimated_minutes`` dataclass default. ``TaskCreateRequest``
#: declares the field ``int | None`` (client may omit it), while ``Task`` itself
#: requires a concrete ``int`` - route handlers normalise ``None`` before it
#: reaches the store in the normal HTTP path (see ``task_crud.py``), so this is
#: a same-default fallback for the type checker, not a behaviour change.
_DEFAULT_ESTIMATED_MINUTES = 30


async def _retry_io(fn: Any, *args: Any) -> Any:
    """Retry a sync file I/O function with exponential backoff.

    Retries on transient OSError (e.g. EAGAIN, NFS stale handle).
    Raises TaskStoreUnavailable after exhausting retries.
    Raises OSError immediately for non-transient errors (ENOSPC, EROFS).
    """
    import errno

    max_retries = _TASK_DEFAULTS.max_io_retries
    # ELOOP/ENOTDIR come from an anchored write refusing a component that is a
    # symlink or not a directory. That is a statement about the layout, not a
    # condition that clears on its own, so retrying only delays the same
    # failure and reports it as a store outage rather than as what it is.
    non_transient = {errno.ENOSPC, errno.EROFS, errno.EACCES, errno.EPERM, errno.ELOOP, errno.ENOTDIR}
    last_exc: OSError | None = None
    for attempt in range(max_retries):
        try:
            return await asyncio.to_thread(fn, *args)
        except OSError as exc:
            if exc.errno in non_transient:
                raise
            last_exc = exc
            if attempt < max_retries - 1:
                await asyncio.sleep(0.1 * (2**attempt))
                logger.warning(
                    "Transient I/O error (attempt %d/%d): %s",
                    attempt + 1,
                    max_retries,
                    exc,
                )
    raise TaskStoreUnavailable(f"File I/O failed after {max_retries} retries: {last_exc}") from last_exc


# ---------------------------------------------------------------------------
# TaskStore
# ---------------------------------------------------------------------------

DEFAULT_ARCHIVE_PATH = Path(".sdd/archive/tasks.jsonl")

# Grace period: completed tasks remain visible in status for 30 seconds
# before any cleanup pass may evict them from the active task set.
PANEL_GRACE_MS: int = 30_000

# reason used when auto-failing a task due to empty result_summary.
_EMPTY_COMPLETION_REASON = "completion missing summary"
_ZERO_YIELD_PLANNING_REASON = "Planning task produced no child tasks"

# rotate the per-task progress JSONL file once it exceeds 5 MiB.
# Old rollovers become ``{task_id}.jsonl.1``; replay also reads them so no
# history is silently dropped between restarts.
_PROGRESS_ROTATE_BYTES: int = 5 * 1024 * 1024


class EmptyCompletionError(TaskDomainError):
    """Raised when ``complete()`` is called with an empty ``result_summary``.

    Before raising, ``complete()`` auto-transitions the task to ``FAILED``
    with ``reason=_EMPTY_COMPLETION_REASON`` so the slot is freed and the
    watchdog does not need to flip the task later.  The HTTP layer maps
    this to a 422 response so the client knows the task was marked failed.
    """

    def __init__(self, task_id: str, task: Task | None = None) -> None:
        self.task_id = task_id
        self.task = task
        super().__init__(
            f"Cannot complete task {task_id!r}: result_summary must be non-empty "
            f"(provide diff or log reference). Task auto-failed with "
            f"reason={_EMPTY_COMPLETION_REASON!r}."
        )


class AttachmentPreview(NamedTuple):
    """Derived tasks and manifest digest returned by read-only attachment preview."""

    tasks: tuple[Task, ...]
    manifest_sha256: str


class TaskStore:
    """Thread-safe in-memory task store with JSONL persistence.

    All mutations go through this class so the JSONL log stays consistent.

    Concurrency model:
        Mutations are coordinated by an in-process ``asyncio.Lock`` and the
        JSONL append path does NOT take an OS-level file lock (no
        ``fcntl.flock``). The store is therefore **single-process only** -
        running the server under ``uvicorn --workers N`` (or with
        ``WEB_CONCURRENCY>1``) interleaves appends, produces torn lines
        that ``replay_jsonl`` silently drops, and lets multiple workers
        claim the same top-priority task.

        The server enforces this via
        :func:`bernstein.core.server.server_app.preflight_multi_worker_guard`,
        which refuses to boot with ``workers>1``. Long-term multi-worker
        coordination (``fcntl.flock`` / SQLite WAL / Redis) is tracked as a
        separate ticket.
    """

    def __init__(
        self,
        jsonl_path: Path,
        archive_path: Path = DEFAULT_ARCHIVE_PATH,
        metrics_jsonl_path: Path | None = None,
        *,
        claim_control_path: Path | None = None,
        claim_controller_id: str | None = None,
    ) -> None:
        if (claim_control_path is None) != (claim_controller_id is None):
            raise ValueError("Claim control path and controller id must be configured together")
        self._claim_controller = (
            ClaimAdmissionController(claim_control_path, claim_controller_id, jsonl_path)
            if claim_control_path is not None and claim_controller_id is not None
            else None
        )
        self._task_listeners: list[Callable[[Task], None]] = []
        self._task_created_listeners: list[Callable[[Task], None]] = []
        self._tasks: dict[str, Task] = {}
        self._agents: dict[str, AgentSession] = {}
        # Secondary indices for O(1) status/role lookups
        self._by_status: dict[TaskStatus, dict[str, Task]] = {s: {} for s in TaskStatus}
        self._by_role_status: dict[tuple[str, TaskStatus], list[str]] = {}
        # parent_task_id -> set of child task ids. Maintained alongside
        # ``_by_status`` and ``_by_role_status`` inside ``self._lock`` so route
        # callers can count subtasks without walking the full task list.
        self._by_parent: dict[str, set[str]] = {}
        # (tenant, key digest) -> (validated request digest, child id)
        self._subtask_requests: dict[tuple[str, str], tuple[str, str]] = {}
        # session_id -> set of task_ids (claimed_by_session / assigned_agent)
        # and synthetic session id -> set of task_ids for O(1) tenant-gate lookups.
        self._by_session: dict[str, set[str]] = {}
        self._by_synthetic_session: dict[str, set[str]] = {}
        # Min-heaps keyed by (role, status) - entries are (priority, task_id)
        # Uses lazy deletion: stale entries are discarded in claim_next()
        self._priority_queues: dict[tuple[str, TaskStatus], list[tuple[int, str]]] = {}
        self._jsonl_path: Path = jsonl_path
        self._archive_path: Path = archive_path
        self._metrics_jsonl_path: Path = (
            metrics_jsonl_path
            if metrics_jsonl_path is not None
            else jsonl_path.parent.parent / "metrics" / "tasks.jsonl"
        )
        self._sdd_dir: Path = jsonl_path.parent.parent if jsonl_path.parent.name == "runtime" else jsonl_path.parent
        self._lock: asyncio.Lock = asyncio.Lock()
        self._write_buffer: list[str] = []
        self._dirty: bool = False
        self._start_ts: float = time.time()
        self._cost_cache: dict[str, float] = {}
        self._cost_cache_mtime: float = 0.0
        self._cost_cache_offset: int = 0
        # In-memory progress snapshots for stall detection (last 10 per task)
        self._progress_snapshots: dict[str, deque[ProgressSnapshot]] = {}
        # directory for per-task progress JSONL files. Each
        # ``add_progress``/``add_snapshot`` call appends (and fsyncs) a line
        # here so that progress history survives a server crash.  Rebuilt on
        # startup by ``replay_progress()``.
        self._progress_dir: Path = jsonl_path.parent / "progress"
        # Audit chain the claim ledger is written to (#3037). Attached by
        # ``create_app`` on every server, so a plain ``bernstein serve`` node
        # mints release receipts without the orchestrator's ``BERNSTEIN_AUDIT``
        # wiring. ``None`` in bare store usage (CLI, tests), where the receipt
        # is skipped rather than the transition refused.
        self._audit_chain: AuditChainStore | None = None
        self.administrative_runs: Any = None

    def read_store_identity(self) -> str:
        """Read a pre-initialized identity; never create or repair one."""
        from bernstein.core.server.server_models import TaskStoreIdentity

        try:
            raw = Path(str(self._jsonl_path) + ".identity.json").read_bytes()
            return TaskStoreIdentity.from_json(raw).store_id
        except OSError as exc:
            raise ValueError("missing or unreadable task store identity") from exc

    async def initialize_store_identity(self) -> str:
        """Explicit, create-once initialization, independent of task records."""
        async with self._lock:
            path = Path(str(self._jsonl_path) + ".identity.json")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with fsynced_write(path, mode="x") as handle:
                    json.dump({"schema_version": "task-store-identity/v1", "store_id": uuid.uuid4().hex}, handle)
            except FileExistsError:
                pass
            return self.read_store_identity()

    async def preview_attachment(self, raw: str | bytes, pools: Mapping[str, PoolSpec]) -> AttachmentPreview:
        """Validate and copy only selected tasks under the lock, without admission."""
        from bernstein.core.admission.models import PoolSpec, Posture, canonical_name
        from bernstein.core.server.server_models import AttachmentManifest

        async with self._lock:
            manifest = AttachmentManifest.from_json(raw)
            if manifest.store_id != self.read_store_identity():
                raise ValueError("attachment store_id mismatch")
            name = manifest.limits.resources.pool
            pool = pools.get(name)
            if (
                not isinstance(pool, PoolSpec)
                or pool.name != name
                or canonical_name(pool.name) != name
                or pool.posture is not Posture.ENFORCE
                or type(pool.slots) is not int
                or pool.slots < 0
            ):
                raise ValueError("attachment requires an existing valid ENFORCE pool")
            selected: list[Task] = []
            for entry in sorted(manifest.tasks, key=lambda entry: entry.task_id):
                task = self._tasks.get(entry.task_id)
                if task is None or task.version != entry.version or task.tenant_id != manifest.tenant_id:
                    raise ValueError(f"missing, stale or cross-tenant attachment task: {entry.task_id}")
                selected.append(deepcopy(task))
            return AttachmentPreview(tuple(selected), manifest.digest())

    # -- claim ledger --------------------------------------------------------

    def attach_audit_chain(self, chain: AuditChainStore | None) -> None:
        """Route this store's claim ledger to *chain* (#3037).

        Claims mint a ``task.claim_receipt``; every transition that surrenders
        a held claim mints the matching ``task.release_receipt`` here, so the
        chain records both halves and a replay reports the real holder of a
        task instead of the last node that acquired it.

        Args:
            chain: Audit chain store to append release receipts to, or
                ``None`` to detach.
        """
        self._audit_chain = chain

    def add_task_created_listener(self, listener: Callable[[Task], None]) -> None:
        """Register a best-effort callback for newly persisted tasks (not replay)."""
        if listener not in self._task_created_listeners:
            self._task_created_listeners.append(listener)

    def remove_task_created_listener(self, listener: Callable[[Task], None]) -> None:
        """Unregister a creation callback when its owning server stops."""
        if listener in self._task_created_listeners:
            self._task_created_listeners.remove(listener)

    def _notify_task_created(self, task: Task) -> None:
        """Creation notifications must never fail a committed store mutation."""
        for listener in list(self._task_created_listeners):
            try:
                listener(task)
            except Exception:
                logger.exception("Error in task creation listener for task %s", task.id)

    def add_task_listener(self, listener: Callable[[Task], None]) -> None:
        """Register a callback invoked whenever a task's status or record is updated."""
        if listener not in self._task_listeners:
            self._task_listeners.append(listener)

    def remove_task_listener(self, listener: Callable[[Task], None]) -> None:
        """Unregister a task update callback."""
        if listener in self._task_listeners:
            self._task_listeners.remove(listener)

    def _notify_task_updated(self, task: Task) -> None:
        """Invoke registered task listeners with the updated task."""
        for listener in list(self._task_listeners):
            try:
                listener(task)
            except Exception:
                logger.exception("Error in task listener for task %s", task.id)

    @staticmethod
    def _claim_snapshot(task: Task) -> ClaimSnapshot:
        """Capture *task*'s claim state before a transition that may end it (#3037).

        Must be read before the transition: the releasing paths clear
        ``claimed_at`` / ``claimed_by_session`` and move the status, so after
        the fact there is nothing left to attribute the release to.

        ``held`` is decided on claim evidence carried by the task, not on its
        status. ``OPEN -> WAITING_FOR_SUBTASKS`` and ``... -> BLOCKED`` are
        legal without any claim, so a status test mints a surrender for a
        claim that never existed, and a fabricated surrender on a signed chain
        is worse than a missing one: a verifier folding the chain cannot tell
        it apart from a real one.

        Args:
            task: The task about to transition.

        Returns:
            The status, claim owner, and whether the task carried evidence of
            an actual claim. The owner matches the ``claimed_by`` field of the
            claim receipt, so claim and release receipts name the same
            identity.
        """
        return ClaimSnapshot(
            status=task.status,
            holder=task.claimed_by_session or task.assigned_agent or "",
            held=task.claimed_at is not None or bool(task.claimed_by_session),
        )

    def _record_release_receipt(
        self,
        task: Task,
        snapshot: ClaimSnapshot,
        *,
        release_path: str,
        reason: str,
    ) -> None:
        """Mirror a surrendered claim into the audit chain (#3037).

        The counterpart of the claim receipt the claim path mints. Called by
        every transition that surrenders a held claim, after the transition
        has been applied, so the receipt carries the post-transition task
        version.

        No-ops when no chain is attached or when the task carried no claim
        evidence (a never-claimed task being cancelled surrenders nothing).
        Best-effort: a chain append failure never rolls back the transition
        that already happened.

        Args:
            task: The task whose claim ended, already transitioned.
            snapshot: Claim state captured by :meth:`_claim_snapshot` before
                the transition.
            release_path: Which path ended the claim.
            reason: The transition's recorded reason.
        """
        chain = self._audit_chain
        if chain is None or not snapshot.held:
            return
        from bernstein.core.security.audit_chain import record_task_release_receipt

        try:
            record_task_release_receipt(
                chain=chain,
                task_id=task.id,
                role=task.role,
                released_by=snapshot.holder,
                task_version=task.version,
                release_path=release_path,
                reason=reason,
                from_status=snapshot.status.value,
                to_status=task.status.value,
            )
        except Exception as exc:  # intentional-broad-except: receipt mirror is best-effort, never blocks the transition
            logger.warning("task.release receipt append failed: %s", type(exc).__name__)

    # -- index helpers -------------------------------------------------------

    def _index_add(self, task: Task) -> None:
        """Add *task* to secondary indices at its current status."""
        self._by_status[task.status][task.id] = task
        key = (task.role, task.status)
        ids = self._by_role_status.setdefault(key, [])
        if task.id not in ids:
            ids.append(task.id)
        if task.status == TaskStatus.OPEN:
            pq = self._priority_queues.setdefault(key, [])
            heapq.heappush(pq, (task.priority, task.id))
        for sid in (task.claimed_by_session, task.assigned_agent):
            if sid:
                self._by_session.setdefault(sid, set()).add(task.id)
        short = str(task.id).replace("-", "")[:8]
        if short:
            syn_key = f"synthetic-{task.role or 'agent'}-{short}"
            self._by_synthetic_session.setdefault(syn_key, set()).add(task.id)

    def _index_remove(self, task: Task) -> None:
        """Remove *task* from secondary indices at its current status."""
        self._by_status[task.status].pop(task.id, None)
        ids = self._by_role_status.get((task.role, task.status))
        if ids is not None:
            with contextlib.suppress(ValueError):
                ids.remove(task.id)
        for sid in (task.claimed_by_session, task.assigned_agent):
            if sid and (bucket := self._by_session.get(sid)) is not None:
                bucket.discard(task.id)
                if not bucket:
                    self._by_session.pop(sid, None)
        short = str(task.id).replace("-", "")[:8]
        if short:
            syn_key = f"synthetic-{task.role or 'agent'}-{short}"
            if (syn_bucket := self._by_synthetic_session.get(syn_key)) is not None:
                syn_bucket.discard(task.id)
                if not syn_bucket:
                    self._by_synthetic_session.pop(syn_key, None)

    def session_task_ids(self, session_id: str) -> tuple[str, ...]:
        """Return task IDs currently associated with *session_id* in O(1)."""
        if not session_id:
            return ()
        out: list[str] = []
        bucket = self._by_session.get(session_id)
        if bucket:
            for tid in tuple(bucket):
                task = self._tasks.get(tid)
                if task is not None and (task.claimed_by_session == session_id or task.assigned_agent == session_id):
                    out.append(tid)
        if session_id.startswith("synthetic-"):
            syn_bucket = self._by_synthetic_session.get(session_id)
            if syn_bucket:
                for tid in tuple(syn_bucket):
                    if tid in out:
                        continue
                    task = self._tasks.get(tid)
                    if task is not None:
                        short = str(task.id).replace("-", "")[:8]
                        if short and f"synthetic-{task.role or 'agent'}-{short}" == session_id:
                            out.append(tid)
        return tuple(out)

    def _parent_index_add(self, task: Task) -> None:
        """Add *task* to the parent->children index.

        ``_by_parent`` tracks task identity (not status), so this is invoked
        only when a task first enters ``self._tasks`` (create, batch create,
        replay). Callers must hold ``self._lock`` for create paths; replay
        runs single-threaded at startup before the lock is in use.
        """
        if task.parent_task_id is None:
            return
        children = self._by_parent.setdefault(task.parent_task_id, set())
        children.add(task.id)

    def _parent_index_remove(self, task: Task) -> None:
        """Remove *task* from the parent->children index.

        Currently unused (the store soft-archives via status; it never deletes
        records from ``self._tasks``). Provided for symmetry so that any future
        hard-delete path can keep the index consistent.
        """
        if task.parent_task_id is None:
            return
        children = self._by_parent.get(task.parent_task_id)
        if children is None:
            return
        children.discard(task.id)
        if not children:
            self._by_parent.pop(task.parent_task_id, None)

    def count_subtasks(self, parent_task_id: str) -> int:
        """Return the number of direct subtasks for *parent_task_id*.

        O(1) lookup via the ``_by_parent`` index. Replaces the
        ``sum(1 for t in store.list_tasks() ...)`` pattern in the
        self-create route, which materialised the whole task list per call.
        """
        return len(self._by_parent.get(parent_task_id, ()))

    def _planning_yield_is_zero(self, task: Task) -> bool:
        """Return True when planning *task* produced no work of its own.

        "Produced no work" (#4401) is scoped to this task's own attempt
        (#4466), and a planning task can show its yield two ways:

        * a task naming it in ``parent_task_id`` - the explicit link the
          in-process splitter and the ``self-create`` route write; or
        * a task that came into existence after this one was claimed - the
          only signal the agent-driven planner path leaves, because its
          prompt has the manager POST plain ``/tasks`` bodies carrying no
          back-link, and tells it to drop the link outright when the parent
          id does not resolve for its token.

        Demanding the back-link alone would fail every agent-driven planner
        that decomposed correctly, and the run then re-plans from scratch and
        multiplies the subtasks instead of failing loudly. Asking only "does
        the store hold any other task" (the original form) is satisfied by any
        prior history at all, including this task's own earlier attempt, so it
        never fires on a real run. The window from claim to completion is the
        part of the store that belongs to this attempt: work that predates the
        claim is somebody else's, and an empty window is a zero yield.
        """
        if self.count_subtasks(task.id) > 0:
            return False
        started_at = task.claimed_at if task.claimed_at is not None else task.created_at
        return not any(other.id != task.id and other.created_at > started_at for other in self._tasks.values())

    # -- persistence --------------------------------------------------------

    def replay_jsonl(self) -> None:
        """Rebuild state from the JSONL log on disk.

        Each line is a JSON object with at least ``id`` and ``status``.
        Lines are replayed in order so the last write wins.

        after the task log is replayed we also replay the
        per-task progress JSONL files so ``progress_log`` and
        ``_progress_snapshots`` survive a server restart.  Progress replay
        runs unconditionally so fresh installations with only progress on
        disk (no committed task log yet) still hydrate correctly.
        """
        if self._jsonl_path.exists():
            try:
                lines = self._jsonl_path.read_text().splitlines()
            except OSError as exc:
                raise TaskStoreUnavailable(f"Cannot read task JSONL at {self._jsonl_path}: {exc}") from exc
            for line_num, raw_line in enumerate(lines, 1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record: TaskRecord = json.loads(line)
                except json.JSONDecodeError:
                    logger.error(
                        "Corrupted JSONL record at %s:%d - skipping: %s",
                        self._jsonl_path,
                        line_num,
                        raw_line[:500],
                    )
                    continue
                task_id: str = record.get("id", "")
                if not task_id:
                    continue
                if task_id in self._tasks:
                    task = self._tasks[task_id]
                    self._index_remove(task)
                    task.status = TaskStatus(record.get("status", task.status.value))
                    if "dispatch_tier" in record:
                        task.dispatch_tier = DispatchTier(record["dispatch_tier"])
                    if "model" in record:
                        task.model = record["model"]
                    if "effort" in record:
                        task.effort = record["effort"]
                    if "cli" in record:
                        task.cli = record["cli"]
                    if "requires" in record:
                        task.requires = list(record["requires"])
                    if "approval_spec" in record:
                        # Keep this whole field atomic: never clear a gate just
                        # because the new value is unusable. A task that was
                        # meant to wait for human sign-off must not quietly
                        # become ungated after a corrupt journal line.
                        raw_spec: object = record["approval_spec"]
                        if raw_spec is None:
                            task.approval_spec = None
                        elif isinstance(raw_spec, dict):
                            try:
                                task.approval_spec = ApprovalSpec.from_dict(raw_spec)
                            except (KeyError, TypeError, ValueError) as exc:
                                logger.warning(
                                    "Ignoring malformed approval_spec for task %s at %s:%d; "
                                    "keeping the last valid policy: %s",
                                    task_id,
                                    self._jsonl_path,
                                    line_num,
                                    exc,
                                )
                        else:
                            logger.warning(
                                "Ignoring invalid approval_spec for task %s at %s:%d; "
                                "expected a mapping or null, got %s: keeping the last valid policy",
                                task_id,
                                self._jsonl_path,
                                line_num,
                                type(raw_spec).__name__,
                            )
                    task.assigned_agent = record.get("assigned_agent", task.assigned_agent)
                    task.claimed_at = record.get("claimed_at", task.claimed_at)
                    task.claimed_by_session = record.get("claimed_by_session", task.claimed_by_session)
                    # A legacy snapshot has no execution identity. Never inherit
                    # an older grant's token across a mixed-version journal.
                    task.claim_token = record.get("claim_token")
                    task.result_summary = record.get("result_summary", task.result_summary)
                    task.subtask_wait_started_at = record.get("subtask_wait_started_at", task.subtask_wait_started_at)
                    if isinstance(version := record.get("version"), int):
                        task.version = version
                    task.terminal_reason = record.get("terminal_reason", task.terminal_reason)
                    if isinstance(metadata := record.get("metadata"), dict):
                        task.metadata = metadata
                    task.tenant_id = normalize_tenant_id(str(record.get("tenant_id", task.tenant_id) or task.tenant_id))
                    self._index_add(task)
                else:
                    # First-seen record is a task creation. Fail closed on a
                    # malformed gate: skipping the line leaves no task with a
                    # silently dropped approval requirement. A later valid
                    # creation line for the same id can still replay normally.
                    raw_spec: object = record.get("approval_spec")
                    if raw_spec is not None:
                        if isinstance(raw_spec, dict):
                            try:
                                ApprovalSpec.from_dict(raw_spec)
                            except (KeyError, TypeError, ValueError) as exc:
                                logger.warning(
                                    "Skipping task creation with malformed approval_spec for task %s at %s:%d: %s",
                                    task_id,
                                    self._jsonl_path,
                                    line_num,
                                    exc,
                                )
                                continue
                        else:
                            logger.warning(
                                "Skipping task creation with invalid approval_spec for task %s at %s:%d; "
                                "expected a mapping or null, got %s",
                                task_id,
                                self._jsonl_path,
                                line_num,
                                type(raw_spec).__name__,
                            )
                            continue
                    task = Task.from_dict(cast("dict[str, Any]", record))
                    self._tasks[task_id] = task
                    self._index_add(task)
                    self._parent_index_add(task)
                    key_digest = record.get("split_key_digest")
                    request_digest = record.get("split_request_digest")
                    if task.parent_task_id and key_digest and request_digest:
                        self._subtask_requests[task.tenant_id, key_digest] = (request_digest, task.id)
        self.replay_progress()

    def recover_stale_claimed_tasks(self) -> int:
        """Reset CLAIMED and IN_PROGRESS tasks to OPEN after a server restart.

        When the server process is killed mid-task, all CLAIMED and IN_PROGRESS
        tasks have no active agent.  This method re-queues them as OPEN so a
        fresh agent can pick them up.  Call this once after ``replay_jsonl()``
        during startup.

        The release is persisted to the JSONL log synchronously (bug
        ````): without this, the in-memory reset is lost on crash and
        the stale CLAIMED line replays on the next restart, enabling duplicate
        execution.

        Returns:
            Number of tasks reset to open.
        """
        reset_count = 0
        reset_tasks: list[Task] = []
        for stale_status in (TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS):
            for task in list(self._by_status.get(stale_status, {}).values()):
                snapshot = self._claim_snapshot(task)
                self._index_remove(task)
                # Use the FSM for the transition so audit/telemetry fire and
                # any illegal jump is caught.  CLAIMED→OPEN and
                # IN_PROGRESS→OPEN are both allow-listed in
                # ``lifecycle.TASK_TRANSITIONS``.
                transition_task(
                    task,
                    TaskStatus.OPEN,
                    actor="task_store",
                    reason="recover_stale_after_restart",
                )
                task.claimed_at = None
                task.claimed_by_session = None
                # No live claim, so no report is authorized to land on it: the
                # token goes with the claim, or a replay of the dead agent's
                # terminal report would still match after the restart.
                task.claim_token = None
                self._index_add(task)
                self._record_release_receipt(
                    task,
                    snapshot,
                    release_path="restart_recovery",
                    reason="recover_stale_after_restart",
                )
                reset_tasks.append(task)
                reset_count += 1
        if reset_count:
            # Flush release records to the JSONL log so the reset survives a
            # subsequent crash.  Without this flush, a kill before the task's
            # next mutation replays the CLAIMED line and a new agent can claim
            # a task another agent was already running (work duplication).
            for task in reset_tasks:
                self._append_jsonl_sync(self._task_to_record(task))
            logger.info("recover_stale_claimed_tasks: reset %d task(s) to open after restart", reset_count)
        return reset_count

    def reopen_tasks_for_node(self, node_id: str) -> int:
        """Reset a departed cluster node's in-flight tasks back to OPEN.

        A cluster worker claims through ``/tasks/next`` with its node id
        recorded as the claim owner (``claimed_by_session``). When that node
        leaves -- by heartbeat timeout (crash) or graceful unregister -- its
        CLAIMED/IN_PROGRESS tasks would otherwise stay claimed forever with no
        live agent, and no reaper would ever release them (#2801). This
        re-queues exactly that node's tasks so a surviving worker can pick them
        up.

        Mirrors :meth:`recover_stale_claimed_tasks` but scoped to one node.
        The method performs no ``await``, so it runs atomically with respect to
        concurrent claims in the single-threaded async server loop and is safe
        to call from both the async node reaper and the sync unregister route.

        Args:
            node_id: Owning node id whose claims should be released.

        Returns:
            Number of tasks reset to open.
        """
        if not node_id:
            return 0
        reset_count = 0
        reset_tasks: list[Task] = []
        for stale_status in (TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS):
            for task in list(self._by_status.get(stale_status, {}).values()):
                if task.claimed_by_session != node_id:
                    continue
                snapshot = self._claim_snapshot(task)
                self._index_remove(task)
                transition_task(
                    task,
                    TaskStatus.OPEN,
                    actor="task_store",
                    reason="recover_node_departed",
                )
                task.claimed_at = None
                task.claimed_by_session = None
                task.claim_token = None
                task.version += 1
                self._index_add(task)
                self._record_release_receipt(
                    task,
                    snapshot,
                    release_path="node_departure",
                    reason="recover_node_departed",
                )
                reset_tasks.append(task)
                reset_count += 1
        if reset_count:
            for task in reset_tasks:
                self._append_jsonl_sync(self._task_to_record(task))
            logger.info(
                "reopen_tasks_for_node: reset %d task(s) for departed node %s",
                reset_count,
                for_log(node_id),
            )
        return reset_count

    def _append_jsonl_sync(self, record: TaskRecord) -> None:
        """Synchronously append a record to the JSONL log.

        Used during startup recovery where the async
        :meth:`_append_jsonl` cannot be awaited (the caller is sync) and we
        still need the mutation durable on disk before returning.  Mirrors
        the tenant-scoped backlog file the async path writes.
        """
        line = json.dumps(record, default=str) + "\n"
        self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with fsynced_write(self._jsonl_path) as handle:
            handle.write(line)

        try:
            tenant_paths = ensure_tenant_layout(self._sdd_dir, str(record["tenant_id"]))
            with anchored_append(tenant_paths.anchor.child("backlog"), "tasks.jsonl") as handle:
                handle.write(line)
        except OSError as exc:
            # Tenant mirror is best-effort during recovery; the authoritative
            # JSONL log above is already durable.
            logger.warning("Failed to mirror recover_stale record to tenant backlog: %s", exc)
        self._record_administrative_update(record)

    _BUFFER_MAX: int = 1

    async def _flush_buffer_unlocked(self) -> None:
        """Write buffered JSONL records to disk. Caller must hold self._lock.

        Raises:
            TaskStoreUnavailable: After exhausting retries on transient I/O errors.
            OSError: Immediately on non-transient errors (disk full, permission denied).
        """
        if not self._write_buffer:
            return
        self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        data = "".join(self._write_buffer)
        self._write_buffer.clear()

        def _write() -> None:
            with fsynced_write(self._jsonl_path) as f:
                f.write(data)

        await _retry_io(_write)

    async def _append_jsonl(self, record: TaskRecord) -> None:
        """Append a JSON record to the JSONL log, flushing immediately.

        Each mutation is flushed to disk right away (_BUFFER_MAX=1) so that
        no state is lost on a server crash.  The lifespan shutdown handler
        also calls flush_buffer() as a safety net.
        """
        line = json.dumps(record, default=str) + "\n"
        self._write_buffer.append(line)
        await self._append_tenant_backlog_record(record, line)
        if len(self._write_buffer) >= self._BUFFER_MAX:
            await self._flush_buffer_unlocked()
        self._record_administrative_update(record)

    def _record_administrative_update(self, record: TaskRecord) -> None:
        run_id = (record.get("metadata") or {}).get("administrative_run_id")
        if run_id and self.administrative_runs is not None:
            task = self._tasks[str(record["id"])]
            self.administrative_runs.persist_task(str(run_id), task)

    async def flush_buffer(self) -> None:
        """Flush any buffered JSONL records to disk (acquires the store lock)."""
        async with self._lock:
            await self._flush_buffer_unlocked()

    def read_archive(self, limit: int = 50, tenant_id: str | None = None) -> list[ArchiveRecord]:
        """Return the last *limit* archived task records, oldest-first.

        Reads from the archive JSONL file on disk.

        Args:
            limit: Maximum number of records to return.

        Returns:
            List of archive records, oldest-first (last N from file).
        """
        if not self._archive_path.exists():
            return []

        records: list[ArchiveRecord] = []
        try:
            with self._archive_path.open() as f:
                for line_num, raw_line in enumerate(f, 1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        logger.error(
                            "Corrupted archive record at %s:%d - skipping: %s",
                            self._archive_path,
                            line_num,
                            raw_line[:500],
                        )
        except OSError as exc:
            logger.warning("Cannot read archive at %s: %s", self._archive_path, exc)
            return []

        if tenant_id is not None:
            normalized = normalize_tenant_id(tenant_id)
            # The stored value goes through unchanged. Coercing it first turns
            # a row that cannot be read into one that reads as a tenant name:
            # `str(True)` is `"True"` and `str(None)` is `"None"`, both valid
            # identifiers, so the row would be handed to whichever tenant
            # happens to be called that.
            records = [record for record in records if try_normalize_tenant_id(record.get("tenant_id")) == normalized]
        return records[-limit:]

    async def _append_archive(self, task: Task, completed_at: float) -> None:
        """Append a completed/failed task record to the archive JSONL.

        Raises:
            TaskStoreUnavailable: After exhausting retries on transient I/O errors.
            OSError: Immediately on non-transient errors (disk full, permission denied).
        """
        self._archive_path.parent.mkdir(parents=True, exist_ok=True)
        record: ArchiveRecord = {
            "task_id": task.id,
            "title": task.title,
            "role": task.role,
            "status": task.status.value,
            "created_at": task.created_at,
            "completed_at": completed_at,
            "duration_seconds": round(completed_at - task.created_at, 3),
            "result_summary": task.result_summary,
            "cost_usd": None,
            "assigned_agent": task.assigned_agent,
            "owned_files": list(task.owned_files),
            "tenant_id": normalize_tenant_id(task.tenant_id),
            "claimed_by_session": task.claimed_by_session,
        }
        line = json.dumps(record, default=str) + "\n"

        def _write() -> None:
            with fsynced_write(self._archive_path) as f:
                f.write(line)

        await _retry_io(_write)
        await self._append_tenant_archive_record(task.tenant_id, line)

    async def _append_tenant_backlog_record(self, record: TaskRecord, line: str) -> None:
        """Mirror task lifecycle records into a tenant-scoped backlog file."""

        tenant_paths = ensure_tenant_layout(self._sdd_dir, str(record["tenant_id"]))
        backlog = tenant_paths.anchor.child("backlog")

        def _write() -> None:
            with anchored_append(backlog, "tasks.jsonl") as handle:
                handle.write(line)

        await _retry_io(_write)

    async def _append_tenant_archive_record(self, tenant_id: str, line: str) -> None:
        """Mirror archive records into a tenant-scoped backlog archive file."""

        tenant_paths = ensure_tenant_layout(self._sdd_dir, tenant_id)
        backlog = tenant_paths.anchor.child("backlog")

        def _write() -> None:
            with anchored_append(backlog, "archive.jsonl") as handle:
                handle.write(line)

        await _retry_io(_write)

    # -- per-task progress JSONL persistence ---------------------

    def _progress_file(self, task_id: str) -> Path:
        """Return the JSONL file storing progress/snapshot records for *task_id*.

        The parent directory is created on demand so callers never have to
        check it first.
        """
        self._progress_dir.mkdir(parents=True, exist_ok=True)
        return self._progress_dir / f"{task_id}.jsonl"

    def _append_progress_record(self, task_id: str, record: dict[str, Any]) -> None:
        """Append *record* to the task's progress JSONL file with fsync.

        The write is synchronous on purpose: progress is often posted from
        short-lived agents that may be SIGKILL'd seconds later.  Rotation is
        attempted before every append so that a single hot task cannot grow
        the file without bound.
        """
        path = self._progress_file(task_id)
        rotate_log_file(path, max_bytes=_PROGRESS_ROTATE_BYTES, max_backups=1)
        line = json.dumps(record, default=str) + "\n"
        try:
            with fsynced_write(path) as handle:
                handle.write(line)
        except OSError as exc:
            # Progress is advisory: the in-memory log is already updated and
            # the task itself has its own durable JSONL.  Log and move on so
            # a full disk cannot break ``/progress``.
            logger.warning("Failed to persist progress for %s: %s", task_id, exc)

    def replay_progress(self) -> None:
        """Rebuild ``progress_log`` and ``_progress_snapshots`` from disk.

        Scans ``.sdd/runtime/progress/*.jsonl`` (and any rotated ``*.jsonl.N``
        companions) and replays each record into the matching in-memory
        task.  Safe to call multiple times: entries are appended in file
        order, so the resulting list matches what was on disk.

        Callers are expected to invoke this after ``replay_jsonl()`` so the
        target tasks exist before progress is applied.
        """
        if not self._progress_dir.exists():
            return
        # Collect the live file plus any rotated backups, grouped by task id.
        per_task: dict[str, list[Path]] = {}
        for entry in self._progress_dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name.endswith(".jsonl"):
                task_id = name[: -len(".jsonl")]
                per_task.setdefault(task_id, []).append(entry)
            elif ".jsonl." in name:
                base, _, _ = name.rpartition(".jsonl.")
                per_task.setdefault(base, []).append(entry)

        def _order(path: Path) -> tuple[int, str]:
            # Rotated backups sort before the live file: ``.jsonl.2`` before
            # ``.jsonl.1`` before ``.jsonl`` (older entries first).
            suffix = path.suffix.lstrip(".")
            if suffix.isdigit():
                return (-int(suffix), path.name)
            return (0, path.name)

        for task_id, paths in per_task.items():
            task = self._tasks.get(task_id)
            if task is None:
                # Owning task has been purged - progress is orphaned, skip.
                continue
            progress: list[ProgressEntry] = cast("list[ProgressEntry]", task.progress_log)  # type: ignore[reportUnknownMemberType]
            snap_q = self._progress_snapshots.setdefault(task_id, deque(maxlen=10))
            for path in sorted(paths, key=_order):
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except OSError as exc:
                    logger.warning("Cannot read progress file %s: %s", path, exc)
                    continue
                for line_num, raw in enumerate(lines, 1):
                    stripped = raw.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except json.JSONDecodeError:
                        logger.error(
                            "Corrupted progress record at %s:%d - skipping: %s",
                            path,
                            line_num,
                            stripped[:500],
                        )
                        continue
                    kind = record.get("kind")
                    if kind == "entry":
                        progress.append(
                            {
                                "timestamp": float(record.get("timestamp", 0.0)),
                                "message": str(record.get("message", "")),
                                "percent": int(record.get("percent", 0)),
                            }
                        )
                    elif kind == "snapshot":
                        snap_q.append(
                            ProgressSnapshot(
                                timestamp=float(record.get("timestamp", 0.0)),
                                files_changed=int(record.get("files_changed", 0)),
                                tests_passing=int(record.get("tests_passing", -1)),
                                errors=int(record.get("errors", 0)),
                                last_file=str(record.get("last_file", "")),
                            )
                        )
                    # Unknown kinds are tolerated for forward compatibility.

    def _task_to_record(self, task: Task) -> TaskRecord:
        """Serialise a Task to a dict suitable for JSONL storage."""
        return {
            "id": task.id,
            "title": task.title,
            "description": task.description,
            "role": task.role,
            "priority": task.priority,
            "dispatch_tier": task.dispatch_tier.value,
            "model": task.model,
            "effort": task.effort,
            "cli": task.cli,
            "requires": list(task.requires),
            "scope": task.scope.value,
            "complexity": task.complexity.value,
            "estimated_minutes": task.estimated_minutes,
            "status": task.status.value,
            "task_type": task.task_type.value,
            "upgrade_details": asdict(task.upgrade_details) if task.upgrade_details else None,
            "depends_on": task.depends_on,
            "parent_task_id": task.parent_task_id,
            "depends_on_repo": task.depends_on_repo,
            "owned_files": task.owned_files,
            "assigned_agent": task.assigned_agent,
            "result_summary": task.result_summary,
            "tenant_id": normalize_tenant_id(task.tenant_id),
            "cell_id": task.cell_id,
            "repo": task.repo,
            "batch_eligible": task.batch_eligible is True,
            "eu_ai_act_risk": task.eu_ai_act_risk,
            "approval_required": task.approval_required,
            "approval_spec": task.approval_spec.to_dict() if task.approval_spec is not None else None,
            "risk_level": task.risk_level,
            "slack_context": task.slack_context,
            "version": task.version,
            "claimed_at": task.claimed_at,
            "completed_at": task.completed_at,
            "closed_at": task.closed_at,
            "claimed_by_session": task.claimed_by_session,
            # The fence has to survive a restart: claims are replayed from this
            # log, and a token that came back as None would silently disarm the
            # check for every task the server reloads.
            "claim_token": task.claim_token,
            "parent_session_id": task.parent_session_id,
            "subtask_wait_started_at": task.subtask_wait_started_at,
            # The parent agent's context summary is what ties a subtask back to
            # the exploration that produced it; omitting it here rebuilt every
            # subtask without its parent context after a replay.
            "parent_context": task.parent_context,
            # retry bookkeeping (typed source of truth).
            "retry_count": task.retry_count,
            "max_retries": task.max_retries,
            "retry_delay_s": task.retry_delay_s,
            "terminal_reason": task.terminal_reason,
            "max_output_tokens": task.max_output_tokens,
            "meta_messages": list(task.meta_messages),
            "metadata": dict(task.metadata),
            "max_turns": task.max_turns,
        }

    # -- public API ---------------------------------------------------------

    @staticmethod
    def _detect_cycle(tasks: dict[str, Task], new_task: Task) -> list[str] | None:
        """Return the cycle path if adding *new_task* creates a dependency cycle, else None.

        Args:
            tasks: Existing tasks (not yet including new_task).
            new_task: The task about to be inserted.

        Returns:
            A list of task IDs forming the cycle (first == last), or None.
        """
        # Build adjacency map including the new task.
        graph: dict[str, list[str]] = {t.id: list(t.depends_on) for t in tasks.values()}
        graph[new_task.id] = list(new_task.depends_on)

        # DFS from new_task only - existing tasks were validated on insertion.
        visited: set[str] = set()
        path: list[str] = []

        def dfs(node: str) -> list[str] | None:
            if node in path:
                cycle_start = path.index(node)
                return [*path[cycle_start:], node]
            if node in visited:
                return None
            visited.add(node)
            path.append(node)
            for neighbour in graph.get(node, []):
                result = dfs(neighbour)
                if result is not None:
                    return result
            path.pop()
            return None

        return dfs(new_task.id)

    async def _mark_blocked_by_failed_dep(self, task: Task, blocking_task_id: str) -> bool:
        """Move *task* to ``BLOCKED_BY_FAILED_DEP``, naming what stranded it.

        Mirrors the abandon cascade's per-downstream body (#1350): the claim is
        surrendered, the row is journalled, and a release receipt is minted,
        because a downstream can be CLAIMED or IN_PROGRESS under a different
        node than the one whose task ended.

        Returns ``True`` when the task moved, ``False`` when it was already
        past the point where the cascade applies.
        """
        blocker = self._tasks.get(blocking_task_id)
        if blocker is None:
            return False
        reason = f"dependency {blocking_task_id} is {blocker.status.value}"
        snapshot = self._claim_snapshot(task)
        self._index_remove(task)
        try:
            transition_task(task, TaskStatus.BLOCKED_BY_FAILED_DEP, actor="task_store", reason=reason)
        except IllegalTransitionError:
            # Restore index entry - leave the task untouched, exactly as the
            # abandon cascade does for a downstream it may not move.
            self._index_add(task)
            return False
        task.result_summary = reason
        task.terminal_reason = "blocked_by_failed_dependency"
        # The id, not an inference: "why did this never run" is answered by a
        # task id a replay can look up.
        task.metadata["blocking_task_id"] = blocking_task_id
        task.version += 1
        self._index_add(task)
        await self._append_jsonl(self._task_to_record(task))
        self._record_release_receipt(
            task,
            snapshot,
            release_path="failed_dependency_cascade",
            reason=reason,
        )
        logger.info(
            "Task %s blocked by failed dependency %s (%s)",
            task.id,
            blocking_task_id,
            blocker.status.value,
        )
        self._notify_task_updated(task)
        return True

    async def _cascade_failed_dependency(self, *task_ids: str) -> None:
        """Strand every task that can no longer run because *task_ids* ended.

        Propagation is transitive: a task moved to ``BLOCKED_BY_FAILED_DEP``
        is itself a stranding dependency, so the next ring is found on the
        following pass. Each ring is walked in id order and each stranded task
        records its own nearest cause, so a chain A -> B -> C names B as C's
        cause rather than A.

        Several ids seed one walk rather than one walk each, so a subtree
        cancelled together strands its dependents in a single pass and a task
        depending on two of them still records only its nearest cause
        (#4247). The four single-task terminal transitions pass one id; the
        cancel cascade passes the whole set it cancelled.

        Must be called with ``self._lock`` held.
        """
        frontier = set(task_ids)
        while frontier:
            next_frontier: set[str] = set()
            for candidate in sorted(self._tasks.values(), key=lambda t: t.id):
                if candidate.id in frontier or not frontier.intersection(candidate.depends_on):
                    continue
                blocker_id = blocking_dependency(candidate, self._tasks)
                if blocker_id is None:
                    continue
                if await self._mark_blocked_by_failed_dep(candidate, blocker_id):
                    next_frontier.add(candidate.id)
            frontier = next_frontier

    async def _unblock_task(self, task: Task, unblocker_task_id: str) -> bool:
        """Move *task* from ``BLOCKED_BY_FAILED_DEP`` back to ``OPEN``.

        Returns ``True`` when the task moved, ``False`` otherwise.
        """
        reason = f"dependency {unblocker_task_id} completed"
        snapshot = self._claim_snapshot(task)
        self._index_remove(task)
        try:
            transition_task(task, TaskStatus.OPEN, actor="task_store", reason=reason)
        except IllegalTransitionError:
            self._index_add(task)
            return False
        task.result_summary = None
        task.terminal_reason = None
        # See batch_ops._retry_task: returning a task to the pool ends the claim
        # that was held on it, and a token left behind would keep validating the
        # dead holder's reports against a task nobody has claimed yet.
        task.claim_token = None
        if isinstance(task.metadata, dict):
            task.metadata.pop("blocking_task_id", None)
        task.version += 1
        self._index_add(task)
        await self._append_jsonl(self._task_to_record(task))
        self._record_release_receipt(
            task,
            snapshot,
            release_path="unblock_dependency_cascade",
            reason=reason,
        )
        logger.info(
            "Task %s unblocked by completed dependency %s",
            sanitize_log(task.id),
            sanitize_log(unblocker_task_id),
        )
        self._notify_task_updated(task)
        return True

    async def _cascade_unblock_dependency(self, *completed_task_ids: str) -> None:
        """Unblock tasks that were stranded by failed dependencies now succeeded by *completed_task_ids*.

        Propagation is transitive: unblocking a task allows its downstream
        dependents to be unblocked on subsequent passes.

        Must be called with ``self._lock`` held.
        """
        solved_blocker_ids = set(completed_task_ids)
        for tid in completed_task_ids:
            completed_task = self._tasks.get(tid)
            if completed_task is None:
                continue
            if isinstance(completed_task.metadata, dict):
                orig_id = completed_task.metadata.get("original_task_id")
                retry_of = completed_task.metadata.get("retry_of")
                if isinstance(orig_id, str) and orig_id:
                    solved_blocker_ids.add(orig_id)
                if isinstance(retry_of, str) and retry_of:
                    solved_blocker_ids.add(retry_of)

        frontier = set(completed_task_ids)
        completed = [*self._by_status[TaskStatus.DONE].values(), *self._by_status[TaskStatus.CLOSED].values()]
        succeeded_ids = satisfied_dependency_ids(completed)
        while frontier:
            next_frontier: set[str] = set()
            for candidate in sorted(self._tasks.values(), key=lambda t: t.id):
                if candidate.status is not TaskStatus.BLOCKED_BY_FAILED_DEP:
                    continue
                blocker_id = (
                    candidate.metadata.get("blocking_task_id") if isinstance(candidate.metadata, dict) else None
                )
                blocker = self._tasks.get(blocker_id) if blocker_id else None
                blocker_unblocked = blocker is not None and blocker.status not in UNSUCCESSFUL_TERMINAL_STATUSES
                blocker_cleared = bool(blocker_id and (blocker_id in solved_blocker_ids or blocker_unblocked))
                if not blocker_cleared and not self._dependencies_satisfied(candidate):
                    continue

                remaining_blocker = min(
                    (
                        dep_id
                        for dep_id in candidate.depends_on
                        if dep_id not in succeeded_ids
                        and (dependency := self._tasks.get(dep_id)) is not None
                        and dependency.status in UNSUCCESSFUL_TERMINAL_STATUSES
                    ),
                    default=None,
                )
                if remaining_blocker is not None:
                    if remaining_blocker != blocker_id:
                        candidate.metadata["blocking_task_id"] = remaining_blocker
                        candidate.result_summary = (
                            f"dependency {remaining_blocker} is {self._tasks[remaining_blocker].status.value}"
                        )
                        candidate.version += 1
                        await self._append_jsonl(self._task_to_record(candidate))
                        self._notify_task_updated(candidate)
                    continue

                if await self._unblock_task(candidate, blocker_id or candidate.id):
                    solved_blocker_ids.add(candidate.id)
                    next_frontier.add(candidate.id)
            frontier = next_frontier

    def _dependencies_satisfied(self, task: Task) -> bool:
        # A dependency is satisfied by either terminal-success status: tasks
        # move from "done" to "closed" once their agent is reaped and its
        # branch merged (the store soft-archives via status). Accepting only
        # "done" here rejected claims of dependents whose dependency had
        # already completed and been closed.
        completed_tasks = list(self._by_status[TaskStatus.DONE].values()) + list(
            self._by_status[TaskStatus.CLOSED].values()
        )
        # Shared with the orchestrator's readiness filter: the two carried
        # separate copies of this lineage fold and only one of them had it.
        done_ids = satisfied_dependency_ids(completed_tasks)

        # A dependency that ended without delivering never satisfies its
        # dependents (#3452). The classification lives in one place so a path
        # that moves a task to a new terminal status cannot forget it.
        if blocking_dependency(task, self._tasks) is not None:
            return False

        if not all(dep in done_ids for dep in task.depends_on):
            return False
        if task.depends_on_repo is None:
            return True
        if not task.depends_on:
            return any(done_task.repo == task.depends_on_repo for done_task in completed_tasks)
        return all(
            (self._tasks.get(dep_id) is not None and self._tasks[dep_id].repo == task.depends_on_repo)
            for dep_id in task.depends_on
        )

    async def create(self, req: TaskCreateRequest) -> Task:
        """Create a new task and persist it.

        Args:
            req: Validated creation request (TaskCreate from server).

        Returns:
            The newly created Task.

        Raises:
            HTTPException: 422 if depends_on references a non-existent task or creates a cycle.
        """
        task = self._prepare_task(req)
        async with self._lock:
            self._validate_creation(task)
            self._tasks[task.id] = task
            self._index_add(task)
            self._parent_index_add(task)
            await self._append_jsonl(self._task_to_record(task))

        self._announce_creation(task)
        return task

    @staticmethod
    def _prepare_task(req: TaskCreateRequest) -> Task:
        """Construct a task without publishing it to readers or to the journal."""
        from bernstein.core.tasks.models import Complexity, Scope

        # Determine batch eligibility: use caller's flag, then auto-detect for non-critical tasks
        batch_eligible: bool = getattr(req, "batch_eligible", False)
        complexity_val = Complexity(req.complexity)
        if not batch_eligible and req.priority != 1:
            from bernstein.core.fast_path import TaskLevel, classify_task

            _probe = Task(
                id="__probe__",
                title=req.title,
                description=req.description,
                role=req.role,
                priority=req.priority,
                scope=Scope(req.scope),
                complexity=complexity_val,
                model=req.model,
            )
            _cls = classify_task(_probe)
            batch_eligible = _cls.level in (TaskLevel.L0, TaskLevel.L1)

        # Forward retry bookkeeping so the typed fields survive
        # across task clones.  ``None`` => keep Task dataclass default.
        retry_count_raw = getattr(req, "retry_count", None)
        max_retries_raw = getattr(req, "max_retries", None)
        retry_delay_raw = getattr(req, "retry_delay_s", None)
        meta_messages_raw = getattr(req, "meta_messages", None)
        max_turns_raw = getattr(req, "max_turns", None)
        # Issue #3110: fail closed on a malformed artifact declaration. The
        # TaskCreate schema already refused it at the API boundary; this
        # re-parse covers every other TaskCreateRequest implementer, so a
        # malformed block can never be stored as a silent code_diff task.
        try:
            artifact_spec = _artifact_spec_from_request(getattr(req, "artifact_spec", None))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        logger.info(
            "TaskStore.create: max_turns=%r for title=%r (None => auto-computed at spawn time)",
            max_turns_raw,
            sanitize_log(req.title),
        )

        return Task(
            id=getattr(req, "id", None) or uuid.uuid4().hex[:12],
            title=req.title,
            description=req.description,
            role=req.role,
            priority=req.priority,
            scope=Scope(req.scope),
            complexity=complexity_val,
            estimated_minutes=(
                req.estimated_minutes if req.estimated_minutes is not None else _DEFAULT_ESTIMATED_MINUTES
            ),
            depends_on=list(req.depends_on),
            parent_task_id=getattr(req, "parent_task_id", None),
            owned_files=list(req.owned_files),
            tenant_id=normalize_tenant_id(getattr(req, "tenant_id", "default")),
            cell_id=req.cell_id,
            repo=getattr(req, "repo", None),
            depends_on_repo=getattr(req, "depends_on_repo", None),
            task_type=TaskType(req.task_type),
            dispatch_tier=DispatchTier(getattr(req, "dispatch_tier", DispatchTier.LOCAL)),
            upgrade_details=_parse_upgrade_dict(req.upgrade_details),
            model=req.model,
            effort=req.effort,
            cli=getattr(req, "cli", None),
            requires=list(getattr(req, "requires", ())),
            batch_eligible=batch_eligible,
            eu_ai_act_risk=getattr(req, "eu_ai_act_risk", "minimal"),
            approval_required=bool(getattr(req, "approval_required", False)),
            risk_level=getattr(req, "risk_level", "low"),
            completion_signals=[
                CompletionSignal(type=_narrow_signal_type(s.type), value=s.value) for s in req.completion_signals
            ],
            artifact_spec=artifact_spec,
            slack_context=dict(req.slack_context) if req.slack_context is not None else None,
            metadata=getattr(req, "metadata", None) or {},
            parent_session_id=getattr(req, "parent_session_id", None),
            parent_context=getattr(req, "parent_context", None),
            retry_count=int(retry_count_raw) if retry_count_raw is not None else 0,
            max_retries=int(max_retries_raw) if max_retries_raw is not None else 3,
            retry_delay_s=float(retry_delay_raw) if retry_delay_raw is not None else 0.0,
            terminal_reason=getattr(req, "terminal_reason", None),
            max_output_tokens=getattr(req, "max_output_tokens", None),
            meta_messages=list(meta_messages_raw) if meta_messages_raw is not None else [],
            max_turns=int(max_turns_raw) if max_turns_raw is not None else None,
        )

    def _validate_creation(self, task: Task) -> None:
        """Validate dependencies and run membership while holding the store lock."""
        admin_run_id = task.metadata.get("administrative_run_id")
        if admin_run_id and self.administrative_runs is not None:
            self.administrative_runs.require_open(str(admin_run_id), task.tenant_id)
        if task.depends_on:
            missing = [dep for dep in task.depends_on if dep not in self._tasks]
            if missing:
                raise HTTPException(
                    status_code=422,
                    detail=f"depends_on references non-existent task(s): {', '.join(missing)}",
                )
            cycle = self._detect_cycle(self._tasks, task)
            if cycle is not None:
                raise HTTPException(
                    status_code=400,
                    detail="Circular dependency detected: " + " -> ".join(cycle),
                )
        if task.depends_on_repo is not None:
            if not task.depends_on:
                raise HTTPException(
                    status_code=422,
                    detail="depends_on_repo requires at least one depends_on task id",
                )
            mismatched = [
                dep for dep in task.depends_on if dep in self._tasks and self._tasks[dep].repo != task.depends_on_repo
            ]
            if mismatched:
                raise HTTPException(
                    status_code=422,
                    detail=("depends_on_repo does not match dependency repo for task(s): " + ", ".join(mismatched)),
                )

    def _announce_creation(self, task: Task) -> None:
        self._notify_task_created(task)

        # SOC 2 audit: log task creation (not a status transition, so lifecycle doesn't cover it)
        from bernstein.core.tasks.lifecycle import _content_hash, get_audit_log

        audit = get_audit_log()
        if audit is not None:
            input_data = {"title": task.title, "role": task.role, "priority": task.priority}
            output_data = {"task_id": task.id, "status": task.status.value}
            audit.log(
                event_type=HookEvent.TASK_CREATED.value,
                actor="task_store",
                resource_type="task",
                resource_id=task.id,
                details={
                    "action": "create",
                    "title": task.title,
                    "role": task.role,
                    "priority": task.priority,
                    "input_hash": _content_hash(input_data),
                    "output_hash": _content_hash(output_data),
                },
            )

    async def _publish_subtask_split(self, lines: str) -> None:
        """Commit flat task records through a single same-directory rename.

        Other task log readers also expect ordinary JSONL rows. Stream the
        existing log in bounded memory. Only staging runs in a thread, so a
        cancelled request cannot leave a background rename racing a later
        writer after lock release.
        """
        path = self._jsonl_path
        original = path.lstat()
        if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
            raise OSError("Keyed splits require a regular task journal with one link")

        def stage(output: IO[bytes]) -> None:
            with path.open("rb") as source:
                length = original.st_size
                if length:
                    source.seek(-1, os.SEEK_END)
                    if source.read(1) != b"\n":
                        raise OSError("Incomplete task journal tail")
                    source.seek(0)
                shutil.copyfileobj(source, output)
                payload = lines.encode("utf-8")
                output.write(payload)
                output.flush()
                if output.tell() != length + len(payload):
                    raise OSError("Short task journal write")
                os.fsync(output.fileno())

        with contextlib.ExitStack() as cleanup:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".task-split-", delete=False) as staged:
                staging_path = Path(staged.name)
                cleanup.callback(staging_path.unlink, missing_ok=True)
                await asyncio.to_thread(stage, staged.file)
            # The store lock covers all supported writers. Also reject
            # observable external changes during the copy instead of losing them.
            current = path.lstat()
            if (
                not os.path.samestat(current, original)
                or current.st_size != original.st_size
                or current.st_mtime_ns != original.st_mtime_ns
                or current.st_nlink != 1
            ):
                raise OSError("Task journal changed during staging")
            promote_atomic(staging_path, path)
            cleanup.pop_all()

    async def create_subtask_once(
        self, req: TaskCreateRequest, *, key_digest: str, request_digest: str
    ) -> tuple[Task, Task | None, bool]:
        """Return the child, any newly waiting parent and whether this call created the child."""
        child = self._prepare_task(req)
        key = (child.tenant_id, key_digest)
        async with self._lock:
            parent = self._tasks.get(child.parent_task_id or "")
            if parent is None or parent.tenant_id != child.tenant_id:
                raise HTTPException(status_code=404, detail="Parent task not found")
            prior = self._subtask_requests.get(key)
            if prior is not None:
                digest, task_id = prior
                existing = self._tasks.get(task_id)
                if (
                    digest != request_digest
                    or existing is None
                    or existing.parent_task_id != parent.id
                    or existing.tenant_id != child.tenant_id
                ):
                    raise HTTPException(status_code=409, detail="Subtask key already used for another request")
                return existing, None, False

            if child.id in self._tasks:
                raise HTTPException(status_code=503, detail="Retry the split with the same key and body")
            self._validate_creation(child)
            row = self._task_to_record(child)
            row["split_key_digest"] = key_digest
            row["split_request_digest"] = request_digest
            records = [row]
            waiting = None
            count = self.count_subtasks(parent.id) + 1
            if parent.status != TaskStatus.WAITING_FOR_SUBTASKS:
                try:
                    _validate_task_transition(parent, TaskStatus.WAITING_FOR_SUBTASKS)
                except IllegalTransitionError as exc:
                    raise HTTPException(status_code=409, detail="Parent cannot wait for subtasks") from exc
                waiting = replace(
                    parent,
                    status=TaskStatus.WAITING_FOR_SUBTASKS,
                    version=parent.version + 1,
                    result_summary=f"Split into {count} subtasks",
                    subtask_wait_started_at=time.time(),
                )
                records.append(self._task_to_record(waiting))

            lines = "".join(json.dumps(record, default=str) + "\n" for record in records)
            try:
                await self._flush_buffer_unlocked()
                await self._publish_subtask_split(lines)
            except (OSError, TaskStoreUnavailable) as exc:
                raise HTTPException(status_code=503, detail="Retry the split with the same key and body") from exc

            # No await between publication and installing the complete state.
            self._tasks[child.id] = child
            self._index_add(child)
            self._parent_index_add(child)
            self._subtask_requests[key] = (request_digest, child.id)
            if waiting is not None:
                self._index_remove(parent)
                parent.version = waiting.version
                parent.result_summary = waiting.result_summary
                parent.subtask_wait_started_at = waiting.subtask_wait_started_at
                try:
                    transition_task(
                        parent,
                        TaskStatus.WAITING_FOR_SUBTASKS,
                        actor="task_store",
                        reason=f"split into {count} subtasks",
                    )
                finally:
                    self._index_add(parent)
                self._record_administrative_update(records[-1])
            self._announce_creation(child)
            try:
                await self._append_tenant_backlog_record(row, lines)
            except (OSError, TaskStoreUnavailable):
                logger.exception("Tenant mirror unavailable for committed subtask %s", child.id)
            return child, parent if waiting is not None else None, True

    # -- clearance-gate wiring (#2556) --------------------------------------
    # A ``blocker`` bulletin signal materializes a clearance task with a
    # deterministic id (derived from the blocker content hash) plus injected
    # ``depends_on`` edges onto the open dependent tasks in scope. The clearance
    # task participates as an ordinary dependency edge, so ``claim_next`` and the
    # ``list_tasks(status="open")`` exclusion already withhold dependent work
    # until the gate is terminal. These additive helpers let the deterministic
    # projection create a task at a chosen id and inject the edges without going
    # through the id-generating ``create`` path.

    async def create_gate_task(
        self,
        *,
        clearance_task_id: str,
        title: str,
        role: str,
        cell_id: str | None = None,
        priority: int = 1,
        tenant_id: str = "default",
    ) -> Task:
        """Create a clearance task with a caller-supplied deterministic id.

        Args:
            clearance_task_id: The projected clearance-task id (``clearance-…``).
            title: Human-readable gate title.
            role: Role lane the clearance task belongs to (kept distinct from
                worker roles so workers never claim the gate itself).
            cell_id: Cell scope the gate belongs to.
            priority: Task priority (defaults to 1 so the gate surfaces first).
            tenant_id: Tenant scope.

        Returns:
            The created clearance :class:`Task`.

        Raises:
            ValueError: If a task with ``clearance_task_id`` already exists.
        """
        task = Task(
            id=clearance_task_id,
            title=title,
            description=f"Clearance gate for a bulletin blocker in cell {cell_id or 'global'}.",
            role=role,
            priority=priority,
            status=TaskStatus.OPEN,
            cell_id=cell_id,
            tenant_id=normalize_tenant_id(tenant_id),
        )
        async with self._lock:
            if clearance_task_id in self._tasks:
                raise ValueError(f"clearance task already exists: {clearance_task_id}")
            self._tasks[task.id] = task
            self._index_add(task)
            self._parent_index_add(task)
            await self._append_jsonl(self._task_to_record(task))
        self._notify_task_created(task)
        return task

    async def create_gate_with_edges(
        self,
        *,
        clearance_task_id: str,
        title: str,
        role: str,
        cell_id: str | None = None,
        priority: int = 1,
        tenant_id: str = "default",
        dependent_task_ids: Sequence[str] | None = None,
    ) -> tuple[Task, list[str]]:
        """Create a clearance gate and inject every dependent edge atomically.

        Creating the gate task and injecting the ``depends_on`` edges as two
        separate lock acquisitions leaves a claim race window: between the two
        steps the gate exists but the dependents are not yet gated, so
        ``claim_next`` can hand out work the gate was meant to withhold. This
        method performs the whole mutation under a single lock acquisition and
        re-selects the OPEN dependents *inside* that lock, so no claim can
        interleave and no dependent that was open at gate time is missed.

        The mutation is transactional: if any step raises (for example a failed
        journal append), every in-memory change made by this call is rolled
        back, so an interrupted materialization leaves neither an orphan gate
        task nor an orphan edge.

        Args:
            clearance_task_id: The projected clearance-task id (``clearance-…``).
            title: Human-readable gate title.
            role: Role lane the clearance task belongs to (kept distinct from
                worker roles so workers never claim the gate itself).
            cell_id: Cell scope the gate belongs to.
            priority: Task priority (defaults to 1 so the gate surfaces first).
            tenant_id: Tenant scope.
            dependent_task_ids: Optional explicit dependent set. When supplied,
                only these ids receive an edge (intersected with the OPEN tasks
                re-selected under the lock). When ``None``, every OPEN task in
                the gate's cell scope **and tenant** is gated; tasks belonging
                to another tenant are never gated by this gate.

        Returns:
            A tuple of ``(gate_task, injected_dependent_ids)`` where the id list
            is sorted and de-duplicated.

        Raises:
            ValueError: If a task with ``clearance_task_id`` already exists.
        """
        gate = Task(
            id=clearance_task_id,
            title=title,
            description=f"Clearance gate for a bulletin blocker in cell {cell_id or 'global'}.",
            role=role,
            priority=priority,
            status=TaskStatus.OPEN,
            cell_id=cell_id,
            tenant_id=normalize_tenant_id(tenant_id),
        )
        requested = set(dependent_task_ids) if dependent_task_ids is not None else None

        async with self._lock:
            if clearance_task_id in self._tasks:
                raise ValueError(f"clearance task already exists: {clearance_task_id}")

            # Re-select the OPEN dependents under the same lock that creates the
            # gate. A gate never gates another gate, and never gates itself.
            # Scope by tenant as well as cell. Every other selection path in
            # this store filters candidates by normalized tenant; omitting it
            # here would let a gate created for one tenant inject depends_on
            # edges onto another tenant's OPEN tasks in the same cell, which is
            # a containment failure rather than a cosmetic gap (#2648).
            candidates = [
                task.id
                for task in self._by_status[TaskStatus.OPEN].values()
                if task.id != clearance_task_id
                and not task.id.startswith("clearance-")
                and (cell_id is None or task.cell_id == cell_id)
                and task.tenant_id == gate.tenant_id
                and (requested is None or task.id in requested)
            ]
            targets = sorted(set(candidates))

            edged: list[Task] = []
            created = False
            staged = len(self._write_buffer)
            try:
                self._tasks[gate.id] = gate
                self._index_add(gate)
                self._parent_index_add(gate)
                created = True

                for dependent_id in targets:
                    dependent = self._tasks[dependent_id]
                    if clearance_task_id in dependent.depends_on:
                        continue
                    dependent.depends_on = [*dependent.depends_on, clearance_task_id]
                    dependent.version += 1
                    edged.append(dependent)

                # Stage the gate row and every edge row, then flush once. The
                # buffer is written by a single fsynced write, so the journal
                # never records a gate without its edges: replaying a crashed
                # materialization restores the whole gate or none of it.
                rows = [self._task_to_record(task) for task in (gate, *edged)]
                lines = [json.dumps(record, default=str) + "\n" for record in rows]
                self._write_buffer.extend(lines)
                await self._flush_buffer_unlocked()
            except BaseException:
                # Roll back every in-memory mutation so a partial failure leaves
                # neither an orphan gate nor an orphan edge behind.
                del self._write_buffer[staged:]
                for dependent in edged:
                    dependent.depends_on = [d for d in dependent.depends_on if d != clearance_task_id]
                    dependent.version -= 1
                if created:
                    self._index_remove(gate)
                    self._parent_index_remove(gate)
                    self._tasks.pop(gate.id, None)
                raise

            # Mirror into the tenant backlog only after the primary journal
            # write committed, so a rolled-back gate never appears in the
            # tenant view. The mirror is a derived view: by this point the
            # mutation is durable, so a mirror failure is logged rather than
            # raised, which would report failure for a committed gate and
            # strand it with no receipt.
            for record, line in zip(rows, lines, strict=True):
                try:
                    await self._append_tenant_backlog_record(record, line)
                except Exception:
                    logger.exception(
                        "tenant backlog mirror failed for clearance gate %s; the gate is committed",
                        clearance_task_id,
                    )

        self._notify_task_created(gate)
        return gate, targets

    async def inject_dependency(self, task_id: str, depends_on_id: str) -> Task:
        """Inject a ``depends_on`` edge onto an existing non-terminal task.

        The edge is idempotent (a repeated injection is a no-op) and the target
        dependency must already exist so the dependency gate can resolve it. The
        task's version is bumped and the change is persisted.

        Args:
            task_id: The dependent task receiving the edge.
            depends_on_id: The clearance (or other) task it must now wait on.

        Returns:
            The updated dependent :class:`Task`.

        Raises:
            KeyError: If either task id is unknown.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if depends_on_id not in self._tasks:
                raise KeyError(depends_on_id)
            if depends_on_id not in task.depends_on:
                task.depends_on = [*task.depends_on, depends_on_id]
                task.version += 1
                await self._append_jsonl(self._task_to_record(task))
        return task

    async def resolve_gate_task(self, clearance_task_id: str, *, resolution: str = "cleared") -> Task:
        """Mark a clearance task terminal so its dependents are released.

        Transitions the gate ``OPEN -> CLAIMED -> DONE`` (both legal steps) so
        the terminal ``DONE`` status satisfies the dependency gate and dependent
        work becomes claimable again. ``resolution`` is recorded in the result
        summary for the archive trail.

        Args:
            clearance_task_id: The clearance task to resolve.
            resolution: ``cleared`` or ``expired`` (recorded in the summary).

        Returns:
            The resolved clearance :class:`Task`.

        Raises:
            KeyError: If ``clearance_task_id`` is unknown.
            ClearanceResolutionRefusal: If ``resolution`` is outside
                ``{cleared, expired}``. The refusal happens before the lock is
                taken, so an unrecognised resolution never reaches the task
                state or the result summary (#2648).
        """
        from bernstein.core.security.audit_chain import (
            GATE_TERMINAL_RESOLUTIONS,
            validate_gate_resolution,
        )

        validate_gate_resolution(resolution, allowed=GATE_TERMINAL_RESOLUTIONS)
        async with self._lock:
            task = self._tasks.get(clearance_task_id)
            if task is None:
                raise KeyError(clearance_task_id)
            if task.status not in (TaskStatus.DONE, TaskStatus.CLOSED):
                self._index_remove(task)
                if task.status == TaskStatus.OPEN:
                    transition_task(task, TaskStatus.CLAIMED, actor="clearance_gate", reason="gate resolve")
                transition_task(task, TaskStatus.DONE, actor="clearance_gate", reason=f"gate {resolution}")
                task.result_summary = f"clearance {resolution}"
                task.completed_at = time.time()
                task.version += 1
                self._index_add(task)
                await self._append_jsonl(self._task_to_record(task))
        return task

    async def create_batch(
        self,
        requests: Sequence[TaskCreateRequest],
        *,
        dedup_by_title: bool = True,
    ) -> tuple[list[Task], list[str]]:
        """Atomically create multiple tasks, deduplicating by title.

        All insertions happen under a single lock acquisition so the batch
        is visible atomically to other callers.  Dependency validation
        errors skip the individual task rather than aborting the batch.

        Args:
            requests: Task creation requests to process.
            dedup_by_title: When True, skip requests whose normalised title
                (lowered + stripped) already exists in the store or earlier
                in the same batch.

        Returns:
            A tuple of (created_tasks, skipped_titles).
        """
        from bernstein.core.tasks.lifecycle import _content_hash, get_audit_log
        from bernstein.core.tasks.models import Complexity, Scope

        created_tasks: list[Task] = []
        skipped_titles: list[str] = []

        async with self._lock:
            existing_titles: set[str] = set()
            if dedup_by_title:
                existing_titles = {t.title.lower().strip() for t in self._tasks.values()}

            for req in requests:
                normalised = req.title.lower().strip()
                if dedup_by_title and normalised in existing_titles:
                    skipped_titles.append(req.title)
                    continue

                # -- build task (mirrors create() logic) --
                batch_eligible: bool = getattr(req, "batch_eligible", False)
                complexity_val = Complexity(req.complexity)
                if not batch_eligible and req.priority != 1:
                    from bernstein.core.fast_path import TaskLevel, classify_task

                    _probe = Task(
                        id="__probe__",
                        title=req.title,
                        description=req.description,
                        role=req.role,
                        priority=req.priority,
                        scope=Scope(req.scope),
                        complexity=complexity_val,
                        model=req.model,
                    )
                    _cls = classify_task(_probe)
                    batch_eligible = _cls.level in (TaskLevel.L0, TaskLevel.L1)

                # Issue #3110: fail closed per entry - a malformed artifact
                # declaration skips this entry with the field named (matching
                # the dependency-validation skip below) and never becomes a
                # silent code_diff task; the rest of the batch continues.
                try:
                    artifact_spec = _artifact_spec_from_request(getattr(req, "artifact_spec", None))
                except ValueError as exc:
                    logger.warning("create_batch: skipping %r - %s", req.title, exc)
                    skipped_titles.append(req.title)
                    continue

                task = Task(
                    id=uuid.uuid4().hex[:12],
                    title=req.title,
                    description=req.description,
                    role=req.role,
                    priority=req.priority,
                    scope=Scope(req.scope),
                    complexity=complexity_val,
                    estimated_minutes=(
                        req.estimated_minutes if req.estimated_minutes is not None else _DEFAULT_ESTIMATED_MINUTES
                    ),
                    depends_on=list(req.depends_on),
                    parent_task_id=getattr(req, "parent_task_id", None),
                    owned_files=list(req.owned_files),
                    tenant_id=normalize_tenant_id(getattr(req, "tenant_id", "default")),
                    cell_id=req.cell_id,
                    repo=getattr(req, "repo", None),
                    depends_on_repo=getattr(req, "depends_on_repo", None),
                    task_type=TaskType(req.task_type),
                    dispatch_tier=DispatchTier(getattr(req, "dispatch_tier", DispatchTier.LOCAL)),
                    upgrade_details=_parse_upgrade_dict(req.upgrade_details),
                    model=req.model,
                    effort=req.effort,
                    cli=getattr(req, "cli", None),
                    requires=list(getattr(req, "requires", ())),
                    batch_eligible=batch_eligible,
                    eu_ai_act_risk=getattr(req, "eu_ai_act_risk", "minimal"),
                    approval_required=bool(getattr(req, "approval_required", False)),
                    risk_level=getattr(req, "risk_level", "low"),
                    completion_signals=[
                        CompletionSignal(type=_narrow_signal_type(s.type), value=s.value)
                        for s in req.completion_signals
                    ],
                    artifact_spec=artifact_spec,
                    slack_context=dict(req.slack_context) if req.slack_context is not None else None,
                    metadata=getattr(req, "metadata", None) or {},
                    parent_session_id=getattr(req, "parent_session_id", None),
                )

                # -- dependency validation (skip on error, don't abort batch) --
                if task.depends_on:
                    missing = [dep for dep in task.depends_on if dep not in self._tasks]
                    if missing:
                        logger.warning(
                            "create_batch: skipping %r - depends_on references non-existent task(s): %s",
                            task.title,
                            ", ".join(missing),
                        )
                        skipped_titles.append(req.title)
                        continue
                    cycle = self._detect_cycle(self._tasks, task)
                    if cycle is not None:
                        logger.warning(
                            "create_batch: skipping %r - circular dependency: %s",
                            task.title,
                            " -> ".join(cycle),
                        )
                        skipped_titles.append(req.title)
                        continue

                self._tasks[task.id] = task
                self._index_add(task)
                self._parent_index_add(task)
                await self._append_jsonl(self._task_to_record(task))
                self._notify_task_created(task)

                if dedup_by_title:
                    existing_titles.add(normalised)

                created_tasks.append(task)

        # Fire audit log entries outside the lock (non-critical I/O)
        audit = get_audit_log()
        if audit is not None:
            for task in created_tasks:
                input_data = {"title": task.title, "role": task.role, "priority": task.priority}
                output_data = {"task_id": task.id, "status": task.status.value}
                audit.log(
                    event_type=HookEvent.TASK_CREATED.value,
                    actor="task_store",
                    resource_type="task",
                    resource_id=task.id,
                    details={
                        "action": "create_batch",
                        "title": task.title,
                        "role": task.role,
                        "priority": task.priority,
                        "input_hash": _content_hash(input_data),
                        "output_hash": _content_hash(output_data),
                    },
                )

        return created_tasks, skipped_titles

    async def _claim_control_io(self, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Keep the store lock until durable control I/O finishes, even on cancellation."""
        operation_task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                result = await asyncio.shield(operation_task)
                break
            except asyncio.CancelledError as exc:
                if operation_task.cancelled():
                    raise
                cancelled = exc
        if cancelled is not None:
            raise cancelled
        return result

    @property
    def claim_admission_controlled(self) -> bool:
        """Whether this store has explicitly configured claim admission control."""
        return self._claim_controller is not None

    async def _require_claim_admission(self) -> None:
        """Called only while holding the claim/transition lock, before effects."""
        if self._claim_controller is None:
            return
        try:
            status = await self._claim_control_io(self._claim_controller.snapshot)
        except ClaimControlError as exc:
            raise HTTPException(
                status_code=503, detail="Claim admission unavailable; operator action required"
            ) from exc
        if status["halted"]:
            raise HTTPException(status_code=503, detail="Task claim admission is halted")

    async def claim_admission_status(self) -> ClaimAdmissionStatus:
        if self._claim_controller is None:
            raise HTTPException(status_code=409, detail="Claim admission controller is not configured")
        async with self._lock:
            try:
                return await self._claim_control_io(self._claim_controller.snapshot)
            except ClaimControlError as exc:
                raise HTTPException(
                    status_code=503, detail="Claim admission unavailable; operator action required"
                ) from exc

    async def change_claim_admission(
        self, action: ClaimAction, *, actor: str, reason: str, expected_revision: int
    ) -> ClaimAdmissionStatus:
        """Operator boundary; HTTP callers must authenticate before invoking it."""
        if self._claim_controller is None:
            raise HTTPException(status_code=409, detail="Claim admission controller is not configured")
        async with self._lock:
            try:
                return await self._claim_control_io(
                    self._claim_controller.transition,
                    action,
                    actor=actor,
                    reason=reason,
                    expected_revision=expected_revision,
                )
            except ClaimControlError as exc:
                raise HTTPException(
                    status_code=503, detail="Claim control transition refused; preserve state for operator recovery"
                ) from exc

    async def claim_next(
        self,
        role: str,
        tenant_id: str | None = None,
        claimed_by_session: str | None = None,
        parent_session_id: str | None = None,
        task_ids: Collection[str] | None = None,
    ) -> Task | None:
        """Claim the highest-priority open task for *role*.

        Priority is ascending (1 = critical). Among equal priorities,
        the first inserted task wins (dict insertion order).

        Args:
            role: Agent role to match.
            tenant_id: Optional tenant scope filter.
            claimed_by_session: Parent orchestrator session ID to record as claim owner.
            parent_session_id: If set, only claim tasks whose ``parent_session_id``
                matches this value. Workers from a coordinator should pass their
                coordinator's session ID here so they never steal tasks belonging to
                a different orchestrator namespace.
            task_ids: If set, only tasks whose id is in this collection are
                candidates; an empty collection makes nothing claimable.  The
                claim-next route passes a task-scoped caller's scope here so
                an out-of-scope task is never chosen.  Skipped candidates stay
                queued for callers whose scope includes them.

        Returns:
            The claimed Task, or None if nothing is available.
        """
        async with self._lock:
            await self._require_claim_admission()
            pq = self._priority_queues.get((role, TaskStatus.OPEN))
            if not pq:
                return None
            task: Task | None = None
            blocked_entries: list[tuple[int, str]] = []
            # Stranded candidates are moved off the queue rather than back
            # onto it (#3452); mutating mid-drain would reorder the heap.
            stranded_entries: list[tuple[Task, str]] = []
            normalized_tenant = normalize_tenant_id(tenant_id) if tenant_id is not None else None
            while pq:
                priority, task_id = heapq.heappop(pq)
                candidate = self._tasks.get(task_id)
                if candidate is None or candidate.status != TaskStatus.OPEN:
                    continue
                # Lazy-delete stale heap entries left by priority mutations
                # (prioritize/update/update_task_priority/force_claim re-add the
                # task with the new priority but do not clean up the old entry).
                if candidate.priority != priority:
                    continue
                if normalized_tenant is not None and candidate.tenant_id != normalized_tenant:
                    blocked_entries.append((priority, task_id))
                    continue
                if parent_session_id is not None and candidate.parent_session_id != parent_session_id:
                    blocked_entries.append((priority, task_id))
                    continue
                # Checked before the stranding pass below so an out-of-scope
                # candidate is left exactly as it was, not transitioned.
                if task_ids is not None and task_id not in task_ids:
                    blocked_entries.append((priority, task_id))
                    continue
                # A dependency that ended without delivering makes this
                # candidate unclaimable for good, so re-queuing it just burns
                # a heap slot every tick, forever (#3452).
                stranding_dep = blocking_dependency(candidate, self._tasks)
                if stranding_dep is not None:
                    stranded_entries.append((candidate, stranding_dep))
                    continue
                if not self._dependencies_satisfied(candidate):
                    blocked_entries.append((priority, task_id))
                    continue
                # TASK-003: file ownership overlap check
                overlap_msg = self._check_file_ownership_overlap(candidate)
                if overlap_msg is not None:
                    logger.info("claim_next: skipping %s - %s", task_id, overlap_msg)
                    blocked_entries.append((priority, task_id))
                    continue
                task = candidate
                break
            for entry in blocked_entries:
                heapq.heappush(pq, entry)
            for stranded, stranding_dep in stranded_entries:
                await self._mark_blocked_by_failed_dep(stranded, stranding_dep)
            if task is None:
                return None
            self._index_remove(task)
            transition_task(task, TaskStatus.CLAIMED, actor="task_store", reason="claim_next")
            task.claimed_at = time.time()
            task.claimed_by_session = claimed_by_session
            # A grant mints a fresh execution-claim identity; a terminal report
            # has to name this one to move the task. Rotating it here is what
            # retires the previous holder's right to report.
            task.claim_token = uuid.uuid4().hex
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            return task

    async def claim_by_id(
        self,
        task_id: str,
        expected_version: int | None = None,
        agent_role: str | None = None,
        claimed_by_session: str | None = None,
    ) -> Task:
        """Claim a specific task by ID with optional optimistic locking and role matching.

        When ``expected_version`` is provided, the claim only succeeds if
        the task's current version matches (compare-and-swap). This
        prevents two nodes from claiming the same task in a distributed
        cluster.

        When ``agent_role`` is provided, the claim only succeeds if the
        task's role matches the agent's role (role-locked claiming).

        Args:
            task_id: Task identifier.
            expected_version: If set, CAS - reject if task.version != this.
            agent_role: If set, reject if task.role != agent_role.
            claimed_by_session: Parent orchestrator session ID to record as claim owner.

        Returns:
            The claimed Task.

        Raises:
            KeyError: If task_id does not exist.
            ValueError: If expected_version doesn't match (CAS conflict),
                if agent_role doesn't match task role, or if the task is
                not in an OPEN state (already claimed / in progress / terminal).
        """
        async with self._lock:
            await self._require_claim_admission()
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if expected_version is not None and task.version != expected_version:
                raise ValueError(
                    f"Version conflict: task {task_id} is at version {task.version}, expected {expected_version}"
                )
            if agent_role is not None and task.role != agent_role:
                raise role_mismatch_error(task_id, task.role, agent_role)
            if task.status != TaskStatus.OPEN:
                # never silently re-return an already-claimed or
                # terminal task - that enables double-claim. Raise so the
                # HTTP layer can map it to 409 Conflict.
                raise ValueError(
                    f"task {task_id} is not open (status={task.status.value}); "
                    f"cannot claim (already claimed by session "
                    f"{task.claimed_by_session!r})"
                )
            if not self._dependencies_satisfied(task):
                raise ValueError(f"task {task_id} has unresolved dependencies")
            # TASK-003: file ownership overlap check
            overlap_msg = self._check_file_ownership_overlap(task)
            if overlap_msg is not None:
                raise ValueError(overlap_msg)
            self._index_remove(task)
            transition_task(task, TaskStatus.CLAIMED, actor="task_store", reason="claim_by_id")
            task.claimed_at = time.time()
            task.claimed_by_session = claimed_by_session
            task.claim_token = uuid.uuid4().hex
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            return task

    async def claim_batch(
        self,
        task_ids: list[str],
        agent_id: str,
        agent_role: str | None = None,
        claimed_by_session: str | None = None,
        tenant_id: str | None = None,
    ) -> tuple[list[str], list[str]]:
        """Atomically claim multiple tasks by ID with optional role matching.

        Tasks that are not in OPEN status are skipped and reported as failed.
        If agent_role is provided, tasks with mismatched roles are also
        reported as failed (not claimed).

        Args:
            task_ids: List of task identifiers to claim.
            agent_id: The agent claiming the tasks.
            agent_role: If set, only tasks with matching role can be claimed.
            claimed_by_session: Parent orchestrator session ID to record as claim owner.
            tenant_id: If set, tasks must belong to this tenant scope.
                Tasks outside the scope (including tasks that no longer
                exist or whose tenant has changed) are reported as failed.
                The check runs inside the lock so the authorization decision
                is atomic with the claim, eliminating a TOCTOU race against
                concurrent deletes or tenant rewrites.

        Returns:
            A tuple of (claimed_ids, failed_ids).
        """
        claimed: list[str] = []
        failed: list[str] = []
        normalized_tenant = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        async with self._lock:
            await self._require_claim_admission()
            for task_id in task_ids:
                task = self._tasks.get(task_id)
                if task is None or task.status != TaskStatus.OPEN or not self._dependencies_satisfied(task):
                    failed.append(task_id)
                    continue
                # Tenant authorization happens inside the lock so it cannot
                # be invalidated between check and claim by a concurrent
                # request mutating the task.
                if normalized_tenant is not None and task.tenant_id != normalized_tenant:
                    failed.append(task_id)
                    continue
                if agent_role is not None and task.role != agent_role:
                    failed.append(task_id)
                    continue
                # TASK-003: file ownership overlap check
                if self._check_file_ownership_overlap(task) is not None:
                    failed.append(task_id)
                    continue
                self._index_remove(task)
                transition_task(task, TaskStatus.CLAIMED, actor="task_store", reason=f"claim_batch by {agent_id}")
                task.claimed_at = time.time()
                task.assigned_agent = agent_id
                task.claimed_by_session = claimed_by_session
                task.claim_token = uuid.uuid4().hex
                task.version += 1
                self._index_add(task)
                await self._append_jsonl(self._task_to_record(task))
                claimed.append(task_id)
        return claimed, failed

    async def complete(
        self,
        task_id: str,
        result_summary: str,
        *,
        completion: WorkerCompletion | None = None,
        claim_token: str | None = None,
    ) -> Task:
        """Mark a task as done.

        Args:
            task_id: Task identifier.
            result_summary: Non-empty summary of what was done (diff or log reference).
            completion: Optional contract-validated completion payload
                (#2244). When provided, the payload, contract version, and
                validation outcome are persisted in ``task.metadata`` and
                recorded as an HMAC-chained audit event.
            claim_token: Execution-claim identity the reporter holds. When
                supplied it must still be the task's current claim, or nothing
                is written and :class:`ClaimFenceError` is raised. ``None`` is a
                pre-fence caller and is accepted unchanged.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            ClaimFenceError: If *claim_token* is not the task's current claim.
            EmptyCompletionError: If *result_summary* is empty.
                The task is auto-transitioned to ``FAILED`` with
                ``reason='completion missing summary'`` before this is
                raised, so the slot is released atomically and the
                watchdog does not need to intervene.  The HTTP layer
                maps this to a 422 response.
        """
        # when result_summary is empty/None, auto-fail the task
        # under the lock so the slot is freed atomically.  A caller that
        # bailed out of ``complete()`` previously left the task CLAIMED
        # until the watchdog flipped it, allowing a fresh agent to
        # duplicate work that was already committed.
        if not result_summary or not result_summary.strip():
            async with self._lock:
                task = self._tasks.get(task_id)
                if task is None:
                    raise KeyError(task_id)
                # Fenced before the auto-fail too: an empty summary from a dead
                # claim must not fail a task somebody else is now running.
                check_claim_fence(task, claim_token)
                # If the task is already in a terminal state, do not re-fail.
                if task.status in (
                    TaskStatus.DONE,
                    TaskStatus.FAILED,
                    TaskStatus.CANCELLED,
                    TaskStatus.CLOSED,
                    TaskStatus.REFUSED,
                    TaskStatus.STOP_REQ,
                ):
                    raise EmptyCompletionError(task_id, task)
                snapshot = self._claim_snapshot(task)
                self._index_remove(task)
                transition_task(
                    task,
                    TaskStatus.FAILED,
                    actor="task_store",
                    reason=_EMPTY_COMPLETION_REASON,
                )
                task.result_summary = _EMPTY_COMPLETION_REASON
                task.completed_at = time.time()
                task.version += 1
                self._index_add(task)
                completed_at = task.completed_at
                await self._append_jsonl(self._task_to_record(task))
                await self._append_archive(task, completed_at)
                # The slot this frees is a surrender, not a delivery: the
                # worker held the claim and produced nothing, so the ledger
                # needs the release half or the chain keeps naming it as the
                # holder of a task it never finished (#3037).
                self._record_release_receipt(
                    task,
                    snapshot,
                    release_path="fail_empty_completion",
                    reason=_EMPTY_COMPLETION_REASON,
                )
            raise EmptyCompletionError(task_id, task)

        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            # The fence is evaluated here, under the same lock as the
            # transition it guards. A caller that checked the task beforehand
            # can still be overtaken by a release-and-reclaim in the gap; this
            # position cannot.
            check_claim_fence(task, claim_token)

            if task.status == TaskStatus.STOP_REQ:
                raise IllegalTransitionError("task", task_id, task.status.value, TaskStatus.DONE.value)

            # Issue #4401: A planning/manager task that created zero child tasks has not
            # accomplished any work. It must fail rather than falsely reporting success.
            # Scoped to this task's own attempt (issue #4466) - see
            # ``_planning_yield_is_zero``.
            if task.role == "manager" and self._planning_yield_is_zero(task):
                snapshot = self._claim_snapshot(task)
                self._index_remove(task)
                transition_task(
                    task,
                    TaskStatus.FAILED,
                    actor="task_store",
                    reason=_ZERO_YIELD_PLANNING_REASON,
                )
                task.result_summary = _ZERO_YIELD_PLANNING_REASON
                task.completed_at = time.time()
                task.version += 1
                self._index_add(task)
                completed_at = task.completed_at
                await self._append_jsonl(self._task_to_record(task))
                await self._append_archive(task, completed_at)
                self._record_release_receipt(
                    task,
                    snapshot,
                    release_path="fail_zero_yield_planning",
                    reason=_ZERO_YIELD_PLANNING_REASON,
                )
                logger.warning(
                    "Planning task %s completed without creating child tasks; marked FAILED (%s).",
                    for_log(task_id),
                    _ZERO_YIELD_PLANNING_REASON,
                )
                return task

            self._index_remove(task)
            transition_task(task, TaskStatus.DONE, actor="task_store", reason="complete")
            task.result_summary = result_summary
            if completion is not None:
                from bernstein.core.tasks.contracts import WORKER_CONTRACT_VERSION

                task.metadata["worker_completion"] = completion.to_dict()
                task.metadata["contract_version"] = WORKER_CONTRACT_VERSION
                task.metadata["contract_validation"] = "valid"
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            await self._complete_parent_if_ready(task.parent_task_id)
            await self._cascade_unblock_dependency(task_id)
        if completion is not None:
            self._audit_contract_outcome(task_id, outcome="valid")
        return task

    async def close(self, task_id: str) -> Task:
        """Mark a verified task as closed (terminal success state).

        Transitions DONE -> CLOSED after janitor verification and merge.

        Args:
            task_id: Task identifier.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            _validate_task_transition(task, TaskStatus.CLOSED)
            self._index_remove(task)
            transition_task(task, TaskStatus.CLOSED, actor="task_store", reason="verified and closed")
            task.closed_at = time.time()
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            await self._cascade_unblock_dependency(task_id)
            return task

    async def wait_for_subtasks(self, task_id: str, subtask_count: int) -> Task:
        """Mark a parent task as waiting for its newly created subtasks."""
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            _validate_task_transition(task, TaskStatus.WAITING_FOR_SUBTASKS)
            self._index_remove(task)
            transition_task(
                task,
                TaskStatus.WAITING_FOR_SUBTASKS,
                actor="task_store",
                reason=f"split into {subtask_count} subtasks",
            )
            task.result_summary = f"Split into {subtask_count} subtasks"
            task.subtask_wait_started_at = time.time()
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            return task

    async def fail(
        self,
        task_id: str,
        reason: str,
        *,
        terminal_reason: str | None = None,
        claim_token: str | None = None,
    ) -> Task:
        """Mark a task as failed.

        Args:
            task_id: Task identifier.
            reason: Why it failed.
            terminal_reason: Optional machine-readable failure class
                (e.g. ``"contract_violation"``) persisted on the task.
            claim_token: Execution-claim identity the reporter holds; see
                :meth:`complete`. A late failure from the claim that is still
                current is accepted here even when the task already reads DONE
                -- that is the authorized correction, not a stale overwrite.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            ClaimFenceError: If *claim_token* is not the task's current claim.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            check_claim_fence(task, claim_token)
            _validate_task_transition(task, TaskStatus.FAILED)
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.FAILED, actor="task_store", reason=reason)
            task.result_summary = reason
            if terminal_reason is not None:
                task.terminal_reason = terminal_reason
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            self._record_release_receipt(task, snapshot, release_path="fail", reason=reason)
            await self._cascade_failed_dependency(task_id)
            return task

    async def fail_contract_violation(
        self, task_id: str, violation: ContractViolation, *, claim_token: str | None = None
    ) -> Task:
        """Fail a task whose terminal payload violated the completion contract.

        Distinct from a plain :meth:`fail` in that the contract version,
        validation outcome, and schema error path are persisted in
        ``task.metadata`` and recorded as an HMAC-chained audit event, so
        chain verification covers "this task's terminal payload was
        rejected against contract vX" (#2244).

        Args:
            task_id: Task identifier.
            violation: The schema violation raised by the contract parser.
            claim_token: Execution claim supplied with the invalid completion.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            ClaimFenceError: If another claim took over during validation.
            IllegalTransitionError: If the task cannot transition to FAILED.
        """
        from bernstein.core.tasks.contracts import WORKER_CONTRACT_VERSION

        reason = f"contract_violation: {violation.path}: {violation.message}"
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            check_claim_fence(task, claim_token)
            _validate_task_transition(task, TaskStatus.FAILED)
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.FAILED, actor="task_store", reason=reason)
            task.result_summary = reason
            task.terminal_reason = "contract_violation"
            task.metadata["contract_version"] = WORKER_CONTRACT_VERSION
            task.metadata["contract_validation"] = "violation"
            task.metadata["contract_error_path"] = violation.path
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            self._record_release_receipt(task, snapshot, release_path="fail_contract_violation", reason=reason)
            await self._cascade_failed_dependency(task_id)
        self._audit_contract_outcome(task_id, outcome="violation", schema_error_path=violation.path)
        return task

    async def refuse(self, task_id: str, refusal: WorkerRefusal, *, claim_token: str | None = None) -> Task:
        """Mark *task_id* as :class:`TaskStatus.REFUSED` with a typed refusal.

        Distinct from :meth:`fail`: REFUSED is the terminal state for a
        worker that reported - via the completion contract (#2244) - that
        the task cannot proceed as specified. The validated refusal
        payload, contract version, and validation outcome are persisted
        on the task record and recorded as an HMAC-chained audit event.

        Args:
            task_id: Task identifier.
            refusal: The validated refusal payload.
            claim_token: Execution-claim identity the reporter holds; see
                :meth:`complete`.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            ClaimFenceError: If *claim_token* is not the task's current claim.
            IllegalTransitionError: If the current status cannot
                transition to REFUSED (e.g. already terminal).
        """
        from bernstein.core.tasks.contracts import WORKER_CONTRACT_VERSION

        outcome = f"refused:{refusal.kind.value}"
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            check_claim_fence(task, claim_token)
            _validate_task_transition(task, TaskStatus.REFUSED)
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.REFUSED, actor="task_store", reason=refusal.detail)
            task.result_summary = refusal.detail
            task.terminal_reason = outcome
            task.metadata["refusal"] = refusal.to_dict()
            task.metadata["contract_version"] = WORKER_CONTRACT_VERSION
            task.metadata["contract_validation"] = outcome
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            self._record_release_receipt(task, snapshot, release_path="refuse", reason=outcome)
            await self._cascade_failed_dependency(task_id)
        self._audit_contract_outcome(task_id, outcome=outcome)
        return task

    async def create_refusal_follow_ups(self, parent: Task, refusal: WorkerRefusal) -> list[Task]:
        """Create the deterministic follow-up task set for a scope_exceeded refusal.

        Task ids are content-addressed (see
        :func:`bernstein.core.tasks.contracts.derive_follow_up_specs`), so
        the same refusal payload always yields the same follow-up set and a
        redelivered refusal is a no-op for ids that already exist.

        Args:
            parent: The refused task the split derives from.
            refusal: Validated refusal; non-``scope_exceeded`` kinds
                yield an empty list.

        Returns:
            The newly created follow-up tasks (existing ids are skipped).
        """
        from bernstein.core.tasks.contracts import WORKER_CONTRACT_VERSION, derive_follow_up_specs

        specs = derive_follow_up_specs(parent.id, refusal)
        created: list[Task] = []
        async with self._lock:
            for spec in specs:
                if spec.task_id in self._tasks:
                    continue
                task = Task(
                    id=spec.task_id,
                    title=spec.title,
                    description=spec.description,
                    role=parent.role,
                    priority=parent.priority,
                    scope=parent.scope,
                    complexity=parent.complexity,
                    parent_task_id=parent.id,
                    tenant_id=parent.tenant_id,
                    cell_id=parent.cell_id,
                    repo=parent.repo,
                    batch_eligible=False,
                    metadata={
                        "origin": "scope_exceeded_split",
                        "refused_task_id": parent.id,
                        "contract_version": WORKER_CONTRACT_VERSION,
                    },
                )
                self._tasks[task.id] = task
                self._index_add(task)
                self._parent_index_add(task)
                await self._append_jsonl(self._task_to_record(task))
                self._notify_task_created(task)
                created.append(task)
        if created:
            logger.info(
                "Refusal split created %d follow-up task(s) for %s",
                len(created),
                sanitize_log(parent.id),
            )
        return created

    def _audit_contract_outcome(self, task_id: str, *, outcome: str, schema_error_path: str = "") -> None:
        """Record a contract-validation outcome in the HMAC-chained audit log.

        Best-effort: audit is additive, so a missing or failing audit log
        never blocks the task mutation that already happened.
        """
        from bernstein.core.tasks.contracts import WORKER_CONTRACT_VERSION
        from bernstein.core.tasks.lifecycle import get_audit_log

        audit = get_audit_log()
        if audit is None:
            return
        details: dict[str, Any] = {
            "contract_version": WORKER_CONTRACT_VERSION,
            "outcome": outcome,
        }
        if schema_error_path:
            details["schema_error_path"] = schema_error_path
        try:
            audit.log(
                event_type="task.contract_validation",
                actor="task_store",
                resource_type="task",
                resource_id=task_id,
                details=details,
            )
        except OSError as exc:
            logger.warning("Contract audit event write failed for %s: %s", for_log(task_id), exc)

    async def reopen(self, task_id: str, reason: str, *, dispatch_tier: DispatchTier | None = None) -> Task:
        """Reopen a done task that failed janitor verification.

        Transitions DONE -> OPEN so the SAME task (same id) is re-claimed and
        re-attempted - no new task is created. Increments
        ``metadata['janitor_reopen_count']`` so the orchestrator can bound the
        number of reopen cycles before permanent failure.

        Args:
            task_id: Task identifier.
            reason: Why the task is being reopened (e.g. failed janitor signals).
            dispatch_tier: Explicit backend tier; omission preserves the current value.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            IllegalTransitionError: If the task is not in DONE status.
        """
        if dispatch_tier is not None:
            dispatch_tier = DispatchTier(dispatch_tier)
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            _validate_task_transition(task, TaskStatus.OPEN)
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.OPEN, actor="task_store", reason=reason)
            reopen_count = int(task.metadata.get("janitor_reopen_count", 0) or 0) + 1
            task.metadata["janitor_reopen_count"] = reopen_count
            if dispatch_tier is not None:
                task.metadata["dispatch_tier_transition"] = {
                    "old": task.dispatch_tier.value,
                    "new": dispatch_tier.value,
                    "reason": reason,
                }
                task.dispatch_tier = dispatch_tier
            task.claimed_at = None
            task.claimed_by_session = None
            task.claim_token = None
            task.assigned_agent = None
            task.completed_at = None
            task.result_summary = None
            task.priority = 0
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            self._record_release_receipt(task, snapshot, release_path="reopen", reason=reason)
            logger.info(
                "task.reopen: task_id=%s reopen_count=%d reason=%s",
                for_log(task_id),
                reopen_count,
                for_log(reason),
            )
            return task

    async def release(self, task_id: str, reason: str = "") -> Task:
        """Release an in-flight task back to OPEN so another node can claim it.

        Distinct from :meth:`fail` (terminal FAILED) and :meth:`reopen`
        (DONE -> OPEN): this returns a CLAIMED/IN_PROGRESS task to the pool
        without marking it failed. It exists for the case where a worker claims
        a task but cannot start its agent -- e.g. the workspace is unusable or
        the adapter spawn fails -- so the task must not be stranded in CLAIMED
        with no live agent (#3018).

        Unlike :meth:`force_claim`, the original priority is preserved, so a
        released task does not jump ahead of untried work; it simply becomes
        claimable again by any node.

        Args:
            task_id: Task identifier.
            reason: Why the task is being released (audited on the transition).

        Returns:
            The updated Task (now OPEN).

        Raises:
            KeyError: If task_id does not exist.
            IllegalTransitionError: If the task is not CLAIMED or IN_PROGRESS.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            # Validate the transition *before* mutating the index so an illegal
            # release (e.g. the task is already OPEN or terminal) cannot leave
            # the task de-indexed. Only in-flight tasks can be released.
            if task.status not in (TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS):
                raise IllegalTransitionError("task", task.id, task.status.value, TaskStatus.OPEN.value)
            # Read the claim off the task before the transition clears it: this
            # path returns the task to the pool, so it is a surrender and needs
            # the matching task.release_receipt (#3037).
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(
                task,
                TaskStatus.OPEN,
                actor="task_store",
                reason=reason or "released_to_pool",
            )
            task.claimed_at = None
            task.claimed_by_session = None
            task.claim_token = None
            task.assigned_agent = None
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            self._record_release_receipt(
                task,
                snapshot,
                release_path="release",
                reason=reason or "released_to_pool",
            )
            logger.info(
                "task.release: task_id=%s reason=%s",
                for_log(task_id),
                for_log(reason or "released_to_pool"),
            )
            return task

    async def abandon(
        self,
        task_id: str,
        reason: str,
        detail: str = "",
        *,
        adapter: str = "",
        agent_id: str = "",
        cost_to_date_usd: float = 0.0,
    ) -> Task:
        """Mark *task_id* as :class:`TaskStatus.ABANDONED` and record a ledger row.

        Distinct from :meth:`fail`. ABANDONED is a terminal status that
        agents reach voluntarily after deciding the task cannot be
        finished honestly (#1350). Downstream tasks that depend on this
        one cascade to :class:`TaskStatus.BLOCKED_BY_ABANDON` so the
        dependency scanner stops waiting for an output that will never
        arrive.

        Args:
            task_id: Task identifier.
            reason: One of the :class:`AbandonReason` enum values (string
                form). Unknown values raise :class:`ValueError`.
            detail: Free-form human-readable rationale.
            adapter: Adapter/CLI label that originated the call.
            agent_id: Adapter session identifier.
            cost_to_date_usd: Cost accumulated on the task so far.

        Returns:
            The updated :class:`Task`.

        Raises:
            KeyError: If ``task_id`` is unknown.
            ValueError: If *reason* is not a valid :class:`AbandonReason`.
            IllegalTransitionError: If the current task status cannot
                transition to ``ABANDONED`` (e.g. already terminal).
        """
        # Import locally to avoid bootstrapping the abandon module at
        # task_store_core import time (keeps module-import cost flat).
        from bernstein.core.tasks.abandon import (
            AbandonmentLedger,
            new_abandonment,
        )

        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            # Coerce reason early so we surface a ValueError before any
            # state mutation. ``new_abandonment`` calls ``coerce`` too,
            # but doing it here means a bad reason never partial-writes.
            row = new_abandonment(
                task_id=task_id,
                reason=reason,
                detail=detail,
                role=task.role,
                adapter=adapter,
                agent_id=agent_id,
                cost_to_date_usd=cost_to_date_usd,
                attempts=task.retry_count,
            )

            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.ABANDONED, actor="task_store", reason=detail or reason)
            task.result_summary = detail or reason
            task.terminal_reason = row.reason.value
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            self._record_release_receipt(
                task,
                snapshot,
                release_path="abandon",
                reason=row.reason.value,
            )

            # Cascade: downstream tasks waiting on this one move to
            # BLOCKED_BY_ABANDON so consumers stop waiting forever. A
            # downstream can be CLAIMED or IN_PROGRESS under a different node
            # than the one that abandoned the upstream, so this loop ends
            # claims it never granted and owes each one a receipt (#3037).
            for downstream in list(self._tasks.values()):
                if task_id not in downstream.depends_on:
                    continue
                if downstream.status not in {
                    TaskStatus.OPEN,
                    TaskStatus.CLAIMED,
                    TaskStatus.IN_PROGRESS,
                    TaskStatus.WAITING_FOR_SUBTASKS,
                }:
                    continue
                downstream_snapshot = self._claim_snapshot(downstream)
                self._index_remove(downstream)
                try:
                    transition_task(
                        downstream,
                        TaskStatus.BLOCKED_BY_ABANDON,
                        actor="task_store",
                        reason=f"upstream {task_id} abandoned: {row.reason.value}",
                    )
                except IllegalTransitionError:
                    # Restore index entry - leave downstream untouched.
                    self._index_add(downstream)
                    continue
                downstream.result_summary = f"upstream {task_id} abandoned"
                downstream.version += 1
                self._index_add(downstream)
                await self._append_jsonl(self._task_to_record(downstream))
                self._record_release_receipt(
                    downstream,
                    downstream_snapshot,
                    release_path="abandon_cascade",
                    reason=f"upstream {task_id} abandoned: {row.reason.value}",
                )

            # Ledger write is last so the in-memory state is the source
            # of truth even when the ledger file is read-only / OOS.
            ledger = AbandonmentLedger(self._sdd_dir)
            try:
                ledger.append(row)
            except OSError as exc:
                logger.warning("Abandonment ledger write failed for %s: %s", task_id, exc)
            return task

    async def block(self, task_id: str, reason: str) -> Task:
        """Mark a task as blocked (requires human intervention).

        Args:
            task_id: Task identifier.
            reason: Why the task is blocked.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            _validate_task_transition(task, TaskStatus.BLOCKED)
            self._index_remove(task)
            transition_task(task, TaskStatus.BLOCKED, actor="task_store", reason=reason)
            task.result_summary = reason
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            return task

    async def suspend_for_rendezvous(self, task_id: str, open_entry_hash: str) -> TaskStatus:
        """Persist cooperative suspension and return the state to restore.

        This is deliberately smaller than :func:`park_task`: the worker,
        process and sandbox remain allocated.  The referenced mailbox open
        entry is the durable reason for the state change.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            resume_status = task.status
            if resume_status not in {TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS}:
                raise ValueError(f"task {task_id!r} cannot ask while {resume_status.value}")
            self._index_remove(task)
            transition_task(
                task,
                TaskStatus.SUSPENDED,
                actor="mailbox_rendezvous",
                reason=open_entry_hash,
            )
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            self._notify_task_updated(task)
            return resume_status

    async def resume_from_rendezvous(
        self,
        task_id: str,
        *,
        resume_status: TaskStatus,
        close_entry_hash: str,
    ) -> Task:
        """Persist cooperative resumption after a mailbox close is observed."""
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.status != TaskStatus.SUSPENDED:
                raise ValueError(f"task {task_id!r} is not suspended")
            if resume_status not in {TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS}:
                raise ValueError(f"invalid rendezvous resume status {resume_status.value!r}")
            self._index_remove(task)
            if resume_status == TaskStatus.CLAIMED:
                transition_task(
                    task,
                    TaskStatus.CLAIMED,
                    actor="mailbox_rendezvous",
                    reason=close_entry_hash,
                )
            elif resume_status == TaskStatus.IN_PROGRESS:
                transition_task(
                    task,
                    TaskStatus.IN_PROGRESS,
                    actor="mailbox_rendezvous",
                    reason=close_entry_hash,
                )
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            self._notify_task_updated(task)
            return task

    async def recover_rendezvous_wait(
        self,
        task_id: str,
        *,
        resume_status: TaskStatus,
        open_entry_hash: str,
    ) -> Task:
        """Restore a cooperative waiter after its live wait exits abnormally.

        No mailbox close is invented here.  The referenced open remains
        unresolved in the authoritative mailbox chain; this transition only
        prevents a cancelled or locally failed request from retaining the
        task's live claim in ``SUSPENDED`` forever.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.status != TaskStatus.SUSPENDED:
                raise ValueError(f"task {task_id!r} is not suspended")
            if resume_status not in {TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS}:
                raise ValueError(f"invalid rendezvous recovery status {resume_status.value!r}")
            self._index_remove(task)
            if resume_status == TaskStatus.CLAIMED:
                transition_task(
                    task,
                    TaskStatus.CLAIMED,
                    actor="mailbox_rendezvous_recovery",
                    reason=open_entry_hash,
                )
            elif resume_status == TaskStatus.IN_PROGRESS:
                transition_task(
                    task,
                    TaskStatus.IN_PROGRESS,
                    actor="mailbox_rendezvous_recovery",
                    reason=open_entry_hash,
                )
            task.version += 1
            self._index_add(task)
            await self._append_jsonl(self._task_to_record(task))
            self._notify_task_updated(task)
            return task

    async def _complete_parent_if_ready(self, parent_task_id: str | None) -> None:
        """Complete a waiting ancestor chain when all descendant subtasks are done.

        Walks up the ``parent_task_id`` chain iteratively (not recursively) and
        promotes each ancestor to ``DONE`` as long as it is ``WAITING_FOR_SUBTASKS``
        and every direct child is already ``DONE``. The iterative form avoids
        re-entering ``self._lock`` (``asyncio.Lock`` is not re-entrant) and the
        ``visited`` set guards against parent_task_id cycles from bad data.

        Fix for previously only the immediate parent was promoted, so
        a grandparent G never bubbled up and stayed ``WAITING_FOR_SUBTASKS``
        until timeout escalation forced it to ``BLOCKED``.
        """
        current_id = parent_task_id
        visited: set[str] = set()
        while current_id is not None and current_id not in visited:
            visited.add(current_id)
            parent = self._tasks.get(current_id)
            if parent is None or parent.status != TaskStatus.WAITING_FOR_SUBTASKS:
                return
            subtasks = [task for task in self._tasks.values() if task.parent_task_id == current_id]
            if not subtasks or any(task.status != TaskStatus.DONE for task in subtasks):
                return
            self._index_remove(parent)
            transition_task(
                parent,
                TaskStatus.DONE,
                actor="task_store",
                reason="all subtasks completed",
            )
            parent.result_summary = f"Completed via {len(subtasks)} subtasks"
            parent.completed_at = time.time()
            parent.version += 1
            self._index_add(parent)
            completed_at = parent.completed_at
            await self._append_jsonl(self._task_to_record(parent))
            await self._append_archive(parent, completed_at)
            # Bubble up: attempt to complete this task's own parent.
            current_id = parent.parent_task_id

    async def add_progress(self, task_id: str, message: str, percent: int) -> Task:
        """Append an intermediate progress update to a task.

        Args:
            task_id: Task identifier.
            message: Human-readable progress message.
            percent: Completion percentage (0-100).

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            entry: ProgressEntry = {"timestamp": time.time(), "message": message, "percent": percent}
            progress: list[ProgressEntry] = cast("list[ProgressEntry]", task.progress_log)  # type: ignore[reportUnknownMemberType]
            progress.append(entry)
            # durably record the entry so progress history survives
            # a server crash.  I/O happens inside the lock (like
            # ``_append_jsonl``) to preserve ordering with in-memory state.
            await asyncio.to_thread(
                self._append_progress_record,
                task_id,
                {
                    "kind": "entry",
                }
                | entry,
            )
            return task

    def add_snapshot(
        self,
        task_id: str,
        files_changed: int,
        tests_passing: int,
        errors: int,
        last_file: str,
    ) -> ProgressSnapshot:
        """Store a progress snapshot for a task (last 10 kept).

        Args:
            task_id: Task identifier.
            files_changed: Number of files modified since agent start.
            tests_passing: Number of tests currently passing (-1 = unknown).
            errors: Number of active errors / compilation failures.
            last_file: Last file the agent was editing.

        Returns:
            The new ProgressSnapshot.
        """
        snap = ProgressSnapshot(
            timestamp=time.time(),
            files_changed=files_changed,
            tests_passing=tests_passing,
            errors=errors,
            last_file=last_file,
        )
        q = self._progress_snapshots.setdefault(task_id, deque(maxlen=10))
        q.append(snap)
        # persist alongside progress entries so snapshot history
        # is recovered after a crash.  Keeping snapshots and entries in the
        # same file simplifies replay (one pass per task).
        self._append_progress_record(
            task_id,
            {
                "kind": "snapshot",
                "timestamp": snap.timestamp,
                "files_changed": snap.files_changed,
                "tests_passing": snap.tests_passing,
                "errors": snap.errors,
                "last_file": snap.last_file,
            },
        )
        return snap

    def get_snapshots(self, task_id: str) -> list[ProgressSnapshot]:
        """Return stored progress snapshots for a task, oldest-first.

        Args:
            task_id: Task identifier.

        Returns:
            List of ProgressSnapshot objects (up to 10), oldest-first.
        """
        return list(self._progress_snapshots.get(task_id, deque()))

    async def cancel(self, task_id: str, reason: str) -> Task:
        """Cancel a task that has not yet finished.

        Args:
            task_id: Task identifier.
            reason: Why it was cancelled.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            ValueError: If the task is in a terminal state (done, failed, cancelled).
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            _cancellable = {
                TaskStatus.OPEN,
                TaskStatus.CLAIMED,
                TaskStatus.IN_PROGRESS,
                TaskStatus.BLOCKED,
                TaskStatus.WAITING_FOR_SUBTASKS,
                TaskStatus.SUSPENDED,
                TaskStatus.PLANNED,
            }
            if task.status not in _cancellable:
                raise ValueError(f"Task '{task_id}' cannot be cancelled from status '{task.status.value}'")
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.CANCELLED, actor="task_store", reason=reason)
            task.result_summary = reason
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            self._record_release_receipt(task, snapshot, release_path="cancel", reason=reason)
            await self._cascade_failed_dependency(task_id)
            return task

    # -- TASK-002: WAITING_FOR_SUBTASKS timeout with escalation ---------------

    SUBTASK_WAIT_TIMEOUT_S: float = _TASK_DEFAULTS.subtask_wait_timeout_s

    async def check_subtask_timeouts(
        self,
        timeout_s: float | None = None,
    ) -> list[Task]:
        """Find WAITING_FOR_SUBTASKS tasks that have exceeded their timeout.

        Timed-out tasks are transitioned to BLOCKED and tagged for escalation
        (``result_summary`` is set to an escalation message).

        Args:
            timeout_s: Override for the default timeout in seconds.

        Returns:
            List of tasks that were escalated due to timeout.
        """
        threshold = timeout_s if timeout_s is not None else self.SUBTASK_WAIT_TIMEOUT_S
        now = time.time()
        escalated: list[Task] = []

        async with self._lock:
            waiting = list(self._by_status.get(TaskStatus.WAITING_FOR_SUBTASKS, {}).values())
            for task in waiting:
                wait_start = task.subtask_wait_started_at or task.created_at
                if now - wait_start < threshold:
                    continue
                self._index_remove(task)
                transition_task(
                    task,
                    TaskStatus.BLOCKED,
                    actor="task_store",
                    reason=f"subtask wait timeout after {threshold:.0f}s",
                )
                task.result_summary = (
                    f"ESCALATION: subtask wait exceeded {threshold:.0f}s - "
                    "requires manager review or human intervention"
                )
                task.version += 1
                self._index_add(task)
                await self._append_jsonl(self._task_to_record(task))
                escalated.append(task)

        return escalated

    # -- TASK-003: File ownership validation before claim -------------------

    def _check_file_ownership_overlap(
        self,
        task: Task,
    ) -> str | None:
        """Check if a task's owned_files overlap with any active (claimed/in-progress) task.

        Args:
            task: Task about to be claimed.

        Returns:
            Error message describing the conflict, or None if no overlap.
        """
        if not task.owned_files:
            return None

        task_files = set(task.owned_files)
        for active_status in (TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS):
            for other in self._by_status.get(active_status, {}).values():
                if other.id == task.id:
                    continue
                other_files = set(other.owned_files)
                overlap = task_files & other_files
                if overlap:
                    return f"File ownership conflict: {', '.join(sorted(overlap))} already claimed by task {other.id!r}"
        return None

    # -- TASK-005: Cascading cancellation for subtasks ----------------------

    async def cancel_cascade(self, task_id: str, reason: str, *, cooperative: bool = False) -> list[Task]:
        """Cancel a task and all of its descendant subtasks.

        Walks the subtask tree (``parent_task_id`` references) and cancels
        every non-terminal descendant.  The root task itself is also cancelled.

        Args:
            task_id: Root task identifier.
            reason: Why the tree is being cancelled.
            cooperative: Keep active worker claims until stop confirmation.

        Returns:
            List of tasks cancelled or awaiting cooperative stop confirmation.

        Raises:
            KeyError: If *task_id* does not exist.
        """
        cancelled: list[Task] = []
        stopping: list[Task] = []
        async with self._lock:
            root = self._tasks.get(task_id)
            if root is None:
                raise KeyError(task_id)

            # Collect all descendants via BFS
            to_cancel: list[str] = [task_id]
            idx = 0
            while idx < len(to_cancel):
                parent_id = to_cancel[idx]
                idx += 1
                for t in self._tasks.values():
                    if t.parent_task_id == parent_id and t.id not in to_cancel:
                        to_cancel.append(t.id)

            # Cancel each in BFS order (parent before children)
            cancellable = {
                TaskStatus.OPEN,
                TaskStatus.CLAIMED,
                TaskStatus.IN_PROGRESS,
                TaskStatus.BLOCKED,
                TaskStatus.WAITING_FOR_SUBTASKS,
                TaskStatus.SUSPENDED,
                TaskStatus.PLANNED,
            }
            for tid in to_cancel:
                task = self._tasks.get(tid)
                if task is None or task.status not in cancellable:
                    continue
                cascade_reason = reason if tid == task_id else f"parent {task_id} cancelled: {reason}"
                if cooperative and task.status in {TaskStatus.CLAIMED, TaskStatus.IN_PROGRESS}:
                    self._index_remove(task)
                    transition_task(task, TaskStatus.STOP_REQ, actor="task_store", reason=cascade_reason)
                    task.result_summary = f"stop requested: {reason}"
                    task.version += 1
                    self._index_add(task)
                    await self._append_jsonl(self._task_to_record(task))
                    stopping.append(task)
                    continue
                snapshot = self._claim_snapshot(task)
                self._index_remove(task)
                transition_task(
                    task,
                    TaskStatus.CANCELLED,
                    actor="task_store",
                    reason=cascade_reason,
                )
                task.result_summary = reason if tid == task_id else f"Cascade: parent {task_id} cancelled"
                task.completed_at = time.time()
                task.version += 1
                self._index_add(task)
                completed_at = task.completed_at
                await self._append_jsonl(self._task_to_record(task))
                await self._append_archive(task, completed_at)
                self._record_release_receipt(
                    task,
                    snapshot,
                    release_path="cancel_cascade",
                    reason=cascade_reason,
                )
                cancelled.append(task)

            # Dependents are stranded after the whole subtree is cancelled,
            # not per task inside the loop. A dependent that is itself a
            # descendant must be cancelled by the walk above rather than
            # marked blocked first: ``cancellable`` does not include
            # ``BLOCKED_BY_FAILED_DEP``, so an early mark would make the
            # cascade skip it and a subtask would end in the wrong terminal
            # status. Seeding one walk with the whole set also means a task
            # depending on two cancelled tasks records a single nearest cause.
            if cancelled:
                await self._cascade_failed_dependency(*(t.id for t in cancelled))

        return cancelled + stopping

    async def confirm_stop(self, task_id: str, reason: str) -> Task:
        """Release a cooperative stop's held claim after worker acknowledgement."""
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.status != TaskStatus.STOP_REQ:
                raise ValueError(f"Task '{task_id}' is not awaiting stop confirmation (status '{task.status.value}')")
            snapshot = self._claim_snapshot(task)
            self._index_remove(task)
            transition_task(task, TaskStatus.CANCELLED, actor="task_store", reason=reason)
            task.result_summary = reason or "stop confirmed"
            task.completed_at = time.time()
            task.version += 1
            self._index_add(task)
            completed_at = task.completed_at
            await self._append_jsonl(self._task_to_record(task))
            await self._append_archive(task, completed_at)
            self._record_release_receipt(task, snapshot, release_path="stop_confirmed", reason=reason)
            await self._cascade_failed_dependency(task_id)
            return task

    async def update(
        self,
        task_id: str,
        role: str | None,
        priority: int | None,
        model: str | None = None,
        cli: str | None = None,
        meta_messages: list[str] | None = None,
        escalation_ladder_step: int | None = None,
        escalation_ladder_attempts: int | None = None,
    ) -> Task:
        """Update mutable task fields (role, priority, model) - manager corrections.

        Only open or failed tasks can be reassigned; claimed/in-progress tasks
        are left to finish before the new assignment takes effect.

        ``cli``, ``meta_messages`` and the two ladder-position fields persist
        an escalation hop onto the retry task (issue #4855). The position is
        written under its own metadata keys; no other metadata is touched.

        Args:
            task_id: Task identifier.
            role: New role if provided.
            priority: New priority if provided.
            model: New model id if provided. Stored unmodified.
            cli: Adapter name for the new model, when the ladder step names one.
            meta_messages: Replacement operational nudges, including the
                escalation-context line.
            escalation_ladder_step: Ladder rung the retry task runs on.
            escalation_ladder_attempts: Attempts already spent on that rung.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            role_changed = role is not None and role != task.role
            priority_changed = priority is not None and priority != task.priority
            if role_changed or priority_changed:
                # Role and priority are both inputs to the priority heap / role
                # index; any change requires re-indexing so the heap entry
                # reflects the new key.  A stale (old_priority, id) entry may
                # remain in the old heap - claim_next lazy-deletes it on pop
                # by comparing against the live task.priority.
                self._index_remove(task)
                if role_changed:
                    task.role = cast("str", role)
                if priority_changed:
                    task.priority = cast("int", priority)
                self._index_add(task)
            if model is not None:
                task.model = model
            if cli is not None:
                task.cli = cli
            if meta_messages is not None:
                task.meta_messages = list(meta_messages)
            from bernstein.core.routing.escalation_ladder import (
                LADDER_ATTEMPTS_METADATA_KEY,
                LADDER_STEP_METADATA_KEY,
            )

            if escalation_ladder_step is not None:
                task.metadata[LADDER_STEP_METADATA_KEY] = escalation_ladder_step
            if escalation_ladder_attempts is not None:
                task.metadata[LADDER_ATTEMPTS_METADATA_KEY] = escalation_ladder_attempts
            task.version += 1
            await self._append_jsonl(self._task_to_record(task))
            return task

    async def prioritize(self, task_id: str) -> Task:
        """Set a task's priority to 0 (highest) so it is claimed next.

        Works on any non-terminal task (open, claimed, in_progress).

        Args:
            task_id: Task identifier.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.priority != 0:
                # Re-index so the priority heap learns about the new priority.
                # The old (priority, id) heap entry is lazy-deleted on pop.
                self._index_remove(task)
                task.priority = 0
                self._index_add(task)
            task.version += 1
            await self._append_jsonl(self._task_to_record(task))
            return task

    async def force_claim(self, task_id: str) -> Task:
        """Force a task back to open with priority 0 so it is claimed immediately.

        If the task is already open its priority is set to 0 and it stays open.
        If it is in a terminal state (done, failed, cancelled) it is returned
        unchanged - only open/claimed/in_progress tasks can be force-claimed.

        Args:
            task_id: Task identifier.

        Returns:
            The updated Task.

        Raises:
            KeyError: If task_id does not exist.
            ValueError: If the task is in a terminal state and cannot be re-queued.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            terminal = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REFUSED}
            if task.status in terminal:
                raise ValueError(
                    f"Task '{task_id}' is in terminal state '{task.status.value}' and cannot be force-claimed"
                )
            if task.status != TaskStatus.OPEN:
                _validate_task_transition(task, TaskStatus.OPEN)
            snapshot = self._claim_snapshot(task)
            # Set priority *before* re-indexing so the heap entry carries the
            # final priority - otherwise the pushed (old_priority, id) tuple
            # diverges from task.priority and claim_next will skip it as
            # lazy-deleted (or, worse, pop it at the wrong priority).
            if task.status != TaskStatus.OPEN:
                # Reset claimed/in_progress back to open
                self._index_remove(task)
                transition_task(task, TaskStatus.OPEN, actor="task_store", reason="force_claim")
                task.priority = 0
                task.claimed_by_session = None  # Clear ownership before re-indexing
                self._index_add(task)
            elif task.priority != 0 or task.claimed_by_session is not None:
                # Already OPEN - re-index to refresh heap/session buckets.
                self._index_remove(task)
                task.priority = 0
                task.claimed_by_session = None  # Clear ownership before re-indexing
                self._index_add(task)
            task.claimed_at = None  # Clear claim timestamp on force-claim
            task.claim_token = None
            task.version += 1
            await self._append_jsonl(self._task_to_record(task))
            self._record_release_receipt(task, snapshot, release_path="force_claim", reason="force_claim")
            return task

    # -- query / listing (delegated from task_store_index) ------------------

    def list_tasks(
        self,
        status: str | None = None,
        cell_id: str | None = None,
        tenant_id: str | None = None,
        claimed_by_session: str | None = None,
        parent_session_id: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[Task]:
        """Return all tasks, optionally filtered by status, cell_id, and/or claim owner.

        When status='open', tasks whose dependencies are not all done are
        excluded (they are not yet available for agents to pick up).

        Args:
            status: If provided, only tasks with this status are returned.
            cell_id: If provided, only tasks in this cell are returned.
            tenant_id: If provided, only tasks in this tenant are returned.
            claimed_by_session: If provided, only tasks claimed by this
                parent session are returned.
            parent_session_id: If provided, only tasks whose ``parent_session_id``
                matches (tasks scoped to this coordinator session) are returned.
            limit: If provided, return at most this many tasks after filtering.
                Pushed into the store so routes (#1727 pagination, export, costs)
                no longer slice in Python.
            offset: If provided, skip this many tasks after filtering. Combine
                with ``limit`` for paginated iteration.

        Returns:
            List of matching tasks.
        """
        # Choose the smallest seed collection: when status is supplied, the
        # by-status index is already partitioned, otherwise walk all tasks.
        if status is not None:
            try:
                ts = TaskStatus(status)
                seed: list[Task] = list(self._by_status[ts].values())
            except ValueError:
                return []
        else:
            seed = list(self._tasks.values())

        # Resolve filter constants once; previously each pass recomputed them
        # (or normalized strings) on every iteration.
        normalized_tenant = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        check_open_deps = status == "open"

        # Single-pass filter: evaluate every predicate together so we walk
        # the task list once instead of rebuilding it N times.
        filtered = [
            t
            for t in seed
            if (cell_id is None or t.cell_id == cell_id)
            and (normalized_tenant is None or t.tenant_id == normalized_tenant)
            and (claimed_by_session is None or t.claimed_by_session == claimed_by_session)
            and (parent_session_id is None or t.parent_session_id == parent_session_id)
            and (not check_open_deps or self._dependencies_satisfied(t))
        ]

        if offset is limit is None:
            return filtered

        start = max(0, offset) if offset is not None else 0
        if limit is None:
            return filtered[start:]
        end = start + max(0, limit)
        return filtered[start:end]

    def count_tasks(
        self,
        status: str | None = None,
        cell_id: str | None = None,
        tenant_id: str | None = None,
        claimed_by_session: str | None = None,
        parent_session_id: str | None = None,
    ) -> int:
        """Return task count, optionally filtered, without materialising task lists.

        Args:
            status: If provided, only count tasks with this status.
            cell_id: If provided, only count tasks in this cell.
            tenant_id: If provided, only count tasks in this tenant.
            claimed_by_session: If provided, only count tasks claimed by this session.
            parent_session_id: If provided, only count tasks scoped to this parent session.

        Returns:
            Number of matching tasks.
        """
        if status is not None:
            try:
                ts = TaskStatus(status)
                seed: list[Task] = list(self._by_status[ts].values())
            except ValueError:
                return 0
        else:
            seed = list(self._tasks.values())

        normalized_tenant = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        check_open_deps = status == "open"

        count = 0
        for t in seed:
            if (
                (cell_id is None or t.cell_id == cell_id)
                and (normalized_tenant is None or t.tenant_id == normalized_tenant)
                and (claimed_by_session is None or t.claimed_by_session == claimed_by_session)
                and (parent_session_id is None or t.parent_session_id == parent_session_id)
                and (not check_open_deps or self._dependencies_satisfied(t))
            ):
                count += 1
        return count

    def count_by_status(self, tenant_id: str | None = None) -> dict[str, int]:
        """Return task counts per status without materialising task lists.

        This is O(N) in the worst case when tenant filtering is applied, but
        avoids serialising full task bodies - ideal for the /tasks/counts
        endpoint that the orchestrator polls every tick.

        Args:
            tenant_id: If provided, only count tasks belonging to this tenant.

        Returns:
            Dict mapping status name -> count, plus a ``total`` key.
        """
        if tenant_id is not None:
            normalized = normalize_tenant_id(tenant_id)
            counts: dict[str, int] = {}
            total = 0
            for ts, bucket in self._by_status.items():
                n = sum(1 for t in bucket.values() if t.tenant_id == normalized)
                counts[ts.value] = n
                total += n
            counts["total"] = total
            return counts

        counts = {ts.value: len(bucket) for ts, bucket in self._by_status.items()}
        counts["total"] = len(self._tasks)
        return counts

    def get_task(self, task_id: str) -> Task | None:
        """Look up a single task by id."""
        return self._tasks.get(task_id)

    def update_task_priority(self, task_id: str, new_priority: int, version: int) -> Task | None:
        """Update task priority with optimistic locking.

        Args:
            task_id: Task identifier.
            new_priority: New priority value.
            version: Expected version for optimistic locking.

        Returns:
            Updated Task, or None if not found or version mismatch.
        """
        task = self._tasks.get(task_id)
        if task is None:
            return None

        if task.version != version:
            return None

        if task.priority != new_priority:
            # Refresh heap entry - the old (priority, id) tuple is lazy-deleted
            # on pop via the priority mismatch check in claim_next.
            self._index_remove(task)
            task.priority = new_priority
            self._index_add(task)
        task.version += 1

        return task

    # -- agents / heartbeats ------------------------------------------------

    def heartbeat(
        self,
        agent_id: str,
        role: str,
        status: Literal["starting", "working", "idle", "dead"],
        *,
        tenant_id: str | None = None,
    ) -> float:
        """Record agent heartbeat.

        Args:
            agent_id: Unique agent identifier.
            role: Agent's role.
            status: Agent's self-reported status.
            tenant_id: Optional owning tenant identifier to bind onto the session.

        Returns:
            Server timestamp of the heartbeat.
        """
        now = time.time()
        if agent_id in self._agents:
            agent = self._agents[agent_id]
            agent.heartbeat_ts = now
            if agent.status != status:
                try:
                    transition_agent(agent, status, actor="heartbeat", reason=f"agent {agent_id} self-report")
                except IllegalTransitionError:
                    logger.warning(
                        "Ignoring illegal heartbeat transition %s -> %s for %s",
                        for_log(str(agent.status)),
                        for_log(str(status)),
                        for_log(agent_id),
                    )
        else:
            self._agents[agent_id] = AgentSession(
                id=agent_id,
                role=role,
                heartbeat_ts=now,
                status=status,
                tenant_id=tenant_id,
            )
        return now

    def stale_agents(self, threshold_s: float = 60.0) -> list[AgentSession]:
        """Return agents whose last heartbeat is older than *threshold_s*."""
        now = time.time()
        return [a for a in self._agents.values() if now - a.heartbeat_ts > threshold_s]

    def mark_stale_dead(self, threshold_s: float = 60.0) -> int:
        """Mark agents with stale heartbeats as dead.

        Returns:
            Number of agents marked dead.
        """
        count = 0
        for agent in self.stale_agents(threshold_s):
            if agent.status == "dead":
                continue
            transition_agent(agent, "dead", actor="task_store", reason="stale heartbeat")
            count += 1
        return count

    # -- status summary / cost tracking --------------------------------------

    def status_summary(self, tenant_id: str | None = None) -> dict[str, Any]:
        """Return aggregated task counts for the dashboard.

        Args:
            tenant_id: If provided, the task figures are computed over that
                tenant's rows only.  ``None`` keeps the whole-store roll-up,
                matching :meth:`list_tasks`, whose ``tenant_id`` is optional
                for the same reason: the CLI, the TUI and the supervisor read
                this store outside any request and have no scope to apply.

        Note:
            A tenant scope narrows the *task* figures.  The cost figures keep
            folding in the per-role metrics JSONL, which carries no tenant of
            its own, exactly as they did before - narrowing untenanted cost
            records is a separate question from narrowing task rows, and
            ``/status`` reads that same file directly for its headline spend
            besides.

            Per-status counts are read from the same by-status index the
            unscoped roll-up and :meth:`count_by_status` read, filtered rather
            than recomputed, so a scoped ``/status`` and a scoped
            ``/tasks/counts`` cannot disagree with each other.
        """
        normalized_tenant = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        counted_statuses = (
            TaskStatus.OPEN,
            TaskStatus.CLAIMED,
            TaskStatus.DONE,
            TaskStatus.FAILED,
            TaskStatus.REFUSED,
        )
        if normalized_tenant is None:
            tasks = list(self._tasks.values())
            status_counts = {status: len(self._by_status.get(status, {})) for status in counted_statuses}
        else:
            tasks = [task for task in self._tasks.values() if task.tenant_id == normalized_tenant]
            status_counts = {
                status: sum(
                    1 for task in self._by_status.get(status, {}).values() if task.tenant_id == normalized_tenant
                )
                for status in counted_statuses
            }

        role_counts = self._build_role_counts(tasks)
        total_cost, cost_by_role = self._compute_costs(tasks)

        per_role = []
        for role, counts in sorted(role_counts.items()):
            entry: dict[str, Any] = {
                "role": role,
            } | counts
            if role in cost_by_role:
                entry["cost_usd"] = round(cost_by_role[role], 4)
            per_role.append(entry)

        summary: dict[str, Any] = {
            "total": len(tasks),
            "open": status_counts[TaskStatus.OPEN],
            "claimed": status_counts[TaskStatus.CLAIMED],
            "done": status_counts[TaskStatus.DONE],
            "failed": status_counts[TaskStatus.FAILED],
            "refused": status_counts[TaskStatus.REFUSED],
            "per_role": per_role,
            "total_cost_usd": round(total_cost, 4),
            # Read-only projection (#3452): tasks that can never run, each
            # with the dependency that stranded it. Derived from the graph on
            # every read, so an operator recomputing it from the journal gets
            # the same list in the same order.
            "unreachable": [
                {"task_id": task_id, "blocked_by": blocking_id} for task_id, blocking_id in unreachable_tasks(tasks)
            ],
        }
        self._attach_bandit_stats(summary)
        return summary

    def _build_role_counts(self, tasks: list[Task]) -> dict[str, dict[str, int]]:
        """Build per-role breakdown across all statuses for *tasks*."""
        role_counts: dict[str, dict[str, int]] = {}
        for task in tasks:
            if task.role not in role_counts:
                role_counts[task.role] = {"open": 0, "claimed": 0, "done": 0, "failed": 0}
            status_key = task.status.value
            if status_key in role_counts[task.role]:
                role_counts[task.role][status_key] += 1
        return role_counts

    def _compute_costs(self, tasks: list[Task]) -> tuple[float, dict[str, float]]:
        """Compute total cost from *tasks* and the metrics JSONL."""
        total_cost = sum(t.cost_usd for t in tasks if hasattr(t, "cost_usd") and t.cost_usd)
        cost_by_role = self._read_cost_by_role()
        metrics_cost = sum(cost_by_role.values())
        if metrics_cost > total_cost:
            total_cost = metrics_cost
        return total_cost, cost_by_role

    def _attach_bandit_stats(self, summary: dict[str, Any]) -> None:
        """Attach bandit routing stats to summary if available."""
        bandit_state_path = self._jsonl_path.parent.parent / "routing" / "bandit_state.json"
        if not bandit_state_path.exists():
            return
        try:
            bandit_data = json.loads(bandit_state_path.read_text())
            summary["routing"] = {
                "mode": bandit_data.get("mode", "bandit"),
                "total_completions": bandit_data.get("total_completions", 0),
                "selection_frequency": bandit_data.get("selection_counts", {}),
                "exploration_stats": bandit_data.get("exploration_stats", {}),
                "shadow_stats": bandit_data.get("shadow_stats", {}),
            }
        except json.JSONDecodeError:
            logger.warning("Corrupted bandit state at %s - skipping", bandit_state_path)
        except OSError as exc:
            logger.warning("Cannot read bandit state at %s: %s", bandit_state_path, exc)

    def recently_completed(self, grace_ms: int = PANEL_GRACE_MS) -> list[Task]:
        """Return tasks completed within the grace period.

        These tasks should remain visible in status panels before eviction.

        Args:
            grace_ms: Grace window in milliseconds (default: PANEL_GRACE_MS).

        Returns:
            List of tasks that completed within the grace window, newest first.
        """
        cutoff = time.time() - grace_ms / 1000.0
        terminal = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REFUSED}
        result: list[Task] = []
        for status in terminal:
            for task in self._by_status.get(status, {}).values():
                if task.completed_at is not None and task.completed_at >= cutoff:
                    result.append(task)
        result.sort(key=lambda t: t.completed_at or 0.0, reverse=True)
        return result

    def _read_cost_by_role(self) -> dict[str, float]:
        """Return cost_usd summed per role, using an mtime+offset-based cache.

        The metrics JSONL is append-only, so when the file changes we only
        read bytes beyond the last known offset.  This makes the hot path
        O(new_lines) instead of O(all_lines).
        """
        if not self._metrics_jsonl_path.exists():
            return self._cost_cache.copy()
        stat = self._metrics_jsonl_path.stat()
        mtime = stat.st_mtime
        if mtime == self._cost_cache_mtime:
            return self._cost_cache.copy()
        file_size = stat.st_size
        # Handle truncation: if offset is past end of file, reset.
        if self._cost_cache_offset > file_size:
            self._cost_cache_offset = 0
            self._cost_cache = {}
        with self._metrics_jsonl_path.open("rb") as fh:
            fh.seek(self._cost_cache_offset)
            new_bytes = fh.read()
            new_offset = self._cost_cache_offset + len(new_bytes)
        for raw_line in new_bytes.decode(errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record_data: dict[str, Any] = json.loads(line)
            except json.JSONDecodeError:
                logger.error(
                    "Corrupted metrics record in %s - skipping: %s",
                    self._metrics_jsonl_path,
                    raw_line[:500],
                )
                continue
            role = record_data.get("role", "")
            cost = record_data.get("cost_usd")
            if role and isinstance(cost, (int, float)):
                self._cost_cache[role] = self._cost_cache.get(role, 0.0) + float(cost)
        self._cost_cache_offset = new_offset
        self._cost_cache_mtime = mtime
        return self._cost_cache.copy()

    @property
    def agents(self) -> dict[str, AgentSession]:
        """All known agent sessions."""
        return self._agents

    @property
    def agent_count(self) -> int:
        """Number of known agents."""
        return len(self._agents)

    def cost_by_role(self) -> dict[str, float]:
        """Return cost_usd summed per role (public accessor)."""
        return self._read_cost_by_role()

    @property
    def start_ts(self) -> float:
        """Server start timestamp."""
        return self._start_ts

    @property
    def jsonl_path(self) -> Path:
        """Path to the primary task JSONL file."""
        return self._jsonl_path

    @property
    def metrics_jsonl_path(self) -> Path:
        """Path to the metrics JSONL file (for dashboard cost history)."""
        return self._metrics_jsonl_path

    @property
    def archive_path(self) -> Path:
        """Path to the append-only archive JSONL file."""
        return self._archive_path
