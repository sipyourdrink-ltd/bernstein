"""Agent work-in-progress checkpoints for crash recovery.

On each heartbeat, the agent's current state (files modified, last output,
step count) is saved to disk. After a crash, the orchestrator can detect
recoverable tasks (worktree has uncommitted changes) and spawn a new agent
with checkpoint context so work continues instead of restarting.

Issue #3649 — grant-bound recovery
-----------------------------------
A checkpoint is now also an authority record.  At suspend time the checkpoint
captures a hash of the grant that was live: role name, resolved
``allowed_paths`` / ``denied_paths`` (from :func:`get_permissions_for_role`),
``task_id``, ``parent_run_id``, and the chain head at that moment.

At resume time :func:`is_checkpoint_recoverable` re-derives the current grant
from the same inputs and compares hashes **before** any side effect is taken.
A narrowed role, reassigned task, or cancelled parent causes an explicit refusal
naming the bindings the grant hash covers.

A successful resume appends a :class:`ContinuationEntry` to the run journal
binding ``(checkpoint_hash, grant_hash, chain_head_at_suspend,
chain_head_at_resume)`` so a verifier can chain suspend → resume with no
filesystem access.  Absence of the entry means the resume never completed; the
verifier treats absence as a new run, never as evidence of continuity.

The grant answers whether the run may still act.  It says nothing about the
bytes the suspended work was derived from, which can move while a checkpoint
sits without any grant field changing.  :func:`capture_worktree_observations`
binds those bytes at suspend and :func:`evaluate_observations` re-derives them
at resume.  The outcome there is deliberately not a refusal: a moved
observation makes the checkpoint a *discard candidate*, and
:func:`discard_checkpoint` is the expected answer -- respawning re-reads the
tree, while resuming onto changed bytes and recording it as continuity does
not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.persistence.atomic_write import write_atomic_json
from bernstein.core.security.permissions import AgentPermissions, get_permissions_for_role

_CHECKPOINT_FILENAME = "checkpoint.json"
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Grant hashing
# ---------------------------------------------------------------------------


def compute_grant_hash(
    role: str,
    permissions: AgentPermissions,
    task_id: str,
    parent_run_id: str,
    chain_head: str,
) -> str:
    """Stable SHA-256 of the grant that was live at suspend time.

    The hash binds: role name, resolved ``allowed_paths`` / ``denied_paths``
    (sorted for stability), ``task_id``, ``parent_run_id``, and the Merkle
    chain head at the moment of suspension.

    Args:
        role: Agent role name (e.g. ``"backend"``).
        permissions: Resolved :class:`AgentPermissions` for the role.
        task_id: Task the agent was executing.
        parent_run_id: Run that owns the task.
        chain_head: Journal Merkle-head hash at suspend time.

    Returns:
        Lowercase hex SHA-256 string.
    """
    payload = json.dumps(
        {
            "role": role,
            "allowed_paths": sorted(permissions.allowed_paths),
            "denied_paths": sorted(permissions.denied_paths),
            "task_id": task_id,
            "parent_run_id": parent_run_id,
            "chain_head_at_suspend": chain_head,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def compute_interpreter_hash(adapter: str, model: str) -> str:
    """Stable SHA-256 of the interpreter (adapter + resolved model).

    Binds the adapter registry name and the *resolved* model identity -- not
    the requested string -- so ``model: auto`` is captured as whatever it
    resolved to, or the field proves nothing.  Stable across processes and
    Python runs: the same inputs always produce the same hash.

    Args:
        adapter: Adapter registry name (e.g. ``"claude_code"``).
        model: Resolved model identity the adapter ran under.

    Returns:
        Lowercase hex SHA-256 string.
    """
    payload = json.dumps(
        {"adapter": adapter, "model": model},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def compute_observations_hash(observations: dict[str, str]) -> str:
    """Stable SHA-256 hash of the observations mapping.

    Observations are key-value pairs captured during agent execution.
    This hash is stable across runs: the same observations always produce
    the same digest regardless of the original dict key order.

    Args:
        observations: Mapping of observation keys to values.

    Returns:
        Lowercase hex SHA-256 string.
    """
    payload = json.dumps(
        observations,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def checkpoint_hash(checkpoint: AgentCheckpoint) -> str:
    """Stable SHA-256 fingerprint of an :class:`AgentCheckpoint`.

    Excludes timing fields (``checkpointed_at``, ``elapsed_seconds``) so
    two logically identical checkpoints written at different wall-clock times
    produce the same digest.  Used by the continuation entry.
    """
    stable = {k: v for k, v in asdict(checkpoint).items() if k not in {"checkpointed_at", "elapsed_seconds"}}
    payload = json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# ContinuationEntry — appended to the journal on a successful resume
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContinuationEntry:
    """Authenticated chain link written to the journal on successful resume.

    A verifier that finds this entry can reconstruct the suspend → resume
    arc with no filesystem access: it re-derives the grant hash from current
    configuration and confirms it matches ``grant_hash``.

    Absence of this entry for a given checkpoint means the resumed run never
    completed its first side-effect-free authority check; the verifier treats
    the run as a *new* run, never as a continuation.

    Attributes:
        checkpoint_hash: SHA-256 of the :class:`AgentCheckpoint` at suspend.
        grant_hash: SHA-256 of the grant that was live at suspend time.
        chain_head_at_suspend: Journal Merkle-head at the moment of suspension.
        chain_head_at_resume: Journal Merkle-head at the moment of resumption.
        interpreter_hash: SHA-256 of the interpreter (adapter + resolved
            model) the suspended run ran under, so a verifier with no
            filesystem access can tell the resumed run ran under the same
            interpreter.
        interpreter_overridden: Whether the operator forced the resume past an
            interpreter mismatch (``--override-interpreter``). A later reader
            can distinguish an overridden resume from a clean one.
        observations_hash: SHA-256 of the observations the suspended work was
            derived from, or ``""`` when the checkpoint bound none.
        observations_overridden: Whether the operator resumed past moved
            observations (``--override-observations``) instead of discarding
            the checkpoint and respawning.
        resumed_at: Unix timestamp of resumption.
    """

    checkpoint_hash: str
    grant_hash: str
    chain_head_at_suspend: str
    chain_head_at_resume: str
    interpreter_hash: str = ""
    interpreter_overridden: bool = False
    observations_hash: str = ""
    observations_overridden: bool = False
    resumed_at: float = field(default_factory=time.time)


# ---------------------------------------------------------------------------
# AgentCheckpoint dataclass
# ---------------------------------------------------------------------------


@dataclass
class AgentCheckpoint:
    """Snapshot of an agent's in-progress work for crash recovery.

    Attributes:
        agent_id: Unique identifier of the agent process.
        task_id: Identifier of the task the agent is working on.
        worktree_path: Filesystem path to the agent's git worktree.
        files_modified: Paths of files the agent has modified so far.
        last_output: Trailing output buffer from the agent.
        step_count: Number of discrete steps the agent has performed.
        elapsed_seconds: Wall-clock seconds the agent has been running.
        checkpointed_at: Unix timestamp when the checkpoint was written.
        crash_recoverable: Whether this checkpoint is eligible for recovery.
        role: Agent role name at suspend time (e.g. ``"backend"``).
        grant_hash: SHA-256 of the live grant at suspend time.
        parent_run_id: Run that owns the task.
        chain_head_at_suspend: Journal Merkle-head at the moment of suspension.
        observations: Mapping of artifact paths to their content hashes at
            suspend time. Each key is a repo-relative artifact path, each value
            is the ``sha256:``-prefixed content hash.
        adapter: Adapter registry name (e.g. ``"claude_code"``).
        model: Resolved model identity the adapter ran under.
        interpreter_hash: SHA-256 of the interpreter (adapter + resolved model).
    """

    agent_id: str
    task_id: str
    worktree_path: str
    files_modified: list[str] = field(default_factory=list)
    last_output: str = ""
    step_count: int = 0
    elapsed_seconds: float = 0.0
    checkpointed_at: float = field(default_factory=time.time)
    crash_recoverable: bool = True
    # --- grant fields (issue #3649) ---
    role: str = ""
    grant_hash: str = ""
    parent_run_id: str = ""
    chain_head_at_suspend: str = ""
    # --- observations (new) ---
    observations: dict[str, str] = field(default_factory=dict)
    # --- interpreter fields (issue #3852) ---
    adapter: str = ""
    model: str = ""
    interpreter_hash: str = ""


def save_checkpoint(checkpoint: AgentCheckpoint, runtime_dir: Path) -> Path:
    """Persist checkpoint to ``.sdd/runtime/agents/{agent_id}/checkpoint.json``.

    Args:
        checkpoint: The checkpoint to persist.
        runtime_dir: Root runtime directory (typically ``.sdd/runtime``).

    Returns:
        Path to the written checkpoint file.
    """
    agent_dir = runtime_dir / "agents" / checkpoint.agent_id
    path = agent_dir / _CHECKPOINT_FILENAME
    write_atomic_json(path, asdict(checkpoint), indent=None, sort_keys=True)
    return path


def load_checkpoint(agent_id: str, runtime_dir: Path) -> AgentCheckpoint | None:
    """Load a checkpoint for ``agent_id``; returns None if missing."""
    path = runtime_dir / "agents" / agent_id / _CHECKPOINT_FILENAME
    if not path.exists():
        return None
    return AgentCheckpoint(**json.loads(path.read_text()))


def discard_checkpoint(agent_id: str, runtime_dir: Path) -> bool:
    """Remove the checkpoint for ``agent_id``; return whether one was removed.

    Once the agent checkpoint is gone, the next run has no grant
    continuation entry from it. The separate task checkpoint is preserved.
    """
    path = runtime_dir / "agents" / agent_id / _CHECKPOINT_FILENAME
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


class AmbiguousAgentCheckpointError(ValueError):
    """An explicit discard cannot select a unique checkpoint for the task."""


def find_checkpoint_for_task(task_id: str, runtime_dir: Path, *, for_discard: bool = False) -> AgentCheckpoint | None:
    """Find the checkpoint for ``task_id`` across all agent directories.

    Checkpoints are stored per **agent** (``agents/{agent_id}/checkpoint.json``)
    while resume is driven by **task**, so callers resolving a task must scan
    rather than key by id — looking up ``agents/{task_id}/`` would silently
    miss every real checkpoint. Returns the newest match (``checkpointed_at``)
    when several agents checkpointed the same task; ``None`` when none did.
    An explicit discard needs a complete scan and a unique match so removing
    one checkpoint cannot silently select an older attempt for the same task.
    """
    agents_dir = runtime_dir / "agents"
    try:
        agent_dirs = list(agents_dir.iterdir())
    except FileNotFoundError:
        return None
    except OSError:
        if for_discard:
            raise
        return None
    best: AgentCheckpoint | None = None
    for agent_dir in agent_dirs:
        path = agent_dir / _CHECKPOINT_FILENAME
        try:
            candidate = AgentCheckpoint(**json.loads(path.read_text()))
        except (FileNotFoundError, NotADirectoryError, TypeError, ValueError):
            continue
        except OSError:
            if for_discard:
                raise
            continue
        if candidate.task_id != task_id:
            continue
        if for_discard and best is not None:
            raise AmbiguousAgentCheckpointError(f"Multiple agent checkpoints match task {task_id!r}.")
        if best is None or candidate.checkpointed_at > best.checkpointed_at:
            best = candidate
    return best


def scan_orphaned_checkpoints(runtime_dir: Path) -> list[AgentCheckpoint]:
    """Find all checkpoints whose owning process is no longer alive.

    Args:
        runtime_dir: Root runtime directory to scan.

    Returns:
        The list of orphaned checkpoints that may be recovered.
    """
    agents_dir = runtime_dir / "agents"
    if not agents_dir.exists():
        return []
    orphans: list[AgentCheckpoint] = []
    for agent_dir in agents_dir.iterdir():
        if not agent_dir.is_dir():
            continue
        checkpoint_path = agent_dir / _CHECKPOINT_FILENAME
        pid_path = agent_dir / "pid"
        if not checkpoint_path.exists():
            continue
        # Check if pid is alive
        pid = _read_pid(pid_path)
        if pid is not None and _pid_alive(pid):
            continue  # still running, not orphaned
        try:
            orphans.append(AgentCheckpoint(**json.loads(checkpoint_path.read_text())))
        except (json.JSONDecodeError, TypeError):
            continue
    return orphans


def _read_pid(pid_path: Path) -> int | None:
    if not pid_path.exists():
        return None
    try:
        return int(pid_path.read_text().strip())
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    """Return True if ``pid`` refers to a running process.

    Uses the standard POSIX ``os.kill(pid, 0)`` probe. On Windows this can
    raise ``OSError(WinError 87) "The parameter is incorrect"`` for PIDs
    that do not correspond to a live process (instead of the expected
    ``ProcessLookupError``), so we treat any ``OSError`` from ``os.kill``
    on Windows as "not alive". ``PermissionError`` always means the PID
    exists but is not ours; that still counts as alive.
    """
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # PID exists, owned by another user - still a live process.
        return True
    except OSError:
        # On Windows, os.kill raises OSError(WinError 87) for dead/invalid
        # PIDs instead of ProcessLookupError. Treat any OSError on Windows
        # as "not alive"; on POSIX, re-raise so genuine bugs surface.
        if sys.platform == "win32":
            return False
        raise
    return True


def is_checkpoint_recoverable(
    checkpoint: AgentCheckpoint,
    *,
    role_overrides: dict[str, AgentPermissions] | None = None,
    current_role: str | None = None,
    current_task_id: str | None = None,
    current_parent_run_id: str | None = None,
    current_chain_head: str | None = None,
    current_adapter: str | None = None,
    current_model: str | None = None,
    override_interpreter: bool = False,
) -> tuple[bool, str]:
    """Check if a checkpoint can be recovered.

    Performs **both** a liveness check (worktree exists, has uncommitted
    changes) and an **authority check** (issue #3649): the grant that was
    live at suspend time is re-derived from current configuration and its
    hash compared against the stored :attr:`~AgentCheckpoint.grant_hash`.

    The authority check runs **before** the liveness checks so that a
    narrowed or revoked grant is detected before any filesystem side effect
    is taken.

    Args:
        checkpoint: The checkpoint to inspect.
        role_overrides: Optional per-project permission overrides forwarded
            to :func:`get_permissions_for_role`.
        current_role: The role currently assigned to the agent.
        current_task_id: The task id currently assigned.
        current_parent_run_id: The parent run id currently assigned.
        current_chain_head: The current journal chain head.
        current_adapter: The adapter the task would resume under.
        current_model: The resolved model the task would resume under.
        override_interpreter: When ``True``, bypass the interpreter mismatch
            check (``--override-interpreter``) so the resume proceeds even
            though the adapter or resolved model moved.

    Returns:
        ``(recoverable, reason)``. Recoverable if the grant still holds, the
        interpreter (when recorded) still matches, and the worktree has
        uncommitted changes that can be resumed.
    """
    # --- Authority check (must happen before any side effect) ---
    if not checkpoint.grant_hash:
        logger.warning(
            "checkpoint for task %s has no grant_hash -- authority check skipped; "
            "resume proceeds with liveness checks only",
            checkpoint.task_id,
        )
    else:
        current_perms = get_permissions_for_role(checkpoint.role, role_overrides)
        expected_hash = compute_grant_hash(
            role=current_role if current_role is not None else checkpoint.role,
            permissions=current_perms,
            task_id=current_task_id if current_task_id is not None else checkpoint.task_id,
            parent_run_id=current_parent_run_id if current_parent_run_id is not None else checkpoint.parent_run_id,
            chain_head=current_chain_head if current_chain_head is not None else checkpoint.chain_head_at_suspend,
        )
        if expected_hash != checkpoint.grant_hash:
            changes = []
            if current_role is not None and current_role != checkpoint.role:
                changes.append("role changed")
            if current_task_id is not None and current_task_id != checkpoint.task_id:
                changes.append("task_id changed")
            if current_parent_run_id is not None and current_parent_run_id != checkpoint.parent_run_id:
                changes.append("parent_run_id changed")
            if current_chain_head is not None and current_chain_head != checkpoint.chain_head_at_suspend:
                changes.append("chain_head_at_suspend changed")

            if changes:
                reason = f"grant mismatch — {', '.join(changes)}"
            elif all(v is None for v in (current_role, current_task_id, current_parent_run_id, current_chain_head)):
                reason = (
                    "grant mismatch — cannot determine which field changed (no current values "
                    "provided); role permissions (allowed_paths/denied_paths) changed"
                )
            else:
                reason = "grant mismatch — role permissions (allowed_paths/denied_paths) changed"
            return False, reason

    # --- Interpreter check (issue #3852) ---
    # A checkpoint written before this field existed carries no interpreter
    # identity. It loads without error and the check is skipped (with a
    # warning) rather than silently treated as a clean match; the resume
    # proceeds with liveness checks only.
    if not checkpoint.interpreter_hash:
        logger.warning(
            "checkpoint for task %s has no interpreter_hash -- interpreter check skipped; "
            "resume proceeds with liveness checks only",
            checkpoint.task_id,
        )
    elif not override_interpreter:
        current_hash = compute_interpreter_hash(
            adapter=current_adapter if current_adapter is not None else checkpoint.adapter,
            model=current_model if current_model is not None else checkpoint.model,
        )
        if current_hash != checkpoint.interpreter_hash:
            changes = []
            if current_adapter is not None and current_adapter != checkpoint.adapter:
                changes.append("adapter changed")
            if current_model is not None and current_model != checkpoint.model:
                changes.append("model changed")
            if changes:
                reason = f"interpreter mismatch — {', '.join(changes)}"
            else:
                reason = "interpreter mismatch — resolved interpreter changed"
            return False, reason

    # --- Liveness checks (only reached when grant is valid or absent) ---
    worktree = Path(checkpoint.worktree_path)
    if not worktree.exists():
        return False, "worktree missing"
    if not (worktree / ".git").exists() and not _is_git_worktree(worktree):
        return False, "not a git worktree"
    # Check for uncommitted changes
    status = _git_status(worktree)
    if status is None:
        return False, "git status failed"
    if not status.strip():
        return False, "worktree is clean"
    return True, "has uncommitted changes"


def _is_git_worktree(path: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"
    except (subprocess.SubprocessError, OSError):
        return False


def _git_status(worktree: Path) -> str | None:
    try:
        git_args, git_env = agent_git(["status", "--porcelain"], worktree)
        result = subprocess.run(
            ["git", *git_args],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **git_env,
        )
        if result.returncode != 0:
            return None
        return result.stdout
    except (subprocess.SubprocessError, OSError):
        return None


# ---------------------------------------------------------------------------
# Observations — the bytes the suspended work was derived from
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ObservationVerdict:
    """Outcome of comparing a checkpoint's observations against the worktree.

    The outcome is deliberately *not* a refusal. A moved grant means the run
    may no longer act and must stop. A moved observation means the suspended
    work was derived from bytes that are no longer on disk, so resuming would
    build on a world model that is wrong -- discarding the checkpoint and
    respawning is the expected answer, and it is a legitimate one.

    Attributes:
        discard_candidate: Whether any bound observation moved or vanished.
        moved: Repo-relative paths whose content hash changed.
        missing: Repo-relative paths that no longer exist.
        reason: Operator-facing sentence naming what moved; ``""`` when
            nothing did.
    """

    discard_candidate: bool
    moved: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    reason: str = ""


def _dirty_paths(worktree: Path) -> list[str]:
    """Repo-relative paths git reports as changed in ``worktree``.

    Uses ``--porcelain -z`` so paths are NUL-separated and never quoted or
    escaped, and ``--untracked-files=all`` so a new directory is expanded to
    the files inside it rather than reported as one directory entry that
    cannot be hashed. Returns ``[]`` when git cannot describe the directory.
    """
    try:
        git_args, git_env = agent_git(["status", "--porcelain", "-z", "--untracked-files=all"], worktree)
        result = subprocess.run(
            ["git", *git_args],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            **git_env,
        )
    except (subprocess.SubprocessError, OSError):
        return []
    if result.returncode != 0:
        return []
    fields = [f for f in result.stdout.split("\0") if f]
    paths: list[str] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        status, path = record[:2], record[3:]
        # A rename or copy is followed by its source path in its own field;
        # consume it so it is not mistaken for the next status record.
        if "R" in status or "C" in status:
            index += 1
        paths.append(path)
    return paths


def capture_worktree_observations(worktree: Path) -> dict[str, str]:
    """Content-hash the uncommitted files in ``worktree``.

    What a checkpoint can bind without inferring a dependency set is the work
    it is carrying: the files git reports as changed. Those are exactly the
    bytes a resume picks up and continues from, so they are the bytes whose
    movement makes the resume unsound.

    Files the suspended agent *read* but did not change are **not** bound --
    identifying them needs dependency inference, which no part of the
    checkpoint records today.

    Keyed by repo-relative POSIX path, valued by the ``sha256:``-prefixed
    content hash, so a file deleted and recreated with identical bytes is
    identical here. Paths that no longer exist (deletions, and files removed
    between the status call and the read) are skipped: there is nothing to
    hash, and a deletion is already visible as an absent key.

    Args:
        worktree: The agent's worktree.

    Returns:
        Mapping of repo-relative path to content hash; empty when git cannot
        describe the directory.
    """
    from bernstein.core.lineage.spine import content_hash_of

    root = Path(worktree)
    observations: dict[str, str] = {}
    for relative in _dirty_paths(root):
        candidate = root / relative
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            observations[relative] = content_hash_of(candidate.read_bytes())
        except OSError:
            continue
    return observations


def evaluate_observations(
    checkpoint: AgentCheckpoint,
    *,
    worktree: Path | None = None,
) -> ObservationVerdict:
    """Compare a checkpoint's bound observations against the live worktree.

    Call after :func:`is_checkpoint_recoverable` says the grant still holds.
    A checkpoint that bound nothing is never a discard candidate: absence of
    a binding is not evidence that something moved.

    Args:
        checkpoint: The checkpoint whose observations to re-derive.
        worktree: Override for the worktree to read; defaults to the path the
            checkpoint recorded.

    Returns:
        An :class:`ObservationVerdict`.
    """
    from bernstein.core.lineage.spine import content_hash_of

    if not checkpoint.observations:
        return ObservationVerdict(discard_candidate=False)

    root = Path(worktree) if worktree is not None else Path(checkpoint.worktree_path)
    moved: list[str] = []
    missing: list[str] = []
    for relative, recorded_hash in sorted(checkpoint.observations.items()):
        candidate = root / relative
        try:
            content = candidate.read_bytes()
        except OSError:
            missing.append(relative)
            continue
        if content_hash_of(content) != recorded_hash:
            moved.append(relative)

    if not moved and not missing:
        return ObservationVerdict(discard_candidate=False)

    parts: list[str] = []
    if moved:
        parts.append("changed: " + ", ".join(moved))
    if missing:
        parts.append("gone: " + ", ".join(missing))
    reason = (
        "observations moved since suspend (" + "; ".join(parts) + ") — "
        "the suspended work was derived from bytes that are no longer on disk, "
        "so this checkpoint is a discard candidate: respawn the task from "
        "scratch rather than continue on a stale world model"
    )
    return ObservationVerdict(
        discard_candidate=True,
        moved=tuple(moved),
        missing=tuple(missing),
        reason=reason,
    )


def build_continuation_entry(
    checkpoint: AgentCheckpoint,
    *,
    chain_head_at_resume: str = "",
    interpreter_overridden: bool = False,
    observations_overridden: bool = False,
) -> ContinuationEntry:
    """Build the authenticated journal entry for a successful resume.

    Call this **after** :func:`is_checkpoint_recoverable` returns ``True``
    and **before** dispatching the first agent side effect.  Persist the
    returned entry to the run journal so a verifier can chain suspend →
    resume with no filesystem access.

    Absence of a continuation entry for a checkpoint is always read as
    *new run*, never as evidence of continuity.

    Args:
        checkpoint: The checkpoint that was verified and is now resuming.
        chain_head_at_resume: The journal Merkle-head at resumption time.
        interpreter_overridden: Whether the operator forced the resume past an
            interpreter mismatch (``--override-interpreter``). Recorded so a
            later reader can tell an overridden resume from a clean one.
        observations_overridden: Whether the operator resumed past moved
            observations instead of discarding the checkpoint. Recorded for
            the same reason.

    Returns:
        A :class:`ContinuationEntry` ready to append to the journal.
    """
    return ContinuationEntry(
        checkpoint_hash=checkpoint_hash(checkpoint),
        grant_hash=checkpoint.grant_hash,
        chain_head_at_suspend=checkpoint.chain_head_at_suspend,
        chain_head_at_resume=chain_head_at_resume,
        interpreter_hash=checkpoint.interpreter_hash,
        interpreter_overridden=interpreter_overridden,
        # An empty mapping bound nothing; an empty hash says so, rather than
        # publishing the digest of ``{}`` as if something had been bound.
        observations_hash=(compute_observations_hash(checkpoint.observations) if checkpoint.observations else ""),
        observations_overridden=observations_overridden,
    )


def build_resume_prompt(checkpoint: AgentCheckpoint, original_goal: str) -> str:
    """Build a system-prompt addendum for an agent resuming from checkpoint.

    Args:
        checkpoint: The checkpoint describing prior progress.
        original_goal: The task goal as originally given to the agent.

    Returns:
        A markdown-formatted prompt fragment that instructs the new agent to
        continue from the prior work rather than restart.
    """
    files_summary = ", ".join(checkpoint.files_modified[:10]) or "(none yet)"
    return (
        f"## Resuming from checkpoint\n\n"
        f"You were previously working on this task. Here's what the previous "
        f"agent accomplished before being interrupted:\n\n"
        f"- **Original goal**: {original_goal}\n"
        f"- **Steps taken**: {checkpoint.step_count}\n"
        f"- **Elapsed time**: {checkpoint.elapsed_seconds:.0f}s\n"
        f"- **Files modified**: {files_summary}\n\n"
        f"The files above are already in the worktree. Review them first, then "
        f"continue from where the previous agent left off. Do NOT restart from "
        f"scratch - build on the existing work.\n\n"
        f"Last output from previous agent:\n"
        f"```\n{checkpoint.last_output[:2000]}\n```\n"
    )
