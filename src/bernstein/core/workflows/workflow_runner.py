"""DAG runner for declarative YAML workflow manifests.

Drives a :class:`bernstein.core.workflows.workflow_spec.WorkflowSpec`
through a topological execution: every layer of ready nodes runs in
parallel, agent-typed nodes dispatch through the existing
:class:`bernstein.core.spawner.AgentSpawner`, and command-typed nodes
run inside an isolated process group / Windows Job Object with bounded
pipe readers.

Notes:

* Approval gates (``interactive: true``) are deliberately stubbed.  Any
  encounter raises ``NotImplementedError`` referencing ticket #1110,
  which owns that feature.
* Audit emission is best-effort: when no audit log is wired in we fall
  back to a structured log line so workflow runs are still observable
  in production.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, cast

from bernstein.core.config.platform_compat import (
    IS_WINDOWS,
    ProcessReapReceipt,
    WindowsJobObject,
    kill_process_group,
    process_group_popen_kwargs,
    reap_owned_process_tree,
)
from bernstein.core.persistence.workspace import is_workspace_trusted

if TYPE_CHECKING:  # pragma: no cover - typing only
    from bernstein.core.spawner import AgentSpawner
    from bernstein.core.workflows.workflow_spec import LoopSpec, WorkflowNode, WorkflowSpec

logger = logging.getLogger(__name__)
_PREDICATE_TIMEOUT_SECONDS = 30
_DEFAULT_MAX_COMMAND_OUTPUT_BYTES = 4 * 1024 * 1024
_TRUNCATED_OUTPUT_NOTICE = "\n...[truncated: command output exceeded limit]...\n"
_WIN_PIPE_EOF_ERRORS = frozenset({109, 233})  # ERROR_BROKEN_PIPE, ERROR_PIPE_NOT_CONNECTED
_LAYER_CANCEL_EVENT: ContextVar[threading.Event | None] = ContextVar("_LAYER_CANCEL_EVENT", default=None)


def _empty_bytes_list() -> list[bytes]:
    return []


@dataclass
class _PipeDrainState:
    """Thread-safe bounded accumulator for one command stream."""

    chunks: list[bytes] = field(default_factory=_empty_bytes_list)
    captured_bytes: int = 0
    truncated: bool = False
    eof: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


def _win_pipe_kernel32() -> Any:
    """Return kernel32 with ``use_last_error=True`` (Windows only; seam for POSIX unit tests)."""
    import ctypes

    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]


def _win_osfhandle(fd: int) -> int:
    """Return the underlying Win32 ``HANDLE`` integer for *fd* (Windows only)."""
    import msvcrt

    return int(msvcrt.get_osfhandle(fd))  # type: ignore[attr-defined]


def _win_last_error() -> int:
    """Return the thread-local Win32 ``ctypes.get_last_error()`` value (Windows only)."""
    import ctypes

    return int(ctypes.get_last_error())  # type: ignore[attr-defined]


def _drain_pipe_windows(
    stream: IO[bytes],
    state: _PipeDrainState,
    stop_readers: threading.Event,
    append_capped: Callable[[_PipeDrainState, bytes], None],
) -> None:
    """Drain a Windows pipe via ``PeekNamedPipe`` + ``os.read``, failing closed on non-EOF errors."""
    import ctypes

    try:
        fd = stream.fileno()
        win_handle = ctypes.c_void_p(_win_osfhandle(fd))
        kernel32 = _win_pipe_kernel32()
        avail = ctypes.c_uint32(0)
        while not stop_readers.is_set():
            avail.value = 0
            ok = bool(kernel32.PeekNamedPipe(win_handle, None, 0, None, ctypes.byref(avail), None))
            if not ok:
                if _win_last_error() in _WIN_PIPE_EOF_ERRORS:
                    state.eof = True
                break
            if avail.value > 0:
                chunk = os.read(fd, min(int(avail.value), 65536))
                if not chunk:
                    state.eof = True
                    break
                append_capped(state, chunk)
            else:
                stop_readers.wait(0.02)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            stream.close()


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


class NodeStatus(StrEnum):
    """Terminal status for a single workflow node execution.

    ``SKIPPED`` covers two distinct situations, told apart by
    :attr:`NodeExecution.condition_skipped`: a node whose ``depends_on``
    included a failed (or cascade-skipped) node - which keeps blocking
    anything depending on *it* in turn - versus a node whose own ``when``
    predicate came back false, which does not.
    """

    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class WorkflowRunError(RuntimeError):
    """Raised for unrecoverable runner-level failures.

    Used for cycles caught at run time, missing agent spawners on
    agent-typed nodes, exhausted loop iterations, and the explicit
    interactive-gate stub.  Per-node failures are reported via
    :class:`NodeExecution.status` rather than as exceptions so the
    runner can surface partial results to the caller.
    """


class UntrustedWorkspaceError(WorkflowRunError):
    """Raised when manifest-authored shell text would run in an untrusted workspace.

    Command nodes and ``when`` / ``loop.until`` predicates are shell
    strings taken from the manifest, which normally lives in the
    repository being worked on.  They run only once the workspace has
    been explicitly trusted, the same rule the plugin manager applies
    to committed hook scripts.
    """

    def __init__(self, workdir: Path) -> None:
        super().__init__(
            f"workspace {workdir} is not trusted; refusing to run manifest shell commands. "
            "Run `bernstein trust` there (writes .sdd/runtime/workspace_trust.json) before running this workflow."
        )
        self.workdir = workdir


@dataclass
class NodeExecution:
    """Outcome of running one node (with all its loop iterations).

    Attributes:
        node_id: The id of the executed node.
        status: Terminal status.  ``SKIPPED`` is used both when a node is
            preempted because an upstream dependency failed, and when
            the node's own ``when`` predicate came back false - see
            ``condition_skipped`` to tell them apart.
        iterations: How many times the node fired.  ``1`` for
            non-looping nodes; up to ``loop.max_iterations`` for loops.
        exit_code: Final exit code for command-typed nodes.  Always 0
            on success; non-zero or ``None`` on failure (``None`` means
            the process never produced an exit code, e.g. timeout).
        stdout: Captured stdout of the last iteration.
        stderr: Captured stderr of the last iteration.
        session_id: Agent session id for agent-typed nodes (last
            iteration if looping).  Empty string for command nodes.
        error: Human-readable error message when status is FAILED.
        wall_time_seconds: Wall clock spent in this node, end-to-end.
        condition_skipped: ``True`` only when ``status`` is ``SKIPPED``
            because this node's own ``when`` predicate was false.  Such a
            skip was intentional - it does not fail the run and does not
            block nodes that depend on this one, unlike a skip cascading
            from a failed (or itself-blocked) dependency.
    """

    node_id: str
    status: NodeStatus
    iterations: int = 0
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    session_id: str = ""
    error: str = ""
    wall_time_seconds: float = 0.0
    condition_skipped: bool = False
    cleanup_confirmed: bool | None = None
    reap_receipt: dict[str, Any] | None = None


@dataclass
class WorkflowExecution:
    """Aggregate outcome of running a whole workflow.

    Attributes:
        spec_name: Workflow ``name`` from the manifest.
        run_id: Random run identifier; surfaces in audit events so the
            same logical run can be tied together across nodes.
        nodes: Per-node results, in the order they finished.
        wall_time_seconds: Total wall clock for the run.
        succeeded: ``True`` only if every node ended in
            :attr:`NodeStatus.SUCCESS` or was intentionally
            condition-skipped (``NodeExecution.condition_skipped``); a
            dependency-failure skip still fails the run.
    """

    spec_name: str
    run_id: str
    nodes: list[NodeExecution] = field(default_factory=list)
    wall_time_seconds: float = 0.0
    succeeded: bool = False


# ---------------------------------------------------------------------------
# Spec digest & state persistence
# ---------------------------------------------------------------------------


def spec_digest(spec: WorkflowSpec) -> str:
    """Return a stable content digest of a :class:`WorkflowSpec`.

    Hashes the spec's JSON projection (with key ordering) so two specs
    that parse to identical structure produce the same digest regardless
    of formatting or comment differences in the source YAML.  Used to
    detect manifest drift between a run start and a resume - a mismatched
    digest means the spec changed, which is refused.
    """
    raw = spec.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


STATE_VERSION = 1

#: Checkpoint root relative to the runner's working directory.
STATE_DIR_RELPATH = "runs"

#: File written alongside the state directory recording the spec digest
#: and name the run was started with.
SPEC_SNAPSHOT_FILE = "spec_snapshot.json"

#: Per-node checkpoint file written after each node transitions to a
#: terminal state.  ``run``/resume re-derives the full execution record
#: by reading these files.
NODE_STATE_SUFFIX = ".node.json"
RUN_COMPLETE_FILE = "run_complete.json"


def _run_state_dir(workdir: Path, run_id: str) -> Path:
    """Return the directory holding checkpoint state for one workflow run.

    Mirrors the orchestrator's ``run_journal_path`` containment check: run
    ids are single safe path segments so a crafted id cannot escape the
    runs root.
    """
    from bernstein.core.replay.journal import run_journal_path

    # Reuse the orchestrator's run-journal path to maintain consistency
    # between the workflow engine and the higher-level orchestrator.
    # Return the parent directory (without the journal filename).
    return run_journal_path(workdir, run_id).parent


def _validated_run_id(run_id: str) -> str:
    """Return *run_id* when it is a safe single path segment, else raise.

    A workflow run id appears in a filesystem path and must not carry
    separators or ``..`` components.
    """
    if run_id in {".", ".."} or "/" in run_id or "\\" in run_id or not _RUN_ID_PATTERN.match(run_id):
        raise WorkflowRunError(f"invalid workflow run id {run_id!r}")
    return run_id


_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


def _goal_digest(goal: str) -> str:
    try:
        encoded = goal.encode("utf-8")
    except UnicodeEncodeError:
        raise WorkflowRunError("workflow goal must be valid UTF-8 text") from None
    return hashlib.sha256(encoded).hexdigest()


def _check_spec_digest(snapshot: dict[str, Any], current: str, run_id: str) -> None:
    recorded = snapshot.get("spec_digest")
    if not isinstance(recorded, str) or not re.fullmatch(r"[0-9a-f]{64}", recorded):
        raise WorkflowRunError(f"invalid manifest digest in workflow run {run_id}")
    if recorded != current:
        raise WorkflowRunError(
            f"refusing to resume workflow run {run_id}: spec digest mismatch - "
            f"recorded {recorded[:16]}... but current spec hashes to {current[:16]}...; "
            "the manifest changed between run start and resume"
        )


def _run_lock_path(workdir: Path, run_id: str) -> Path:
    return workdir / ".sdd" / "runtime" / "workflow-run-locks" / f"{_validated_run_id(run_id)}.lock"


def _write_exclusive_json(path: Path, payload: dict[str, Any]) -> bool:
    """Publish *payload* to *path* only if *path* does not yet exist.

    Writes and fsyncs a sibling temporary file first, then links it to *path*
    so readers never observe a partial write and an already-published snapshot
    is never overwritten.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_str = tempfile.mkstemp(prefix=f"{path.name}.tmp.{os.getpid()}.", dir=str(path.parent))
    tmp_path = Path(tmp_str)
    try:
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            with contextlib.suppress(OSError):
                os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp_path, path)
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in {
                getattr(errno, "EXDEV", None),
                getattr(errno, "EPERM", None),
                getattr(errno, "EACCES", None),
                getattr(errno, "EOPNOTSUPP", None),
                getattr(errno, "ENOSYS", None),
            }:
                raise
            if path.exists():
                return False
            os.replace(tmp_path, path)
            return True
    finally:
        tmp_path.unlink(missing_ok=True)


def _initialize_snapshot(
    workdir: Path,
    run_id: str,
    spec: WorkflowSpec,
    source: str | None,
    digest: str,
    goal_digest: str | None,
    *,
    already_locked: bool = False,
    ignore_origin: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return the original snapshot and whether this caller published it."""
    from bernstein.core.persistence.file_locks import cross_process_lock

    path = _run_state_dir(workdir, run_id) / SPEC_SNAPSHOT_FILE
    legacy_lock = path.with_suffix(".lock")

    def read_existing() -> dict[str, Any]:
        existing = load_spec_snapshot(workdir, run_id)
        if not isinstance(existing, dict):
            raise WorkflowRunError(f"cannot read the existing snapshot for workflow run {run_id}")
        _check_spec_digest(existing, digest, run_id)
        return existing

    if path.exists():
        return read_existing(), False
    with ExitStack() as stack:
        if not already_locked:
            stack.enter_context(cross_process_lock(_run_lock_path(workdir, run_id)))
            if legacy_lock.exists():
                stack.enter_context(cross_process_lock(legacy_lock))
        if path.exists():
            return read_existing(), False
        if _has_run_progress(path.parent, ignore_origin=ignore_origin):
            raise WorkflowRunError(
                f"cannot resume workflow run {run_id}: missing {SPEC_SNAPSHOT_FILE}; "
                "restore the original snapshot or start a new run with a new run ID"
            )
        snapshot: dict[str, Any] = {
            "version": STATE_VERSION,
            "spec_name": spec.name,
            "spec_version": spec.version,
            "spec_digest": digest,
            "node_ids": [n.id for n in spec.nodes],
            "source": source,
        }
        if goal_digest is not None:
            snapshot["goal_digest"] = goal_digest
        if not _write_exclusive_json(path, snapshot):
            return read_existing(), False
        return snapshot, True


def _has_run_progress(state_dir: Path, *, ignore_origin: Path | None = None) -> bool:
    """Look for published checkpoints regardless of the incoming manifest's node IDs."""
    if not state_dir.exists():
        return False
    return any(
        entry != ignore_origin
        and (
            entry.name.endswith(NODE_STATE_SUFFIX)
            or entry.name.endswith(".loop.json")
            or entry.name in {RUN_COMPLETE_FILE, "command_loops.json"}
        )
        for entry in state_dir.iterdir()
    )


def record_spec_snapshot(
    workdir: Path,
    run_id: str,
    spec: WorkflowSpec,
    manifest_source: str | None = None,
    *,
    goal_digest: str | None = None,
    _already_locked: bool = False,
    _ignore_origin: Path | None = None,
    _out_result: list[tuple[dict[str, Any], bool]] | None = None,
) -> str:
    """Record the first manifest snapshot, preserving the original no-goal helper format."""
    digest = spec_digest(spec)
    snap, published = _initialize_snapshot(
        workdir,
        run_id,
        spec,
        manifest_source,
        digest,
        goal_digest,
        already_locked=_already_locked,
        ignore_origin=_ignore_origin,
    )
    if _out_result is not None:
        _out_result.append((snap, published))
    return digest


def record_node_state(workdir: Path, run_id: str, node_exec: NodeExecution, spec_digest: str) -> None:
    """Persist one terminal-node checkpoint.

    The file is named ``<node_id>.node.json`` so resume can look up the
    last recorded iteration for loop nodes and skip already-completed
    nodes without re-executing their side effects.
    """
    state_dir = _run_state_dir(workdir, run_id)
    payload = {
        "version": STATE_VERSION,
        "spec_digest": spec_digest,
        "node_id": node_exec.node_id,
        "status": node_exec.status.value,
        "iterations": node_exec.iterations,
        "exit_code": node_exec.exit_code,
        "stdout": node_exec.stdout,
        "stderr": node_exec.stderr,
        "session_id": node_exec.session_id,
        "error": node_exec.error,
        "wall_time_seconds": node_exec.wall_time_seconds,
        "condition_skipped": node_exec.condition_skipped,
    }
    cleanup_confirmed = getattr(node_exec, "cleanup_confirmed", None)
    if cleanup_confirmed is not None:
        payload["cleanup_confirmed"] = cleanup_confirmed
    reap_receipt = getattr(node_exec, "reap_receipt", None)
    if reap_receipt is not None:
        payload["reap_receipt"] = reap_receipt
    from bernstein.core.persistence.atomic_write import write_atomic_json

    write_atomic_json(state_dir / f"{node_exec.node_id}.node.json", payload)


def load_node_state(workdir: Path, run_id: str, node_id: str) -> dict[str, Any] | None:
    """Return the persisted checkpoint for one node, or ``None``."""
    path = _run_state_dir(workdir, run_id) / f"{node_id}.node.json"
    if not path.exists():
        return None
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], data) if isinstance(data, dict) else None


def load_spec_snapshot(workdir: Path, run_id: str) -> dict[str, Any] | None:
    """Return the spec snapshot for a run, or ``None`` if not started."""
    path = _run_state_dir(workdir, run_id) / SPEC_SNAPSHOT_FILE
    if not path.exists():
        return None
    try:
        loaded: Any = json.loads(path.read_text(encoding="utf-8"))
        return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def record_run_complete(workdir: Path, run_id: str, succeeded: bool) -> None:
    """Write a sentinel so resume knows the run already finished."""
    state_dir = _run_state_dir(workdir, run_id)
    state_dir.mkdir(parents=True, exist_ok=True)
    from bernstein.core.persistence.atomic_write import write_atomic_json

    write_atomic_json(state_dir / RUN_COMPLETE_FILE, {"succeeded": succeeded, "completed_at_epoch": time.time()})


def run_complete_marker_exists(workdir: Path, run_id: str) -> dict[str, Any] | None:
    """Return the completion marker if the run finished, else None."""
    path = _run_state_dir(workdir, run_id) / RUN_COMPLETE_FILE
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------------------
# Audit hook
# ---------------------------------------------------------------------------

# An audit emitter is a sync callable matching the loose contract used
# elsewhere in core (handlers in core/protocols/acp use the same shape):
# ``(event_type, resource_id, details)``.  Keeping it as a Callable
# instead of importing :class:`AuditLog` avoids a hard dependency on the
# security stack - the runner runs fine without it.
AuditEmitter = Callable[[str, str, dict[str, Any]], None]


def _default_audit_emitter(event_type: str, resource_id: str, details: dict[str, Any]) -> None:
    """Log audit events at INFO level when no real audit log is wired in.

    This keeps workflow runs observable in production without forcing the
    user to bring up the HMAC chain - which is wired in higher layers
    (orchestrator boot) and not always present in CLI-direct runs.
    """
    logger.info("workflow.audit event=%s resource=%s details=%s", event_type, resource_id, details)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _validate_cleanup_fields(
    payload: dict[str, Any],
    *,
    status: NodeStatus,
    source_label: str,
) -> tuple[bool | None, dict[str, Any] | None]:
    """Validate optional ``cleanup_confirmed`` and ``reap_receipt`` checkpoint fields fail-closed."""
    cleanup_confirmed: bool | None = None
    if "cleanup_confirmed" in payload:
        raw_cc = payload["cleanup_confirmed"]
        if type(raw_cc) is not bool:
            raise WorkflowRunError(f"invalid cleanup_confirmed field in {source_label}")
        cleanup_confirmed = raw_cc
        if cleanup_confirmed is False and status != NodeStatus.FAILED:
            raise WorkflowRunError(f"contradictory cleanup_confirmed=False for {status.value} node in {source_label}")

    reap_receipt: dict[str, Any] | None = None
    if "reap_receipt" in payload:
        raw_rr = payload["reap_receipt"]
        if type(raw_rr) is not dict:
            raise WorkflowRunError(f"invalid reap_receipt field in {source_label}")
        typed_rr = cast(dict[str, Any], raw_rr)
        raw_cd: object = typed_rr.get("confirmed_dead")
        if type(raw_cd) is not bool:
            raise WorkflowRunError(f"invalid reap_receipt.confirmed_dead field in {source_label}")
        pipes_ok = True
        if "pipes_closed" in typed_rr:
            raw_pc: object = typed_rr["pipes_closed"]
            if type(raw_pc) is not bool:
                raise WorkflowRunError(f"invalid reap_receipt.pipes_closed field in {source_label}")
            pipes_ok = raw_pc
        expected_cc = raw_cd and pipes_ok
        if cleanup_confirmed is None or cleanup_confirmed != expected_cc:
            raise WorkflowRunError(f"contradictory cleanup_confirmed and reap_receipt in {source_label}")
        reap_receipt = typed_rr

    return cleanup_confirmed, reap_receipt


def _load_validated_node_state(
    workdir: Path,
    run_id: str,
    node_id: str,
    expected_digest: str,
) -> NodeExecution | None:
    """Load and strictly validate ``<node_id>.node.json``, raising :class:`WorkflowRunError` on corruption."""
    state_dir = _run_state_dir(workdir, run_id)
    path = state_dir / f"{node_id}{NODE_STATE_SUFFIX}"
    saved = load_node_state(workdir, run_id, node_id)
    if saved is None:
        if path.exists():
            raise WorkflowRunError(f"unreadable saved node {node_id} in workflow run {run_id}")
        return None
    if saved.get("spec_digest") != expected_digest or saved.get("node_id") != node_id:
        raise WorkflowRunError(f"invalid saved node {node_id} in workflow run {run_id}")
    raw_status = saved.get("status")
    if type(raw_status) is not str or raw_status not in (
        NodeStatus.SUCCESS.value,
        NodeStatus.FAILED.value,
        NodeStatus.SKIPPED.value,
    ):
        raise WorkflowRunError(f"invalid saved node status for {node_id}")
    cond_skipped = saved.get("condition_skipped", False)
    if type(cond_skipped) is not bool:
        raise WorkflowRunError(f"invalid saved node {node_id} in workflow run {run_id}")
    iterations = saved.get("iterations", 1)
    if type(iterations) is not int or iterations < 0:
        raise WorkflowRunError(f"invalid saved node {node_id} in workflow run {run_id}")
    exit_code = saved.get("exit_code")
    if exit_code is not None and type(exit_code) is not int:
        raise WorkflowRunError(f"invalid saved node {node_id} in workflow run {run_id}")
    stdout = saved.get("stdout", "")
    stderr = saved.get("stderr", "")
    session_id = saved.get("session_id", "")
    error = saved.get("error", "")
    wall_time = saved.get("wall_time_seconds", 0.0)
    if (
        type(stdout) is not str
        or type(stderr) is not str
        or type(session_id) is not str
        or type(error) is not str
        or type(wall_time) not in (int, float)
    ):
        raise WorkflowRunError(f"invalid saved node {node_id} in workflow run {run_id}")

    status_enum = NodeStatus(raw_status)
    cleanup_confirmed, reap_receipt = _validate_cleanup_fields(
        saved,
        status=status_enum,
        source_label=path.name,
    )
    return NodeExecution(
        node_id=node_id,
        status=status_enum,
        iterations=iterations,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        session_id=session_id,
        error=error,
        wall_time_seconds=float(wall_time),
        condition_skipped=cond_skipped,
        cleanup_confirmed=cleanup_confirmed,
        reap_receipt=reap_receipt,
    )


def _read_loop_json(path: Path) -> dict[str, Any]:
    try:
        value: Any = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return cast(dict[str, Any], value)
    except (OSError, UnicodeError, ValueError) as exc:
        raise WorkflowRunError(f"unreadable command-loop checkpoint {path.name}") from exc


@dataclass
class _CommandLoopState:
    path: Path
    node_id: str
    digest: str
    phase: str = "new"
    iteration: int = 1
    result: NodeExecution | None = None

    @classmethod
    def load(cls, directory: Path, node: WorkflowNode, digest: str) -> _CommandLoopState:
        path = directory / f"{node.id}.loop.json"
        state = cls(path, node.id, digest)
        if not path.exists():
            return state
        data = _read_loop_json(path)
        index, phase = data.get("iteration"), data.get("phase")
        assert node.loop is not None
        if (
            data.get("version") != 1
            or data.get("node_id") != node.id
            or data.get("spec_digest") != digest
            or type(index) is not int
            or not 1 <= index <= node.loop.max_iterations
            or (phase in ("new", "checking when") and index != 1)
            or phase
            not in (
                "new",
                "checking when",
                "ready",
                "running command",
                "command finished",
                "checking until",
                "terminal",
            )
        ):
            raise WorkflowRunError(f"invalid command-loop checkpoint {path.name}")
        state.iteration, state.phase = index, phase
        if phase in ("command finished", "terminal"):
            try:
                raw_result: object = data["result"]
                if not isinstance(raw_result, dict):
                    raise TypeError("expected result object")
                result_payload = cast(dict[str, Any], raw_result)
                raw_status = result_payload["status"]
                if type(raw_status) is not str:
                    raise TypeError("expected string status")
                status_enum = NodeStatus(raw_status)
                cond_skipped = result_payload.get("condition_skipped", False)
                if type(cond_skipped) is not bool:
                    raise TypeError("expected bool condition_skipped")
                cleanup_confirmed, reap_receipt = _validate_cleanup_fields(
                    result_payload,
                    status=status_enum,
                    source_label=path.name,
                )
                result_data: dict[str, Any] = {
                    **result_payload,
                    "status": status_enum,
                    "cleanup_confirmed": cleanup_confirmed,
                    "reap_receipt": reap_receipt,
                }
                state.result = NodeExecution(**result_data)
                if state.result.node_id != node.id or state.result.iterations not in (0, index):
                    raise ValueError("node or iteration mismatch")
                if phase == "command finished" and (
                    state.result.status != NodeStatus.SUCCESS or state.result.iterations != index
                ):
                    raise ValueError("expected successful command")
            except WorkflowRunError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise WorkflowRunError(f"invalid command result in {path.name}") from exc
        return state

    def write(self, phase: str, iteration: int, result: NodeExecution | None = None) -> None:
        from bernstein.core.persistence.atomic_write import write_atomic_json

        payload: dict[str, Any] = {
            "version": 1,
            "node_id": self.node_id,
            "spec_digest": self.digest,
            "phase": phase,
            "iteration": iteration,
        }
        if result is not None:
            result_dict = asdict(result)
            if result.cleanup_confirmed is None:
                result_dict.pop("cleanup_confirmed", None)
            if result.reap_receipt is None:
                result_dict.pop("reap_receipt", None)
            payload["result"] = result_dict
        write_atomic_json(self.path, payload)
        self.phase, self.iteration, self.result = phase, iteration, result


class WorkflowRunner:
    """Executes :class:`WorkflowSpec` manifests.

    Args:
        spawner: Optional :class:`AgentSpawner` for agent-typed nodes.
            When omitted, agent-typed nodes raise
            :class:`WorkflowRunError`.  Tests building command-only
            workflows can pass ``None`` here.
        workdir: Working directory for command-typed node executions
            (isolated process group / Windows Job Object).  Defaults to
            the current process's cwd.
        audit_emitter: Optional callable for audit events.  Defaults to
            a logger that writes structured INFO lines.
        max_parallel: Cap on concurrent node executions.  ``None``
            uses ``min(layer_size, 8)`` per layer.
        env: Environment overlay applied to command nodes.  ``None``
            inherits the runner's environment.
        max_output_bytes: Per-stream byte cap for captured ``stdout`` and
            ``stderr`` on command nodes.  Defaults to 4 MiB.
    """

    def __init__(
        self,
        *,
        spawner: AgentSpawner | None = None,
        workdir: Path | None = None,
        audit_emitter: AuditEmitter | None = None,
        max_parallel: int | None = None,
        env: dict[str, str] | None = None,
        max_output_bytes: int = _DEFAULT_MAX_COMMAND_OUTPUT_BYTES,
    ) -> None:
        if max_output_bytes < 1:
            raise ValueError("max_output_bytes must be >= 1")
        self._spawner = spawner
        self._workdir = (workdir or Path.cwd()).resolve()
        self._audit = audit_emitter or _default_audit_emitter
        self._max_parallel = max_parallel
        self._env = env
        self._max_output_bytes = max_output_bytes

    # ----- public entry -----------------------------------------------------

    def resume(
        self,
        spec: WorkflowSpec,
        *,
        goal: str = "",
        run_id: str | None = None,
    ) -> WorkflowExecution:
        """Resume a saved workflow under its run's execution lock."""
        if run_id is None:
            raise WorkflowRunError("resume requires a run_id to re-enter a prior run")
        with self._entry(spec, run_id, goal=goal, new_allowed=False) as before_effects:
            return self._resume(spec, goal=goal, run_id=run_id, before_effects=before_effects)

    def _resume(
        self,
        spec: WorkflowSpec,
        *,
        goal: str = "",
        run_id: str,
        before_effects: Callable[[str], None],
    ) -> WorkflowExecution:
        """Resume a workflow run from the first non-completed node.

        Validates that the provided spec matches the digest recorded at
        run start; a mismatch is refused with a clear error so two manifest
        definitions are never mixed.

        Args:
            spec: Validated workflow manifest.
            goal: Free-text goal substituted into ``{goal}`` placeholders.
            run_id: Pre-allocated run id.  Required when resuming a run
                that was started with one - the id is the resume key.

        Returns:
            A :class:`WorkflowExecution` whose ``nodes`` include every
            already-completed node from the prior run (read from disk)
            plus every node executed by this resume.

        Spec digest validation:
        The SHA-256 digest is computed from the spec's canonical JSON
        projection (key-sorted, no defaults, no None fields) at run start.
        Resume computes the same digest from the current spec; a mismatch
        raises ``WorkflowRunError`` with the first 16 hex chars of each
        digest for easy comparison.  Formatting differences in the YAML
        source do not affect the digest.

        Loop node resume behavior:
        A command loop continues at its first unstarted effect using its
        retained iteration budget. An effect whose outcome is uncertain
        requires the operator to review the retained results.

        Raises:
            WorkflowRunError: The run is already finished, the spec
                digest does not match, or no prior run state exists.
        """
        recorded_digest = spec_digest(spec)
        execution = WorkflowExecution(spec_name=spec.name, run_id=run_id)
        start = time.monotonic()

        before_effects("workflow.resume")
        results: dict[str, NodeExecution] = {}
        layers = spec.topological_order()
        aborted = False
        unconfirmed_cleanup = False

        for layer in layers:
            layer_aborted = aborted
            layer_unconfirmed = unconfirmed_cleanup
            ready_nodes: list[WorkflowNode] = []
            for node in layer:
                if layer_unconfirmed or (layer_aborted and not node.always_run):
                    skipped = NodeExecution(
                        node_id=node.id,
                        status=NodeStatus.SKIPPED,
                        error="skipped: prior node process cleanup unconfirmed" if layer_unconfirmed else "",
                    )
                    results[node.id] = skipped
                    execution.nodes.append(skipped)
                    continue

                # --- resume: check if node already completed ---
                existing = _load_validated_node_state(self._workdir, run_id, node.id, recorded_digest)
                if existing is not None:
                    # Node already executed in a prior run; skip it
                    # but respect its recorded state.
                    results[node.id] = existing
                    execution.nodes.append(existing)
                    # If this node failed, abort downstream processing
                    if existing.status == NodeStatus.FAILED:
                        aborted = True
                    if existing.cleanup_confirmed is False:
                        unconfirmed_cleanup = True
                    # If node succeeded or was condition-skipped, don't re-execute
                    # downstream nodes need to see the aborted flag only if FAILED
                    elif existing.status == NodeStatus.SUCCESS or existing.status == NodeStatus.SKIPPED:
                        pass  # continue - normal flow
                    continue  # node already done, skip re-execution

                if not node.always_run and not all(
                    self._dep_satisfied(results.get(dep)) for dep in node.depends_on if dep in results
                ):
                    skipped = NodeExecution(node_id=node.id, status=NodeStatus.SKIPPED)
                    results[node.id] = skipped
                    execution.nodes.append(skipped)
                    continue
                condition = self._command_loop_when(node, run_id)
                if condition is not None:
                    results[node.id] = condition
                    execution.nodes.append(condition)
                    if condition.status == NodeStatus.FAILED:
                        record_node_state(self._workdir, run_id, condition, recorded_digest)
                        aborted = True
                    continue
                ready_nodes.append(node)

            if not ready_nodes:
                continue

            layer_results = self._execute_layer(ready_nodes, goal=goal, run_id=run_id, spec_digest=recorded_digest)
            for node_exec in layer_results:
                results[node_exec.node_id] = node_exec
                execution.nodes.append(node_exec)
                if node_exec.status == NodeStatus.FAILED:
                    aborted = True
                if node_exec.cleanup_confirmed is False:
                    unconfirmed_cleanup = True

        execution.wall_time_seconds = time.monotonic() - start
        execution.succeeded = not aborted and all(
            r.status == NodeStatus.SUCCESS or r.condition_skipped for r in execution.nodes
        )
        record_run_complete(self._workdir, run_id, execution.succeeded)
        self._audit(
            "workflow.finish",
            spec.name,
            {
                "run_id": run_id,
                "succeeded": execution.succeeded,
                "wall_time_seconds": round(execution.wall_time_seconds, 3),
            },
        )
        return execution

    def run(
        self,
        spec: WorkflowSpec,
        *,
        goal: str = "",
        run_id: str | None = None,
    ) -> WorkflowExecution:
        """Run a new or interrupted workflow."""
        rid = run_id or uuid.uuid4().hex[:12]
        with self._entry(spec, rid, goal=goal, new_allowed=True) as before_effects:
            return self._run(spec, goal=goal, run_id=rid, before_effects=before_effects)

    def _run(
        self,
        spec: WorkflowSpec,
        *,
        goal: str = "",
        run_id: str,
        before_effects: Callable[[str], None],
    ) -> WorkflowExecution:
        """Execute ``spec`` end-to-end, with state persistence for resume.

        Args:
            spec: Validated workflow manifest.
            goal: Free-text goal substituted into ``{goal}`` placeholders
                in node prompts.  Mirrors ``bernstein run -g``.
            run_id: Optional pre-allocated run id.  When ``None`` a fresh
                short id is generated so audit consumers can correlate.

        Returns:
            A :class:`WorkflowExecution` describing every node that ran.
            The runner does not raise on per-node failure: callers
            inspect ``execution.succeeded`` and per-node statuses.

        Side effects (for resume support):
        - Records the spec and goal digests under ``runs/<run_id>/``
          relative to the configured working directory.
        - Persists a terminal ``NodeExecution`` checkpoint after every node
          transitions, so a later ``bernstein workflow resume`` can re-enter
          at the first non-completed node.
        - Writes ``run_complete.json`` when the run finishes, so a second
          ``resume`` call refuses with a clear error instead of re-running
          a finished DAG.

        State persisted under ``runs/<run_id>/``:

        * ``spec_snapshot.json`` - manifest name, version, digest, and
          optional source path; ``resume`` re-validates the digest.
        * ``<node_id>.node.json`` - one checkpoint per completed node.
        * ``<node_id>.loop.json`` - command-loop progress and iteration count.
        * ``run_complete.json`` - sentinel written when the DAG finishes
          (succeeded or failed).

        Resume behavior:
        ``run()`` also supports resume inline: if a ``run_id`` is given
        that already has persisted node state, already-completed nodes are
        read back from disk and skipped, so a killed run re-entered via
        ``bernstein workflow resume`` finishes the remaining nodes.  The
        spec digest recorded at run start is re-validated; a mismatch is
        refused with ``WorkflowRunError``.
        """
        rid = run_id
        execution = WorkflowExecution(spec_name=spec.name, run_id=rid)
        start = time.monotonic()

        spec_digest_result = spec_digest(spec)
        before_effects("workflow.start")
        results: dict[str, NodeExecution] = {}
        layers = spec.topological_order()
        aborted = False
        unconfirmed_cleanup = False

        for layer in layers:
            layer_aborted = aborted
            layer_unconfirmed = unconfirmed_cleanup
            ready_nodes: list[WorkflowNode] = []
            for node in layer:
                if layer_unconfirmed or (layer_aborted and not node.always_run):
                    skipped = NodeExecution(
                        node_id=node.id,
                        status=NodeStatus.SKIPPED,
                        error="skipped: prior node process cleanup unconfirmed" if layer_unconfirmed else "",
                    )
                    results[node.id] = skipped
                    execution.nodes.append(skipped)
                    continue

                # --- resume: check if node already completed ---
                existing = _load_validated_node_state(self._workdir, rid, node.id, spec_digest_result)
                if existing is not None:
                    # Node already executed in a prior run; skip it
                    # but respect its recorded state.
                    results[node.id] = existing
                    execution.nodes.append(existing)
                    # If this node failed, abort downstream processing
                    if existing.status == NodeStatus.FAILED:
                        aborted = True
                    if existing.cleanup_confirmed is False:
                        unconfirmed_cleanup = True
                    # If node succeeded or was condition-skipped, don't re-execute
                    # downstream nodes need to see the aborted flag only if FAILED
                    elif existing.status == NodeStatus.SUCCESS or existing.status == NodeStatus.SKIPPED:
                        pass  # continue - normal flow
                    continue  # node already done, skip re-execution

                if not node.always_run and not all(
                    self._dep_satisfied(results.get(dep)) for dep in node.depends_on if dep in results
                ):
                    skipped = NodeExecution(node_id=node.id, status=NodeStatus.SKIPPED)
                    results[node.id] = skipped
                    execution.nodes.append(skipped)
                    continue
                condition = self._command_loop_when(node, rid)
                if condition is not None:
                    results[node.id] = condition
                    execution.nodes.append(condition)
                    if condition.status == NodeStatus.FAILED:
                        record_node_state(self._workdir, rid, condition, spec_digest_result)
                        aborted = True
                    continue
                ready_nodes.append(node)

            if not ready_nodes:
                continue

            layer_results = self._execute_layer(ready_nodes, goal=goal, run_id=rid, spec_digest=spec_digest_result)
            for node_exec in layer_results:
                results[node_exec.node_id] = node_exec
                execution.nodes.append(node_exec)
                if node_exec.status == NodeStatus.FAILED:
                    aborted = True
                if node_exec.cleanup_confirmed is False:
                    unconfirmed_cleanup = True

        execution.wall_time_seconds = time.monotonic() - start
        execution.succeeded = not aborted and all(
            r.status == NodeStatus.SUCCESS or r.condition_skipped for r in execution.nodes
        )
        record_run_complete(self._workdir, rid, execution.succeeded)
        self._audit(
            "workflow.finish",
            spec.name,
            {
                "run_id": rid,
                "succeeded": execution.succeeded,
                "wall_time_seconds": round(execution.wall_time_seconds, 3),
            },
        )
        return execution

    # ----- internal helpers -------------------------------------------------

    @contextmanager
    def _entry(
        self,
        spec: WorkflowSpec,
        run_id: str,
        *,
        goal: str,
        new_allowed: bool,
    ) -> Generator[Callable[[str], None], None, None]:
        from bernstein.core.persistence.atomic_write import write_atomic_json
        from bernstein.core.persistence.file_locks import LockTimeout, cross_process_lock

        state_dir = _run_state_dir(self._workdir, _validated_run_id(run_id))
        lock = _run_lock_path(self._workdir, run_id)
        legacy_snapshot_lock = state_dir / "spec_snapshot.lock"
        loops = any(node.kind == "command" and node.loop is not None for node in spec.nodes)
        digest = spec_digest(spec)
        goal_hash = _goal_digest(goal)

        def _refuse_if_completed() -> None:
            if run_complete_marker_exists(self._workdir, run_id) is not None:
                self._audit(
                    "workflow.resume_refused",
                    spec.name,
                    {"run_id": run_id, "reason": "run already completed"},
                )
                raise WorkflowRunError(
                    f"workflow run {run_id} already completed; cannot resume a finished run, start a new run instead"
                )

        def _refuse_if_unconfirmed_cleanup(promoted: Sequence[NodeExecution] = ()) -> None:
            for node in spec.nodes:
                validated = _load_validated_node_state(self._workdir, run_id, node.id, digest)
                if validated is not None and validated.cleanup_confirmed is False:
                    self._audit(
                        "workflow.resume_refused",
                        spec.name,
                        {"run_id": run_id, "node_id": node.id, "reason": "unconfirmed process cleanup"},
                    )
                    raise WorkflowRunError(
                        f"cannot resume workflow run {run_id}: node {node.id} has unconfirmed process cleanup; "
                        "verify no processes remain before starting a new run"
                    )
            for res in promoted:
                if res.cleanup_confirmed is False:
                    self._audit(
                        "workflow.resume_refused",
                        spec.name,
                        {"run_id": run_id, "node_id": res.node_id, "reason": "unconfirmed process cleanup"},
                    )
                    raise WorkflowRunError(
                        f"cannot resume workflow run {run_id}: node {res.node_id} has unconfirmed process cleanup; "
                        "verify no processes remain before starting a new run"
                    )

        with ExitStack() as held:
            holding_legacy_lock = False
            try:
                held.enter_context(cross_process_lock(lock, timeout=0 if loops else None))
                if legacy_snapshot_lock.exists():
                    held.enter_context(cross_process_lock(legacy_snapshot_lock, timeout=0 if loops else None))
                    holding_legacy_lock = True
            except LockTimeout as exc:
                raise WorkflowRunError(f"workflow run {run_id} already has an active caller") from exc

            snapshot_path = state_dir / SPEC_SNAPSHOT_FILE
            origin = state_dir / "command_loops.json"
            initializing_marker = {
                "version": 2,
                "spec_digest": digest,
                "phase": "initializing",
                "goal_digest": goal_hash,
            }
            active_marker = {"version": 2, "spec_digest": digest, "phase": "active"}
            previous_marker = {"version": 1, "spec_digest": digest}

            if snapshot_path.exists():
                snapshot = load_spec_snapshot(self._workdir, run_id)
                if snapshot is None:
                    if not new_allowed:
                        raise WorkflowRunError(
                            f"no workflow run state for run {run_id} under {self._workdir / STATE_DIR_RELPATH}: "
                            f"{SPEC_SNAPSHOT_FILE} is missing or unreadable; "
                            "restore the original snapshot or start a new run with `bernstein workflow run`"
                        )
                    raise WorkflowRunError(f"unreadable manifest snapshot for workflow run {run_id}")
                _check_spec_digest(snapshot, digest, run_id)
                _refuse_if_completed()
                if "goal_digest" in snapshot:
                    self._check_goal(snapshot, spec, run_id, goal_hash, digest=digest)
            else:
                snapshot = None

            marker = _read_loop_json(origin) if origin.exists() else None
            initializing = False
            if marker is not None:
                if marker in (active_marker, previous_marker):
                    initializing = False
                elif (
                    marker.get("version") == 2
                    and marker.get("spec_digest") == digest
                    and marker.get("phase") == "initializing"
                    and set(marker) <= {"version", "spec_digest", "phase", "goal_digest"}
                ):
                    marker_goal = marker.get("goal_digest")
                    if marker_goal is not None and (
                        not isinstance(marker_goal, str) or re.fullmatch(r"[0-9a-f]{64}", marker_goal) is None
                    ):
                        raise WorkflowRunError(f"workflow run {run_id}: invalid command-loop manifest marker")
                    if snapshot is not None:
                        if "goal_digest" in snapshot:
                            if marker_goal != snapshot["goal_digest"]:
                                raise WorkflowRunError(
                                    f"workflow run {run_id}: command-loop initialization conflicts with recorded goal"
                                )
                        elif marker_goal is not None:
                            raise WorkflowRunError(
                                f"workflow run {run_id}: command-loop initialization conflicts with legacy snapshot"
                            )
                    elif marker_goal is not None and marker_goal != goal_hash:
                        raise WorkflowRunError(
                            f"goal mismatch for workflow run {run_id}; repeat the exact original goal"
                        )
                    initializing = True
                else:
                    raise WorkflowRunError(f"workflow run {run_id}: invalid command-loop manifest marker")

            if snapshot is None:
                if (marker is not None and not initializing) or _has_run_progress(state_dir, ignore_origin=origin):
                    raise WorkflowRunError(
                        f"cannot resume workflow run {run_id}: missing {SPEC_SNAPSHOT_FILE}; "
                        "restore the original snapshot or start a new run with a new run ID"
                    )
                if not new_allowed:
                    raise WorkflowRunError(
                        f"no workflow run state for run {run_id} under {self._workdir / STATE_DIR_RELPATH}: "
                        f"{SPEC_SNAPSHOT_FILE} is missing or unreadable; "
                        "restore the original snapshot or start a new run with `bernstein workflow run`"
                    )

            fresh = snapshot is None and marker is None and new_allowed
            initialize: list[_CommandLoopState] = []
            promote: list[NodeExecution] = []
            if loops:
                if initializing and (
                    any(state_dir.glob(f"*{NODE_STATE_SUFFIX}"))
                    or any(_read_loop_json(path).get("phase") != "new" for path in state_dir.glob("*.loop.json"))
                ):
                    raise WorkflowRunError(f"workflow run {run_id}: progress found during command-loop initialization")
                initialize, promote = self._preflight_loops(
                    spec,
                    run_id,
                    state_dir,
                    digest,
                    undispatched=fresh or initializing,
                    legacy=marker is None and not fresh,
                )
            if snapshot is not None:
                _refuse_if_unconfirmed_cleanup(promote)
            if snapshot is not None and "goal_digest" not in snapshot:
                self._check_goal(snapshot, spec, run_id, goal_hash, digest=digest, promoted=promote)

            def before_effects(start_event: str) -> None:
                nonlocal snapshot, fresh, initializing, initialize, promote, holding_legacy_lock
                snapshot_written = False
                if snapshot is None:
                    if not holding_legacy_lock and legacy_snapshot_lock.exists():
                        try:
                            held.enter_context(cross_process_lock(legacy_snapshot_lock, timeout=0 if loops else None))
                            holding_legacy_lock = True
                        except LockTimeout as exc:
                            raise WorkflowRunError(f"workflow run {run_id} already has an active caller") from exc
                    if snapshot_path.exists() or _has_run_progress(
                        state_dir, ignore_origin=origin if initializing else None
                    ):
                        snapshot, snapshot_written = _initialize_snapshot(
                            self._workdir,
                            run_id,
                            spec,
                            spec.name,
                            digest,
                            goal_hash,
                            already_locked=True,
                            ignore_origin=origin if initializing else None,
                        )
                        _refuse_if_completed()
                        if "goal_digest" in snapshot:
                            self._check_goal(snapshot, spec, run_id, goal_hash, digest=digest)
                        fresh = False
                        initializing = False
                        if loops:
                            initialize, promote = self._preflight_loops(
                                spec,
                                run_id,
                                state_dir,
                                digest,
                                undispatched=False,
                                legacy=not origin.exists(),
                            )
                        _refuse_if_unconfirmed_cleanup(promote)
                        if "goal_digest" not in snapshot:
                            self._check_goal(snapshot, spec, run_id, goal_hash, digest=digest, promoted=promote)
                    else:
                        wrote_origin = False

                        def _rollback_tentative_origin() -> None:
                            if wrote_origin:
                                with contextlib.suppress(OSError, WorkflowRunError):
                                    if origin.exists() and _read_loop_json(origin) == initializing_marker:
                                        origin.unlink(missing_ok=True)

                        if loops and fresh:
                            write_atomic_json(origin, initializing_marker)
                            wrote_origin = True
                        out_box: list[tuple[dict[str, Any], bool]] = []
                        try:
                            record_spec_snapshot(
                                self._workdir,
                                run_id,
                                spec,
                                manifest_source=spec.name,
                                goal_digest=goal_hash,
                                _already_locked=True,
                                _ignore_origin=origin if (wrote_origin or initializing) else None,
                                _out_result=out_box,
                            )
                        except WorkflowRunError:
                            _rollback_tentative_origin()
                            raise
                        if out_box:
                            snapshot, snapshot_written = out_box[0]
                        else:
                            loaded_after = load_spec_snapshot(self._workdir, run_id)
                            snapshot = loaded_after or {}
                            snapshot_written = loaded_after is not None
                        if not snapshot_written:
                            _rollback_tentative_origin()
                            fresh = False
                            initializing = False
                            _refuse_if_completed()
                            if "goal_digest" in snapshot:
                                self._check_goal(snapshot, spec, run_id, goal_hash, digest=digest)
                            if loops:
                                initialize, promote = self._preflight_loops(
                                    spec,
                                    run_id,
                                    state_dir,
                                    digest,
                                    undispatched=False,
                                    legacy=not origin.exists(),
                                )
                            _refuse_if_unconfirmed_cleanup(promote)
                            if "goal_digest" not in snapshot:
                                self._check_goal(snapshot, spec, run_id, goal_hash, digest=digest, promoted=promote)

                self._audit(
                    start_event,
                    spec.name,
                    {"run_id": run_id, "node_count": len(spec.nodes), "goal": goal},
                )
                if snapshot_written:
                    self._audit(
                        "workflow.spec_snapshot_recorded",
                        spec.name,
                        {"run_id": run_id, "spec_digest": digest},
                    )
                for state in initialize:
                    state.write("new", 1)
                for result in promote:
                    record_node_state(self._workdir, run_id, result, digest)
                if loops and (fresh or initializing):
                    # An absent loop record is recoverable only until this
                    # transition. All sibling effects are still undispatched.
                    write_atomic_json(origin, active_marker)
                if not loops:
                    held.close()

            yield before_effects

    def _loop_state(self, node: WorkflowNode, run_id: str) -> _CommandLoopState:
        snapshot = load_spec_snapshot(self._workdir, run_id)
        assert snapshot is not None
        state = _CommandLoopState.load(_run_state_dir(self._workdir, run_id), node, snapshot["spec_digest"])
        if not state.path.exists():
            raise WorkflowRunError(f"uncertain command loop {node.id}: no iteration checkpoint")
        return state

    def _preflight_loops(
        self,
        spec: WorkflowSpec,
        run_id: str,
        directory: Path,
        digest: str,
        *,
        undispatched: bool,
        legacy: bool,
    ) -> tuple[list[_CommandLoopState], list[NodeExecution]]:
        # Terminal node files are authoritative. Check the entire eligible graph
        # before writing recovery state or evaluating any sibling's condition.
        initialize: list[_CommandLoopState] = []
        promote: list[NodeExecution] = []
        blocked: set[str] = set()
        aborted = False
        for layer in spec.topological_order():
            layer_aborted = aborted
            for node in layer:
                if layer_aborted and not node.always_run:
                    blocked.add(node.id)
                    continue
                saved_exec = _load_validated_node_state(self._workdir, run_id, node.id, digest)
                if saved_exec is not None:
                    if saved_exec.status == NodeStatus.FAILED:
                        aborted = True
                        blocked.add(node.id)
                    elif saved_exec.status == NodeStatus.SKIPPED and not saved_exec.condition_skipped:
                        blocked.add(node.id)
                    continue
                if not node.always_run and blocked.intersection(node.depends_on):
                    blocked.add(node.id)
                    continue
                if node.kind != "command" or node.loop is None:
                    continue
                state = _CommandLoopState.load(directory, node, digest)
                if not state.path.exists():
                    if not undispatched:
                        history = "legacy " if legacy else ""
                        raise WorkflowRunError(
                            f"uncertain {history}command loop {node.id}: no iteration checkpoint; "
                            "review effects before starting a new run"
                        )
                    initialize.append(state)
                if state.phase in {"checking when", "running command", "checking until"}:
                    raise WorkflowRunError(
                        f"uncertain command loop {node.id}, iteration {state.iteration} ({state.phase}); "
                        "review effects before starting a new run"
                    )
                if state.phase == "terminal":
                    assert state.result is not None
                    promote.append(state.result)
                    if state.result.status == NodeStatus.FAILED:
                        aborted = True
                        blocked.add(node.id)
                    elif state.result.status == NodeStatus.SKIPPED and not state.result.condition_skipped:
                        blocked.add(node.id)
        return initialize, promote

    def _check_goal(
        self,
        snapshot: dict[str, Any],
        spec: WorkflowSpec,
        run_id: str,
        goal_digest: str,
        *,
        digest: str,
        promoted: Sequence[NodeExecution] = (),
    ) -> None:
        if "goal_digest" in snapshot:
            recorded = snapshot["goal_digest"]
            if not isinstance(recorded, str) or re.fullmatch(r"[0-9a-f]{64}", recorded) is None:
                raise WorkflowRunError(f"invalid goal binding in workflow run {run_id}")
            if recorded != goal_digest:
                raise WorkflowRunError(f"goal mismatch for workflow run {run_id}; repeat the exact original goal")
        elif self._legacy_goal_needed(spec, run_id, digest=digest, promoted=promoted):
            raise WorkflowRunError(
                f"workflow run {run_id} has no original goal binding for a remaining prompt; "
                "review the retained results and start a new run"
            )

    def _legacy_goal_needed(
        self,
        spec: WorkflowSpec,
        run_id: str,
        *,
        digest: str,
        promoted: Sequence[NodeExecution] = (),
    ) -> bool:
        """Could an unfinished prompt consume the goal? Never evaluate a predicate here."""
        promoted_by_id = {res.node_id: res for res in promoted}
        unblocked: set[str] = set()
        aborted = False
        for layer in spec.topological_order():
            layer_aborted = aborted
            halted_by_interactive = False
            for node in layer:
                if layer_aborted and not node.always_run:
                    continue
                existing = _load_validated_node_state(self._workdir, run_id, node.id, digest)
                if existing is None and node.id in promoted_by_id:
                    existing = promoted_by_id[node.id]

                if existing is not None:
                    if existing.status == NodeStatus.FAILED:
                        aborted = True
                    elif self._dep_satisfied(existing):
                        unblocked.add(node.id)
                elif node.always_run or unblocked.issuperset(node.depends_on):
                    if node.interactive and node.when is None:
                        # An unconditional interactive gate stops the runner in this layer.
                        halted_by_interactive = True
                    elif not node.interactive and node.agent is not None and "{goal}" in (node.prompt or ""):
                        return True
                    # An unexecuted node may succeed or be intentionally condition-skipped.
                    unblocked.add(node.id)
            if halted_by_interactive:
                break
        return False

    @staticmethod
    def _dep_satisfied(dep_result: NodeExecution | None) -> bool:
        """Whether a dependency's outcome unblocks nodes depending on it.

        A plain success always unblocks.  A condition-gated skip
        (``when`` was false) unblocks too - it was intentionally not
        needed, not aborted.  Any other skip (cascading from a failed or
        itself-blocked dependency) still blocks, exactly as before
        ``when`` existed.
        """
        if dep_result is None:
            return False
        if dep_result.status == NodeStatus.SUCCESS:
            return True
        return dep_result.status == NodeStatus.SKIPPED and dep_result.condition_skipped

    def _execute_layer(
        self,
        nodes: list[WorkflowNode],
        *,
        goal: str,
        run_id: str,
        spec_digest: str,
    ) -> list[NodeExecution]:
        """Run a layer of ready nodes in parallel and collect their results.

        Each node's checkpoint is written as that node finishes, not when the
        layer joins.  A kill while a sibling is still running therefore keeps
        the record of every node that already completed, so a resume does not
        repeat their side effects.

        Args:
            nodes: Nodes whose dependencies are already satisfied.
            goal: Goal text passed through to agent prompts.
            run_id: Run identifier propagated into audit events.
            spec_digest: Digest recorded in each node checkpoint and
                re-validated on resume.

        Returns:
            One :class:`NodeExecution` per input node.
        """
        cancel_event = threading.Event()
        if len(nodes) == 1:
            only = self._execute_node(nodes[0], goal=goal, run_id=run_id, cancel_event=cancel_event)
            record_node_state(self._workdir, run_id, only, spec_digest)
            return [only]

        cap = self._max_parallel if self._max_parallel is not None else max(1, min(len(nodes), 8))
        results: list[NodeExecution] = []
        with ThreadPoolExecutor(max_workers=cap, thread_name_prefix="workflow") as pool:
            futures: dict[Future[NodeExecution], WorkflowNode] = {
                pool.submit(
                    self._execute_node,
                    node,
                    goal=goal,
                    run_id=run_id,
                    cancel_event=cancel_event,
                ): node
                for node in nodes
            }
            try:
                for future in as_completed(futures):
                    completed = future.result()
                    record_node_state(self._workdir, run_id, completed, spec_digest)
                    results.append(completed)
            except BaseException:
                cancel_event.set()
                for pending in futures:
                    pending.cancel()
                raise
        # Sort to preserve stable, deterministic order for callers.
        order = {node.id: idx for idx, node in enumerate(nodes)}
        results.sort(key=lambda r: order.get(r.node_id, 0))
        return results

    def _execute_node(
        self,
        node: WorkflowNode,
        *,
        goal: str,
        run_id: str,
        cancel_event: threading.Event | None = None,
    ) -> NodeExecution:
        """Run a single node, including any loop iterations.

        Args:
            node: The node to execute.
            goal: Goal text for prompt substitution.
            run_id: Run identifier for audit events.
            cancel_event: Optional per-layer cancellation signal shared across
                sibling workers so layer failure/interrupt aborts in-flight commands.

        Returns:
            The terminal :class:`NodeExecution` for this node.
        """
        active_cancel = cancel_event if cancel_event is not None else _LAYER_CANCEL_EVENT.get()
        if active_cancel is not None and active_cancel.is_set():
            raise KeyboardInterrupt
        token = _LAYER_CANCEL_EVENT.set(active_cancel)
        try:
            if node.interactive:
                self._audit("workflow.interactive_blocked", node.id, {"run_id": run_id})
                raise NotImplementedError(
                    f"node {node.id!r} requires an interactive approval gate; approval gates ship in #1110",
                )

            self._audit(
                "workflow.node_start",
                node.id,
                {"run_id": run_id, "kind": node.kind, "loop": node.loop is not None},
            )
            start = time.monotonic()
            result: NodeExecution
            if node.loop is not None:
                result = self._execute_loop_node(node, node.loop, goal=goal, run_id=run_id)
            else:
                result = self._execute_once(node, goal=goal, run_id=run_id, iteration=1)
                result.iterations = 1
            result.wall_time_seconds = time.monotonic() - start
            finish_details: dict[str, Any] = {
                "run_id": run_id,
                "status": result.status.value,
                "iterations": result.iterations,
                "exit_code": result.exit_code,
                "wall_time_seconds": round(result.wall_time_seconds, 3),
            }
            if result.cleanup_confirmed is not None:
                finish_details["cleanup_confirmed"] = result.cleanup_confirmed
            if result.reap_receipt is not None:
                finish_details["reap_receipt"] = result.reap_receipt
            self._audit("workflow.node_finish", node.id, finish_details)
            return result
        finally:
            _LAYER_CANCEL_EVENT.reset(token)

    def _execute_loop_node(
        self,
        node: WorkflowNode,
        loop: LoopSpec,
        *,
        goal: str,
        run_id: str,
    ) -> NodeExecution:
        """Re-fire a node until ``loop.until`` exits 0 or budget runs out.

        Args:
            node: The looping node.
            loop: The :class:`LoopSpec` attached to ``node``.
            goal: Goal text for prompt substitution.
            run_id: Run identifier for audit events.

        Returns:
            The final :class:`NodeExecution`.  When iterations exhaust
            without the predicate passing, status is FAILED with a
            descriptive ``error`` message.
        """
        if node.kind == "command":
            return self._execute_command_loop(node, loop, goal=goal, run_id=run_id)
        last: NodeExecution | None = None
        for iteration in range(1, loop.max_iterations + 1):
            last = self._execute_once(node, goal=goal, run_id=run_id, iteration=iteration)
            last.iterations = iteration
            if last.status == NodeStatus.FAILED:
                return last
            try:
                if self._loop_predicate_passes(loop.until):
                    return last
            except subprocess.TimeoutExpired:
                last.status = NodeStatus.FAILED
                last.exit_code = None
                last.error = f"loop predicate timed out after {_PREDICATE_TIMEOUT_SECONDS}s"
                return last
            self._audit(
                "workflow.loop_continue",
                node.id,
                {"run_id": run_id, "iteration": iteration, "predicate": loop.until},
            )

        # Exhausted without the predicate passing.
        assert last is not None
        last.status = NodeStatus.FAILED
        last.error = f"loop exhausted after {loop.max_iterations} iterations; predicate never exited 0: {loop.until!r}"
        return last

    def _execute_command_loop(self, node: WorkflowNode, loop: LoopSpec, *, goal: str, run_id: str) -> NodeExecution:
        state = self._loop_state(node, run_id)
        for index in range(state.iteration, loop.max_iterations + 1):
            if state.phase == "command finished":
                assert state.result is not None
                result = state.result
            elif state.phase == "ready":
                state.write("running command", index)
                result = self._execute_once(node, goal=goal, run_id=run_id, iteration=index)
                result.iterations = index
                if result.status == NodeStatus.FAILED:
                    state.write("terminal", index, result)
                    return result
                state.write("command finished", index, result)
            else:
                raise WorkflowRunError(
                    f"unexpected command-loop phase for {node.id}, iteration {state.iteration} ({state.phase})"
                )
            try:
                stopped = self._command_loop_predicate(loop.until, state, "checking until")
            except subprocess.TimeoutExpired:
                result.status = NodeStatus.FAILED
                result.exit_code = None
                result.error = f"loop predicate timed out after {_PREDICATE_TIMEOUT_SECONDS}s"
                state.write("terminal", index, result)
                return result
            if stopped:
                state.write("terminal", index, result)
                return result
            if index == loop.max_iterations:
                result.status = NodeStatus.FAILED
                result.error = (
                    f"loop exhausted after {loop.max_iterations} iterations; predicate never exited 0: {loop.until!r}"
                )
                state.write("terminal", index, result)
            else:
                state.write("ready", index + 1)
            self._audit(
                "workflow.loop_continue", node.id, {"run_id": run_id, "iteration": index, "predicate": loop.until}
            )
            if index == loop.max_iterations:
                return result
        raise WorkflowRunError(f"invalid command-loop iteration for {node.id}")

    def _command_loop_when(self, node: WorkflowNode, run_id: str) -> NodeExecution | None:
        if node.kind != "command" or node.loop is None:
            return self._evaluate_when(node, run_id)
        state = self._loop_state(node, run_id)
        if state.phase in {"ready", "command finished"}:
            return None
        if state.phase != "new":
            raise WorkflowRunError(
                f"unexpected command-loop phase for {node.id}, iteration {state.iteration} ({state.phase})"
            )
        if node.when is not None:
            outcome = self._evaluate_when(node, run_id, loop_state=state)
            if outcome is not None:
                state.write("terminal", 1, outcome)
                if outcome.status == NodeStatus.SKIPPED:
                    record_node_state(self._workdir, run_id, outcome, state.digest)
                return outcome
        state.write("ready", 1)
        return None

    def _command_loop_predicate(self, predicate: str, state: _CommandLoopState, checking_phase: str) -> bool:
        previous = state.phase, state.iteration, state.result
        state.write(checking_phase, state.iteration)
        try:
            return self._loop_predicate_passes(predicate)
        except UntrustedWorkspaceError:
            # This dispatch gate refuses before opening the predicate process.
            # Restore the last known state, including a completed command.
            state.write(*previous)
            raise

    def _evaluate_when(
        self, node: WorkflowNode, run_id: str, *, loop_state: _CommandLoopState | None = None
    ) -> NodeExecution | None:
        """Return the terminal outcome of a false or timed-out when predicate."""
        if node.when is None:
            return None
        try:
            passed = (
                self._loop_predicate_passes(node.when)
                if loop_state is None
                else self._command_loop_predicate(node.when, loop_state, "checking when")
            )
            if passed:
                return None
        except subprocess.TimeoutExpired:
            return NodeExecution(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error=f"when predicate timed out after {_PREDICATE_TIMEOUT_SECONDS}s",
            )
        self._audit("workflow.node_condition_skipped", node.id, {"run_id": run_id, "when": node.when})
        return NodeExecution(node_id=node.id, status=NodeStatus.SKIPPED, condition_skipped=True)

    def _require_trusted_workspace(self, resource_id: str, kind: str) -> None:
        """Refuse shell execution unless the workdir has been trusted.

        Args:
            resource_id: Node id (or ``"predicate"``) for the audit event.
            kind: What was about to run (``"command"`` or ``"predicate"``).

        Raises:
            UntrustedWorkspaceError: When the workspace is not trusted.
        """
        if is_workspace_trusted(self._workdir):
            return
        self._audit(
            "workflow.untrusted_workspace",
            resource_id,
            {"workdir": str(self._workdir), "kind": kind},
        )
        raise UntrustedWorkspaceError(self._workdir)

    def _loop_predicate_passes(self, predicate: str) -> bool:
        """Return ``True`` when the bash predicate exits with status 0.

        Shared by loop's ``until`` and a node's ``when``: both are
        manifest-authored bash predicates evaluated the same way (the
        name predates ``when`` - kept as-is since it's a monkeypatch
        seam an existing test reaches into directly).

        Raises:
            UntrustedWorkspaceError: When the workspace is not trusted.
            subprocess.TimeoutExpired: When the predicate exceeds its deadline.
        """
        self._require_trusted_workspace("predicate", "predicate")
        # SECURITY: shell=True required because predicates are manifest-authored
        # bash expressions (e.g. "test -f marker") that rely on shell parsing; not user input.
        # POSIX pipe EOF preserves the normal completion behavior of a
        # predicate with foreground or background output producers. On
        # Windows, use no pipes so a surviving descendant cannot hold a
        # communicate reader thread open after the deadline.
        output = subprocess.DEVNULL if IS_WINDOWS else subprocess.PIPE
        with subprocess.Popen(
            predicate,
            shell=True,  # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true
            cwd=str(self._workdir),
            env=self._env,
            stdout=output,
            stderr=output,
            start_new_session=not IS_WINDOWS,
        ) as proc:
            try:
                proc.communicate(timeout=_PREDICATE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                if not kill_process_group(proc.pid, sig=9):
                    proc.kill()
                raise
            return proc.returncode == 0

    def _execute_once(
        self,
        node: WorkflowNode,
        *,
        goal: str,
        run_id: str,
        iteration: int,
    ) -> NodeExecution:
        """Run a single iteration of a node.

        Routes by node kind: command-typed nodes shell out, agent-typed
        nodes go through the spawner.  Errors are caught and converted
        to FAILED :class:`NodeExecution` entries so the runner can
        surface them without aborting the whole DAG via exception.
        """
        if node.kind == "command":
            return self._execute_command(node, run_id=run_id, iteration=iteration)
        return self._execute_agent(node, goal=goal, run_id=run_id, iteration=iteration)

    def _reap_command_tree(
        self,
        proc: subprocess.Popen[Any],
        *,
        job: WindowsJobObject | None = None,
    ) -> ProcessReapReceipt:
        """Reap a command node's owned process group / Windows job tree."""
        return reap_owned_process_tree(
            proc,
            job=job,
            grace_seconds=0.5,
            confirm_seconds=0.5,
            poll_interval=0.02,
        )

    def _wait_for_command_completion(
        self,
        proc: subprocess.Popen[Any],
        out_thread: threading.Thread,
        err_thread: threading.Thread,
        *,
        command: str,
        timeout_seconds: int,
        deadline: float,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Wait for pipe EOF first, then reap the command leader process.

        Joining *out_thread* and *err_thread* before ``proc.wait()`` keeps an
        exited POSIX session leader as an unreaped zombie across the entire
        *timeout_seconds* window whenever a detached descendant holds
        ``stdout`` or ``stderr`` open, preventing the kernel from recycling
        ``pgid == proc.pid`` before timeout reaping runs.
        """
        active_cancel = cancel_event if cancel_event is not None else _LAYER_CANCEL_EVENT.get()

        def _remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        for reader in (out_thread, err_thread):
            while reader.is_alive():
                if active_cancel is not None and active_cancel.is_set():
                    raise KeyboardInterrupt
                rem = _remaining()
                if rem <= 0.0:
                    # Brief drain grace when the process closed its pipes right on
                    # the deadline boundary, without calling proc.poll()/wait().
                    reader.join(timeout=0.05)
                    if reader.is_alive():
                        raise subprocess.TimeoutExpired(command, timeout_seconds)
                    break
                reader.join(timeout=min(rem, 0.05))

        while True:
            if active_cancel is not None and active_cancel.is_set():
                raise KeyboardInterrupt
            rem = _remaining()
            wait_slice = 0.02 if rem <= 0.0 else min(rem, 0.05)
            try:
                proc.wait(timeout=wait_slice)
                return
            except subprocess.TimeoutExpired:
                if _remaining() <= 0.0:
                    raise subprocess.TimeoutExpired(command, timeout_seconds) from None

    def _execute_command(
        self,
        node: WorkflowNode,
        *,
        run_id: str = "",
        iteration: int = 1,
        cancel_event: threading.Event | None = None,
    ) -> NodeExecution:
        """Execute a command-typed node inside an owned process group / job.

        Uses ``shell=True`` so manifest authors can write idiomatic bash
        (pipes, redirects, &&).  ``timeout_seconds`` bounds both pipe EOF and
        process exit: on timeout or ``KeyboardInterrupt`` the owned process
        group (POSIX) or Job Object / process tree (Windows) is reaped, output
        readers are cancelled cleanly, and ``cleanup_confirmed`` is ``True``
        only when both group/job exit and pipe closure were observed.

        An untrusted workspace yields a FAILED node without spawning
        anything.
        """
        assert node.command is not None
        active_cancel = cancel_event if cancel_event is not None else _LAYER_CANCEL_EVENT.get()
        if active_cancel is not None and active_cancel.is_set():
            raise KeyboardInterrupt
        try:
            self._require_trusted_workspace(node.id, "command")
        except UntrustedWorkspaceError as exc:
            return NodeExecution(node_id=node.id, status=NodeStatus.FAILED, exit_code=None, error=str(exc))

        out_state = _PipeDrainState()
        err_state = _PipeDrainState()
        stop_readers = threading.Event()
        cap = self._max_output_bytes

        def _append_capped(state: _PipeDrainState, data: bytes) -> None:
            with state.lock:
                if state.captured_bytes < cap:
                    room = cap - state.captured_bytes
                    if len(data) <= room:
                        state.chunks.append(data)
                        state.captured_bytes += len(data)
                    else:
                        state.chunks.append(data[:room])
                        state.captured_bytes = cap
                        state.truncated = True
                else:
                    state.truncated = True

        def _format_stream(state: _PipeDrainState) -> str:
            with state.lock:
                raw = b"".join(state.chunks)
                was_truncated = state.truncated
            text = raw.decode("utf-8", errors="replace")
            if IS_WINDOWS:
                text = text.replace("\r\n", "\n")
            if was_truncated:
                text += _TRUNCATED_OUTPUT_NOTICE
            return text

        def _drain_pipe(stream: IO[bytes] | None, state: _PipeDrainState) -> None:
            if stream is None:
                state.eof = True
                return
            if IS_WINDOWS:
                _drain_pipe_windows(stream, state, stop_readers, _append_capped)
                return

            import selectors

            sel: selectors.BaseSelector | None = None
            try:
                fd = stream.fileno()
                os.set_blocking(fd, False)
                sel = selectors.DefaultSelector()
                sel.register(fd, selectors.EVENT_READ)
                while not stop_readers.is_set():
                    if not sel.select(timeout=0.04):
                        continue
                    while not stop_readers.is_set():
                        try:
                            chunk = os.read(fd, 65536)
                        except BlockingIOError:
                            break
                        if not chunk:
                            state.eof = True
                            return
                        _append_capped(state, chunk)
            except OSError:
                pass
            finally:
                if sel is not None:
                    with contextlib.suppress(OSError):
                        sel.close()
                with contextlib.suppress(OSError):
                    stream.close()

        deadline: float = time.monotonic() + node.timeout_seconds

        with ExitStack() as stack:
            job: WindowsJobObject | None = None
            if WindowsJobObject.available():
                candidate_job = stack.enter_context(WindowsJobObject())
                if candidate_job.create():
                    job = candidate_job

            started_threads: list[threading.Thread] = []
            out_started = False
            err_started = False

            def _reap_and_close_readers(target_proc: subprocess.Popen[Any]) -> tuple[ProcessReapReceipt, bool]:
                receipt = self._reap_command_tree(target_proc, job=job)
                eof_deadline = time.monotonic() + 0.15
                for t in started_threads:
                    t.join(timeout=max(0.0, eof_deadline - time.monotonic()))
                stop_readers.set()
                for t in started_threads:
                    t.join(timeout=0.5)
                if not out_started and target_proc.stdout is not None:
                    with contextlib.suppress(OSError):
                        target_proc.stdout.close()
                if not err_started and target_proc.stderr is not None:
                    with contextlib.suppress(OSError):
                        target_proc.stderr.close()
                pipes_closed = out_state.eof and err_state.eof and all(not t.is_alive() for t in started_threads)
                if receipt.confirmed_dead and pipes_closed:
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        target_proc.wait(timeout=0.05)
                return receipt, pipes_closed

            # SECURITY: shell=True required because command-typed workflow nodes are
            # manifest-authored bash strings using idiomatic pipes/redirects/&&; not user input.
            popen_kwargs: dict[str, Any] = {
                "cwd": str(self._workdir),
                "env": self._env,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "bufsize": 0,
                **process_group_popen_kwargs(),
            }
            if active_cancel is not None and active_cancel.is_set():
                raise KeyboardInterrupt
            proc = subprocess.Popen(
                node.command,
                shell=True,  # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true
                **popen_kwargs,
            )
            try:
                if job is not None and not job.assign(proc.pid):
                    logger.warning(
                        "Failed to assign command node %s (PID %d) to Windows Job Object",
                        node.id,
                        proc.pid,
                    )

                out_thread = threading.Thread(
                    target=_drain_pipe,
                    args=(proc.stdout, out_state),
                    name=f"wf-stdout-{node.id}",
                    daemon=True,
                )
                err_thread = threading.Thread(
                    target=_drain_pipe,
                    args=(proc.stderr, err_state),
                    name=f"wf-stderr-{node.id}",
                    daemon=True,
                )
                out_thread.start()
                out_started = True
                started_threads.append(out_thread)
                err_thread.start()
                err_started = True
                started_threads.append(err_thread)

                self._wait_for_command_completion(
                    proc,
                    out_thread,
                    err_thread,
                    command=node.command,
                    timeout_seconds=node.timeout_seconds,
                    deadline=deadline,
                    cancel_event=active_cancel,
                )
            except subprocess.TimeoutExpired:
                receipt, pipes_closed = _reap_and_close_readers(proc)
                confirmed = receipt.confirmed_dead and pipes_closed
                details = {**receipt.to_details(), "pipes_closed": pipes_closed}
                self._audit(
                    "workflow.command_timeout_reap",
                    node.id,
                    {
                        "run_id": run_id,
                        "timeout_seconds": node.timeout_seconds,
                        "cleanup_confirmed": confirmed,
                        **details,
                    },
                )
                error = (
                    f"command timed out after {node.timeout_seconds}s"
                    if confirmed
                    else f"command timed out after {node.timeout_seconds}s (process cleanup unconfirmed)"
                )
                return NodeExecution(
                    node_id=node.id,
                    status=NodeStatus.FAILED,
                    exit_code=None,
                    stdout=_format_stream(out_state),
                    stderr=_format_stream(err_state),
                    error=error,
                    cleanup_confirmed=confirmed,
                    reap_receipt=dict(details),
                )
            except KeyboardInterrupt:
                receipt, pipes_closed = _reap_and_close_readers(proc)
                confirmed = receipt.confirmed_dead and pipes_closed
                details = {**receipt.to_details(), "pipes_closed": pipes_closed}
                self._audit(
                    "workflow.command_interrupt_reap",
                    node.id,
                    {"run_id": run_id, "cleanup_confirmed": confirmed, **details},
                )
                if not confirmed and run_id:
                    snap = load_spec_snapshot(self._workdir, run_id)
                    snap_digest = snap.get("spec_digest") if isinstance(snap, dict) else None
                    if isinstance(snap_digest, str) and re.fullmatch(r"[0-9a-f]{64}", snap_digest):
                        record_node_state(
                            self._workdir,
                            run_id,
                            NodeExecution(
                                node_id=node.id,
                                status=NodeStatus.FAILED,
                                iterations=max(iteration, 1),
                                exit_code=None,
                                stdout=_format_stream(out_state),
                                stderr=_format_stream(err_state),
                                error="command interrupted (process cleanup unconfirmed)",
                                cleanup_confirmed=False,
                                reap_receipt=dict(details),
                            ),
                            snap_digest,
                        )
                raise
            except BaseException:
                _reap_and_close_readers(proc)
                raise

        exit_code = proc.returncode if proc.returncode is not None else 1
        status = NodeStatus.SUCCESS if exit_code == 0 else NodeStatus.FAILED
        return NodeExecution(
            node_id=node.id,
            status=status,
            exit_code=exit_code,
            stdout=_format_stream(out_state),
            stderr=_format_stream(err_state),
            error="" if status == NodeStatus.SUCCESS else f"exit {exit_code}",
        )

    def _execute_agent(
        self,
        node: WorkflowNode,
        *,
        goal: str,
        run_id: str,
        iteration: int,
    ) -> NodeExecution:
        """Dispatch an agent-typed node through the existing AgentSpawner.

        Builds a one-shot :class:`Task` from the node's ``agent`` (role)
        and ``prompt`` and feeds it to :meth:`AgentSpawner.spawn_for_tasks`.
        Result correlation is via the returned :class:`AgentSession.id`.
        """
        if self._spawner is None:
            return NodeExecution(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error="agent-typed node requires a configured AgentSpawner",
            )
        if node.agent is None or node.prompt is None:  # pragma: no cover - guarded by validator
            return NodeExecution(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error="agent-typed node missing agent/prompt fields",
            )

        from bernstein.core.tasks.models import Task

        prompt_body = _substitute_goal(node.prompt, goal)
        # Carry workflow context inside the description so audit / token
        # accounting can attribute the spend to the manifest, and so a
        # ``fresh_context`` loop creates a distinct task id per iteration
        # - the spawner uses task id as the session correlation key.
        suffix = f"@iter{iteration}" if node.fresh_context or iteration > 1 else ""
        task_id = f"wf-{node.id}-{run_id}{suffix}"
        task = Task(
            id=task_id,
            title=f"workflow:{node.id}",
            description=prompt_body,
            role=node.agent,
            cli=node.cli,
            model=node.model,
            effort=node.effort,
        )

        try:
            session = self._spawner.spawn_for_tasks([task])
        except Exception as exc:
            logger.exception("Spawner raised for node %s", node.id)
            return NodeExecution(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error=f"spawn failed: {exc}",
            )

        return NodeExecution(
            node_id=node.id,
            status=NodeStatus.SUCCESS,
            session_id=session.id,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _substitute_goal(prompt: str, goal: str) -> str:
    """Substitute ``{goal}`` placeholders without breaking literal braces.

    A single-pass ``str.replace`` is sufficient - workflow prompts don't
    use full Python ``str.format`` because nodes routinely embed shell
    snippets and curly braces in code samples that we must not interpret.

    Args:
        prompt: Raw prompt text from the manifest.
        goal: Goal string to substitute in.

    Returns:
        Prompt text with ``{goal}`` replaced.
    """
    if "{goal}" not in prompt:
        return prompt
    return prompt.replace("{goal}", goal)


def shell_join(parts: list[str]) -> str:
    """Public ``shlex.join`` wrapper for tests that build commands."""
    return shlex.join(parts)
