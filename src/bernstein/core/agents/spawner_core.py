"""Core AgentSpawner class and prompt rendering utilities."""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import inspect
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from bernstein.adapters.base import (
    DEFAULT_TIMEOUT_SECONDS,
    AdapterCooldownError,
    RateLimitError,
    SpawnError,
    SpawnResult,
    accepts_keyword,
)
from bernstein.adapters.env_isolation import agent_token_scope, use_agent_token
from bernstein.adapters.openclaw import API_KEY_ENV as OPENCLAW_API_KEY_ENV
from bernstein.adapters.openclaw import resolve_openclaw_route
from bernstein.adapters.plugin_sdk import (
    SAMPLING_PARAM_KEYS,
    SamplingParamsRefusal,
    ensure_sampling_params_supported,
)
from bernstein.adapters.registry import adapter_name_for_provider, get_adapter, registry_name_for
from bernstein.adapters.skills_injector import inject_skills, refresh_protocol_skills
from bernstein.agents.registry import AgentRegistry, get_registry
from bernstein.bridges.base import AgentState, AgentStatus, BridgeError, RuntimeBridge, SpawnRequest
from bernstein.core import defaults as _defaults
from bernstein.core.agents import project_context as _project_context
from bernstein.core.agents.adapter_health import AdapterHealthMonitor
from bernstein.core.agents.agent_signals import agent_signal_file
from bernstein.core.agents.attachment_dispatch import (
    AttachmentDispatchError,
    DispatchedAttachments,
    collect_declared_attachments,
    dispatch_for_spawn,
    rebuild_context_for_resume,
    stamp_dispatch,
)
from bernstein.core.agents.container import (
    ContainerConfig,
    ContainerError,
    ContainerManager,
    MountSpec,
    WorkspaceProtectionError,
)
from bernstein.core.agents.context_attachments import (
    collect_declared_context_files,
    resolve_context_attachments,
)
from bernstein.core.agents.context_receipt import build_context_receipt
from bernstein.core.agents.heartbeat import HeartbeatMonitor
from bernstein.core.agents.in_process_agent import InProcessAgent
from bernstein.core.agents.project_context import resolve_project_context
from bernstein.core.agents.response_style import (
    ResponseStyleTemplateError,
    addendum_sha256,
    render_style_addendum,
    resolve_response_style,
)
from bernstein.core.agents.sandbox_landing import DETACHED_BRANCH, SandboxWork, land_sandbox_work
from bernstein.core.agents.spawn_errors import (
    AdapterNotConfiguredError,
    ModelNotConfiguredError,
    RetryStrategy,
    classify_spawn_error,
)
from bernstein.core.agents.spawn_rate_limiter import SpawnRateLimiter, SpawnRateLimitExceeded

# Import sub-module functions
from bernstein.core.agents.spawner_merge import (
    finalize_agent_trace,
    merge_and_cleanup_worktree,
    merge_worktree_branch,
    reap_container,
    reap_in_process,
    reap_openclaw,
    reap_subprocess,
)
from bernstein.core.agents.spawner_merge import (
    reap_completed_agent as _reap_completed_agent,
)
from bernstein.core.agents.spawner_merge import (
    update_trace_outcome as _update_trace_outcome,
)
from bernstein.core.agents.spawner_prompt_cache import mark_cacheable_prefix
from bernstein.core.agents.spawner_sandbox_session import (
    SandboxExecHandle,
    cancel_session_exec,
    submit_session_exec,
    write_prompt_to_session,
)
from bernstein.core.agents.spawner_warm_pool import (
    _CLAUDE_TIER_MODELS,
    _coerce_model_for_non_claude_adapter,
    _select_batch_config,
    _should_use_router,
)
from bernstein.core.agents.spawner_worktree import (
    cleanup_artifact_workspace,
    create_artifact_workspace,
    release_warm_pool_slot,
    worktree_manager_for_repo,
)
from bernstein.core.agents.spawner_worktree import (
    cleanup_worktree as _cleanup_worktree,
)
from bernstein.core.agents.spawner_worktree import (
    prune_orphan_worktrees as _prune_orphan_worktrees,
)
from bernstein.core.config import platform_compat
from bernstein.core.context import TaskContextBuilder
from bernstein.core.context_recommendations import RecommendationEngine
from bernstein.core.defaults import SDD_SERVER_PORT, SPAWN
from bernstein.core.evidence.run_artifacts import record_persistent_agent_step
from bernstein.core.git.own_files import write_own_file
from bernstein.core.git.protected_changes import ProtectedChangeGate, commit_of
from bernstein.core.git_ops import MergeResult
from bernstein.core.lessons import gather_lessons_for_context
from bernstein.core.lifecycle import transition_agent
from bernstein.core.models import (
    AbortReason,
    AgentBackend,
    AgentSession,
    IsolationDowngrade,
    IsolationMode,
    ModelConfig,
    Task,
    TransitionReason,
)
from bernstein.core.orchestrator import ShutdownInProgress
from bernstein.core.prometheus import (
    agent_spawn_duration,
    sandbox_exec_count_total,
    sandbox_session_created_total,
)
from bernstein.core.router import ProviderHealthStatus, RouterError, TierAwareRouter
from bernstein.core.sandbox import DockerSandbox, spawn_in_sandbox
from bernstein.core.sandbox.selector import SandboxSelectionError
from bernstein.core.security.executor_admission import (
    AdmissionDecision,
    AdmissionPolicy,
    AdmissionPolicyError,
    AdmissionSubject,
)
from bernstein.core.security.external_policy_hook import HookRequest, HookVerdict, PolicyHookRegistry
from bernstein.core.security.path_containment import PathContainmentError, contained_path
from bernstein.core.security.permission_rules import (
    PermissionRulesError,
    blocking_rule_ids,
    require_permission_rules,
)
from bernstein.core.security.role_adapter_policy import RoleAdapterDenied, enforce_for_workdir
from bernstein.core.tasks.artifact_completion import needs_git_worktree
from bernstein.core.team_state import TeamStateStore
from bernstein.core.traces import AgentTrace, TraceStore, new_trace
from bernstein.core.worktree import WorktreeError, WorktreeManager, WorktreeSetupConfig
from bernstein.core.worktree_claude_md import claude_md_origin, write_claude_md
from bernstein.plugins.manager import get_plugin_manager
from bernstein.templates.renderer import TemplateError, render_role_prompt

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from bernstein.adapters.base import CLIAdapter
    from bernstein.agents.catalog import CatalogAgent, CatalogRegistry
    from bernstein.core.agency_loader import AgencyAgent
    from bernstein.core.agents.context_receipt import ContextReceipt
    from bernstein.core.agents.in_process_agent import _ThreadResult
    from bernstein.core.agents.warm_pool import PoolSlot, WarmPool
    from bernstein.core.bulletin import BulletinBoard
    from bernstein.core.config.platform_compat import ProcessReapReceipt
    from bernstein.core.cost.model_call_ledger import ModelCallRecord
    from bernstein.core.git.protected_changes import ProtectedChange
    from bernstein.core.knowledge.task_graph import TaskGraph
    from bernstein.core.mcp_manager import MCPManager
    from bernstein.core.mcp_registry import MCPRegistry
    from bernstein.core.memory.trust_policy import MemoryTrustPolicy
    from bernstein.core.resource_limits import ResourceLimits
    from bernstein.core.routing.provider_availability import ChainElement, ProbeResult
    from bernstein.core.sandbox.backend import SandboxBackend, SandboxSession
    from bernstein.core.sandbox.manifest import WorkspaceManifest
    from bernstein.core.workspace import Workspace

# ---------------------------------------------------------------------------
# Module-level file cache (mtime-keyed, automatically invalidates on change)
# ---------------------------------------------------------------------------
_DIR_CACHE: dict[str, tuple[float, list[str]]] = {}

# The implementation moved to ``project_context`` so this module and
# ``spawn_prompt`` share one cache and one resolver. These names stay: the
# warm pool reads role YAML through the reader, ``spawner.py`` re-exports
# both, and tests reach for the cache to assert invalidation.
_FILE_CACHE = _project_context._FILE_CACHE
_read_cached = _project_context.read_cached

# Serializes every sandbox lifecycle audit append across threads.
#
# AuditLog has no internal locking: each instance recovers the chain tail
# from disk in __init__ and appends with that prev_hmac. Sandbox events are
# emitted concurrently - session_create/exec_start on the spawn thread,
# exec_end/session_destroy on per-agent exec-done callback threads - so
# unserialized appends let two writers recover the same tail and write
# sibling records, forking the HMAC chain and breaking verify() for the
# whole daily log. Module-level (not per-spawner) so multiple spawner
# instances in one process share the same critical section.
_SANDBOX_AUDIT_LOCK = threading.Lock()
_POST_EXIT_TIMEOUT_S = 1.0
# How long a kill may wait for a sandboxed agent's commits.
_KILL_SYNC_BACK_LIMIT_S = 3
# How long a sandboxed agent whose task is complete gets to exit by itself
# before its exec is stopped. The same wind-down an idle agent is given.
_COMPLETION_EXIT_GRACE_S = 30.0

#: How long settling waits for a sync-back under way: a bundle and a fetch.
_SANDBOX_RETRIEVAL_LIMIT_S = 300.0
_STOP_FINISH_REASONS = ("kill_requested", "kill_requested_after_abort")


@dataclass
class _SessionExecution:
    """Ephemeral identity of one dispatch, independent of mutable registries."""

    session: AgentSession
    in_process: bool
    pgid: int | None
    request: Callable[[], None]
    observe: Callable[[], bool]
    cleanup: Callable[[], None]
    completed: bool = False
    spawn_result: SpawnResult | None = None
    thread_result: _ThreadResult | None = None
    outcome_collected: bool = False


def _post_exit_incomplete(result: SpawnResult) -> bool:
    """Only explicitly optional bookkeeping may run past finalization."""
    thread = result.post_exit_thread
    checked = getattr(result, "post_exit_outcome_checked", None)
    if checked is None and getattr(result, "post_exit_bookkeeping_only", False) is True:
        return False
    if thread is None:
        return checked is not None and checked is not True
    try:
        thread.join(timeout=_POST_EXIT_TIMEOUT_S)
        # Read after joining. A terminated callback can also have failed to check.
        return thread.is_alive() or getattr(result, "post_exit_outcome_checked", None) is not True
    except RuntimeError:
        # An unstarted thread or a self-join cannot confirm completion.
        return True


def _adapter_abort_error(session: AgentSession) -> str:
    """Ignore only the stop recorded by cleanup itself after a provider result."""
    if session.abort_reason == AbortReason.SHUTDOWN_SIGNAL and session.finish_reason == "kill_requested":
        return ""
    return (session.abort_detail or str(session.abort_reason)) if session.abort_reason else ""


def _in_process_observer(spawner: Any, session: AgentSession) -> Callable[[], bool] | None:
    """Resolve a real thread handle; synthetic pid values never identify a process."""
    record = getattr(spawner, "_session_executions", {}).get(session.id)
    if record is not None:
        if record.session is not session:
            return lambda: True  # stale session has no authority over its replacement
        return record.observe if record.in_process else None
    in_process = getattr(spawner, "_in_process", None)
    if not isinstance(in_process, InProcessAgent):
        return None
    handle = in_process.active_sessions.get(session.id)
    return handle.thread.is_alive if handle is not None else None


def _leader_pgid(pid: int | None) -> int | None:
    """Return a process group only when the spawned process leads it safely."""
    if pid is None:
        return None
    if platform_compat.IS_WINDOWS:
        return pid if pid > 0 else None
    if os.name != "posix" or pid <= 1:
        return None
    try:
        if os.getpgid(pid) == pid and pid != os.getpgrp():
            return pid
    except OSError:
        return None
    return None


def _list_subdirs_cached(path: Path) -> list[str]:
    """Return sorted list of immediate subdirectory names, cached by mtime.

    Args:
        path: Directory to list.

    Returns:
        Sorted subdirectory names, or empty list if path is not a directory.
    """
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _DIR_CACHE.pop(key, None)
        return []
    cached = _DIR_CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    names = sorted(d.name for d in path.iterdir() if d.is_dir())
    _DIR_CACHE[key] = (mtime, names)
    return names


logger = logging.getLogger(__name__)

# Large provider payloads stay in their original file for recovery. Cleanup
# must not read an arbitrary-size file or infer a status from a partial JSON row.
_MAX_COMPLETION_MARKER_BYTES = 1024 * 1024


@dataclass(frozen=True)
class _UnreadCompletionMarker:
    observed_exit: int | None


_CompletionMarkerOutcome = tuple[str, str] | _UnreadCompletionMarker

#: The ``cli:`` value meaning "auto-detect an adapter" rather than naming
#: one. It is not a registry name, so it must never be resolved against the
#: adapter catalog (see :meth:`AgentSpawner._resolve_configured_cli`).
#: Mirrors the seed parser's own sentinel.
_AUTO_CLI_SENTINEL = "auto"


def emit_process_reap_receipt(
    workdir: Path,
    session_id: str,
    receipt: ProcessReapReceipt | None,
    *,
    reason: str,
    actor: str = "spawner",
) -> None:
    """Mirror a process-tree reap receipt into the audit chain (#2367).

    Best-effort by design: audit mirroring must never mask the kill itself
    (mirrors ``_emit_routing_failover_receipt``).  ``None`` receipts (from
    adapters that could not report a reap) are skipped silently.

    Args:
        workdir: Project root containing ``.sdd/audit``.
        session_id: Agent session whose process tree was reaped.
        receipt: The reap receipt returned by the adapter kill path.
        reason: Why the reap ran (e.g. ``"kill_requested"``).
        actor: Recorded actor for the audit event.
    """
    if receipt is None:
        return
    try:
        from bernstein.core.security.audit_chain import (
            AuditChainStore,
            record_process_reap_receipt,
        )

        chain = AuditChainStore(workdir / ".sdd" / "audit")
        record_process_reap_receipt(
            chain=chain,
            session_id=session_id,
            pgid=receipt.pgid,
            os_name=receipt.os_name,
            method=receipt.method,
            delivered=receipt.delivered,
            escalated=receipt.escalated,
            grace_seconds=receipt.grace_seconds,
            reason=reason,
            actor=actor,
            already_gone=receipt.already_gone,
            confirmed_dead=receipt.confirmed_dead,
        )
    except Exception as exc:  # audit must never block the reap path
        logger.warning(
            "Could not emit process.reap_receipt audit event for session %s: %s",
            session_id,
            type(exc).__name__,
        )


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Error-aware spawn-failure extraction
# ---------------------------------------------------------------------------
# Ground truth: work/bernstein/proofs/d2/minimax/FAIL-NOTE.md. Adapter
# fast-exit probes (``CLIAdapter._probe_fast_exit`` in adapters/base.py)
# raise a ``SpawnError``/``RateLimitError`` whose message embeds only the
# LAST LINE of the runner's log (``tail_lines[-1]``). In the D2 MiniMax
# incident, the openai_agents runner actually died on
# ``BadRequestError: 400 ... does not support max tokens > 196608``, but
# the log's last line was a benign, unrelated SDK tracing warning
# (``OPENAI_API_KEY is not set, skipping trace export``) - the real error
# sat further up in the per-session runtime log. That masking happened
# across 7 run attempts before the real defect was found by hand.
#
# Fixing the extraction inside adapters/base.py is out of scope for this
# change (file-ownership boundary - see PR description), so this
# re-derives a full, error-aware failure reason downstream, in the
# spawner's own exception handler, by independently re-reading the same
# per-session log the adapter wrote (``<spawn_cwd>/.sdd/runtime/
# <session_id>.log`` - see e.g. adapters/openai_agents.py's ``log_path``
# construction) rather than trusting the already-truncated exception
# message.
_TRACEBACK_HEADER = "Traceback (most recent call last):"
_ERROR_LEVEL_RE = re.compile(r"\b(ERROR|CRITICAL)\b")
_EXCEPTION_CLASS_RE = re.compile(r"\b\w+(?:Error|Exception)\b")
_HTTP_STATUS_RE = re.compile(r"\b[45]\d{2}\b")
_SPAWN_EXIT_CODE_RE = re.compile(r"exited early with code (-?\d+)")
_FAILURE_REASON_MAX_CHARS = 4000
_FAILURE_REASON_FALLBACK_LINES = 10


def extract_error_aware_reason(log_text: str, max_chars: int = _FAILURE_REASON_MAX_CHARS) -> str:
    """Extract the LAST genuine error record from a runner's log text.

    Scans (in priority order) for: the last ``Traceback (most recent call
    last):`` block through to its final exception line; failing that, the
    last line matching an ERROR/CRITICAL log level, an exception-class
    pattern (``\\w+Error``/``Exception``), or an HTTP 4xx/5xx status code
    mention. This deliberately does NOT just grab the log's last line -
    that naive approach is the exact masking bug this function replaces
    (see module docstring above and FAIL-NOTE.md).

    Args:
        log_text: Full contents of the runner's log (stdout/stderr
            concatenated, or a per-session ``.sdd/runtime/<id>.log``).
        max_chars: Cap on the returned text, measured from the start of
            the matched error record (not a truncation of the message
            body - it's a generous ceiling so pathological logs can't
            balloon a caller's log line without limit).

    Returns:
        The full matched error text (traceback or multi-line block from
        the last matching error line to end of log), capped at
        ``max_chars``. When no error pattern is found anywhere in the
        log, returns the last ``_FAILURE_REASON_FALLBACK_LINES`` lines,
        clearly prefixed with "(no error pattern found, showing last N
        lines)" so callers can tell a fallback from a real match.
    """
    if not log_text or not log_text.strip():
        return "(no error pattern found, showing last 10 lines): <log empty or unavailable>"

    lines = log_text.splitlines()

    # 1. Traceback blocks are the most authoritative signal - prefer the
    #    LAST one (a runner may log an earlier, recovered exception too).
    traceback_starts = [i for i, line in enumerate(lines) if line.strip() == _TRACEBACK_HEADER]
    if traceback_starts:
        start = traceback_starts[-1]
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j].strip() == "":
                end = j
                break
        block = "\n".join(lines[start:end]).strip()
        if block:
            return block[:max_chars]

    # 2. Otherwise, find the LAST line matching an ERROR/CRITICAL level,
    #    an exception-class name, or an HTTP 4xx/5xx status code, and
    #    return everything from there to the end of the log (full
    #    multi-line error body, e.g. an HTTP error response payload that
    #    follows the status-code line).
    match_idx = None
    for i, line in enumerate(lines):
        if _ERROR_LEVEL_RE.search(line) or _EXCEPTION_CLASS_RE.search(line) or _HTTP_STATUS_RE.search(line):
            match_idx = i
    if match_idx is not None:
        block = "\n".join(lines[match_idx:]).strip()
        if block:
            return block[:max_chars]

    # 3. No error pattern anywhere in the log - fall back to the last N
    #    lines, clearly labeled as a fallback (never silently equal to
    #    just the last line, which is the bug being fixed here).
    tail = "\n".join(lines[-_FAILURE_REASON_FALLBACK_LINES:]).strip()
    return f"(no error pattern found, showing last {_FAILURE_REASON_FALLBACK_LINES} lines)\n{tail}"[:max_chars]


# Roles whose spawn must never run unconfined in the operator checkout.
# The manager/planning role is told (by prompt) not to write files, but prompt
# text is not a boundary: an ungated CLI adapter that ignores the rule writes
# straight into its cwd (issue #2793).
_WRITE_BOUNDARY_ROLES = frozenset({"manager"})

# Why a token recorded in a spawn-capability manifest was not part of the
# chain handed to ``CapabilityRegistry.evaluate_chain``.  The manifest is
# the artefact an auditor reads, so the held-out set carries its reason
# rather than leaving it to be inferred from absence (issue #5052).
_HELD_OUT_OUTER_ENVELOPE = "outer-envelope"
_HELD_OUT_UNDECLARED = "undeclared-tool"


def manager_write_boundary_error(
    role: str,
    spawn_cwd: Path,
    workdir: Path,
    has_os_sandbox: bool,
) -> str | None:
    """Return a refusal message when a planning role has no isolation at all.

    First of two layers for issue #2793. This one is the hard stop for the
    worst case: a planning agent spawned directly in the operator checkout
    with neither a per-session worktree nor an OS sandbox. There is then no
    isolation whatsoever, so the spawn fails loudly instead of proceeding on
    prompt-only protection.

    A per-session worktree lifts this refusal because it confines the agent's
    *relative* writes. It is not, however, a full boundary: an ungated CLI
    adapter can still write an absolute or ``..`` path into the operator
    checkout, which a worktree cwd does not confine. That residual escape is
    handled by the second layer -- the reap-time stray-write sweep
    (:func:`manager_stray_writes` / :func:`quarantine_manager_stray_writes`) --
    which keeps the operator ``git status`` clean regardless of adapter.

    Args:
        role: The role being spawned.
        spawn_cwd: The resolved working directory the agent will spawn into.
        workdir: The operator checkout root.
        has_os_sandbox: Whether an OS-level sandbox confines the agent.

    Returns:
        An actionable error string when the spawn must be refused, else None.
    """
    if role not in _WRITE_BOUNDARY_ROLES:
        return None
    if has_os_sandbox:
        return None
    if spawn_cwd.resolve() != workdir.resolve():
        # A per-session worktree (or a separate repo checkout) confines
        # relative writes; the reap-time sweep catches absolute/`..` escapes.
        return None
    return (
        f"Refusing to spawn a {role!r} agent in the operator checkout with no write "
        f"boundary: prompt-only protection lets a stray write land untracked in your "
        f"working tree. Run with worktree isolation (the default) or an OS sandbox "
        f"(e.g. --sandbox docker). See issue #2793."
    )


# Operator-checkout subtrees that are never a planning-agent stray write:
# ``.sdd`` is Bernstein's own runtime state and ``.git`` is VCS metadata.
_MANAGER_STRAY_IGNORED_TOP = frozenset({".sdd", ".git"})


def operator_tree_untracked(workdir: Path) -> frozenset[str]:
    """Return the untracked paths in the operator checkout (git porcelain).

    Uses ``git status --porcelain --untracked-files=all`` at the operator
    root so untracked *files* are listed individually (not collapsed to their
    parent directory). Returns an empty set when the root is not a git repo or
    git is unavailable, so callers degrade to a no-op rather than failing a
    spawn or a reap.
    """
    from bernstein.core.git.git_basic import run_git

    try:
        result = run_git(["status", "--porcelain", "--untracked-files=all"], workdir)
    except Exception:
        return frozenset()
    if not result.ok:
        return frozenset()
    untracked: set[str] = set()
    for line in result.stdout.splitlines():
        # Porcelain v1 marks untracked entries with a leading "?? ".
        if line.startswith("?? "):
            untracked.add(line[3:].strip().strip('"'))
    return frozenset(untracked)


def manager_stray_writes(workdir: Path, baseline: frozenset[str]) -> list[str]:
    """Return operator-tree untracked paths that appeared since ``baseline``.

    A planning agent is contracted to write no files in the operator checkout
    (it creates tasks via the task server). Any untracked path present now but
    absent at spawn time is therefore a stray write -- typically an absolute
    or ``..`` path an ungated adapter wrote past its worktree cwd (issue
    #2793). Entries under ``.sdd`` or ``.git`` are never counted. Result is
    sorted for deterministic quarantine ordering.
    """
    stray: list[str] = []
    for rel in sorted(operator_tree_untracked(workdir) - baseline):
        if not rel:
            continue
        if PurePosixPath(rel).parts[0] in _MANAGER_STRAY_IGNORED_TOP:
            continue
        stray.append(rel)
    return stray


def quarantine_manager_stray_writes(
    workdir: Path,
    session_id: str,
    stray: list[str],
) -> Path | None:
    """Move stray operator-tree writes into a per-session quarantine directory.

    Keeps the operator ``git status`` clean -- unblocking later merge-backs --
    while preserving the bytes for forensics under
    ``.sdd/runtime/manager-stray/<session_id>/``. Adapter-agnostic: it acts on
    whatever landed in the operator tree, regardless of which CLI wrote it.
    Returns the quarantine directory when anything was moved, else None.
    """
    if not stray:
        return None
    quarantine = workdir / ".sdd" / "runtime" / "manager-stray" / session_id
    moved: list[str] = []
    for rel in stray:
        src = workdir / rel
        if not src.exists():
            continue
        dest = quarantine / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(src), str(dest))
        except OSError:
            continue
        moved.append(rel)
    if not moved:
        return None
    logger.warning(
        "Quarantined %d stray operator-tree write(s) from planning agent %s to %s (issue #2793): %s",
        len(moved),
        session_id,
        quarantine,
        ", ".join(moved),
    )
    return quarantine


def _diagnose_spawn_failure(
    session_id: str,
    spawn_cwd: Path,
    adapter_name: str,
    exc: Exception,
) -> str:
    """Re-derive a full, error-aware failure reason for a failed spawn attempt.

    Independently re-reads the runner's per-session log
    (``<spawn_cwd>/.sdd/runtime/<session_id>.log`` and its
    ``.stderr.log`` sibling, when present) and runs
    :func:`extract_error_aware_reason` over it, instead of trusting
    ``str(exc)`` - which, for adapters that raise via
    ``CLIAdapter._probe_fast_exit`` (adapters/base.py), only ever embeds
    the log's last line. Emits a WARNING with the agent id, exit context,
    the extracted reason, and the log file path so a human can jump
    straight to the full session log.

    Args:
        session_id: Agent session id - also the per-session log's stem.
        spawn_cwd: Worktree cwd the adapter spawned into.
        adapter_name: Adapter name, for the warning log line.
        exc: The exception raised by the failed spawn attempt.

    Returns:
        The error-aware failure reason, or ``str(exc)`` when no
        per-session log file can be found on disk.
    """
    log_path = spawn_cwd / ".sdd" / "runtime" / f"{session_id}.log"
    stderr_path = log_path.with_suffix(".stderr.log")

    log_text_parts: list[str] = []
    found_path: Path | None = None
    for candidate in (log_path, stderr_path):
        try:
            log_text_parts.append(candidate.read_text(encoding="utf-8", errors="replace"))
            found_path = found_path or candidate
        except OSError:
            continue

    if not log_text_parts:
        return str(exc)

    reason = extract_error_aware_reason("\n".join(log_text_parts))

    exit_code_match = _SPAWN_EXIT_CODE_RE.search(str(exc))
    exit_context = f"exit_code={exit_code_match.group(1)}" if exit_code_match else "exit_code=unknown"

    logger.warning(
        "Spawn failure reason extracted for agent %s (adapter=%s, %s): %s | log=%s",
        session_id,
        adapter_name,
        exit_context,
        reason[:2000],
        found_path,
    )

    return reason


def _render_signal_check(session_id: str, workdir: Path | None = None) -> str:
    """Return signal-check instructions to append to every agent's system prompt.

    Args:
        session_id: The session ID assigned to this agent.
        workdir: Root the orchestrator writes signals under, see
            :func:`~bernstein.core.agents.agent_signals.agent_signal_file`.

    Returns:
        Markdown block instructing the agent to poll signal files.
    """
    wakeup, shutdown = (agent_signal_file(session_id, name, workdir) for name in ("WAKEUP", "SHUTDOWN"))
    return (
        "\n## Signal files (check periodically)\n"
        "Every 60 seconds, check for orchestrator signals:\n"
        "```bash\n"
        f"cat {wakeup} 2>/dev/null\n"
        f"cat {shutdown} 2>/dev/null\n"
        "```\n"
        "An empty or missing file means no signal.\n"
        "If **SHUTDOWN** has content:\n"
        "```bash\n"
        'git add -A && git commit -m "[WIP] <task title>" 2>/dev/null || true\n'
        "exit 0\n"
        "```\n"
        "If **WAKEUP** has content: read it, address the concern, then continue working.\n"
    )


def _prompt_with_addendum(prompt: str, system_addendum: str) -> str:
    """Fold protocol-critical instructions into the prompt text itself.

    The container, sandbox, and sandbox-session paths do not call
    ``adapter.spawn()``. They write the prompt to a file and build a raw
    shell command that ``cat``s it into the CLI (see
    :meth:`AgentSpawner._adapter_cmd_for_container`), so the adapter's own
    system-prompt channel -- ``--append-system-prompt`` on Claude Code, and
    its equivalents elsewhere -- is never reached. Without this, an agent
    running under isolation gets no completion or heartbeat instructions at
    all: it does the work and is then reaped as stalled because it was never
    told how to report done (#3565).

    Appending to the user prompt is the weaker of the two channels, and the
    adapter contract says so -- the base ``spawn`` docstring permits it as a
    fallback, and adapters without a system-prompt flag already take it
    (``adapters/devin_terminal.py``). It is used here for the same reason:
    the command is assembled per adapter family, and only one of those
    families has a system-prompt flag to pass. Carrying the instructions in
    the weaker channel beats dropping them.

    Args:
        prompt: The rendered task prompt.
        system_addendum: Protocol-critical instructions, possibly empty.

    Returns:
        The prompt, with the addendum appended when there is one.
    """
    if not system_addendum:
        return prompt
    return f"{prompt}\n\n{system_addendum}"


def _resolve_task_server_url(workdir: Path | None = None) -> str:
    """Resolve the base URL agents use to reach the task server.

    Remote workers export ``BERNSTEIN_SERVER_URL`` into the agent env before
    spawning (``cli/commands/worker_cmd.py``), and it is allow-listed for
    agents (``adapters/env_isolation.py``). Reading it here means a completion
    POST from an agent on a worker node reaches the central server instead of
    the worker's own loopback, and it also fixes local runs started on a
    non-default port.

    When the env var is unset, read the run's own ``.sdd/runtime/server.port``
    before falling back to 8052. The agent spawns into a worktree whose own
    ``.sdd`` has no port file, so the CLI's cwd-relative lookup
    (``cli/helpers.py:resolve_server_url``) missed it and the prompt told the
    agent to POST to 8052 - another run's server, which answered 401 and got
    the task failed as auth_error. ``workdir`` is the operator checkout, where
    ``persist_server_port`` actually wrote the port.
    """
    import os

    configured = os.environ.get("BERNSTEIN_SERVER_URL")
    if configured:
        return configured.rstrip("/")
    if workdir is not None:
        try:
            port = int((workdir / SDD_SERVER_PORT).read_text().strip())
            if 1 <= port <= 65535:
                return f"http://127.0.0.1:{port}"
        except (OSError, ValueError):
            pass
    return "http://127.0.0.1:8052"


#: How much longer than its agent a token lives, so that the agent's last
#: requests still authenticate.
_TOKEN_EXPIRY_MARGIN_S = 3600


def _render_auth_section(token_path: Path, workdir: Path | None = None) -> str:
    """Return authentication instructions to inject into every agent's prompt.

    The token file path is referenced by path rather than embedding the raw
    token so that credentials do not appear in prompt logs.

    The path is coerced to absolute form so the ``cat`` examples resolve
    correctly even when the agent's spawn cwd differs from the orchestrator
    workdir (the worktree case - see #1261). ``resolve(strict=False)``
    keeps the call cheap when the file has not yet been written and never
    fails on missing intermediates.

    Args:
        token_path: Path to the session-scoped JWT token file (mode 0600).

    Returns:
        Markdown block instructing the agent to authenticate all requests.
    """
    absolute = token_path if token_path.is_absolute() else token_path.resolve(strict=False)
    base = _resolve_task_server_url(workdir)
    return (
        "\n## Task Server Authentication\n"
        "Your agent token is stored at this absolute path (do NOT print or "
        "log its contents):\n"
        f"```\n{absolute}\n```\n"
        "Include this header in **all** task server requests - the path is "
        "absolute, so it works regardless of your current shell directory:\n"
        "```bash\n"
        f'-H "Authorization: Bearer $(cat {absolute})"\n'
        "```\n"
        "**Command-form contract - read this before your first request.** Your "
        "`run_command` tool accepts two call forms:\n"
        "- a single command **STRING** (e.g. "
        f'`run_command("curl ... -H \\"Authorization: Bearer $(cat {absolute})\\" ...")`)'
        "\n  → this runs via a shell, so `$(...)`, `$VAR`, pipes, and `&&` all expand normally.\n"
        "- an **argv LIST** (e.g. "
        f'`run_command(["curl", "-H", "Authorization: Bearer $(cat {absolute})", ...])`)'
        "\n  → this execs the process directly with NO shell involved, so `$(...)` and "
        "`$VAR` are never expanded. The literal text (including the dollar sign, "
        "parens, and path) is sent as-is, curl still exits 0, and the task server "
        "returns 401. There is no visible error other than the HTTP status - it "
        "looks like success unless you check it.\n\n"
        "**Every curl below MUST be invoked with `run_command` in the single-STRING "
        "form whenever it uses `$(...)`, `$VAR`, a pipe, or `&&`.** If you are not "
        "sure which form your tool call used, re-issue the request as one string "
        "and re-check the status code.\n\n"
        "**Do not use the `read_file` tool to obtain your token.** `read_file` is "
        "confined to your own worktree, and the token file lives outside it - the "
        "call will fail with a workdir-escape error every time, regardless of the "
        "token's validity. The only supported way to read the token is through "
        "`run_command` in string form running `cat <token-path>` (or interpolating "
        "it into the curl command directly, as shown below).\n\n"
        "**Always check the HTTP status, not just the command's exit code.** curl "
        "exits 0 even on a 401 or 500 - the failure is only visible in the response "
        "body/status line. Add `-w '\\n%{http_code}'` to every call and treat any "
        "status outside 200-299 as a failure: stop, re-verify you used the string "
        "form and the correct token path, and retry. Do not report a task as done, "
        "or give up, based solely on a non-2xx response without first confirming "
        "the command form was correct.\n"
        "**A 404 naming a task id is permanent - do not re-send the same body.** "
        "It means that id does not resolve for you: it does not exist, or it "
        "exists outside the scope your token reaches. Either way the identical "
        "request will keep returning 404, so re-issuing it wastes turns. Pick a "
        "task id you can already read through `GET /tasks`, or drop the "
        "association (omit `parent_task_id`) and create the task standalone.\n"
        "Example - creating a subtask (pass the whole line to `run_command` as ONE string):\n"
        "```bash\n"
        f"curl -sS -w '\\n%{{http_code}}' -X POST {base}/tasks \\\n"
        f'  -H "Authorization: Bearer $(cat {absolute})" \\\n'
        '  -H "Content-Type: application/json" \\\n'
        '  -d \'{"title": "...", "role": "backend", "description": "..."}\'\n'
        "```\n"
        "Marking a task complete - use the first-class CLI, NOT curl. It reads\n"
        "the token and the server port itself, so there is no auth header or\n"
        "JSON body to hand-quote (pass this whole line to `run_command` as ONE string):\n"
        "```bash\n"
        'bernstein task complete <TASK_ID> --summary "Done"\n'
        "```\n"
        "It exits non-zero and prints the reason if the server is unreachable or\n"
        "rejects the token, so you never mis-read a failure as success.\n"
        "If the token file is unreadable or the server refuses its token, use\n"
        "the `BERNSTEIN_AGENT_TOKEN` environment variable instead:\n"
        "```bash\n"
        '-H "Authorization: Bearer $BERNSTEIN_AGENT_TOKEN"\n'
        "```\n"
    )


def _health_check_interval(tasks: list[Task]) -> int:
    """Derive health-check cron interval (minutes) from task batch duration.

    Maps estimated_minutes to a polling frequency:

    - ``< 15`` min (simple tasks): check every **3** minutes
    - ``> 60`` min (complex tasks): check every **10** minutes
    - Otherwise: check every **5** minutes

    Args:
        tasks: Batch of tasks assigned to the agent.

    Returns:
        Cron interval in minutes.
    """
    if not tasks:
        return 5
    max_est = max((t.estimated_minutes for t in tasks), default=30)
    if max_est > 60:
        return 10
    if max_est < 15:
        return 3
    return 5


def _inject_scheduled_tasks(
    workdir: Path,
    session_id: str,
    health_interval_minutes: int = 5,
) -> None:
    """Write ``.claude/scheduled_tasks.json`` with a recurring health-check cron task.

    Claude Code's scheduled-task system fires the cron prompt on the given
    interval inside a running agent session.  This enables agent-internal
    monitoring: the agent self-evaluates its progress and reports via MCP
    rather than the orchestrator guessing from external heartbeat signals.

    The cron task survives context compaction - Claude Code re-fires it even
    after the context window is compressed.

    Args:
        workdir: Working directory for the agent (worktree root).
        session_id: Agent session identifier (used as the cron task ID prefix).
        health_interval_minutes: Cron interval in minutes (1-59).
    """
    tasks_path = workdir / ".claude" / "scheduled_tasks.json"
    tasks_path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "tasks": [
            {
                "id": f"hc-{session_id[:8]}",
                "cron": f"*/{health_interval_minutes} * * * *",
                "prompt": (
                    "Self-check: Are you making progress on your assigned tasks? "
                    "If stuck for >2 minutes, use the bernstein MCP tool to report your status. "
                    "If token budget is >80% consumed, commit your work and wrap up."
                ),
                "createdAt": int(time.time() * 1000),
                "recurring": True,
            }
        ]
    }
    try:
        write_own_file(workdir, tasks_path, json.dumps(payload, indent=2) + "\n")
        logger.debug(
            "Injected scheduled health-check task (interval=%dm) → %s",
            health_interval_minutes,
            tasks_path,
        )
    except OSError as exc:
        logger.debug("Failed to write scheduled_tasks.json for %s: %s", session_id, exc)


def _extract_tags_from_tasks(tasks: list[Task]) -> list[str]:
    """Derive lesson-retrieval tags from a batch of tasks.

    Uses the role and significant title words as tags.

    Args:
        tasks: Batch of tasks.

    Returns:
        List of lowercase tags for lesson lookup.
    """
    stop_words = {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "from",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "can",
        "not",
        "no",
        "all",
        "each",
        "every",
        "both",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "than",
        "too",
        "very",
        "just",
        "into",
        "out",
        "up",
        "down",
        "over",
        "this",
        "that",
        "it",
        "its",
    }
    tags: set[str] = set()
    for task in tasks:
        tags.add(task.role.lower())
        for word in task.title.lower().split():
            cleaned = word.strip("-_.,;:!?()[]{}\"'`#")
            if len(cleaned) > 2 and cleaned not in stop_words:
                tags.add(cleaned)
    return sorted(tags)


def _render_predecessor_context(tasks: list[Task], task_graph: TaskGraph | None) -> str:
    """Build a context section from INFORMS/TRANSFORMS predecessor outputs.

    Args:
        tasks: Batch of tasks being assigned.
        task_graph: Optional task graph for looking up typed edges.

    Returns:
        Markdown section with predecessor results, or empty string.
    """
    if task_graph is None:
        return ""

    lines: list[str] = []
    for task in tasks:
        pred_ctx = task_graph.predecessor_context(task.id)
        for item in pred_ctx:
            summary = item["result_summary"]
            if not summary:
                continue
            edge_label = "informed by" if item["edge_type"] == "informs" else "transforms output of"
            lines.append(f"- **{item['title']}** ({edge_label}): {summary}")

    if not lines:
        return ""
    return (
        "\n## Predecessor context\n"
        "The following completed tasks provide context for your work:\n" + "\n".join(lines) + "\n"
    )


def _render_batch_prompt(task: Task) -> str:
    """Build a /batch prompt for homogeneous large-scale refactors.

    When a task declares ``execution_mode: batch``, Bernstein spawns a single
    Claude Code agent with this prompt.  Claude Code's built-in ``/batch``
    skill handles decomposition into 5-30 independent units, spawns worktree
    subagents in parallel, runs tests and opens a PR per unit, and tracks
    progress internally.  This is far more efficient than Bernstein spawning
    N separate agents for mechanical changes (renames, migrations, API updates).

    The outer agent needs ``--max-turns 200`` (set by the caller) to cover the
    full research -> decompose -> spawn -> track lifecycle.

    Args:
        task: The batch-mode task to delegate.

    Returns:
        Prompt string starting with ``/batch`` that triggers the batch skill.
    """
    lines: list[str] = [f"/batch {task.description}"]
    if task.owned_files:
        lines.append(f"\nAffected paths: {', '.join(task.owned_files)}")
    lines.extend(
        (
            f"\nTask ID for completion reporting: {task.id}",
            "\nAfter all batch units are complete, mark the task done with the "
            "first-class CLI (it reads the token and server port itself - no auth "
            "header or JSON body to hand-quote):\n"
            f'bernstein task complete {task.id} --summary "Batch complete: {task.title}"',
        )
    )
    return "\n".join(lines)


_PERSISTENT_MEMORY_LIMIT = 10
# Over-fetch candidates before applying the trust policy so filtering out
# untrusted rows doesn't starve the final result below the intended limit.
_PERSISTENT_MEMORY_CANDIDATE_LIMIT = 40


def _load_persistent_memory(
    sdd_dir: Path,
    lesson_tags: list[str],
    *,
    trust_policy: MemoryTrustPolicy | None = None,
) -> str:
    """Load persistent memory from SQLite store, replaying only trusted rows.

    Enforces :class:`~bernstein.core.memory.trust_policy.MemoryTrustPolicy`
    (default: :func:`~bernstein.core.memory.trust_policy.active_trust_policy`)
    before any row reaches the prompt. This is the enforcement point for the
    cross-adapter memory-poisoning invariant documented in
    ``docs/operations/memory.md``: a row written under one adapter's (or no)
    provenance must not steer a different adapter's spawned agent by
    default. ``trust_policy`` lets callers (and tests) override the
    env-derived default explicitly.
    """
    db_path = sdd_dir / "memory" / "memory.db"
    if not db_path.exists():
        return ""
    try:
        from bernstein.core.memory.sqlite_store import SQLiteMemoryStore
        from bernstein.core.memory.trust_policy import active_trust_policy

        store = SQLiteMemoryStore(db_path)
        policy = trust_policy if trust_policy is not None else active_trust_policy()
        candidates = store.get_relevant(lesson_tags, limit=_PERSISTENT_MEMORY_CANDIDATE_LIMIT)
        memories = policy.filter_entries(candidates)[:_PERSISTENT_MEMORY_LIMIT]
        if not memories:
            return ""
        lines = ["## Persistent Memory\nRelevant conventions and architectural decisions:"]
        for m in memories:
            lines.append(f"- [{m.type.upper()}] {m.content}")
        return "\n".join(lines) + "\n"
    except Exception as mem_exc:
        logger.debug("Failed to fetch persistent memory: %s", mem_exc)
        return ""


def _build_rag_context(tasks: list[Task], workdir: Path, spawner_config: Any | None) -> str:
    """Build RAG-based smart context injection using snippet ranges."""
    try:
        from bernstein.core.knowledge.rag import CodebaseIndexer
        from bernstein.core.section_dedup import deduplicate_section

        indexer = CodebaseIndexer(workdir)
        if indexer.file_count() == 0:
            return ""
        query = " ".join(t.title for t in tasks)
        rag_cfg = getattr(spawner_config, "rag", None)
        max_files = rag_cfg.max_files if rag_cfg else 5
        max_tokens = rag_cfg.max_tokens if rag_cfg else 50000

        results = indexer.search(query, limit=max_files)
        if not results:
            return ""

        lines = ["## Relevant Code Snippets (RAG)"]
        total_tokens = 0

        for res in results:
            # Estimate tokens for this entry
            entry = (
                f"### {res.file_path} (lines {res.line_start}-{res.line_end})\n"
                f"Symbols: {', '.join(res.symbols) if res.symbols else '(none)'}\n"
                f"```\n{res.snippet}\n```\n"
            )
            entry_tokens = len(entry) // 4  # Rough estimation

            if total_tokens + entry_tokens > max_tokens:
                logger.info("Truncating RAG context: reached budget of %d tokens", max_tokens)
                break

            lines.append(entry)
            total_tokens += entry_tokens

        if len(lines) <= 1:  # Only header, no content
            return ""

        return deduplicate_section("\n".join(lines) + "\n")
    except Exception as rag_exc:
        logger.debug("Smart context injection failed: %s", rag_exc)
        return ""


def _build_file_scope_context(tasks: list[Task]) -> str:
    """Build file-scope context based on owned files."""
    try:
        from bernstein.core.context_activation import activate_context_for_task

        all_owned: list[str] = []
        for t in tasks:
            all_owned.extend(t.owned_files)
        return activate_context_for_task(all_owned)
    except Exception as exc:
        logger.debug("File-scope context activation failed: %s", exc)
        return ""


def _render_output_style(workdir: Path) -> str:
    """Return the operator's active output-style prompt fragment, if any.

    Styles live in ``.bernstein/output-styles/*.md``; ``output_style:`` in
    ``bernstein.yaml`` selects which one is active.  Returns an empty string
    when the workspace defines no styles, so the section is simply absent.
    """
    try:
        from bernstein.core.config.output_styles import load_output_styles

        return load_output_styles(workdir).get_prompt()
    except Exception as exc:
        logger.debug("Output style resolution failed: %s", exc)
        return ""


def _render_prompt_with_receipt(
    tasks: list[Task],
    templates_dir: Path,
    workdir: Path,
    agency_catalog: dict[str, AgencyAgent] | None = None,
    spawner_config: Any | None = None,
    catalog_system_prompt: str | None = None,
    context_builder: TaskContextBuilder | None = None,
    session_id: str = "",
    bulletin_summary: str = "",
    task_graph: TaskGraph | None = None,
    token_budget: int = 0,
    meta_messages: list[str] | None = None,
    max_turns: int | None = None,
    mailbox_section: str = "",
    file_ownership: dict[str, str] | None = None,
    model: str = "",
    context_policy: Any = None,
    agent_sees_host_paths: bool = True,
) -> tuple[str, ContextReceipt]:
    """Build the full agent prompt from role template + tasks + context.

    Uses the Jinja2-style template renderer for proper variable substitution.
    Falls back to simple string concatenation if rendering fails.  When the
    template renderer fallback is used, the agency catalog is checked for
    roles not covered by templates/roles/.

    If *catalog_system_prompt* is provided it replaces the built-in role
    template entirely, so the spawner can inject catalog-defined personas.

    Args:
        tasks: Batch of 1-3 tasks (all same role).
        templates_dir: Root of templates/roles/ directory.
        workdir: Project working directory.
        agent_sees_host_paths: False when the agent runs on another filesystem
            view (container, sandbox, runtime bridge).
        agency_catalog: Optional Agency agent catalog for extended roles.
        spawner_config: Optional spawner config used for prompt-side limits.
        catalog_system_prompt: Optional system prompt from a catalog agent.
            When set, this replaces the template/role-based role prompt.
        context_builder: Optional TaskContextBuilder for rich context injection.
        bulletin_summary: Optional recent bulletin activity to inject as a
            team-awareness section. Empty string means no section is added.
        task_graph: Optional task graph for injecting typed-edge predecessor
            context (INFORMS / TRANSFORMS outputs).
        max_turns: Optional best-effort resolution of the agent's tool-use
            turn cap, known at the spawn call site (see
            ``AgentSpawner.spawn_for_tasks``'s resolution logic just before
            this function is called). When present, renders a static
            "## Turn budget" section so the model self-polices instead of
            exploring until ``MaxTurnsExceeded`` fires with zero output
            (see work/bernstein/m27-nudge-plan.md, Approach C MINIMAL).
            ``None`` means the caller could not resolve a value at
            prompt-build time (e.g. SDK default applies, or the resolved
            adapter doesn't use a turn-capped runner) - the section is
            skipped in that case, not rendered with a placeholder.

    Returns:
        Tuple of ``(prompt, receipt)`` where *prompt* is the complete prompt
        string ready for the CLI adapter (cache block annotation is available
        via mark_cacheable_prefix() vs dynamic, so adapters can apply
        provider-specific caching) and *receipt* is the per-section content
        receipt for the context actually included.
    """
    role = tasks[0].role

    # Build task descriptions block
    task_lines: list[str] = []
    for i, task in enumerate(tasks, 1):
        task_lines.extend((f"### Task {i}: {task.title} (id={task.id})", task.description))
        if task.owned_files:
            task_lines.append(f"Files: {', '.join(task.owned_files)}")
        task_lines.append("")
    task_block = "\n".join(task_lines)

    # Project context from .sdd/project.md if it exists
    project_context = resolve_project_context(tasks, workdir)

    # Completion instructions use the first-class CLI (#3015), NOT a hand-built
    # curl. The command resolves the token and server port itself and retries a
    # completion only on connection refused (evolve-mode hot-reload), never on a
    # 4xx like 409 - so agents never nest a Bearer header and a JSON body inside
    # one shell string just to mark a task done.
    completion_cmds = "\n".join(f'bernstein task complete {t.id} --summary "Completed: {t.title}"' for t in tasks)
    instructions = (
        f"Complete these tasks. When ALL are done:\n\n"
        f"**Step 1: Commit your changes**\n"
        f"```bash\n"
        f'git add -A && git commit -m "feat: <brief summary of what you did>"\n'
        f"```\n\n"
        f"**Step 2: Mark tasks complete on the task server**\n"
        f"```bash\n{completion_cmds}\n```\n"
        f"The command exits non-zero and prints why if the server is unreachable "
        f"or rejects the token; do not treat a task as done unless it succeeds.\n\n"
        f"**Step 3: Exit**"
    )

    # Available roles from templates directory
    available_roles = ""
    if templates_dir.is_dir():
        available_roles = ", ".join(_list_subdirs_cached(templates_dir))

    # Specialist agents from agency catalog
    specialist_block = ""
    if agency_catalog and role == "manager":
        specialists: list[str] = [
            f"- **{agent.name}** ({agent.role}): {agent.description}"
            for agent in sorted(agency_catalog.values(), key=lambda a: a.role)
        ]
        if specialists:
            specialist_block = (
                "\n\n## Available specialist agents (from Agency catalog)\n"
                "When creating tasks, prefer assigning to a specialist role if one matches.\n"
                "Fall back to generic roles (backend, qa, etc.) if no specialist fits.\n\n" + "\n".join(specialists)
            )

    # Build rich task context via TaskContextBuilder
    rich_context = ""
    if context_builder is not None:
        try:
            rich_context = context_builder.build_context(tasks)
        except Exception as exc:
            logger.warning("TaskContextBuilder failed, skipping rich context: %s", exc)

    # Build template context for renderer
    context = {
        "GOAL": tasks[0].title,
        "TASK_DESCRIPTION": task_block,
        "PROJECT_STATE": project_context,
        "AVAILABLE_ROLES": available_roles,
        "INSTRUCTIONS": instructions,
        "SPECIALISTS": specialist_block,
        # The task server this run started, for the role templates that show
        # curl calls against it. The manager's system prompt wrote 8052, so a
        # run on a dynamically allocated port handed the manager task-creation
        # commands aimed at a port nothing listened on, or at another run's
        # server (#5964).
        "SERVER_URL": _resolve_task_server_url(workdir),
    }

    # Use catalog system prompt when available (Agency specialist prompt),
    # otherwise fall back to role template or built-in default.
    #
    # The manager role is exempt from this substitution even if a catalog
    # system prompt is set: templates/roles/manager.md carries the
    # task-server task-creation instructions (POST /tasks schema, decomposition
    # steps) that no catalog persona defines. Letting a catalog prompt replace
    # the manager template silently breaks decomposition - the manager agent
    # would have a persona but no idea how to create child tasks.
    if catalog_system_prompt and role != "manager":
        role_prompt = catalog_system_prompt
    else:
        try:
            role_prompt = render_role_prompt(role, context, templates_dir=templates_dir)
        except (FileNotFoundError, TemplateError) as exc:
            logger.warning(
                "Template render failed for role %s (templates_dir=%s), using fallback: %s",
                role,
                templates_dir,
                exc,
            )
            role_prompt = _render_fallback(role, templates_dir, agency_catalog)

    sdd_dir = workdir / ".sdd"
    lesson_tags = _extract_tags_from_tasks(tasks)
    lesson_context = gather_lessons_for_context(sdd_dir, lesson_tags)
    persistent_memory_context = _load_persistent_memory(sdd_dir, lesson_tags)
    smart_context = _build_rag_context(tasks, workdir, spawner_config)
    file_scope_context = _build_file_scope_context(tasks)

    # Assemble final prompt
    from bernstein.core.section_dedup import deduplicate_section

    named_sections: list[tuple[str, str]] = [("role", role_prompt)]
    if specialist_block:
        named_sections.append(("specialists", specialist_block))
    # Consensus relay section (issue #4678): inject prior cycle decisions for
    # manager-role spawns only. read_file from the file store; omit the section
    # entirely when the store is absent, empty, or chain verification fails.
    if role == "manager":
        try:
            from bernstein.core.orchestration.consensus_relay import (
                MANAGER_RELAY_SECTION,
                spawn_section_for_workdir,
            )

            relay_block = spawn_section_for_workdir(workdir)
            if relay_block:
                named_sections.append((MANAGER_RELAY_SECTION, relay_block))
        except Exception as exc:
            # Never block a spawn because of relay problems - but a section
            # that silently stops appearing is indistinguishable from a store
            # that is simply empty, which is how this feature would die
            # unnoticed.
            logger.warning("Consensus relay section omitted from manager spawn: %s", exc)
    named_sections.append(("tasks", f"\n## Assigned tasks\n{task_block}"))
    # Artifact contract (#4539): surface the kind/path/criteria an
    # artifact-mode task is judged by. Empty for the git path, so a plain
    # coding task's prompt is unchanged.
    from bernstein.core.agents.spawn_prompt import render_artifact_contract

    artifact_contract = render_artifact_contract(tasks)
    if artifact_contract:
        named_sections.append(("artifact_contract", f"\n{artifact_contract}"))
    if lesson_context:
        named_sections.append(("lessons", f"\n{lesson_context}\n"))
    if persistent_memory_context:
        named_sections.append(("persistent_memory", deduplicate_section(f"\n{persistent_memory_context}\n")))
    if smart_context:
        named_sections.append(("rag_context", f"\n{smart_context}\n"))
    if rich_context:
        named_sections.append(("rich_context", f"\n{rich_context}\n"))
    if file_scope_context:
        named_sections.append(("file_scope", deduplicate_section(f"\n## File-scope context\n{file_scope_context}\n")))
    # Task context pack (#4522): what this repository's own history already
    # records about the files this task owns - co-change neighbours, the tests
    # that landed with them, the nearest AGENTS.md, and the tests the gate has
    # quarantined. Off unless the operator sets the flag, and an empty pack
    # renders to nothing, so the prompt is byte-identical without it. The
    # section's content hash in the receipt below is the run record for the
    # pack this spawn consumed.
    from bernstein.core.tasks.context_pack import PACK_SECTION_LABEL, render_pack_section

    context_pack_section = render_pack_section(workdir, [path for task in tasks for path in task.owned_files])
    if context_pack_section:
        named_sections.append((PACK_SECTION_LABEL, context_pack_section))
    # Parent context inheritance: inject parent's context summary
    # when a task was created from decomposing a larger parent task.
    parent_ctx_parts = [t.parent_context for t in tasks if t.parent_context]
    if parent_ctx_parts:
        named_sections.append(
            (
                "parent_context",
                "\n## Parent context (inherited)\n"
                "This task was decomposed from a parent task. The parent agent gathered "
                "the following context:\n" + "\n".join(parent_ctx_parts) + "\n",
            )
        )
    predecessor_ctx = _render_predecessor_context(tasks, task_graph)
    if predecessor_ctx:
        named_sections.append(("predecessor", predecessor_ctx))
    if bulletin_summary:
        named_sections.append(
            (
                "team_awareness",
                deduplicate_section(
                    f"\n## Team awareness\n"
                    f"Other agents are working in parallel. Recent activity:\n{bulletin_summary}\n\n"
                    f"If you need to create a shared utility, check if it already exists first.\n"
                    f"If you define an API endpoint, use consistent naming with existing endpoints.\n"
                ),
            )
        )
    # Coordination mailbox (#2357): typed messages other workers addressed to
    # these tasks, rendered deterministically from the mailbox journal so
    # every adapter type receives byte-identical context.
    if mailbox_section and mailbox_section.strip():
        named_sections.append(("mailbox", deduplicate_section(mailbox_section)))
    file_ownership_section = ""
    if file_ownership:
        other_files = {path: owner for path, owner in file_ownership.items() if owner != session_id}
        if other_files:
            lines = ["\n## Files currently being edited by other agents (do NOT modify):"]
            lines.extend(f"- {path} (by {owner})" for path, owner in sorted(other_files.items()))
            lines.append(
                "\nIf you need changes in these files, post a bulletin requesting the owning agent to make them.\n"
            )
            file_ownership_section = "\n".join(lines)
    try:
        rec_engine = RecommendationEngine(workdir)
        rec_engine.build()
        rec_section = rec_engine.render_for_prompt(role, max_chars=2000)
        if rec_section:
            named_sections.append(("recommendations", f"\n{rec_section}\n"))
    except Exception as exc:
        logger.debug("Recommendation rendering failed: %s", exc)
    if project_context:
        named_sections.append(("project_context", deduplicate_section(f"\n## Project context\n{project_context}\n")))
    output_style_prompt = _render_output_style(workdir)
    if output_style_prompt:
        named_sections.append(("output_style", deduplicate_section(f"\n## Output style\n{output_style_prompt}\n")))
    if token_budget > 0:
        if token_budget >= 1_000_000:
            budget_hint = f"~{token_budget // 1_000_000}M"
        elif token_budget >= 1_000:
            budget_hint = f"~{token_budget // 1_000}K"
        else:
            budget_hint = str(token_budget)
        named_sections.append(
            (
                "token_budget",
                deduplicate_section(
                    f"\n## Token budget\n"
                    f"You have {budget_hint} tokens for this task. Plan your work accordingly - "
                    f"focus on the task, avoid unnecessary exploration, and wrap up promptly.\n"
                ),
            )
        )
    named_sections.append(("instructions", deduplicate_section(f"\n## Instructions\n{instructions}\n")))
    if session_id:
        try:
            heartbeat_instructions = HeartbeatMonitor(workdir).inject_heartbeat_instructions(session_id)
            named_sections.append(
                (
                    "heartbeat",
                    deduplicate_section(
                        "\n## Heartbeat (background)\n"
                        "Run this in the background to report progress:\n"
                        f"```bash\n{heartbeat_instructions}\n```\n"
                    ),
                )
            )
        except Exception as exc:
            logger.debug("Heartbeat instructions unavailable: %s", exc)
    if session_id:
        signals_workdir = workdir if agent_sees_host_paths else None
        named_sections.append(("signal_check", deduplicate_section(_render_signal_check(session_id, signals_workdir))))

    if meta_messages:
        nudges_block = "\n## Operational nudges\n" + "\n".join(f"- {m}" for m in meta_messages) + "\n"
        named_sections.append(("meta_nudges", nudges_block))

    # Turn-budget nudge (work/bernstein/m27-nudge-plan.md, Approach C
    # MINIMAL): models spawned in tool-use loops (observed worst on MiniMax
    # M2.7-highspeed) burn their whole turn cap reading/re-verifying and
    # never write output, then hit MaxTurnsExceeded with nothing to show.
    # Since Bernstein has no live mid-run injection channel into the
    # openai-agents SDK's internal Runner.run_sync loop (see the plan doc's
    # feasibility analysis), the only buildable fix today is a STATIC
    # budget baked into the prompt at spawn time from whatever max_turns
    # value the caller could resolve before this render call. Only render
    # when a real positive value is known - a placeholder/guessed value
    # would be actively misleading.
    if max_turns is not None and max_turns > 0:
        halfway_turn = max(1, max_turns // 2)
        # near_end heuristic: 3 turns before the cap, but never below/at
        # halfway_turn (tiny caps like max_turns=4 would otherwise put
        # near_end before halfway) and never past max_turns itself (the
        # outer min enforces the cap; without it max_turns=1 rendered
        # "By turn 2" against a 1-turn budget).
        near_end_turn = min(max_turns, max(halfway_turn + 1, max_turns - 3))
        turn_budget_block = (
            "\n## Turn budget\n"
            f"You have a hard budget of {max_turns} tool-use turns for this task.\n\n"
            f"- By turn {halfway_turn} (roughly halfway): if the core task is already "
            "done, STOP - write your final summary now. Do not spend remaining turns "
            "re-reading files you've already read or re-verifying work that already "
            "passed.\n"
            f"- By turn {near_end_turn} (near your limit): if you have not yet written "
            "any code/output, you are out of time for further exploration - write "
            "SOMETHING now, even a partial/best-effort change, rather than continuing "
            "to read.\n"
            "- On your FINAL turn: your last message must be plain text summarizing "
            "what you accomplished, what remains unfinished, and any risks. Do not "
            "attempt further tool calls.\n\n"
            "STOP CONDITIONS - if any of these are true, stop immediately and write "
            "your summary:\n"
            "- All requested changes are implemented and tests pass\n"
            "- You have verified your work is correct\n"
            "- You are re-reading files you already read with no new information to "
            "gain\n"
        )
        named_sections.append(("turn_budget", turn_budget_block))
        logger.info(
            "Turn budget nudge injected for session=%s: max_turns=%d halfway=%d near_end=%d",
            session_id,
            max_turns,
            halfway_turn,
            near_end_turn,
        )
    else:
        logger.info(
            "Turn budget nudge skipped for session=%s: max_turns not available at "
            "prompt-build time (resolved value=%r) - agent will not receive a turn-budget "
            "self-check section",
            session_id,
            max_turns,
        )

    # Apply context policy filtering if a policy is provided
    # The policy determines which parts to include and their order
    if context_policy is not None:
        # Check if context_policy is a ContextPolicy object or a dict
        from bernstein.core.agents.context_policy import ContextPolicy

        if isinstance(context_policy, ContextPolicy):
            # Use ContextPolicy.select_parts to determine which parts to include
            # select_parts returns list of (part_id, content) tuples
            policy_parts = context_policy.select_parts(tasks, workdir)
            policy_dict = {
                "policy_id": context_policy.policy_id,
                "policy_version": context_policy.policy_version,
            }

            # Filter named_sections based on policy's part_order
            # Keep only sections whose part_id is in the policy's part_order
            policy_part_ids = set(part_id for part_id, _ in policy_parts)
            filtered_sections = [(label, content) for label, content in named_sections if label in policy_part_ids]

            # Reorder sections according to policy's part_order
            ordered_sections = sorted(
                filtered_sections,
                key=lambda x: (
                    context_policy.part_order.index(x[0])
                    if x[0] in context_policy.part_order
                    else len(context_policy.part_order)
                ),
            )
            named_sections = ordered_sections
            policy = policy_dict
        else:
            # Backward compatibility: context_policy is a dict with policy_id/policy_version
            policy_dict = {
                "policy_id": context_policy.get("policy_id", ""),
                "policy_version": context_policy.get("policy_version", ""),
            }
            policy = policy_dict
    else:
        policy = {}

    if file_ownership_section:
        named_sections.append(("file ownership", file_ownership_section))

    receipt = build_context_receipt(named_sections, policy=policy)

    # Spawn-time prompt budget check (#4377). This is the prompt the adapter
    # is actually handed, so the measurement belongs here rather than only in
    # the batch renderer - a budget checked on a prompt nobody spawns reports
    # nothing about a real run. Non-fatal: an over-budget prompt is a warning,
    # not a refused spawn.
    from bernstein.core.agents.spawn_prompt_budget import check_spawn_prompt_budget

    try:
        budget = check_spawn_prompt_budget(named_sections, model=model, session_id=session_id)
        if budget.over_budget:
            logger.warning(budget.warning_message)
    except Exception:
        logger.exception("Spawn prompt budget check failed for session=%s", session_id)

    sections = [content for _, content in named_sections]

    # Annotate prompt sections with cache hints so adapters can apply
    # provider-specific caching (e.g. Anthropic's cache_control).
    cache_blocks = mark_cacheable_prefix(sections)

    # Cache blocks are computed but the function returns the flat string
    # for backward compatibility.  Callers that need cache hints can call
    # mark_cacheable_prefix(sections) separately.
    _ = cache_blocks  # computed for future use
    return "".join(sections), receipt


def _render_prompt(*args: Any, **kwargs: Any) -> str:
    """Build the agent prompt, discarding the context receipt.

    The receipt was added for the spawner, which records it alongside the
    run. Every other caller — the batch renderer, other modules, and the
    prompt-shape tests — wants the prompt text, so the receipt is an
    addition to the spawner's path rather than a change to this signature.
    See :func:`_render_prompt_with_receipt` when the receipt is needed.
    """
    return _render_prompt_with_receipt(*args, **kwargs)[0]


def _render_fallback(
    role: str,
    templates_dir: Path,
    agency_catalog: dict[str, AgencyAgent] | None = None,
) -> str:
    """Fallback: read raw template, check agency catalog, or generate default.

    Args:
        role: Role name.
        templates_dir: Root of templates/roles/ directory.
        agency_catalog: Optional Agency agent catalog to check for roles
            not found in templates/roles/.

    Returns:
        Raw role prompt string without variable substitution.
    """
    template_path = templates_dir / role / "system_prompt.md"
    if template_path.exists():
        return template_path.read_text(encoding="utf-8")

    # Check agency catalog: look for an agent whose name or role matches.
    if agency_catalog:
        agent = agency_catalog.get(role)
        if agent is None:
            # Try matching by mapped role name.
            for a in agency_catalog.values():
                if a.role == role:
                    agent = a
                    break
        if agent and agent.prompt_body:
            logger.info("Using Agency agent '%s' for role '%s'", agent.name, role)
            return agent.prompt_body

    return f"You are a {role} specialist."


_NUMERIC_SAMPLING_FIELDS = ("temperature", "top_p", "top_k", "max_tokens")


def _numeric_sampling(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Select the four numeric fields consumed by adapter sampling transports."""
    if not config:
        return {}
    values: dict[str, Any] = {}
    for key in _NUMERIC_SAMPLING_FIELDS:
        value = config.get(key)
        numeric = isinstance(value, (int, float)) if key in ("temperature", "top_p") else isinstance(value, int)
        if numeric and not isinstance(value, bool):
            values[key] = value
    return values


def _dispatch_sampling(config: dict[str, Any] | None, parameters: Mapping[str, Any]) -> dict[str, Any] | None:
    """Overlay validated sampling without mutating this or a later attempt's configuration."""
    sampling = _numeric_sampling(parameters)
    if not sampling:
        return config
    return {**(config or {}), **sampling}


def _task_turn_override(adapter: CLIAdapter, tasks: list[Task]) -> int | None:
    """Return the explicit grouped cap only when the executing adapter accepts it."""
    from bernstein.adapters.caching_adapter import CachingAdapter

    cap = max((task.max_turns for task in tasks if task.max_turns is not None), default=None)
    if cap is None:
        return None
    while isinstance(adapter, CachingAdapter):
        adapter = adapter.__wrapped__
    if "explicit_max_turns" in inspect.signature(adapter.spawn).parameters:
        return cap
    logger.warning(
        "Adapter %s spawn() does not accept explicit_max_turns; task max_turns=%d ignored, "
        "falling back to adapter-computed turns",
        adapter.name(),
        cap,
    )
    return None


def _check_dispatch_options(
    adapter: CLIAdapter, requested: Mapping[str, Any], normalized: dict[str, Any], *, accepts_sampling: bool = True
) -> None:
    """Reject normalized options that the selected spawn cannot actually dispatch."""
    sampling = _numeric_sampling(normalized) if accepts_sampling else {}
    missing = requested.keys() - normalized.keys()
    unexpected = normalized.keys() - requested.keys() - sampling.keys()
    invalid_sampling = (normalized.keys() & set(_NUMERIC_SAMPLING_FIELDS)) - sampling.keys()
    if missing or unexpected or invalid_sampling:
        raise ValueError(
            f"Cannot dispatch normalized adapter parameters: missing={sorted(missing)}, "
            f"unsupported={sorted(unexpected | invalid_sampling)}"
        )
    if not isinstance(normalized["effort"], str) or (
        "task_scope" in requested and not isinstance(normalized["task_scope"], str)
    ):
        raise ValueError("Cannot dispatch normalized effort or task scope: expected a string")
    for key in ("timeout_seconds", "budget_multiplier", "explicit_max_turns"):
        if key not in normalized:
            continue
        value = normalized[key]
        expects_integer = key in ("timeout_seconds", "explicit_max_turns")
        numeric = isinstance(value, int) if expects_integer else isinstance(value, (int, float))
        if not numeric or isinstance(value, bool) or value < 0:
            expected_type = "integer" if expects_integer else "number"
            raise ValueError(f"Cannot dispatch normalized {key}: expected a nonnegative {expected_type}")
    if "explicit_max_turns" in normalized and normalized["explicit_max_turns"] > requested["explicit_max_turns"]:
        raise ValueError("Cannot dispatch a normalized turn limit above the explicit task cap")
    if sampling:
        ensure_sampling_params_supported(adapter, sampling)


def _check_fixed_dispatch(requested: Mapping[str, Any], normalized: dict[str, Any]) -> None:
    """A fixed transport cannot apply further adapter-normalized settings."""
    if requested != normalized:
        raise ValueError("Cannot dispatch normalized parameters on this fixed transport")


def _resolve_adapter_policy_name(spawner: Any, adapter: Any) -> str:
    """Resolve the canonical policy identifier for *adapter* without borrowing a distinct primary's registry name."""
    with suppress(Exception):
        reg = registry_name_for(adapter)
        if reg:
            return reg
    primary_adapter = getattr(spawner, "_adapter", None)
    primary_reg = getattr(spawner, "_adapter_registry_name", None)
    if adapter is primary_adapter and isinstance(primary_reg, str) and primary_reg:
        return primary_reg
    name_fn = getattr(adapter, "name", None)
    if callable(name_fn):
        raw_name = name_fn()
        if isinstance(raw_name, str) and raw_name:
            return raw_name
    return str(adapter)


def _adapter_policy_aliases(spawner: Any, adapter_name: str, adapter: Any = None) -> tuple[str, ...]:
    """Return verified registry aliases for the same adapter instance."""
    aliases: list[str] = []
    primary_adapter = getattr(spawner, "_adapter", None)
    primary_reg = getattr(spawner, "_adapter_registry_name", None)
    if adapter is not None:
        with suppress(Exception):
            reg = registry_name_for(adapter)
            if reg:
                aliases.append(reg)
        if adapter is primary_adapter and isinstance(primary_reg, str) and primary_reg:
            aliases.append(primary_reg)
        if not aliases:
            name_fn = getattr(adapter, "name", None)
            if callable(name_fn):
                raw_name = name_fn()
                if isinstance(raw_name, str) and raw_name:
                    aliases.append(raw_name)
    elif primary_adapter is not None and isinstance(primary_reg, str) and primary_reg:
        name_fn = getattr(primary_adapter, "name", None)
        primary_display = name_fn() if callable(name_fn) else None
        if adapter_name == primary_display:
            aliases.append(primary_reg)
    return tuple(a for a in dict.fromkeys(aliases) if a != adapter_name)


def _enforce_spawner_role_policy(
    spawner: Any,
    *,
    role: str,
    adapter_name: str,
    adapter: Any = None,
) -> None:
    """Enforce workspace-persisted and in-process role-adapter policy for *spawner*."""
    raw_workdir = getattr(spawner, "_workdir", None)
    workdir = raw_workdir if isinstance(raw_workdir, Path) else Path(raw_workdir) if raw_workdir else None
    aliases = _adapter_policy_aliases(spawner, adapter_name, adapter)
    enforce_for_workdir(
        role,
        adapter_name,
        workdir=workdir,
        adapter_aliases=aliases,
    )


class AgentSpawner:
    """Spawns short-lived CLI agents for task batches.

    Agents are spawned per-batch and expected to exit after completion.
    No long-running sessions -- see ADR-001.

    Args:
        adapter: CLI adapter for launching agent processes.
        templates_dir: Path to templates/roles/ directory.
        workdir: Project working directory.
        agent_registry: Optional agent registry for dynamic agent types.
        policy_hook_registry: Optional external policy registry for additional
            fail-closed spawn admission, audited in the install chain.
    """

    def __init__(
        self,
        adapter: CLIAdapter,
        templates_dir: Path,
        workdir: Path,
        agent_registry: AgentRegistry | None = None,
        agency_catalog: dict[str, AgencyAgent] | None = None,
        router: TierAwareRouter | None = None,
        mcp_config: dict[str, Any] | None = None,
        mcp_registry: MCPRegistry | None = None,
        mcp_manager: MCPManager | None = None,
        catalog: CatalogRegistry | None = None,
        use_worktrees: bool = True,
        worktree_setup_config: WorktreeSetupConfig | None = None,
        workspace: Workspace | None = None,
        bulletin: BulletinBoard | None = None,
        enable_caching: bool = False,
        container_config: ContainerConfig | None = None,
        sandbox: DockerSandbox | None = None,
        max_tokens_per_task: dict[str, int] | None = None,
        role_model_policy: dict[str, dict[str, str]] | None = None,
        runtime_bridge: RuntimeBridge | None = None,
        backend: AgentBackend = AgentBackend.SUBPROCESS,
        resource_limits: ResourceLimits | None = None,
        warm_pool: WarmPool | None = None,
        spawn_rate_limiter: SpawnRateLimiter | None = None,
        sandbox_session: SandboxSession | None = None,
        sandbox_backend: SandboxBackend | None = None,
        sandbox_manifest_factory: Callable[[], WorkspaceManifest] | None = None,
        sandbox_options: dict[str, Any] | None = None,
        sandbox_server_port: int | None = None,
        default_model: str | None = None,
        provider_availability: dict[str, Any] | None = None,
        availability_prober: Callable[[ChainElement], ProbeResult] | None = None,
        adapter_pinned: bool = False,
        context_policy_config: dict[str, Any] | None = None,
        policy_hook_registry: PolicyHookRegistry | None = None,
        agent_manifest_exporter: Callable[[str, str], list[dict[str, str]]] | None = None,
        server_token: str = "",
    ) -> None:
        # A cluster worker passes its own token here: the central server does not
        # know the tokens this spawner issues.
        self._server_token = server_token
        self._agent_manifest_exporter = agent_manifest_exporter
        self._policy_hook_registry = policy_hook_registry
        self._enable_caching = enable_caching
        # True when the run-level adapter was explicitly selected by the
        # operator (--adapter flag, BERNSTEIN_ADAPTER env var, or a non-"auto"
        # seed ``cli`` value) rather than defaulted by auto mode. An explicit
        # pin must never be overridden by model-name substring inference --
        # see :meth:`_infer_adapter_name_for_provider` (#2751).
        self._adapter_pinned = adapter_pinned
        self._tier_adapters: dict[str, str] = {}
        # Run-level model (e.g. from ``bernstein run --model``), threaded in by
        # the orchestrator from the CLI flag / seed config. Used to coerce
        # Claude tier names (opus/sonnet/haiku) emitted by the heuristic
        # selector into a model the active non-Claude adapter actually
        # understands - see ``_coerce_model_for_non_claude_adapter``.
        self._default_model = default_model
        self._resource_limits = resource_limits
        # Bare spawners (for example worker-only entry points) start from the
        # current tuning-backed orchestrator value. Orchestrator owners wire
        # their concrete config after construction via set_max_agent_runtime_s.
        self._max_agent_runtime_s = int(_defaults.ORCHESTRATOR.max_agent_runtime_s)
        # Off unless a driver that enforces runtime budgets opts in.
        self._runtime_budget_enforced = False
        self._adapter_cache: dict[str, CLIAdapter] = {}
        self._templates_dir = templates_dir
        self._workdir = workdir
        # The run-level adapter is seeded into the cache below without ever
        # going through _get_adapter_by_name's cache-miss path, so it has to
        # receive the host-isolation declaration here too -- otherwise the
        # later cache hit in _get_adapter_by_name skips applying it, and a
        # declared container tier never reaches this adapter (#5341, #5314).
        # `is True`, not truthiness: test doubles built on MagicMock answer
        # every attribute with a truthy mock and would record a declaration
        # for an adapter that owns no vendor sandbox.
        if getattr(adapter, "consumes_host_isolation", False) is True:
            self._apply_host_isolation(adapter.name(), adapter)
        # Resolved BEFORE the CachingAdapter wrap. ``registry_name_for`` matches
        # on the registered class or instance, and ``CachingAdapter`` is not
        # itself registered, so asking the wrapper answers ``None`` for an
        # adapter that is in fact registered.
        self._adapter_registry_name = registry_name_for(adapter)
        if enable_caching:
            from bernstein.adapters.caching_adapter import CachingAdapter

            adapter = CachingAdapter(adapter, workdir)
        self._adapter = adapter
        # Two keys for one instance. The spawn path asks for an adapter by its
        # registry key (see ``_infer_adapter_name_for_provider``), while older
        # call sites and unregistered adapters still ask by display name --
        # and 44 of the 53 registered adapters have a display name that is not
        # their key (``agy`` displays as "Antigravity"). Seeding only the
        # display name makes every registry-key lookup miss, and the miss path
        # in ``_get_adapter_by_name`` silently builds a SECOND instance from
        # the registry: the run-level instance the caller injected is dropped
        # along with its host-isolation declaration and its CachingAdapter
        # wrap, and an injected adapter that is not in the registry at all
        # (test doubles, third-party adapters) fails the spawn outright.
        #
        # Keyed by identity, never by folding a display name back to a key:
        # display names and registry keys are separate namespaces, and a
        # name-string fold silently picks whichever adapter happens to own
        # the folded string.
        self._adapter_cache[self._adapter.name()] = self._adapter
        if self._adapter_registry_name is not None:
            self._adapter_cache[self._adapter_registry_name] = self._adapter
        self._registry = agent_registry or get_registry(
            definitions_dir=workdir / ".sdd" / "agents" / "definitions",
            auto_reload=True,
        )
        self._agency_catalog = agency_catalog
        self._router = router
        self._mcp_config = mcp_config
        self._mcp_registry = mcp_registry
        self._mcp_manager = mcp_manager
        self._catalog = catalog
        self._max_tokens_per_task = max_tokens_per_task or {}
        self._role_model_policy = role_model_policy or {}
        # Issue #2355: per-role provider fallback chains. Parsed eagerly so a
        # chain element below its role's conformance floor is rejected here,
        # at construction/validation time, not at first dispatch. A raised
        # AvailabilityPolicyError is intentional: a misdeclared chain must
        # never reach an unattended run.
        from bernstein.core.routing.provider_availability import (
            ProbeCache,
            parse_provider_availability,
        )

        self._availability_config = (
            parse_provider_availability(provider_availability) if provider_availability else None
        )
        self._availability_prober = availability_prober
        ttl_minutes = self._availability_config.probe_ttl_minutes if self._availability_config else 5
        self._availability_probe_cache = ProbeCache(ttl_seconds=ttl_minutes * 60.0)
        # Context policy system
        from bernstein.core.agents.context_policy import ContextPolicy

        self._context_policy = ContextPolicy.from_config(context_policy_config)
        self._workspace = workspace
        self._bulletin = bulletin
        self._context_builder = TaskContextBuilder(workdir)
        self._file_ownership_provider: Callable[[], dict[str, str]] | None = None
        self._cost_anomaly_spawn_observer: Callable[[list[Task], ModelConfig], None] | None = None
        self._procs: dict[str, subprocess.Popen[bytes] | None] = {}
        self._session_executions: dict[str, _SessionExecution] = {}
        # Per-session baseline of operator-checkout untracked paths, captured
        # at manager/planning spawn so the reap-time sweep can quarantine any
        # stray write that escaped the worktree cwd (issue #2793).
        self._manager_write_baselines: dict[str, frozenset[str]] = {}
        self._shutdown_event: threading.Event | None = None
        self._agent_failure_timestamps: dict[str, float] = {}  # adapter_name -> last failure ts
        self._adapter_health = AdapterHealthMonitor()
        self._use_worktrees = use_worktrees
        #: Holds agent work that changes protected files until a person approves it.
        self._protected_changes = ProtectedChangeGate()
        self._worktree_setup_config = worktree_setup_config
        self._worktree_mgr: WorktreeManager | None = None
        self._worktree_managers: dict[Path, WorktreeManager] = {}
        if use_worktrees:
            self._worktree_mgr = WorktreeManager(workdir, setup_config=worktree_setup_config)
            self._worktree_managers[workdir.resolve()] = self._worktree_mgr
            # Clean stale worktrees from prior crashed/stopped runs
            cleaned = self._worktree_mgr.cleanup_all_stale()
            if cleaned:
                logger.info("Cleaned %d stale worktree(s) from prior run", cleaned)
        self._worktree_paths: dict[str, Path] = {}
        self._worktree_roots: dict[str, Path] = {}
        # Artifact-mode sessions (issue #2996): plain isolated working
        # directories allocated instead of git worktrees. Kept out of the
        # worktree maps on purpose - there is no branch to merge back, so the
        # merge/salvage paths must stay structural no-ops for these sessions.
        self._artifact_workdirs: dict[str, Path] = {}
        self._warm_pool = warm_pool
        self._warm_pool_entries: dict[str, PoolSlot] = {}
        # Per-repo lock to serialize pushes and prevent non-fast-forward races
        self._push_locks: dict[Path, threading.Lock] = {}
        # Per-repo lock to serialize merges and prevent concurrent index corruption.
        # Used as a fallback when no :class:`MergeQueue` has been wired in via
        # :meth:`set_merge_queue` (e.g. in unit tests that construct a bare
        # spawner).  Production callers should route through the merge queue
        # injected by the orchestrator.
        self._merge_locks: dict[Path, threading.Lock] = {}
        # Set by the orchestrator via :meth:`set_merge_queue` after construction.
        # When present, merges are serialised through the FIFO queue so the
        # dashboard can observe pending jobs and so merge-tree conflict checks
        # can be inserted on the queue's boundary ( fix).
        self._merge_queue: Any = None
        self._quality_gate_config: Any = None
        self._traces: dict[str, AgentTrace] = {}
        self._trace_store = TraceStore(workdir / ".sdd" / "traces")
        self._runtime_bridge = runtime_bridge
        self._sandbox = sandbox if sandbox is not None and sandbox.enabled else None
        self._sandbox_managers: dict[str, ContainerManager] = {}
        # Issue #3014: requested-vs-actual isolation downgrades recorded when a
        # container isolation request cannot be honoured and the spawn falls
        # back to a weaker boundary. The run summary drains this so the
        # downgrade is visible in the run outcome, not just a log WARNING.
        self._isolation_downgrades: list[IsolationDowngrade] = []
        # oai-002 phase 1: optional SandboxBackend-issued session.
        # Phase 2 (oai-002b) routes adapter exec through the session
        # via :mod:`spawner_sandbox_session` when the backend is not
        # the local worktree. Worktree-backed sessions still go through
        # the existing direct-subprocess path so the worker wrapper,
        # process-group bookkeeping, and timeout watchdog stay intact.
        self._sandbox_session: SandboxSession | None = sandbox_session
        if sandbox_session is not None:
            sandbox_session_created_total.labels(backend=getattr(sandbox_session, "backend_name", "unknown")).inc()
        # Issue #2162: per-agent sandbox sessions. When a backend plus a
        # manifest factory are attached (instead of a single pre-built
        # session), _spawn_via_sandbox_session provisions ONE session per
        # spawn and destroys it when the exec future resolves, so an exec
        # timeout that kills a container only kills that agent and
        # concurrent agents never share a single workspace clone. The
        # sandbox_session parameter above keeps working unchanged for
        # callers that pass a shared session (tests, back-compat).
        self._sandbox_backend = sandbox_backend
        self._sandbox_manifest_factory = sandbox_manifest_factory
        self._sandbox_options: dict[str, Any] = dict(sandbox_options or {})
        self._sandbox_server_port = sandbox_server_port
        # session_id -> per-spawn SandboxSession owned (and destroyed)
        # by this spawner.  Popped exactly once by _destroy_sandbox_session
        # so the exec-done callback and kill() cannot double-destroy.
        self._sandbox_owned_sessions: dict[str, SandboxSession] = {}
        # session_id -> exec limit of the manifest its session was built from,
        # held from provisioning until the agent command is submitted.
        self._sandbox_manifest_limits: dict[str, int] = {}
        # One reachability probe per spawner instance is enough - the
        # answer is a property of the Docker daemon, not of the session.
        self._sandbox_reachability_checked = False
        # session_id -> SandboxExecHandle for agents whose exec went
        # through SandboxSession.exec.  Consulted by check_alive / kill
        # so the orchestrator's lifecycle paths keep working without a
        # local subprocess PID.
        self._sandbox_exec_handles: dict[str, SandboxExecHandle] = {}
        # session_id -> what its own sandbox holds, until it is settled (#8550).
        self._sandbox_work: dict[str, SandboxWork] = {}
        # Container isolation
        self._container_mgr: ContainerManager | None = None
        if container_config is not None:
            try:
                self._container_mgr = ContainerManager(container_config, workdir)
            except ContainerError as exc:
                logger.warning("Container runtime unavailable, falling back to subprocess: %s", exc)

        # Backend selection
        self._backend = backend
        self._in_process: InProcessAgent | None = None
        if backend == AgentBackend.IN_PROCESS:
            pid_dir = workdir / ".sdd" / "runtime" / "pids"
            self._in_process = InProcessAgent(adapter, workdir, pid_dir=pid_dir)
            logger.info("In-process agent backend enabled (wrapping %s)", adapter.name())
        self._spawn_rate_limiter = spawn_rate_limiter or SpawnRateLimiter()

        # Zero-trust: lazy agent identity store - loaded on first use.
        # Stored as a cached property so the auth directory is not created
        # until the first agent is spawned.
        self._identity_store_instance: Any = None
        # Map session_id → token file path for cleanup on reap.
        self._agent_token_files: dict[str, Path] = {}
        # Rate-limit tracker is optionally injected by the orchestrator.
        self._rate_limit_tracker: Any = None

    @property
    def role_model_policy(self) -> dict[str, dict[str, Any]]:
        """Read-only view of the configured ``role_model_policy``.

        Exposed so callers outside this module (task_lifecycle.py's retry
        escalation, in particular) can determine whether a role has been
        pinned to a non-Claude provider/model *before* stamping a Claude
        tier name ("opus"/"sonnet") onto a retried task - see
        ``_choose_retry_escalation`` for why that matters. Returns a
        shallow copy; mutating it does not affect spawn behavior.
        """
        return self._role_model_policy.copy()

    @property
    def default_adapter_name(self) -> str:
        """Name of the spawner's default (run-level) adapter, e.g. ``claude``."""
        return self._adapter.name()

    @property
    def default_model(self) -> str | None:
        """The run-level model pin (``bernstein run --model``), or ``None``.

        Exposed for the same reason as :attr:`role_model_policy`: retry
        escalation has to know whether the operator named a model before it
        stamps a Claude tier name onto a retried task (#4274). This is the
        pin route that does not pass through ``role_model_policy``.
        """
        return self._default_model

    @property
    def _identity_store(self) -> Any:
        """Return the AgentIdentityStore, creating it on first access."""
        if self._identity_store_instance is None:
            from bernstein.core.identity.agent_jwt import AgentIdentityStore

            auth_dir = self._workdir / ".sdd" / "auth"
            self._identity_store_instance = AgentIdentityStore(auth_dir)
        return self._identity_store_instance

    def _audit_spawn_refused_unreceipted(self, session_id: str, issuer: str, reason: str) -> None:
        """Record that a spawn was refused because its delegation was unreceipted.

        Best-effort by design: the refusal itself is already carried by the
        exception that is about to propagate, so a failure to write the audit row
        must not mask it or replace it with a second, less informative error.
        """
        try:
            from bernstein.core.security.audit_chain import EVENT_SPAWN_REFUSED_UNRECEIPTED, AuditChainStore
            from bernstein.core.security.sanitize import sanitize_log

            AuditChainStore(self._workdir / ".sdd" / "audit").log(
                event_type=EVENT_SPAWN_REFUSED_UNRECEIPTED,
                actor="spawner",
                resource_type="agent_session",
                resource_id=session_id,
                details={
                    "run_id": getattr(self, "_run_id", ""),
                    "issuer": issuer,
                    "reason": sanitize_log(reason),
                },
            )
        except Exception as exc:  # intentional-broad-except: audit mirroring must never mask the refusal
            logger.warning("Spawn-refusal audit row not written for %s: %s", session_id, type(exc).__name__)

    def _issue_agent_token(
        self,
        session_id: str,
        role: str,
        task_ids: list[str],
        *,
        parent_identity_id: str | None = None,
        max_runtime_s: int = 0,
    ) -> Path:
        """Issue a short-lived task-scoped JWT and write it to a 0600 token file.

        The token file path is recorded in ``_agent_token_files`` for cleanup
        when the agent is reaped.

        The returned path is resolved to an absolute path (#1261) - agents
        spawn with cwd set to a git worktree under
        ``.sdd/worktrees/<session>/``, so a relative path here would resolve
        against the worktree at ``cat`` time and miss the real token that
        lives under the orchestrator's project root. The auth section
        injected into the prompt by :func:`_render_auth_section` then ends
        up pointing at a non-existent file, the agent loops on
        ``find ... -name "*.token"``, and every ``POST /tasks`` returns 401.

        Args:
            session_id: The agent session ID (used as identity ID).
            role: The agent's role.
            task_ids: Task IDs the agent is authorised to act on.
            parent_identity_id: The delegating identity: the spawning agent's
                identity for a nested spawn, otherwise the run root.  Minting
                with it records one delegation hop (#5047); ``None`` records
                none, which is the pre-#5047 behaviour.
            max_runtime_s: How long the agent may run. Its token outlives
                that: the agent has no other way to reach the server.

        Returns:
            Absolute path to the written token file.

        Raises:
            DelegationWriteError: the delegation hop could not be recorded.
                Deliberately not caught here: the caller fails the spawn closed
                on this type alone.
        """
        import os

        from bernstein.core.identity.agent_jwt import TASK_TOKEN_EXPIRY_S

        needed_s = max_runtime_s + _TOKEN_EXPIRY_MARGIN_S
        _, raw_token = self._identity_store.create_identity(
            session_id,
            role,
            parent_identity_id=parent_identity_id,
            task_ids=task_ids,
            metadata={"source": "spawner", "run_id": getattr(self, "_run_id", "")},
            # 0 keeps the store's default lifetime.
            token_expiry_s=needed_s if needed_s > TASK_TOKEN_EXPIRY_S else 0,
        )

        # ``resolve(strict=False)`` returns an absolute path even when the
        # directory does not yet exist on disk, so the prompt injection
        # always references the canonical project-root location regardless
        # of the agent's spawn cwd (worktree, container, sandbox).
        tokens_dir = (self._workdir / ".sdd" / "runtime" / "agent_tokens").resolve(strict=False)
        tokens_dir.mkdir(parents=True, exist_ok=True)
        token_path = tokens_dir / f"{session_id}.token"

        fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw_token.encode("utf-8"))
        finally:
            os.close(fd)

        self._agent_token_files[session_id] = token_path
        # Only the session_id and task list (non-secret) are logged; the
        # token itself stays in the on-disk file referenced by token_path.
        # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
        logger.info("Issued zero-trust token for session %s (tasks=%s)", session_id, task_ids or "unrestricted")
        return token_path

    def _authenticate_agent(self, session: AgentSession, prompt: str) -> str:
        """Issue the session's token and return *prompt* with the section that explains it.

        The token goes to the agent twice: as a file named in the prompt and as
        ``BERNSTEIN_AGENT_TOKEN`` in the environment the adapter builds, which
        also works where the file's host path does not (a container). On a
        cluster worker the variable holds the worker's token instead. Auth
        failures never block spawning, with one exception, below.

        Raises:
            DelegationWriteError: the delegation hop could not be recorded.
        """
        # The delegating identity is the spawning agent's for a nested spawn and
        # the run root otherwise; minting under it records the delegation hop
        # (#5047). Empty means no root was minted, and nothing is recorded.
        from bernstein.core.identity.agent_jwt import DelegationWriteError

        delegating_identity: str | None = session.parent_id or getattr(self, "_run_root_identity_id", "") or None
        try:
            token_path = self._issue_agent_token(
                session.id,
                session.role,
                list(session.task_ids),
                parent_identity_id=delegating_identity,
                max_runtime_s=session.timeout_s or 0,
            )
            use_agent_token(getattr(self, "_server_token", "") or token_path.read_text(encoding="utf-8"))
            return prompt + _render_auth_section(token_path, self._workdir)
        except DelegationWriteError as exc:
            # FAIL CLOSED, and only for this type. A delegation that cannot be
            # receipted must not spawn: the chain would be short by exactly the
            # hop a verifier needs, and a hop that was never written is
            # indistinguishable from one that never happened. Every other
            # identity failure keeps the log-and-continue behaviour below it.
            self._audit_spawn_refused_unreceipted(session.id, delegating_identity or "", str(exc))
            logger.error("Spawn refused for %s: delegation hop not recorded: %s", session.id, exc)
            raise
        except Exception as exc:
            # Only the session_id and exception are logged.
            # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
            logger.warning("Zero-trust token issuance failed for %s: %s", session.id, exc)
            return prompt

    def revoke_agent_token(self, session_id: str) -> None:
        """Revoke the identity of an agent that ended and delete its token file.

        Several paths end an agent, and more than one can run for the same
        session. The first call revokes; later ones do nothing.

        Args:
            session_id: The agent session ID whose token should be revoked.
        """
        token_path = self._agent_token_files.pop(session_id, None)
        if token_path is None:
            return
        try:
            self._identity_store.revoke(session_id, reason="agent ended", actor="spawner")
        except Exception as exc:
            logger.warning("Could not revoke identity %s: %s", session_id, exc)

        if token_path.exists():
            try:
                token_path.unlink()
            except OSError as exc:
                # Only the file path (not its contents) is logged.
                # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure  # noqa: E501
                logger.debug("Could not delete token file %s: %s", token_path, exc)

    def set_shutdown_event(self, shutdown_event: threading.Event | None) -> None:
        """Attach the orchestrator shutdown event for spawn/worktree guards."""
        self._shutdown_event = shutdown_event
        for manager in self._worktree_managers.values():
            manager.set_shutdown_event(shutdown_event)

    def _render_mailbox_section(self, tasks: list[Task]) -> str:
        """Render pending coordination-mailbox messages for *tasks* (#2357).

        Records consumption in the audit chain at render time and derives
        ``since_seq`` from the task's own consumption records so a message
        already recorded as consumed is not re-rendered on a later spawn
        or resume (#4151).
        """
        try:
            import hashlib

            from bernstein.core.communication.task_mailbox import (
                TaskMailbox,
                render_mailbox_section,
            )
            from bernstein.core.security.audit_chain import AuditChainStore

            journal = self._workdir / ".sdd" / "runtime" / "mailbox.jsonl"
            if not journal.is_file():
                logger.info("Mailbox journal missing at %s, rendering empty section.", journal)
                return ""
            mailbox = TaskMailbox(journal)
            chain = AuditChainStore(self._workdir / ".sdd" / "audit")

            pending = []
            for task in tasks:
                events = chain.query(
                    event_type="task.mailbox_consumed",
                    resource_id=task.id,
                    include_archived=True,
                )
                cursor = max((int(e.details.get("seq", -1)) for e in events), default=-1)
                pending.extend(mailbox.pending(task.id, since_seq=cursor))

            if pending:
                assembled = render_mailbox_section(pending)
                prompt_digest = hashlib.sha256(assembled.encode("utf-8")).hexdigest()
                for msg in pending:
                    chain.log(
                        event_type="task.mailbox_consumed",
                        actor="spawner",
                        resource_type="task",
                        resource_id=msg.task_id,
                        details={
                            "seq": msg.seq,
                            "entry_hash": msg.entry_hash,
                            "body_hash": msg.body_hash,
                            "kind": msg.kind,
                            "prompt_digest": prompt_digest,
                        },
                    )
                return assembled
            else:
                logger.info("No pending mailbox messages for tasks, rendering empty section.")
                return ""
        except Exception as exc:
            logger.warning("Mailbox section rendering skipped: %s", type(exc).__name__)
            return ""

    # -- Worktree lifecycle (delegated to spawner_worktree) --------------------

    def _worktree_manager_for_repo(self, repo_root: Path) -> WorktreeManager | None:
        return worktree_manager_for_repo(
            repo_root,
            use_worktrees=self._use_worktrees,
            worktree_managers=self._worktree_managers,
            worktree_setup_config=self._worktree_setup_config,
            shutdown_event=self._shutdown_event,
        )

    def get_worktree_path(self, session_id: str) -> Path | None:
        """Return the worktree path for *session_id*, or None if not registered."""
        return self._worktree_paths.get(session_id)

    @property
    def sandbox_session(self) -> SandboxSession | None:
        """Return the optional :class:`SandboxSession` attached to this spawner.

        Phase 1 (oai-002) keeps this purely informational - adapters
        continue to run as local subprocesses against the worktree
        path. The session is exposed so the orchestrator and the
        ``bernstein agents --sandbox-backends`` CLI can report which
        backend the spawner was wired against. Phase 2 (oai-002b)
        routes adapter exec through ``sandbox_session.exec``.
        """
        return self._sandbox_session

    def _sandbox_session_routing_active(self) -> bool:
        """Return True when spawns must route through a sandbox session.

        Two wiring shapes activate the routing seam:

        1. A shared non-worktree :class:`SandboxSession` attached at
           construction (oai-002 phase 2 back-compat).
        2. A :class:`SandboxBackend` plus manifest factory attached at
           construction, which makes ``_spawn_via_sandbox_session``
           provision one session per spawn (issue #2162).
        """
        if self._sandbox_session is not None:
            return getattr(self._sandbox_session, "backend_name", "worktree") != "worktree"
        return self._sandbox_backend is not None and self._sandbox_manifest_factory is not None

    def _agent_sees_host_paths(self) -> bool:
        """Return False when a new agent will not share the host filesystem view."""
        if self._runtime_bridge is not None:
            return False
        if self._in_process is not None and self._backend == AgentBackend.IN_PROCESS:
            return True
        return self._sandbox is None and self._container_mgr is None and not self._sandbox_session_routing_active()

    def _signal_mounts(self, session_id: str, spawn_cwd: Path) -> tuple[MountSpec, ...]:
        """Return the mount that lets a containerized agent read its signals.

        Signals are written under the run's checkout, while the container
        mounts the agent's own directory at ``/workspace`` and reads them
        relative to it. Only this session's directory is mounted, read-only,
        so the agent can neither see other sessions' signals nor plant a link
        where the orchestrator writes.

        Args:
            session_id: Agent session identifier.
            spawn_cwd: Host directory mounted at ``/workspace``.

        Returns:
            One read-only mount, or nothing when the run's checkout itself is
            the workspace or the directory cannot be prepared.
        """
        if spawn_cwd.resolve() == self._workdir.resolve():
            return ()
        relative = PurePosixPath(".sdd", "runtime", "signals")
        try:
            source = contained_path(self._workdir / relative, session_id, label="session id")
            source.mkdir(parents=True, exist_ok=True)
            # Create the mount point too: a runtime running as root would
            # otherwise leave root-owned directories in the workspace. The
            # containment check keeps a link in the workspace from moving it.
            contained_path(spawn_cwd, *relative.parts, session_id, label="signal mount point").mkdir(
                parents=True, exist_ok=True
            )
        except (PathContainmentError, OSError) as exc:
            logger.warning("Agent %s will not receive signals in its container: %s", session_id, exc)
            return ()
        target = PurePosixPath("/workspace") / relative / session_id
        return (MountSpec(host_path=str(source), container_path=str(target), read_only=True),)

    def cleanup_worktree(self, session_id: str) -> None:
        """Remove the worktree and branch for a dead agent session.

        Artifact-mode sessions (issue #2996) have no worktree; their plain
        workspace directory is removed instead, through the same entry point
        so every caller that cleans a dead session covers both modes.
        """
        if session_id in self._artifact_workdirs:
            cleanup_artifact_workspace(session_id, artifact_workdirs=self._artifact_workdirs)
            return
        _cleanup_worktree(
            session_id,
            worktree_roots=self._worktree_roots,
            worktree_paths=self._worktree_paths,
            worktree_managers=self._worktree_managers,
            worktree_mgr=self._worktree_mgr,
            workdir=self._workdir,
        )

    def prune_orphan_worktrees(self, active_session_ids: set[str]) -> int:
        """Remove orphan worktree directories that don't correspond to active sessions."""
        return _prune_orphan_worktrees(
            active_session_ids,
            worktree_managers=self._worktree_managers,
            worktree_paths=self._worktree_paths,
            worktree_roots=self._worktree_roots,
            artifact_workdirs=self._artifact_workdirs,
        )

    def _release_warm_pool_slot(self, session_id: str) -> None:
        """Release a claimed warm pool slot for *session_id*, if any."""
        release_warm_pool_slot(
            session_id,
            warm_pool_entries=self._warm_pool_entries,
            warm_pool=self._warm_pool,
        )

    def _finalize_failed_spawn_call(self, record: Any, session: Any, exc: Exception) -> None:
        """Close the model-call record of a spawn that started nothing."""
        from bernstein.core.cost.model_call_ledger import finalize_session_model_call_on_cleanup

        if record is not None and isinstance(getattr(self, "_workdir", None), Path):
            finalize_session_model_call_on_cleanup(
                self._workdir / ".sdd",
                session,
                error=f"{type(exc).__name__}: {exc}",
            )

    # -- Merge and reap (delegated to spawner_merge) ---------------------------

    def set_merge_queue(self, merge_queue: Any) -> None:
        """Wire in the orchestrator's :class:`MergeQueue` for FIFO merges.

        Called after construction because the orchestrator owns the queue
        and constructs the spawner before itself.  When set, all agent
        merges enqueue through this queue instead of using the ad-hoc
        per-repo lock dict -- fixing.
        """
        self._merge_queue = merge_queue

    def set_file_ownership_provider(self, provider: Callable[[], dict[str, str]]) -> None:
        """Provide the lock-manager ownership snapshot used in spawn prompts."""
        self._file_ownership_provider = provider

    def set_quality_gate_config(self, config: Any) -> None:
        """Wire in the orchestrator's :class:`QualityGatesConfig` (#4393)."""
        self._quality_gate_config = config

    def set_tier_adapters(self, mapping: dict[str, str]) -> None:
        """Map DispatchTier values to adapter (cli) names for tier-aware routing (#6554)."""
        self._tier_adapters = dict(mapping)

    def set_max_agent_runtime_s(self, max_agent_runtime_s: int) -> None:
        """Wire in the orchestrator's upward-only runtime floor."""
        self._max_agent_runtime_s = int(max_agent_runtime_s)

    def set_runtime_budget_enforced(self) -> None:
        """Say that the driver of this spawner reaps agents past their budget.

        Only then may a sandboxed agent command be given a longer exec limit
        than its sandbox manifest's default.
        """
        self._runtime_budget_enforced = True

    def set_run_id(self, run_id: str) -> None:
        """Wire in the orchestrator's run id.

        The merge path records a lineage row per landed path and keys those
        rows by run, so without this the rows have no spine to join.
        """
        self._run_id = run_id

    def set_run_root_identity_id(self, identity_id: str) -> None:
        """Wire in the run-root identity every top-level agent is minted under.

        The orchestrator mints one parentless identity per run and passes its id
        here (#5047).  It becomes the issuer of each top-level agent's delegation
        hop, which is what makes the first hop gradable: without it a top-level
        agent has no parent, no hop is recorded, and a single-level run verifies
        as "no receipts".  Empty when the run minted no root, in which case the
        pre-#5047 behaviour stands and nothing is recorded.
        """
        self._run_root_identity_id = identity_id

    def _merge_and_cleanup_worktree(
        self,
        session: AgentSession,
        skip_merge: bool,
        defer_cleanup: bool = False,
    ) -> MergeResult | None:
        """Merge worktree branch back and optionally clean up."""
        return merge_and_cleanup_worktree(
            session,
            skip_merge,
            defer_cleanup=defer_cleanup,
            worktree_paths=self._worktree_paths,
            worktree_roots=self._worktree_roots,
            worktree_managers=self._worktree_managers,
            merge_locks=self._merge_locks,
            warm_pool_entries=self._warm_pool_entries,
            warm_pool=self._warm_pool,
            workdir=self._workdir,
            merge_worktree_branch_fn=self._merge_worktree_branch,
            merge_queue=self._merge_queue,
            quality_gate_config=self._quality_gate_config,
            run_id=getattr(self, "_run_id", ""),
        )

    def _touch_prespawn_heartbeat(self, session_id: str) -> None:
        """Write the spawn-time heartbeat file before the agent process starts.

        Touched BEFORE spawn so the watchdog sees the agent as alive from the
        moment it starts - otherwise there is a race window where the process
        is running but no heartbeat file exists yet.

        The file carries ``phase="starting"`` explicitly. ``HeartbeatMonitor``
        reads the ``phase`` field alone (issue #3202), and an adapter with
        ``consumes_heartbeat_dir=False`` never overwrites this file, so this
        writer is the only source of the ``starting`` phase for that whole
        population. Without the field the Tier-1 watchdog's starting-phase
        grace window (issue #3012) would not apply to them and a slow first
        turn would be flagged critical at the general stale threshold.

        ``status`` is kept alongside it: it describes the heartbeat file's own
        lifecycle, which is a different fact from the agent's work stage.
        """
        with suppress(OSError):
            hb_dir = self._workdir / ".sdd" / "runtime" / "heartbeats"
            hb_dir.mkdir(parents=True, exist_ok=True)
            hb_file = hb_dir / f"{session_id}.json"
            hb_file.write_text(json.dumps({"timestamp": time.time(), "status": "starting", "phase": "starting"}))

    def _pending_pushes_path(self) -> Path:
        """Return the path to the pending-pushes JSONL file."""
        from bernstein.core.agents.spawner_merge import pending_pushes_path

        return pending_pushes_path(self._workdir)

    def _record_pending_push(self, session_id: str, branch: str, repo_root: Path) -> None:
        """Append a failed push to the retry queue on disk."""
        from bernstein.core.agents.spawner_merge import record_pending_push

        record_pending_push(self._workdir, session_id, branch, repo_root)

    def _validate_pending_push_entry(self, line: str, safe_base: Path) -> tuple[Path, str, str] | None:
        """Parse and validate a single pending-push entry line."""
        from bernstein.core.agents.spawner_merge import validate_pending_push_entry

        return validate_pending_push_entry(line, safe_base)

    def retry_pending_pushes(self) -> int:
        """Retry any pushes recorded in the pending-pushes file."""
        from bernstein.core.agents.spawner_merge import retry_pending_pushes

        return retry_pending_pushes(self._workdir)

    def _persist_initial_trace(self, session: AgentSession, tasks: list[Task]) -> None:
        """Persist the accepted dispatch and its call ID for replay and cost recovery."""
        import dataclasses

        def task_snapshot(task: Task) -> dict[str, Any]:
            snapshot: dict[str, Any] = {}
            for fld in dataclasses.fields(task):
                value: Any = getattr(task, fld.name)
                if hasattr(value, "value"):
                    value = value.value
                elif isinstance(value, list):
                    value = [item.value if hasattr(item, "value") else item for item in cast("list[Any]", value)]
                snapshot[fld.name] = value
            return snapshot

        trace = new_trace(
            session_id=session.id,
            task_ids=session.task_ids,
            role=session.role,
            model=session.model_config.model,
            effort=session.model_config.effort,
            log_path=session.log_path,
            task_snapshots=[task_snapshot(task) for task in tasks],
        )
        trace.context_receipt = session.context_receipt
        trace.model_call_id = session.model_call_id
        self._traces[session.id] = trace
        try:
            self._trace_store.write(trace)
        except Exception as exc:
            logger.warning("Failed to write initial trace for %s: %s", session.id, exc)

    def _finalize_trace(self, session: AgentSession) -> None:
        """Write the finalized trace for a reaped session."""
        finalize_agent_trace(session, self._traces, self._trace_store)

    def _sweep_manager_write_boundary(self, session: AgentSession) -> Path | None:
        """Quarantine stray operator-tree writes a reaped planning agent made.

        Second write-boundary layer for issue #2793. A per-session worktree
        confines only the planning agent's relative writes; an ungated CLI
        adapter can still write an absolute or ``..`` path into the operator
        checkout despite running in a worktree. Once the agent is reaped,
        diff the operator checkout's untracked set against the spawn-time
        baseline and move anything new into a quarantine directory, so a stray
        write cannot block a later merge-back. Adapter-agnostic and best-effort:
        it acts on whatever landed in the tree and never raises into reap.

        Returns the quarantine directory when anything was moved, else None.
        """
        baseline = self._manager_write_baselines.pop(session.id, None)
        if baseline is None or session.role not in _WRITE_BOUNDARY_ROLES:
            return None
        stray = manager_stray_writes(self._workdir, baseline)
        return quarantine_manager_stray_writes(self._workdir, session.id, stray)

    def collect_adapter_outcome(
        self, session: AgentSession, *, outcome: _CompletionMarkerOutcome | None = None
    ) -> None:
        """Consume this dispatch's post-exit evidence before recording a terminal call."""
        execution = self._session_executions.get(session.id)
        if execution is None or execution.session is not session or execution.outcome_collected:
            return
        # The in-process wrapper initially returns a synthetic PID. Its captured
        # handle publishes the actual adapter result and survives registry cleanup.
        handle = execution.thread_result
        result = execution.spawn_result
        if execution.in_process:
            result = handle.spawn_result if handle is not None else None
        incomplete = ""
        if result is not None:
            if _post_exit_incomplete(result):
                incomplete = "adapter post-exit callback incomplete"
            if result.abort_reason is not None:
                if session.abort_reason is None:
                    session.abort_reason = result.abort_reason
                    session.abort_detail = result.abort_detail
                elif session.abort_reason == result.abort_reason and not session.abort_detail:
                    session.abort_detail = result.abort_detail
            if not session.finish_reason and result.finish_reason:
                session.finish_reason = result.finish_reason
        # wait() can time out before spawn returns or while the invocation is
        # still running. A success marker alone cannot settle either case.
        if execution.in_process and (handle is None or result is None or handle.thread.is_alive()):
            incomplete = "in-process adapter outcome unavailable"
        if incomplete and session.abort_reason is None:
            provider_error = outcome[1] if isinstance(outcome, tuple) else ""
            if provider_error:
                session.abort_reason, session.abort_detail = AbortReason.PROVIDER_ERROR, provider_error
            elif execution.in_process and session.exit_code not in (None, 0):
                # The adapter may have exited before it returned a result.
                from bernstein.core.agents.agent_lifecycle import classify_agent_abort_reason

                session.abort_reason, session.abort_detail = classify_agent_abort_reason(session)
            else:
                session.abort_reason, session.abort_detail = AbortReason.UNKNOWN, incomplete
            logger.warning("%s for session %s", incomplete, session.id)
        if handle is not None and result is not None:
            handle.spawn_result = None
        execution.spawn_result = None
        execution.thread_result = None
        execution.outcome_collected = True

    def _model_call_exit_before_cleanup(self, session: AgentSession) -> tuple[int | None, bool]:
        """Observe the owned process before the reaper can change its exit status."""
        prior = session.exit_code
        proc = self._procs.get(session.id)
        if proc is None or prior not in (None, 0):
            return prior, False
        try:
            observed = proc.poll()
        except (OSError, subprocess.SubprocessError):
            logger.debug("Cannot observe execution before reaping %s", session.id, exc_info=True)
            return prior, False
        return (observed if isinstance(observed, int) else prior), observed is None

    def completion_marker_outcome(self, session: AgentSession, marker: Path) -> _CompletionMarkerOutcome | None:
        """Read bounded provider evidence before cleanup, retaining inconclusive files."""
        if not session.model_call_id or not marker.is_file():
            return None
        exit_code, _ = self._model_call_exit_before_cleanup(session)
        try:
            with marker.open("rb") as stream:
                raw = stream.read(_MAX_COMPLETION_MARKER_BYTES + 1)
            if raw.strip() == b"hook:Stop":
                return None
            if len(raw) > _MAX_COMPLETION_MARKER_BYTES:
                return _UnreadCompletionMarker(exit_code)
            payload = json.loads(raw)
        except (OSError, UnicodeError, ValueError, RecursionError):
            return _UnreadCompletionMarker(exit_code)
        if not isinstance(payload, dict):
            return _UnreadCompletionMarker(exit_code)
        subtype, output = payload.get("subtype"), payload.get("result")
        if not isinstance(subtype, str) or not isinstance(output, str):
            return _UnreadCompletionMarker(exit_code)
        if subtype != "success" and subtype != "error" and not subtype.startswith("error_"):
            return _UnreadCompletionMarker(exit_code)
        is_error = payload.get("is_error", False)
        api_status = payload.get("api_error_status")
        terminal_reason = payload.get("terminal_reason")
        valid_api_error = type(api_status) is int and 400 <= api_status <= 599
        invalid_status = (
            type(is_error) is not bool
            or (api_status is not None and not valid_api_error)
            or (terminal_reason is not None and (not isinstance(terminal_reason, str) or len(terminal_reason) > 64))
        )
        cleanup_requested = (
            session.abort_reason == AbortReason.SHUTDOWN_SIGNAL and session.finish_reason == "kill_requested"
        )
        if abort_error := _adapter_abort_error(session):
            return output, abort_error
        if cleanup_requested and exit_code in (-signal.SIGTERM, 128 + signal.SIGTERM):
            exit_code = None
        error = "" if subtype == "success" else subtype
        if not error:
            if terminal_reason in ("aborted_streaming", "aborted_tools"):
                error = f"claude_{terminal_reason}"
            elif valid_api_error:
                error = "claude_api_error"
            elif invalid_status:
                return _UnreadCompletionMarker(exit_code)
            elif is_error:
                error = "claude_result_error"
        if valid_api_error:
            error += f" (api_error_status={api_status})"
        if exit_code not in (None, 0):
            error = f"{error} (exit_code={exit_code})" if error else f"exit_code={exit_code}"
        return output, error

    def _finalize_cleanup_call(
        self,
        session: AgentSession,
        *,
        outcome: _CompletionMarkerOutcome | None = None,
        error: str = "",
        execution_succeeded: bool = False,
    ) -> bool:
        """Finish cleanup and report whether an explicit provider result is durable."""
        from bernstein.core.cost.model_call_ledger import ModelCallLedger, finalize_session_model_call_on_cleanup

        # The marker can predate both process exit and the adapter callback.
        abort_error = _adapter_abort_error(session)
        if isinstance(outcome, _UnreadCompletionMarker):
            # A clean process exit cannot confirm an inconclusive provider result.
            if abort_error or outcome.observed_exit not in (None, 0):
                finalize_session_model_call_on_cleanup(
                    self._workdir / ".sdd", session, error=abort_error or f"exit_code={outcome.observed_exit}"
                )
            logger.warning(
                "Retaining unread completion marker for model call %s on %s", session.model_call_id, session.id
            )
            return False
        if outcome is None:
            finalize_session_model_call_on_cleanup(
                self._workdir / ".sdd", session, error=error, execution_succeeded=execution_succeeded
            )
            return False
        output, provider_error = outcome
        try:
            stored = ModelCallLedger(self._workdir / ".sdd").finalize_call(
                session.model_call_id, output_text=output, error=abort_error or provider_error
            )
            return stored is not None and stored.status in ("succeeded", "failed")
        except Exception:
            logger.exception(
                "Could not finalize provider result for model call %s on session %s; retry by ID",
                session.model_call_id,
                session.id,
            )
            return False

    def reap_completed_agent(
        self,
        session: AgentSession,
        skip_merge: bool = False,
        defer_cleanup: bool = False,
    ) -> MergeResult | None:
        """Terminate and wait on the subprocess for a completed agent."""
        # Before anything reads the branch: a sandbox's commits arrive on it here.
        sandbox_left = self.settle_sandbox_work(session)
        self._stop_completed_sandbox_exec(session.id)
        # Recycled and dead agents are merged from here without an approval step.
        refused = not skip_merge and self.review_protected_change(session) is False
        retain_output = isinstance(session.model_call_id, str) and bool(session.model_call_id)
        prior_exit, was_live = self._model_call_exit_before_cleanup(session) if retain_output else (None, False)
        marker = self._workdir / ".sdd" / "runtime" / "completed" / session.id if retain_output else None
        marker_present = marker is not None and marker.is_file()
        outcome = self.completion_marker_outcome(session, marker) if marker is not None and marker_present else None
        result = _reap_completed_agent(
            session,
            skip_merge=skip_merge or refused or bool(sandbox_left),
            defer_cleanup=defer_cleanup or retain_output,
            runtime_bridge=self._runtime_bridge,
            run_bridge_call_fn=self._run_bridge_call,
            container_mgr=self._container_mgr,
            sandbox_managers=self._sandbox_managers,
            in_process=self._in_process,
            backend=self._backend,
            procs=self._procs,
            worktree_paths=self._worktree_paths,
            worktree_roots=self._worktree_roots,
            worktree_managers=self._worktree_managers,
            merge_locks=self._merge_locks,
            warm_pool_entries=self._warm_pool_entries,
            warm_pool=self._warm_pool,
            workdir=self._workdir,
            merge_worktree_branch_fn=self._merge_worktree_branch,
            traces=self._traces,
            trace_store=self._trace_store,
            merge_queue=self._merge_queue,
            quality_gate_config=self._quality_gate_config,
        )
        self.revoke_agent_token(session.id)
        try:
            self.collect_adapter_outcome(session, outcome=outcome)
            if retain_output:
                termination_codes = (-signal.SIGTERM, 128 + signal.SIGTERM)
                if prior_exit not in (None, 0) or (
                    prior_exit == 0 and (session.exit_code is None or session.exit_code in termination_codes)
                ):
                    session.exit_code = prior_exit
                # A live process reaped after completed work may exit on our
                # own SIGTERM. An untyped stop marker alone proves no result.
                cleanup_signal = was_live and session.exit_code in termination_codes
                confirmed_cleanup = cleanup_signal and not marker_present and session.status != "dead"
                if (
                    isinstance(outcome, _UnreadCompletionMarker)
                    and not cleanup_signal
                    and session.exit_code is not None
                ):
                    outcome = _UnreadCompletionMarker(session.exit_code)
                if isinstance(outcome, tuple) and session.exit_code not in (None, 0) and not cleanup_signal:
                    output, error = outcome
                    outcome = (output, error or f"exit_code={session.exit_code}")
                if outcome is not None or session.abort_reason:
                    self._finalize_cleanup_call(session, outcome=outcome)
                elif session.exit_code is None or (cleanup_signal and marker_present):
                    logger.warning("Model call %s has no observed terminal outcome after reap", session.model_call_id)
                else:
                    self._finalize_cleanup_call(session, execution_succeeded=confirmed_cleanup)
        finally:
            if not defer_cleanup:
                # Capture output before cleanup removes the source log. Workspace
                # ownership must still be released when storage is unavailable.
                if retain_output:
                    self._merge_and_cleanup_worktree(session, skip_merge=True)
                cleanup_artifact_workspace(session.id, artifact_workdirs=self._artifact_workdirs)
            with suppress(Exception):
                self._sweep_manager_write_boundary(session)
        if refused:
            # A failed merge, so that nobody takes the task for a landed one.
            return MergeResult(
                success=False, conflicting_files=[], error="a change to protected files was not approved"
            )
        if sandbox_left and not skip_merge:
            return MergeResult(success=False, conflicting_files=[], error=sandbox_left)
        if result is not None and not result.success:
            self._note_sandbox_merge_failure(session.id, result)
        return result

    def set_protected_change_reviewer(self, ask: Callable[[ProtectedChange], bool]) -> None:
        """Install the function that puts a change to protected files to a person."""
        self._protected_changes.set_reviewer(ask)

    def review_protected_change(self, session: AgentSession, *, for_push: bool = False) -> bool | None:
        """Ask a person about the agent's change to protected files, if it makes one.

        A merge takes the agent's branch and a pull request publishes the HEAD
        of its worktree, so each is asked about its own commit.

        Args:
            session: The agent session whose work is about to land.
            for_push: The work goes to a pull request, not into a local merge.

        Returns:
            The answer, or None when there is nothing to ask.
        """
        worktree = self._worktree_paths.get(session.id)
        if worktree is None:
            return self._protected_changes.earlier_answer(session.id)
        # A provider batch job records no root. The merge takes the same default.
        root = self._worktree_roots.get(session.id, self._workdir)
        commit = commit_of(worktree, "HEAD") if for_push else commit_of(root, f"agent/{session.id}")
        return self._protected_changes.review(session, root, commit, for_push=for_push)

    def commit_to_push(self, session_id: str) -> str:
        """Return the commit a pull request for this session may publish, or an empty string."""
        return self._protected_changes.commit_to_push(session_id)

    def update_trace_outcome(self, session_id: str, outcome: str) -> None:
        """Update the stored trace outcome for a session."""
        _update_trace_outcome(session_id, outcome, self._traces, self._trace_store)

    def _merge_worktree_branch(self, session_id: str, repo_root: Path | None = None) -> MergeResult:
        """Merge the agent's worktree branch with conflict detection."""
        return merge_worktree_branch(
            session_id,
            self._workdir,
            repo_root=repo_root,
            approved_commit=self._protected_changes.approved_commit(session_id),
        )

    def _enforce_lethal_trifecta(
        self,
        session_id: str,
        role: str,
        catalog_agent: CatalogAgent | None,
    ) -> None:
        """Refuse spawns whose configured tool chain trips the full trifecta.

        Records a capability manifest under
        ``.sdd/runtime/spawn_capabilities/`` and raises :class:`SpawnError`
        when enforcement is on.  Warn / off modes only persist the
        manifest.

        The adapter envelope is recorded for traceability but the
        evaluation only considers the catalog-declared tool list - the
        adapter alone is fine-grained-scoped via the worker tool
        allowlist (T578) at runtime.  Once an operator opts into a
        specific tool combination that unions the trifecta, the spawn is
        refused.

        Aliasing defence: the registry is the source of truth.  If an
        operator registers an alias name with the original tool's caps
        (a structural choice they own), that alias contributes to the
        trifecta calculation just like the canonical name.  If they
        register an alias with empty caps to *strip* protections, the
        registry's default-deny semantics take over the moment the
        original (now unknown) tool name is used elsewhere.

        On refusal we additionally emit a ``capability_matrix_refusal``
        event into the HMAC-chained audit log so that SOC2/Dream-Security
        auditors can replay every blocked spawn attempt without parsing
        log lines.  Audit-emission failures degrade gracefully - a missing
        audit log must never silently mask the refusal raise.
        """
        import json
        from datetime import UTC, datetime

        from bernstein.core.defaults import SECURITY
        from bernstein.core.security.capability_matrix import (
            CapabilityRegistry,
            EnforcementMode,
            LethalTrifectaError,
        )

        try:
            mode = EnforcementMode(SECURITY.lethal_trifecta_enforcement)
        except ValueError:
            mode = EnforcementMode.ENFORCE
        registry = CapabilityRegistry.load_default(workdir=self._workdir, mode=mode)

        adapter_token = f"adapter.{self._adapter.name()}"
        catalog_tools = list(catalog_agent.tools) if catalog_agent is not None else []
        chain: list[str] = [adapter_token, *catalog_tools]

        # Spawn-time enforcement only refuses chains where the trifecta is
        # reached via *declared* tool tags - undeclared catalog tools
        # default to all-three at the registry level (so the audit CLI
        # surfaces them as warnings) but a single undeclared tool should
        # not block a spawn.  Once any operator-declared chain unions all
        # three, we deny.
        declared_only = [t for t in catalog_tools if t in registry.tools]
        decision = registry.evaluate_chain(declared_only)

        # The recorded chain is wider than the evaluated one: the adapter
        # envelope is never fed to the gate (every adapter row carries all
        # three capabilities, so it would deny every spawn) and undeclared
        # catalog tools are dropped for the reason above.  Both omissions
        # are deliberate, but a reader of the manifest must not have to
        # infer them from absence - record each held-out token with why it
        # was held out, and keep the evaluated set byte-equal to the chain
        # the decision actually saw.
        held_out: list[dict[str, str]] = []
        accounted: set[str] = set(declared_only)
        for token in chain:
            if token in accounted:
                continue
            accounted.add(token)
            held_out.append(
                {
                    "tool": token,
                    "reason": (_HELD_OUT_OUTER_ENVELOPE if token == adapter_token else _HELD_OUT_UNDECLARED),
                }
            )

        runtime_dir = self._workdir / ".sdd" / "runtime" / "spawn_capabilities"
        try:
            runtime_dir.mkdir(parents=True, exist_ok=True)
            manifest = {
                "agent_id": session_id,
                "role": role,
                "timestamp": datetime.now(UTC).isoformat(),
                "tools": chain,
                "evaluated": list(declared_only),
                "held_out": held_out,
                "triggered": sorted(c.value for c in decision.triggered),
                "allowed": decision.allowed,
                "reason": decision.reason,
                "mode": decision.mode.value,
                "unknown_tools": list(decision.unknown_tools),
                "offending_tools": list(decision.offending_tools),
            }
            (runtime_dir / f"{session_id}.json").write_text(
                json.dumps(manifest, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Could not persist capability manifest for %s: %s", session_id, exc)

        if not decision.allowed:
            err = LethalTrifectaError(decision)
            logger.error(
                "Refusing spawn %s (role=%s): %s - chain=%s",
                session_id,
                role,
                decision.reason,
                chain,
            )
            self._emit_capability_matrix_refusal_audit_event(
                session_id=session_id,
                role=role,
                chain=chain,
                catalog_tools=catalog_tools,
                decision=decision,
            )
            raise SpawnError(f"lethal trifecta: {decision.reason}") from err

    def _emit_capability_matrix_refusal_audit_event(
        self,
        *,
        session_id: str,
        role: str,
        chain: list[str],
        catalog_tools: list[str],
        decision: Any,
    ) -> None:
        """Append a ``capability_matrix_refusal`` event to the HMAC audit chain.

        Persists the structural decision to ``<workdir>/.sdd/audit/`` so
        auditors can verify that no trifecta-prone agent ever spawned
        without a matching deny event.  Failures (key permission, disk
        full) are caught and logged - they must never mask the underlying
        refusal raise.

        Args:
            session_id: Spawn session identifier (becomes the audit
                ``resource_id``).
            role: Agent role being refused.
            chain: The full evaluated tool chain including the adapter
                envelope.
            catalog_tools: The catalog-declared tool list (subset of
                *chain* used for the trifecta evaluation).
            decision: The :class:`ChainDecision` produced by the
                capability registry.
        """
        try:
            from bernstein.core.security.audit import AuditLog

            audit = AuditLog(audit_dir=self._workdir / ".sdd" / "audit")
            audit.log(
                event_type="capability_matrix_refusal",
                actor="spawner",
                resource_type="agent_session",
                resource_id=session_id,
                details={
                    "role": role,
                    "reason": decision.reason,
                    "chain": chain.copy(),
                    "catalog_tools": catalog_tools.copy(),
                    "triggered": sorted(c.value for c in decision.triggered),
                    "offending_tools": list(decision.offending_tools),
                    "unknown_tools": list(decision.unknown_tools),
                    "mode": decision.mode.value,
                },
            )
        except Exception as exc:  # audit must never mask deny - log and move on
            logger.warning(
                "Could not emit capability_matrix_refusal audit event for %s: %s",
                session_id,
                exc,
            )

    def _enforce_model_registry_gate(
        self,
        *,
        session_id: str,
        tasks: list[Task],
        model_config: ModelConfig,
        provider_name: str | None,
        adapter: Any,
        routing_path: str,
    ) -> None:
        """Refuse a final model choice that has no live registry admission.

        Every spawn route (router, role policy, operator pin, failover and
        crash resume) converges on a resolved ``model_config`` just before a
        process starts; this is the one place the model-registry policy
        (``BERNSTEIN_MODEL_REGISTRY_ENFORCEMENT``) is consulted for them. With
        the flag off this is a no-op. With it on, an unadmitted model raises
        :class:`SpawnError` after the refusal has been appended to the audit
        chain, so no agent is started.

        The registry provider is the adapter's declared model vendor, else the
        routed provider name, else the adapter name. The task class is the
        batch's role.

        Args:
            session_id: Spawn session identifier (for the error message).
            tasks: The task batch being spawned.
            model_config: The resolved model for this attempt.
            provider_name: Router-selected provider, if any.
            adapter: The adapter that would run the model.
            routing_path: Which spawn route is asking, recorded on a refusal.

        Raises:
            SpawnError: If enforcement is on and the model is not admitted.
        """
        from bernstein.core.routing.route_decision import (
            ModelNotAdmittedError,
            enforce_model_registry_for_dispatch,
        )

        vendor = getattr(adapter, "model_vendor", "")
        provider = (vendor if isinstance(vendor, str) else "") or provider_name or str(adapter.name())
        try:
            enforce_model_registry_for_dispatch(
                workdir=self._workdir,
                provider=provider,
                model=model_config.model,
                task_class=tasks[0].role,
                routing_path=routing_path,
                run_id=getattr(self, "_run_id", "") or "",
                task_id=tasks[0].id,
            )
        except ModelNotAdmittedError as exc:
            logger.error("Refusing spawn %s (role=%s): %s", session_id, tasks[0].role, exc)
            raise SpawnError(f"model registry refused: {exc}") from exc

    def _enforce_admission_policy(
        self,
        *,
        session_id: str,
        subject: AdmissionSubject,
    ) -> None:
        """Refuse spawns the operator's admission policy does not admit.

        ``bernstein.yaml`` selects an adapter, a model and an endpoint;
        the optional ``admission:`` block declares which of those a
        repository may use at all.  The policy is fail closed - a
        subject matching no allow rule is refused - so widening it is an
        edit to the config rather than an omission in it.

        The decision is persisted under ``.sdd/runtime/spawn_admission/``
        for *both* outcomes: an admitted spawn records the rule id that
        admitted it, so a replay of the same config and the same spawn
        identity reproduces the same decision.  A refusal additionally
        emits an ``admission_refusal`` event into the HMAC-chained audit
        log, mirroring the capability-matrix refusal path above so an
        auditor reads both classes of blocked spawn from one chain.

        A malformed policy raises rather than admitting: a broken
        declaration must never read as an absent one.

        Args:
            session_id: Spawn session identifier (the record's file name
                and the audit ``resource_id``).
            subject: The spawn's executor identity.

        Raises:
            SpawnError: When the policy refuses the subject, or when the
                declared policy cannot be parsed.
        """
        try:
            policy = AdmissionPolicy.load(self._workdir)
        except AdmissionPolicyError as exc:
            logger.error("Refusing spawn %s: invalid admission policy: %s", session_id, exc)
            raise SpawnError(f"admission policy is invalid: {exc}") from exc
        if policy is None:
            self._enforce_external_admission(session_id=session_id, subject=subject)
            return

        decision = policy.evaluate(subject)
        record = decision.as_record()
        record["session_id"] = session_id
        runtime_dir = self._workdir / ".sdd" / "runtime" / "spawn_admission"
        try:
            runtime_dir.mkdir(parents=True, exist_ok=True)
            (runtime_dir / f"{session_id}.json").write_text(
                json.dumps(record, indent=2, sort_keys=True),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Could not persist admission record for %s: %s", session_id, exc)

        if decision.allowed:
            self._enforce_external_admission(session_id=session_id, subject=subject)
            return

        logger.error(
            "Refusing spawn %s (role=%s): %s - subject=%s",
            session_id,
            subject.role,
            decision.reason,
            subject.as_dict(),
        )
        self._emit_admission_refusal_audit_event(session_id=session_id, decision=decision)
        raise SpawnError(f"admission refused: {decision.reason}")

    def _enforce_external_admission(self, *, session_id: str, subject: AdmissionSubject) -> None:
        """Apply the injected registry as an additional, audited spawn boundary.

        Every hook is evaluated and recorded in the install's existing chain.
        Unlike general-purpose ``first_decisive``, admission requires at least
        one explicit allow and rejects any denial, unavailable engine or allow
        obligation. Registry fail-open and default-verdict settings therefore
        cannot weaken this boundary. Native admission denials never reach it.
        """
        registry = self._policy_hook_registry
        if registry is None:
            return

        from bernstein.core.security.audit_chain import AuditChainStore

        try:
            chain = AuditChainStore(self._workdir / ".sdd" / "audit")
            responses = registry.with_audit_chain(chain).evaluate(
                HookRequest(
                    action="spawn",
                    resource=f"agent_session:{session_id}",
                    agent_id=session_id,
                    role=subject.role,
                    metadata=subject.as_dict(),
                )
            )
        except Exception as exc:
            raise SpawnError("external admission could not evaluate or record the policy") from exc

        if any(response.verdict not in (HookVerdict.ALLOW, HookVerdict.ABSTAIN) for response in responses):
            raise SpawnError("external admission refused: policy denied or unavailable")
        if any(response.obligations for response in responses if response.verdict == HookVerdict.ALLOW):
            raise SpawnError("external admission refused: unsupported policy obligation")
        if not any(response.verdict == HookVerdict.ALLOW for response in responses):
            raise SpawnError("external admission refused: no explicit policy allow")

    def _admission_sandbox_tier(self, isolation_mode: IsolationMode) -> str:
        """Return the sandbox tier this spawn runs under, for admission.

        Resolution order mirrors what actually confines the agent, most
        specific first, so an operator's ``sandboxes:`` rule names the
        boundary rather than a proxy for it:

        1. the bound sandbox backend's name (``docker``, ``e2b``, ...);
        2. the configured container runtime, when a ``sandbox:`` block is
           active but no backend object was handed to this spawner;
        3. otherwise the resolved isolation mode (``container`` /
           ``worktree`` / ``none``).

        ``bernstein admission check`` derives the same value from the
        config alone, so the printed decision table matches the gate.

        Args:
            isolation_mode: Isolation resolved for this spawn.

        Returns:
            The tier string the policy matches against.
        """
        if self._sandbox_backend is not None:
            return self._sandbox_backend.name
        if self._sandbox is not None:
            return str(self._sandbox.runtime)
        return isolation_mode.value

    def _emit_admission_refusal_audit_event(
        self,
        *,
        session_id: str,
        decision: AdmissionDecision,
    ) -> None:
        """Append an ``admission_refusal`` event to the HMAC audit chain.

        Failures (key permission, disk full) are caught and logged - a
        missing audit log must never mask the refusal raise.

        Args:
            session_id: Spawn session identifier (audit ``resource_id``).
            decision: The refusing :class:`AdmissionDecision`.
        """
        try:
            from bernstein.core.security.audit import AuditLog

            audit = AuditLog(audit_dir=self._workdir / ".sdd" / "audit")
            audit.log(
                event_type="admission_refusal",
                actor="spawner",
                resource_type="agent_session",
                resource_id=session_id,
                details={
                    "rule_id": decision.rule_id,
                    "effect": decision.effect,
                    "reason": decision.reason,
                    "mode": decision.mode.value,
                    "subject": decision.subject.as_dict(),
                },
            )
        except Exception as exc:  # audit must never mask deny - log and move on
            logger.warning(
                "Could not emit admission_refusal audit event for %s: %s",
                session_id,
                exc,
            )

    @staticmethod
    def _is_fresh_restart_retry(task: Task) -> bool:
        """Return True when this spawn must run as a fresh-context retry.

        Issue #1109: a task opts into fresh-context retries by setting
        ``agent_restart_between_retries=True``.  The flag only takes effect
        on retry attempts (``retry_count > 0``); the very first attempt is
        always a fresh spawn anyway.

        Args:
            task: The task being spawned.

        Returns:
            True when the spawn must drop accumulated state and be audited.
        """
        return bool(task.agent_restart_between_retries) and task.retry_count > 0

    def _strip_failure_context_for_fresh_retry(self, task: Task) -> tuple[str, list[str]]:
        """Return ``(description, meta_messages)`` with failure-context replay removed.

        ``maybe_retry_task`` and ``retry_or_fail_task`` annotate retry tasks
        with the prior failure summary so the next agent learns from it.
        For fresh-context retries that replay is exactly what we want to
        suppress: the agent must start as if this were attempt #1.

        Args:
            task: The task whose carry-over context is being stripped.

        Returns:
            Tuple of the cleaned description and a list of meta-messages
            with any ``Retry N: Previous attempt failed*`` entries removed.
        """
        # Drop the "## Previous attempt failed" section appended by the
        # retry helpers.  Everything before that header is the canonical
        # description; everything after is failure replay.
        description = task.description
        marker = "\n\n## Previous attempt failed\n"
        idx = description.find(marker)
        if idx != -1:
            description = description[:idx]

        # Drop replay messages but keep operator-supplied nudges intact.
        cleaned_messages = [
            msg for msg in task.meta_messages if not msg.startswith("Retry ") or "Previous attempt failed" not in msg
        ]
        return description, cleaned_messages

    def _emit_fresh_restart_on_retry_audit(
        self,
        *,
        task_id: str,
        retry_n: int,
        reason: str,
    ) -> None:
        """Append an ``agent_fresh_restart_on_retry`` event to the audit chain.

        Issue #1109 - every fresh-context retry must leave a trace so
        operators can correlate the restart with the prior failure.  Audit
        failures (key permission, disk full) must never mask the spawn:
        they are logged and swallowed.

        Args:
            task_id: ID of the task being retried (audit ``resource_id``).
            retry_n: Retry attempt number (1, 2, ...).
            reason: Free-form reason string from the prior failure.
        """
        try:
            from bernstein.core.security.audit import (
                AGENT_FRESH_RESTART_ON_RETRY,
                AuditLog,
            )

            audit = AuditLog(audit_dir=self._workdir / ".sdd" / "audit")
            audit.log(
                event_type=AGENT_FRESH_RESTART_ON_RETRY,
                actor="spawner",
                resource_type="task",
                resource_id=task_id,
                details={
                    "task_id": task_id,
                    "retry_n": retry_n,
                    "reason": reason,
                },
            )
        except Exception as exc:  # audit must never block the spawn
            logger.warning(
                "Could not emit agent_fresh_restart_on_retry audit event for task %s: %s",
                task_id,
                exc,
            )

    def _emit_response_profile_audit(
        self,
        *,
        task_ids: list[str],
        style: str,
        source: str,
        profile_content_sha256: str,
    ) -> None:
        """Append a ``task_response_profile`` event to the audit chain.

        Every spawn declares a response-style profile; recording the profile
        name and the rendered-addendum hash per task keeps the audit trail
        aligned with the cost ledger entry written at completion. Audit
        failures (key permission, disk full) never mask the spawn: they are
        logged and swallowed.

        Args:
            task_ids: IDs of the tasks in this spawn batch.
            style: Resolved response style (``verbose``/``balanced``/``terse``).
            source: Which input supplied the style (resolution provenance).
            profile_content_sha256: SHA-256 of the rendered style addendum.
        """
        try:
            from bernstein.core.security.audit import (
                TASK_RESPONSE_PROFILE,
                AuditLog,
            )

            audit = AuditLog(audit_dir=self._workdir / ".sdd" / "audit")
            for task_id in task_ids:
                audit.log(
                    event_type=TASK_RESPONSE_PROFILE,
                    actor="spawner",
                    resource_type="task",
                    resource_id=task_id,
                    details={
                        "task_id": task_id,
                        "response_profile": style,
                        "style_source": source,
                        "profile_content_sha256": profile_content_sha256,
                    },
                )
        except Exception as exc:  # audit must never block the spawn
            logger.warning(
                "Could not emit task_response_profile audit event for tasks %s: %s",
                task_ids,
                exc,
            )

    def _maybe_record_profile_transition(
        self,
        *,
        task_id: str,
        session_id: str,
        prev_profile: str,
        prev_sha: str,
        new_profile: str,
        new_sha: str,
    ) -> None:
        """Record a ``profile_transition`` event when a re-spawn changes profile.

        A task re-spawned under a different response-style profile (for
        example after a role-policy edit between attempts) accumulates
        ledger entries under two profiles. Per-profile cost attribution
        must exclude such tasks rather than split their tokens, so the
        change is recorded to ``.sdd/cost/profile_transitions.jsonl``
        before the new profile overwrites the stamp on task metadata.
        First spawns (no previous stamp) and same-profile re-spawns
        record nothing. Failures are logged and swallowed - attribution
        metadata must never block the spawn.

        Args:
            task_id: The task being re-spawned.
            session_id: The new session's id (recorded as the agent).
            prev_profile: Profile previously stamped on task metadata
                (empty on first spawn).
            prev_sha: Previously stamped addendum hash.
            new_profile: Profile resolved for this spawn.
            new_sha: Rendered-addendum hash for this spawn.
        """
        if not prev_profile or prev_profile == new_profile:
            return
        try:
            from bernstein.core.cost.profile_attribution import (
                default_transitions_path,
                record_profile_transition,
            )

            record_profile_transition(
                default_transitions_path(self._workdir / ".sdd"),
                task_id=task_id,
                agent_id=session_id,
                from_profile=prev_profile,
                to_profile=new_profile,
                from_sha256=prev_sha,
                to_sha256=new_sha,
            )
            logger.info(
                "Profile transition recorded for task %s: %s -> %s",
                task_id,
                prev_profile,
                new_profile,
            )
        except Exception as exc:  # attribution must never block the spawn
            logger.warning(
                "Could not record profile_transition for task %s: %s",
                task_id,
                exc,
            )

    def _reap_openclaw(self, session: AgentSession) -> None:
        """Sync logs from the remote bridge for an OpenClaw session."""
        reap_openclaw(session, self._runtime_bridge, self._run_bridge_call)

    def _reap_container(self, session: AgentSession) -> None:
        """Destroy the container for a containerized agent session."""
        reap_container(session, self._container_mgr, self._sandbox_managers)

    def _reap_in_process(self, session: AgentSession) -> bool:
        """Wait on and clean up an in-process agent. Returns True if reaped."""
        return reap_in_process(session, self._in_process, self._backend)

    def _reap_subprocess(self, session: AgentSession) -> None:
        """Terminate and wait on the OS subprocess."""
        reap_subprocess(session, self._procs)

    def _infer_adapter_name_for_provider(self, provider_name: str | None, model: str) -> str:
        """Resolve adapter name from provider/model identifiers via the adapter registry.

        Delegates to :func:`bernstein.adapters.registry.adapter_name_for_provider`,
        which looks the pair up against the ``provider_name -> adapter_name``
        table built from every adapter's ``provides`` declaration. This
        replaces the old hand-ordered substring `if`/`elif` chain (Root
        Cause A of the provider/adapter routing bug ladder): there is no
        longer any hardcoded branch order to get wrong, and
        :func:`bernstein.adapters.registry._register_provider_alias` raises
        loudly at table-build time if two adapters ever claim the same
        alias, instead of silently misrouting at spawn time.

        Unrecognized provider/model combinations still fall back to
        ``self._adapter.name()`` -- the currently-active adapter -- exactly
        as before, so Claude-only / unrecognized-provider operators are
        unaffected.

        When the run-level adapter is an explicit operator pin
        (``adapter_pinned=True``: the ``--adapter`` flag, the
        ``BERNSTEIN_ADAPTER`` env var, or a non-``auto`` seed ``cli`` value),
        the model string is never consulted (#2751). Without this guard, an
        aggregator route id such as ``openai/gpt-oss-20b:free`` substring-
        matches the ``openai`` alias and hijacks a qwen-pinned spawn to the
        codex adapter. A per-spawn provider selection (task ``cli:`` or
        ``role_model_policy.<role>.provider``) is a more specific explicit
        choice and still wins over the pin, but it is resolved against the
        provider text alone; if it resolves to nothing, the pinned adapter
        is used. Model-name inference applies only when nothing is pinned
        anywhere.
        """
        adapter_pinned = bool(getattr(self, "_adapter_pinned", False))
        logger.debug(
            "_infer_adapter_name_for_provider: provider_name=%r model=%r current_adapter=%r adapter_pinned=%r",
            provider_name,
            model,
            self._adapter.name(),
            adapter_pinned,
        )
        if adapter_pinned:
            resolved = adapter_name_for_provider(provider_name, "") if provider_name else None
            if resolved is not None:
                logger.info(
                    "_infer_adapter_name_for_provider: per-spawn provider_name=%r -> adapter=%r "
                    "(overrides run-level pin %r)",
                    provider_name,
                    resolved,
                    self._adapter.name(),
                )
                return resolved
            pinned = self._adapter.name()
            logger.info(
                "_infer_adapter_name_for_provider: run-level adapter pin %r wins; "
                "model-name inference skipped for provider_name=%r model=%r",
                pinned,
                provider_name,
                model,
            )
            return pinned
        resolved = adapter_name_for_provider(provider_name, model)
        if resolved is not None:
            logger.info(
                "_infer_adapter_name_for_provider: resolved provider_name=%r model=%r -> adapter=%r",
                provider_name,
                model,
                resolved,
            )
            return resolved
        # ``self._adapter_registry_name``, not ``registry_name_for(self._adapter)``:
        # under ``enable_caching`` the run-level adapter is wrapped in a
        # ``CachingAdapter``, which is not itself registered, so re-resolving
        # here reports a registered adapter as unregistered and falls back to
        # the display name -- the exact defect this path fixes (#5348).
        fallback = getattr(self, "_adapter_registry_name", None)
        if fallback is None:
            logger.warning(
                "_infer_adapter_name_for_provider: no registry match for provider_name=%r model=%r; "
                "adapter %r is not registered",
                provider_name,
                model,
                self._adapter.name(),
            )
            return self._adapter.name()
        logger.info(
            "_infer_adapter_name_for_provider: no registry match for provider_name=%r model=%r; "
            "falling back to current adapter %r",
            provider_name,
            model,
            fallback,
        )
        return fallback

    def _get_adapter_by_name(self, adapter_name: str, *, role: str | None = None) -> CLIAdapter:
        """Return cached adapter instance, creating one when needed.

        When *role* is supplied, the per-role adapter deny-list
        (``role_adapter_policy``) is consulted before instantiation. An
        empty allow-list for a role is back-compat: the spawn proceeds.
        A non-empty allow-list rejects spawns whose adapter is not on
        it, raising :exc:`bernstein.core.security.role_adapter_policy.
        RoleAdapterDenied` and emitting a structured ``role.adapter.
        denied`` event into the HMAC audit chain.

        Args:
            adapter_name: Adapter id (``claude``, ``aider``, …).
            role: Effective role of the spawn site (taken from the
                primary task's ``role`` field). Optional so legacy
                call sites that have no role still work.
        """
        if role is not None:
            _enforce_spawner_role_policy(self, role=role, adapter_name=adapter_name)

        cached = self._adapter_cache.get(adapter_name)
        if cached is not None:
            return cached

        adapter = get_adapter(adapter_name)
        if getattr(adapter, "consumes_host_isolation", False):
            self._apply_host_isolation(adapter_name, adapter)
        if self._enable_caching:
            from bernstein.adapters.caching_adapter import CachingAdapter

            adapter = CachingAdapter(adapter, self._workdir)
        self._adapter_cache[adapter_name] = adapter
        return adapter

    def _apply_host_isolation(self, adapter_name: str, adapter: CLIAdapter) -> None:
        """Hand the operator's host-isolation declaration to *adapter* (#5341).

        Only adapters that own a vendor sandbox advertise
        ``consumes_host_isolation``; everything else is left untouched, so an
        adapter with nothing to drop neither gains an attribute nor produces a
        record.

        Runs before the :class:`CachingAdapter` wrap so the attributes land on
        the adapter that actually builds the argv, and behind the adapter cache
        so one run records the declaration once per adapter rather than once
        per spawn.

        A misdeclared tier is reported and then dropped: the resolver raises
        rather than guess, and the safe interpretation of "we could not read
        the declaration" is that no isolation was declared, which leaves the
        vendor sandbox on. Wedging every spawn over a typo in a config key
        would be the worse failure.
        """
        from bernstein.core.config.host_isolation import resolve_host_isolation

        try:
            declaration = resolve_host_isolation(self._workdir)
        except ValueError as exc:
            logger.warning(
                "host isolation declaration ignored for %s: %s; the vendor sandbox stays on",
                adapter_name,
                exc,
            )
            return

        adapter.host_isolation = declaration.tier  # type: ignore[attr-defined]
        adapter.host_isolation_evidence = declaration.evidence  # type: ignore[attr-defined]

        try:
            from bernstein.core.security.audit_chain import (
                AuditChainStore,
                record_host_isolation_declaration,
            )

            record_host_isolation_declaration(
                chain=AuditChainStore(self._workdir / ".sdd" / "audit"),
                run_id=getattr(self, "_run_id", ""),
                adapter=adapter_name,
                tier=str(declaration.tier),
                evidence=declaration.evidence,
                source=str(declaration.source),
                vendor_sandbox_dropped=bool(adapter.host_isolation_drops_vendor_sandbox()),  # type: ignore[attr-defined]
            )
        except Exception as exc:
            logger.warning(
                "host isolation recording failed for %s: %s",
                adapter_name,
                type(exc).__name__,
            )

    def _run_bridge_call(self, awaitable: Any) -> Any:
        """Run a bridge coroutine from the sync orchestration path."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(awaitable)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, awaitable).result()

    def _mcp_config_for_adapter(
        self,
        adapter: CLIAdapter,
        mcp_config: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Attach adapter-specific extras to the per-spawn MCP config.

        Adapters that opt in via a truthy ``consumes_heartbeat_dir``
        attribute (currently ``openai_agents``) receive the orchestrator
        root's heartbeat directory as a ``heartbeat_dir`` key.  Their
        runner processes write heartbeats themselves, but they execute
        inside a per-session worktree and cannot derive the project root
        the ``HeartbeatMonitor`` polls - without this injection the
        heartbeat would land in the worktree and never be observed.

        The SAME attribute gates injection of ``instrumentation_root``:
        the orchestrator's wave-2 phase/task timing (``write_summary_json``)
        lives under ``self._workdir / ".sdd" / "runs" / <run_id>`` (the
        project root), but the runner subprocess only knows its own
        per-session worktree path (``manifest.workdir``) under default
        worktree isolation (``use_worktrees=True``). Without this
        injection ``RunInstrumenter`` writes its llm-calls/tool-calls/
        conversation JSONL under ``<worktree>/.sdd/runs/...`` instead -
        a directory that (a) nobody looks in, since the run report lives
        at the project root, and (b) is deleted outright when the
        worktree is merged/cleaned up after the task finishes, so the
        JSONL files vanish even on a fully successful run. This exactly
        mirrors the pre-existing ``heartbeat_dir`` bug this docstring
        describes above, just for wave-3 instrumentation instead of
        wave-2 heartbeats.

        Adapters without the attribute get ``mcp_config`` back unchanged
        so their MCP config files stay byte-identical.

        Logged at INFO on every call (bug #11): the previous silent
        skip made a ``CachingAdapter``-wrapped adapter's dropped
        ``consumes_heartbeat_dir`` flag invisible - workers wrote
        heartbeats into the worktree, the monitor polled the
        orchestrator root, and every spawn was killed at the stale
        threshold with no log line pointing at the cause.
        """
        consumes = getattr(adapter, "consumes_heartbeat_dir", False)
        injected = bool(consumes)
        if injected:
            heartbeat_dir = str(self._workdir / ".sdd" / "runtime" / "heartbeats")
            instrumentation_root = str(self._workdir)
        logger.info(
            "heartbeat_dir/instrumentation_root injection check: adapter=%s consumes_heartbeat_dir=%s injected=%s",
            adapter.name() if hasattr(adapter, "name") else type(adapter).__name__,
            consumes,
            injected,
        )
        if not injected:
            return mcp_config
        return {
            **(mcp_config or {}),
            "heartbeat_dir": heartbeat_dir,
            "instrumentation_root": instrumentation_root,
        }

    def _primary_adapter_supports_sampling(
        self, model_config: ModelConfig, *, provider_name: str | None = None
    ) -> bool:
        """Best-effort probe: does the adapter for this spawn honour sampling?

        Used to decide whether mode-profile sampling params may be folded
        into the per-spawn config. Only adapters that declare
        :attr:`AdapterCapability.SUPPORTS_SAMPLING_PARAMS` accept them; for
        any other adapter the spawn path's
        :func:`ensure_sampling_params_supported` gate would refuse the
        spawn, so injecting profile defaults there would break otherwise
        valid runs.

        ``provider_name`` is the per-role/per-spawn provider resolved by the
        caller (``_apply_sampling_overrides`` passes the same ``provider_name``
        that ``spawn_for_tasks`` computed from ``role_model_policy``/task
        ``cli`` and fed into ``_resolve_routing``). Passing it through to
        :meth:`_infer_adapter_name_for_provider` is what makes this probe
        target the adapter that will ACTUALLY spawn the role - e.g.
        ``openai_agents`` for a role pinned via ``role_model_policy.<role>.
        provider: openai_agents`` - instead of always resolving from
        ``provider_name=None``, which silently falls back to the *primary*
        adapter (``self._adapter``, e.g. ``claude`` from ``cli: auto``).
        That primary-adapter fallback was the root cause of the mode-profile
        sampling fold (and, before PR3's unconditional role-policy fold, any
        role-scoped sampling override) being silently skipped whenever the
        primary adapter did not declare ``SUPPORTS_SAMPLING_PARAMS`` even
        though the per-role adapter did (see the D2 OpenRouter KILL-NOTE).
        ``provider_name=None`` (the default) preserves the previous
        primary-adapter behavior for call sites that have no role context.

        The probe prefers an already-known adapter instance - the default
        adapter or an already-cached one - to avoid perturbing the failover
        loop's own adapter resolution/caching. But the per-role adapter is
        frequently NOT yet cached at this point in ``spawn_for_tasks``
        (this gate runs before the spawn loop's own
        :meth:`_get_adapter_by_name` call), which is exactly the scenario
        that silently starved the mode-profile fold: a cache-miss used to
        fall straight through to ``self._adapter`` (the primary adapter),
        never actually checking the per-role adapter's capability at all.
        To fix that without perturbing the failover loop, an uncached probe
        instantiates the resolved adapter class directly via
        :func:`bernstein.adapters.registry.get_adapter` - a plain
        constructor call, not :meth:`_get_adapter_by_name` (which enforces
        ``role_adapter_policy`` and writes an audit-log entry as a side
        effect) - checks its capability, and discards the instance without
        adding it to ``self._adapter_cache``. Any failure to construct the
        probe instance (unknown adapter name, missing optional dependency,
        etc.) is swallowed and treated as "does not support sampling", the
        conservative choice that preserves today's behavior.
        """

        def _supports(adapter: object) -> bool:
            from bernstein.adapters.plugin_sdk import AdapterCapability, PluginAdapter

            if not isinstance(adapter, PluginAdapter):
                return False
            try:
                return AdapterCapability.SUPPORTS_SAMPLING_PARAMS in adapter.plugin_info().capabilities
            except Exception:  # pragma: no cover - defensive against bad plugins
                return False

        adapter_name = self._infer_adapter_name_for_provider(provider_name, model_config.model)
        cached = self._adapter_cache.get(adapter_name)
        if cached is not None:
            result = _supports(cached)
            logger.info(
                "_primary_adapter_supports_sampling: provider_name=%r model=%r -> "
                "adapter=%r (cached) supports_sampling=%s",
                provider_name,
                model_config.model,
                adapter_name,
                result,
            )
            return result

        if adapter_name == self._adapter.name():
            result = _supports(self._adapter)
            logger.info(
                "_primary_adapter_supports_sampling: provider_name=%r model=%r -> "
                "adapter=%r (== primary self._adapter) supports_sampling=%s",
                provider_name,
                model_config.model,
                adapter_name,
                result,
            )
            return result

        # Uncached, non-primary adapter (the common case for a role pinned
        # to a different provider than the run's primary adapter, e.g.
        # ``cli: auto`` -> claude primary with a role_model_policy
        # ``provider: openai_agents`` override): probe it directly via the
        # registry factory, read-only, without caching or role-policy
        # enforcement.
        try:
            from bernstein.adapters.registry import get_adapter

            probe_adapter = get_adapter(adapter_name)
        except Exception as exc:
            logger.warning(
                "_primary_adapter_supports_sampling: provider_name=%r model=%r -> "
                "adapter=%r could not be probed (%s); treating as supports_sampling=False",
                provider_name,
                model_config.model,
                adapter_name,
                type(exc).__name__,
            )
            return False

        result = _supports(probe_adapter)
        logger.info(
            "_primary_adapter_supports_sampling: provider_name=%r model=%r -> "
            "adapter=%r (uncached probe, primary=%r) supports_sampling=%s",
            provider_name,
            model_config.model,
            adapter_name,
            self._adapter.name() if hasattr(self._adapter, "name") else type(self._adapter).__name__,
            result,
        )
        return result

    def _apply_sampling_overrides(
        self,
        mcp_config: dict[str, Any] | None,
        *,
        role_policy: dict[str, Any],
        model_config: ModelConfig,
        tasks: list[Task],
        provider_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Fold per-role endpoint/sampling and mode-profile sampling params into config.

        Two opt-in sources feed the per-spawn ``mcp_config`` slots the
        adapter manifest reads (see :data:`SAMPLING_PARAM_KEYS`):

        1. ``role_model_policy[role]`` - the per-role
           :class:`~bernstein.core.config.config_schema.RoleModelPolicyEntry`
           parsed from ``bernstein.yaml``: ``base_url``/``api_key_env`` (the
           OpenAI-compatible endpoint override; ``api_key_env`` was already
           validated at parse time against the fail-closed credential
           allowlist) AND, since PR3, ``temperature``/``top_p``/``top_k``/
           ``max_tokens``/``extra_params``. All of these are explicit
           operator config, so they forward unconditionally; the spawn
           path's capability gate (:func:`ensure_sampling_params_supported`)
           still guards whether the target adapter actually honours them.
        2. The resolved :class:`ModeProfile`'s deterministic sampling params
           (``temperature``, ``top_p``, ``top_k``, ``max_tokens``) via
           :func:`apply_mode_to_spawn`. These are implicit defaults, so they
           are folded in only when the target adapter declares
           ``SUPPORTS_SAMPLING_PARAMS`` - otherwise the capability gate
           would refuse an otherwise valid spawn.

        Precedence is: an explicit value already present in ``mcp_config``
        (operator-set) wins over a role-policy value, which wins over a
        mode-profile value. Absent config leaves ``mcp_config`` unchanged,
        so a run without any of these keys is byte-identical to before.
        (PR3 note: this is the function the design doc referred to as
        ``_fold_role_and_mode_sampling_params_into_mcp_config`` - it was
        already implemented and named ``_apply_sampling_overrides`` when
        this PR started; see the PR3 report for that drift.)

        The merge is deterministic: it reads only the parsed config, the
        selected model id, and the task metadata - no wall-clock or random
        input - so two operators with identical state build identical
        manifests.
        """
        role = tasks[0].role if tasks else None
        logger.debug(
            "_apply_sampling_overrides: entry role=%r model=%r provider_name=%r mcp_config_keys=%s role_policy_keys=%s",
            role,
            model_config.model,
            provider_name,
            sorted((mcp_config or {}).keys()),
            sorted(role_policy.keys()),
        )
        derived: dict[str, Any] = {}

        # Mode-profile sampling params (lowest precedence). Wiring these here
        # is what makes a ModeProfile's sampling params actually reach the
        # adapter manifest; the profile object defined them but nothing
        # forwarded them before. Guarded by the target adapter's capability
        # so a default profile temperature never breaks a spawn on an
        # adapter that cannot honour sampling params. ``provider_name`` is
        # forwarded so the gate probes the adapter that will ACTUALLY spawn
        # this role (e.g. openai_agents pinned via role_model_policy), not
        # always the run's primary adapter (e.g. claude from cli: auto) -
        # see _primary_adapter_supports_sampling's docstring / the D2
        # OpenRouter KILL-NOTE this fixes.
        if self._primary_adapter_supports_sampling(model_config, provider_name=provider_name):
            from bernstein.core.agents.spawner_prompt import apply_mode_to_spawn

            bundle = apply_mode_to_spawn(
                model_id=model_config.model,
                prompt="",
                tools=None,
                task=tasks[0] if tasks else None,
                workdir=self._workdir,
            )
            profile = bundle.profile
            if profile.temperature is not None:
                derived["temperature"] = profile.temperature
            if profile.top_p is not None:
                derived["top_p"] = profile.top_p
            if profile.top_k is not None:
                derived["top_k"] = profile.top_k
            if profile.max_tokens is not None:
                derived["max_tokens"] = profile.max_tokens
            logger.debug(
                "_apply_sampling_overrides: mode-profile %r contributed sampling keys=%s",
                profile.name,
                derived.copy(),
            )
        else:
            logger.debug(
                "_apply_sampling_overrides: adapter for model=%r does not declare "
                "SUPPORTS_SAMPLING_PARAMS, skipping mode-profile sampling defaults",
                model_config.model,
            )

        # Per-role endpoint override (higher precedence than the profile).
        for key in ("base_url", "api_key_env"):
            value = role_policy.get(key)
            if isinstance(value, str) and value:
                derived[key] = value

        # PR3: per-role sampling overrides (RoleModelPolicyEntry.temperature/
        # top_p/top_k/max_tokens/extra_params). Same precedence tier as the
        # endpoint override above - explicit per-role operator config beats
        # the mode-profile default for the same key. Each field is validated
        # for type before folding in so a malformed role_policy entry cannot
        # inject an unexpected type into the manifest.
        role_sampling_before = derived.copy()
        temperature = role_policy.get("temperature")
        if isinstance(temperature, int | float) and not isinstance(temperature, bool):
            derived["temperature"] = float(temperature)
        top_p = role_policy.get("top_p")
        if isinstance(top_p, int | float) and not isinstance(top_p, bool):
            derived["top_p"] = float(top_p)
        top_k = role_policy.get("top_k")
        if isinstance(top_k, int) and not isinstance(top_k, bool):
            derived["top_k"] = top_k
        max_tokens = role_policy.get("max_tokens")
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
            derived["max_tokens"] = max_tokens
        extra_params = role_policy.get("extra_params")
        if isinstance(extra_params, dict) and extra_params:
            derived["extra_params"] = extra_params
        role_overrode = {
            k: v for k, v in derived.items() if k not in role_sampling_before or role_sampling_before[k] != v
        }
        if role_overrode:
            logger.info(
                "_apply_sampling_overrides: role=%r role_model_policy sampling fields=%s take "
                "precedence over mode-profile defaults for the same key(s)",
                role,
                role_overrode,
            )

        gate_adapter_name = self._infer_adapter_name_for_provider(provider_name, model_config.model)

        if not derived:
            logger.info(
                "_apply_sampling_overrides: role=%r gate_adapter=%r (provider_name=%r) - no derived "
                "sampling/endpoint keys, mcp_config unchanged (reason: neither role_model_policy nor "
                "the resolved mode profile contributed any sampling/endpoint keys for this role)",
                role,
                gate_adapter_name,
                provider_name,
            )
            return mcp_config

        # Operator-set values in ``mcp_config`` always win: only fill slots
        # the caller did not already set.
        merged = dict(mcp_config or {})
        filled: dict[str, Any] = {}
        skipped_operator_set: dict[str, Any] = {}
        for key, value in derived.items():
            if merged.get(key) is None:
                merged[key] = value
                filled[key] = value
            else:
                skipped_operator_set[key] = merged[key]
        logger.info(
            "_apply_sampling_overrides: role=%r gate_adapter=%r (provider_name=%r) folded_keys=%s "
            "into runner manifest%s",
            role,
            gate_adapter_name,
            provider_name,
            filled,
            f" (skipped, operator mcp_config already set: {skipped_operator_set})" if skipped_operator_set else "",
        )
        return merged

    def _begin_spawn_model_call(
        self,
        session: AgentSession,
        *,
        adapter: Any,
        adapter_id: str,
        model: str,
        parameters: Mapping[str, Any],
        input_text: str,
        journal_entry_id: str = "",
        check_dispatch: Callable[[dict[str, Any]], None] | None = None,
    ) -> ModelCallRecord:
        """Admit a fresh local or bridge spawn before its adapter can run."""
        from bernstein.core.cost.model_call_ledger import begin_adapter_call

        try:
            return begin_adapter_call(
                self._workdir / ".sdd",
                adapter=adapter,
                capability_id=f"agent.{session.role}" if session.role else "agent.spawn",
                adapter_id=adapter_id,
                model=model,
                parameters=parameters,
                input_text=input_text,
                journal_entry_id=journal_entry_id,
                check_dispatch=check_dispatch,
            )
        except BaseException:
            # Admission did not publish a session. Return a borrowed slot or
            # release its newly allocated checkout. The outside leak guard
            # already owns plain artifact workspace teardown.
            try:
                warm = session.id in self._warm_pool_entries
                self._release_warm_pool_slot(session.id)
                path = self._worktree_paths.get(session.id)
                if warm or path in (self._workdir, self._worktree_roots.get(session.id)):
                    self._worktree_paths.pop(session.id, None)
                    self._worktree_roots.pop(session.id, None)
                elif path is not None:
                    self.cleanup_worktree(session.id)
            except Exception:
                logger.exception("Could not release workspace after model call admission failed for %s", session.id)
            raise

    def _spawn_via_runtime_bridge(
        self,
        *,
        session: AgentSession,
        tasks: list[Task],
        prompt: str,
        spawn_cwd: Path,
        model_config: ModelConfig,
        preferred_log_path: Path,
    ) -> bool:
        """Attempt to spawn via the configured runtime bridge.

        Returns:
            True when the remote run was accepted and ``session`` was populated.

        Raises:
            BridgeError: If the bridge rejects the spawn before acceptance.
        """
        if self._runtime_bridge is None:
            return False
        _enforce_spawner_role_policy(self, role=session.role, adapter_name=self._runtime_bridge.name())
        from bernstein.core.cost.model_call_ledger import finalize_session_model_call_on_cleanup

        request = SpawnRequest(
            agent_id=session.id,
            image="openclaw-agent",
            command=[],
            prompt=prompt,
            workdir=str(spawn_cwd),
            timeout_seconds=session.timeout_s or DEFAULT_TIMEOUT_SECONDS,
            log_path=str(preferred_log_path),
            role=session.role,
            model=model_config.model,
            effort=model_config.effort,
            labels={"session_id": session.id},
        )
        model, effort = self._runtime_bridge.resolve_model_settings(request)
        effective_config = replace(model_config, model=model, effort=effort)
        self._notify_cost_anomaly_spawn(tasks, effective_config)
        bridge_options = {"effort": effort, "timeout_seconds": request.timeout_seconds}
        record = self._begin_spawn_model_call(
            session,
            adapter=self._runtime_bridge,
            adapter_id=self._runtime_bridge.name(),
            model=model,
            parameters=bridge_options,
            check_dispatch=partial(_check_fixed_dispatch, bridge_options),
            input_text=request.prompt,
        )
        session.model_call_id = record.id
        try:
            bridge_status: AgentStatus = self._run_bridge_call(self._runtime_bridge.spawn(request))
        except BaseException as exc:
            finalize_session_model_call_on_cleanup(
                self._workdir / ".sdd", session, error=f"{type(exc).__name__}: {exc}"
            )
            raise
        if not isinstance(bridge_status, object):
            finalize_session_model_call_on_cleanup(self._workdir / ".sdd", session, error="bridge did not accept spawn")
            return False
        session.model_config = effective_config
        session.runtime_backend = self._runtime_bridge.name()
        session.endpoint_adapter_name = session.runtime_backend
        session.endpoint_model = model
        # A bridge transport URL is not an inference endpoint or a model vendor.
        session.endpoint_profile_name = ""
        session.endpoint_base_url = ""
        session.model_vendor = ""
        session.provider = session.runtime_backend
        session.pid = None
        session.log_path = str(preferred_log_path)
        session.bridge_session_key = bridge_status.metadata.get("session_key") or None
        session.bridge_run_id = bridge_status.metadata.get("run_id") or None
        transition_agent(session, "working", actor="spawner", reason="remote bridge run accepted")
        return True

    def _bridge_status(self, session: AgentSession) -> Any:
        """Fetch the latest remote runtime status for a bridge-backed session."""
        if self._runtime_bridge is None:
            raise BridgeError("No runtime bridge configured", agent_id=session.id)
        return self._run_bridge_call(self._runtime_bridge.status(session.id))

    def _bridge_cancel(self, session: AgentSession) -> None:
        """Best-effort cancellation for a bridge-backed session."""
        if self._runtime_bridge is None:
            raise BridgeError("No runtime bridge configured", agent_id=session.id)
        self._run_bridge_call(self._runtime_bridge.cancel(session.id))

    @agent_token_scope()
    def spawn_for_tasks(self, tasks: list[Task], model_override: str | None = None) -> AgentSession:
        """Route, render prompt, and spawn an agent for a task batch."""
        import os

        from bernstein.core.telemetry import start_span

        if not tasks:
            raise ValueError("Cannot spawn agent with empty task list")

        # Propagate W3C trace-context (if the task carries it) to the spawned
        # agent subprocess via the environment. This MUST be scoped to this one
        # spawn: os.environ is process-global, so a value left set here would be
        # inherited by the next task's subprocess -- and, worse, read by
        # record_artifact_write and folded into another task's HMAC-signed
        # lineage entry (silent false attestation). Always set-or-clear all three
        # keys for this task and restore the prior environment in ``finally`` so a
        # task without trace-context can never inherit a previous task's value.
        meta = tasks[0].metadata or {}
        _trace_keys = ("TRACEPARENT", "TRACESTATE", "BAGGAGE")
        _saved_env: dict[str, str | None] = {k: os.environ.get(k) for k in _trace_keys}
        for _k in _trace_keys:
            _value = meta.get(_k.lower())
            if _value:
                os.environ[_k] = str(_value)
            else:
                os.environ.pop(_k, None)

        try:
            with start_span(
                "agent.spawn",
                attributes={
                    "role": tasks[0].role,
                    "task_count": len(tasks),
                    "model_override": model_override,
                },
            ):
                return self._spawn_for_tasks_internal(tasks, model_override=model_override)
        finally:
            for _k, _prev in _saved_env.items():
                if _prev is None:
                    os.environ.pop(_k, None)
                else:
                    os.environ[_k] = _prev

    def _resolve_spawn_timeout(self, tasks: list[Task]) -> int:
        """Resolve the wall-clock timeout bucket for a task batch (#4571).

        Delegates to ``_batch_timeout_seconds`` so the value armed on the
        adapter's watchdog is the same value ``reap_dead_agents`` reads back
        from ``session.timeout_s`` - one source of truth for the timeout.
        """
        from bernstein.core.tasks.task_lifecycle import _batch_timeout_seconds

        return _batch_timeout_seconds(tasks, self._max_agent_runtime_s)

    def _apply_provider_availability(
        self,
        role_name: str,
        task_id: str,
        role_policy: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve the role's provider fallback chain into the role policy (#2355).

        When the role (or ``default``) declares a fallback chain in
        ``provider_availability``, every chain element is health-probed
        (results cached for the configured TTL) and the first healthy element
        wins. The decision is a pure function of the chain and the recorded
        probe outcomes, and it is mirrored into the HMAC-chained audit log as
        a routing receipt before the spawn proceeds -- two operators holding
        the same recorded probe set replay the same routing.

        Args:
            role_name: Role being dispatched.
            task_id: Task id recorded on the routing receipt.
            role_policy: The resolved ``role_model_policy`` entry.

        Returns:
            The role policy with ``cli``/``provider``/``model`` pinned to the
            chosen chain element, or the input unchanged when no chain is
            declared for the role.

        Raises:
            SpawnError: When no chain element is healthy. The refusal is
                receipted first so the outage window stays reconstructable.
        """
        if self._availability_config is None:
            return role_policy
        policy = self._availability_config.policies.get(role_name) or self._availability_config.policies.get("default")
        if policy is None:
            return role_policy

        from bernstein.core.routing.provider_availability import binary_path_probe, resolve_route

        decision = resolve_route(
            policy,
            cache=self._availability_probe_cache,
            prober=self._availability_prober or binary_path_probe,
            probes_enabled=self._availability_config.probes_enabled,
        )
        self._emit_routing_failover_receipt(decision, task_id)

        chosen = decision.chosen
        if chosen is None:
            raise SpawnError(
                f"No healthy provider in the fallback chain for role {role_name!r}: "
                f"all {len(policy.chain)} chain elements failed their health probe "
                f"(decision {decision.decision_hash}). Run 'bernstein doctor --failover-drill'."
            )
        logger.info(
            "Provider availability for role=%s task=%s: chain position %d (%s/%s), reason=%s, decision=%s",
            role_name,
            task_id,
            decision.chosen_index,
            chosen.adapter,
            chosen.model,
            decision.reason,
            decision.decision_hash,
        )
        return role_policy | {
            "cli": chosen.adapter,
            "provider": chosen.adapter,
            "model": chosen.model,
        }

    def _emit_routing_failover_receipt(self, decision: Any, task_id: str) -> None:
        """Mirror a routing decision into the audit chain (#2355).

        Best-effort by design: the receipt must never mask the routing
        decision itself (mirrors ``_emit_fresh_restart_on_retry_audit``).
        """
        try:
            from bernstein.core.security.audit_chain import (
                AuditChainStore,
                record_routing_failover_receipt,
            )

            chain = AuditChainStore(self._workdir / ".sdd" / "audit")
            record_routing_failover_receipt(
                chain=chain,
                role=decision.role,
                task_id=task_id,
                decision_hash=decision.decision_hash,
                chosen_index=decision.chosen_index,
                reason=decision.reason,
                chain_considered=[element.to_dict() for element in decision.chain],
                probe_results=[probe.to_dict() for probe in decision.probes],
            )
        except Exception as exc:  # audit must never block the routing decision
            logger.warning(
                "Could not emit routing.failover_receipt audit event for task %s: %s",
                task_id,
                type(exc).__name__,
            )

    def _preflight_adapter_security_floor(self, adapter_name: str) -> None:
        """Enforce the adapter security floor before a spawn (#2515).

        The spawn boundary is the most privileged hand-off in the system: the
        binary we exec receives the task context, the workspace, and the
        worker's credential scope. For a tracked adapter this probes the
        installed version, seals a chain-anchored preflight receipt for the
        verdict (permit / refusal / warn-override), and refuses a below-floor
        spawn by default so a known-unsafe upstream CLI can no longer receive
        full task context. The receipt -- not the version check -- is the proof
        artefact: a contiguous chain slice proves offline that no below-floor
        adapter was spawned during a window.

        Untracked adapters (no curated floor) are a no-op, so the common
        claude / codex / gemini path pays nothing. The operator opt-out is
        ``BERNSTEIN_ADAPTER_FLOOR_POLICY=warn`` (records a warn-override rather
        than refusing).

        Raises:
            AdapterSecurityFloorRefusal: On a below-floor binary under the
                default block policy. Deliberately not a ``SpawnError``, so the
                per-provider failover loop never swallows it into an
                alternate-provider retry -- a floor refusal is a hard stop.
        """
        from bernstein.adapters.security_floor import security_floor_for

        if security_floor_for(adapter_name) is None:
            return  # untracked adapter: no floor to enforce

        from datetime import UTC, datetime

        from bernstein.adapters.security_floor import (
            VERDICT_WARN_OVERRIDE,
            policy_from_env,
            preflight_spawn_floor,
        )
        from bernstein.core.security.audit_chain import AuditChainStore

        chain = AuditChainStore(self._workdir / ".sdd" / "audit")
        verdict = preflight_spawn_floor(
            adapter=adapter_name,
            chain=chain,
            generated_at=datetime.now(UTC).isoformat(),
            policy=policy_from_env(),
        )
        if verdict.verdict == VERDICT_WARN_OVERRIDE:
            logger.warning(
                "Adapter %s %s is below its security floor %s [%s]; "
                "BERNSTEIN_ADAPTER_FLOOR_POLICY=warn permitted the spawn (receipt anchored)",
                adapter_name,
                verdict.installed_version,
                verdict.floor,
                verdict.advisory_id,
            )

    def _adapter_admission_key(self, adapter_name: str, provider_name: str | None) -> str:
        """Use the registered identity for admission when dispatch fell back to the run pin."""
        if (
            self._adapter_pinned
            and self._adapter_registry_name is not None
            and adapter_name == self._adapter.name()
            and (not provider_name or adapter_name_for_provider(provider_name, "") is None)
        ):
            return self._adapter_registry_name
        return adapter_name

    def _preflight_adapter_admission(self, adapter_name: str) -> None:
        """Refuse an adapter that cannot prove conformance admission (#2610).

        Adapter resolution used to be name-based: a key in the registry
        produced a live adapter regardless of whether its conformance verdict
        was ``ok`` or ``skip``. A skip is inconclusive, not passing, so that
        made "unverified" indistinguishable from "trusted" at the most
        privileged hand-off in the system.

        This re-derives the adapter's admission evidence -- the installed
        binary version, the pinned contract's content hash, the golden
        transcript replay, and the nightly canary attestation -- checks it
        against the sealed admission receipt on disk, and seals a chain-
        anchored receipt for the decision either way. A refusal receipt names
        the reason, the capabilities withheld, and the remediation, so a
        withheld adapter is an actionable finding rather than a silent gap.

        The default policy is warn: the decision is recorded and the spawn
        proceeds, so an operator sees exactly which adapters would be refused
        before flipping ``BERNSTEIN_ADAPTER_ADMISSION_POLICY=enforce``. Under
        enforce the refusal raises. ``mock`` is the only exempt adapter, so
        offline work against the test stub is never blocked; ``generic``
        stopped being exempt in #4752 and is gated like any other adapter.

        Placed alongside the security-floor preflight and outside the inner
        spawn ``try`` for the same reason: a refusal is a hard stop, not an
        alternate-provider failover.

        The gate is invoked directly rather than through
        :func:`~bernstein.adapters.registry.get_adapter`. A spawner can be
        constructed around an adapter instance that was injected rather than
        resolved from the registry -- test doubles and third-party adapters
        both do this -- and re-resolving its name here would raise "unknown
        adapter" for a spawn that is otherwise legitimate. ``get_adapter``
        keeps its own ``admission_gate`` parameter for callers that do resolve
        by name; both routes reach the same gate.

        Raises:
            AdapterAdmissionRefusal: Under the enforce policy, when the
                adapter cannot present a fresh, matching admission receipt.
        """
        from bernstein.adapters.admission import (
            POLICY_OFF,
            AdmissionGate,
            policy_from_env,
        )

        policy = policy_from_env()
        if policy == POLICY_OFF:
            return

        from bernstein.core.security.audit_chain import AuditChainStore

        sdd = self._workdir / ".sdd"
        try:
            chain: object | None = AuditChainStore(sdd / "audit")
        except Exception as exc:
            logger.debug("adapter admission: chain ctor failed (%s); decision will not be anchored", exc)
            chain = None

        gate = AdmissionGate(
            receipts_dir=sdd / "adapters" / "admission",
            chain=chain,
            policy=policy,
            decisions_dir=sdd / "adapters" / "admission" / "decisions",
        )
        gate.admit(adapter_name)

    def _resolve_tier_model(
        self,
        task: Task,
        role_policy: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Resolve the effective role model under an opt-in ``tier_models`` map.

        When ``tier_models`` is absent, returns ``(role_policy.model, None)`` with
        zero feature extraction — byte-identical to pre-#4854 dispatch. When
        present, classifies the task and selects ``tier_models[tier]`` if mapped;
        a classifier exception records the reserved ``error`` marker and falls
        back to the unmapped ``model`` pin so a bug never reads as a cheap tier.
        """
        base_model_raw = role_policy.get("model")
        base_model = base_model_raw.strip() or None if isinstance(base_model_raw, str) else None

        tier_models = role_policy.get("tier_models")
        if not isinstance(tier_models, dict) or not tier_models:
            return base_model, None

        from bernstein.core.routing.task_tier import (
            TIER_ERROR,
            classify_task,
            error_decision,
        )

        try:
            decision = classify_task(task)
        except Exception as exc:
            logger.warning(
                "task-tier classification failed for task %s: %s; recording error marker",
                getattr(task, "id", "?"),
                type(exc).__name__,
            )
            decision = error_decision(reason=type(exc).__name__)

        record = decision.to_record()
        if decision.tier != TIER_ERROR:
            mapped = tier_models.get(decision.tier)
            if isinstance(mapped, str) and mapped.strip():
                return mapped.strip(), record
        return base_model, record

    def _record_adapter_capability_selection(self, adapter_name: str, tasks: list[Task]) -> None:
        """Anchor the capability profile the routed adapter presents (#2663).

        Capability-aware routing has to leave a replay-verifiable trace at the
        dispatch boundary, or a changed adapter declaration is an unexplained
        behaviour change rather than a named hash divergence. For an adapter
        that ships a capability profile this records the content-addressed
        ``profile_hash`` it presents at dispatch, so replay recomputes it and
        detects profile drift as a divergence named by the adapter (AC3).

        When the task declares capability requirements -- ``capability:`` tokens
        on ``Task.requires`` -- the routed adapter's profile is checked against
        them. If the profile cannot satisfy the task, a signed refusal receipt
        is anchored and :exc:`CapabilityMismatchError` propagates, so routing
        refuses rather than silently spawning a weaker adapter (AC2). Like the
        security-floor preflight this runs outside the inner spawn ``try``, so
        the refusal is a hard stop and never an alternate-adapter failover.

        Untracked adapters (no profile) are a no-op, so the common
        claude / codex / gemini path -- served by the generic fallback -- pays
        nothing. Recording failures other than the deliberate refusal are logged
        and swallowed: anchoring the selection must never break a spawn tick.

        When a pending task-tier decision is present (#4854), it is recorded on
        the same seam via :func:`route_and_record`.

        Args:
            adapter_name: The adapter the spawn resolved to.
            tasks: The task batch this spawn serves; their ``requires`` lists
                supply the declared capability requirements.

        Raises:
            CapabilityMismatchError: The routed adapter's profile cannot satisfy
                a declared task requirement. The refusal receipt is anchored
                first. Not a ``SpawnError``, so the per-provider failover loop
                never swallows it into an alternate-adapter retry.
            ProfileValidationError: A ``capability:`` token is malformed; a
                mistyped requirement fails loud rather than passing silently.
        """
        from bernstein.adapters.capability_profile import (
            PROFILES,
            CapabilityMismatchError,
            capability_requirements_from_tokens,
            route_and_record,
        )

        profile = PROFILES.get(adapter_name)
        tier_decision = getattr(self, "_pending_tier_decision", None)
        self._pending_tier_decision: dict[str, Any] | None = None
        if profile is None:
            # Untracked adapter: still record an opt-in tier decision if present.
            if tier_decision is not None:
                try:
                    from bernstein.core.security.audit_chain import (
                        AuditChainStore,
                        record_task_tier_decision,
                    )

                    chain = AuditChainStore(self._workdir / ".sdd" / "audit")
                    record_task_tier_decision(
                        chain=chain,
                        run_id=tasks[0].id if tasks else "",
                        task_id=tasks[0].id if tasks else "",
                        tier=str(tier_decision.get("tier", "")),
                        tier_policy_version=int(tier_decision.get("tier_policy_version", 0)),
                        feature_digest=str(tier_decision.get("feature_digest", "")),
                        features=dict(tier_decision.get("features") or {}),
                        score=int(tier_decision.get("score", 0)),
                    )
                except Exception as exc:
                    logger.warning(
                        "task-tier recording failed for %s: %s",
                        adapter_name,
                        type(exc).__name__,
                    )
            return

        tokens = [tok for task in tasks for tok in getattr(task, "requires", ())]
        requirements = capability_requirements_from_tokens(tokens)
        run_id = tasks[0].id if tasks else ""
        try:
            from bernstein.core.security.audit_chain import AuditChainStore

            chain = AuditChainStore(self._workdir / ".sdd" / "audit")
            route_and_record(
                requirements,
                profiles=[profile],
                audit_chain=chain,
                run_id=run_id,
                tier_decision=tier_decision,
                task_id=run_id,
            )
        except CapabilityMismatchError:
            # AC2: the refusal receipt is already anchored inside route_and_record;
            # re-raise so routing refuses rather than falling back.
            raise
        except Exception as exc:
            logger.warning(
                "capability routing: recording failed for %s: %s",
                adapter_name,
                type(exc).__name__,
            )

    def _preflight_posture_drift(self) -> None:
        """Refuse a spawn when the sovereign posture drifted or is non-compliant (#2518).

        No-op unless the run activated ``--profile sovereign``. When active,
        recomputes the effective residency posture from the live workspace
        config and compares its canonical hash to the attested hash, and
        re-checks live compliance -- storage locality, offline catalog, strict
        EU residency, and endpoint certification against the on-disk receipts.
        A spawn is refused on hash drift (a cloud storage sink added, a catalog
        re-enabled, a role repointed) *or* a live violation (an endpoint whose
        certification receipt was revoked without a config change, which leaves
        the posture hash unchanged). The signed refusal record re-verifies under
        ``bernstein audit verify``, so the divergence is caught at spawn time and
        evidenced on the chain rather than surfacing at audit time.

        The gate arms on either of two independent signals, so no single
        environment edit disables it: the sovereign marker *pair*, or the mere
        presence of a signed attestation in the workspace. A workspace that has
        been attested sovereign stays gated even if a child process is launched
        with the markers stripped -- the receipt on disk is the durable claim,
        the environment is not.

        Raises:
            PostureDriftRefusal: On drift, a live violation, a half-set marker
                pair, an unreadable config, or a missing / untrusted
                attestation. Deliberately not a ``SpawnError`` so the
                per-provider failover loop never retries it -- a hard stop.
        """
        from bernstein.core.security.network_policy import (
            SovereignMarkerError,
            is_sovereign_profile,
            policy_from_env,
        )

        extra_violations: list[str] = []
        try:
            sovereign_active = is_sovereign_profile()
        except SovereignMarkerError as exc:
            # A half-set marker pair is never read as "not sovereign": that is
            # precisely the bypass. Arm the gate and record the inconsistency.
            sovereign_active = True
            extra_violations.append(f"sovereign profile markers are inconsistent: {exc}")

        import time as _time

        from bernstein.core.security.audit_chain import AuditChainStore
        from bernstein.core.security.deployment_profile import (
            PostureDriftRefusal,
            SovereignConfigError,
            attestation_path,
            evaluate_posture_drift,
            load_config_snapshot,
            record_and_sign_drift,
        )

        if not sovereign_active and not attestation_path(self._workdir).is_file():
            return

        try:
            snapshot: dict[str, Any] | None = load_config_snapshot(self._workdir, require=True)
        except SovereignConfigError as exc:
            snapshot = None
            extra_violations.append(str(exc))

        # Pass the runtime policy explicitly rather than letting the evaluator
        # derive it: it only derives one under the airgap marker, so a process
        # whose markers were stripped -- the exact case the attestation-armed
        # branch above exists for -- would skip the egress invariant while
        # ``policy_from_env`` sits at allow-all. An attested deny-all posture
        # over an open runtime must refuse here, not pass quietly.
        evaluation = evaluate_posture_drift(
            workdir=self._workdir,
            config_snapshot=snapshot,
            runtime_policy=policy_from_env(),
            extra_violations=tuple(extra_violations),
        )
        if not evaluation.should_refuse:
            return

        chain = AuditChainStore(self._workdir / ".sdd" / "audit")
        record, record_sha256 = record_and_sign_drift(
            workdir=self._workdir,
            evaluation=evaluation,
            timestamp=int(_time.time()),
            chain=chain,
        )
        diverging = ", ".join(evaluation.diverging_keys) or "(none)"
        violations = "; ".join(evaluation.violations) or "(none)"
        logger.error(
            "spawn refused: sovereign posture - diverging_keys=[%s] violations=[%s] attested=%s observed=%s",
            diverging,
            violations,
            evaluation.attested_hash or "<none>",
            evaluation.observed_hash,
        )
        raise PostureDriftRefusal(
            f"sovereign posture refusal: {evaluation.reason}. Diverging keys: {diverging}. "
            f"Violations: {violations}. Re-activate the profile (bernstein run --profile sovereign) "
            "after restoring the intended posture, or inspect it with 'bernstein doctor sovereign'.",
            record=record,
            record_sha256=record_sha256,
        )

    def _resolve_configured_cli(self, configured_cli: object) -> str | None:
        """Resolve an operator-written ``cli:`` to an adapter registry name.

        ``role_model_policy.<role>.cli`` and a task's per-step ``cli:`` are
        the operator naming the adapter for that spawn. Neither is checked
        against the adapter catalog when it is parsed - the seed parser
        accepts any non-empty string, and a plan file's ``cli:`` is not
        validated at all - so this is the first place the selection meets
        the registry.

        A value that resolves to nothing used to fall through to
        ``self._adapter``, the run-level adapter, and the run then died
        somewhere downstream naming an adapter the operator never chose
        (issue #4134 reported ``cli: ollama`` failing with ``command not
        found: claude``). Refusing here instead names the value that was
        actually written, next to the adapters that would have worked.

        Args:
            configured_cli: The raw ``cli`` value from the role policy or
                the task, or ``None``. The ``"auto"`` sentinel means
                auto-detection, not an adapter, and resolves to ``None``.

        Returns:
            The adapter registry name, or ``None`` when no CLI was chosen.

        Raises:
            AdapterNotConfiguredError: When a CLI was chosen and it names
                neither a provider alias nor a registered adapter.
        """
        if not isinstance(configured_cli, str):
            return None
        cli_name = configured_cli.strip()
        if not cli_name or cli_name == _AUTO_CLI_SENTINEL:
            return None

        resolved = adapter_name_for_provider(cli_name, "")
        if resolved is not None:
            logger.debug(
                "_resolve_configured_cli: cli=%r -> adapter=%r",
                cli_name,
                resolved,
            )
            return resolved

        from bernstein.adapters.registry import (
            closest_adapter_name,
            removed_adapter_message,
            selectable_adapter_names,
        )

        guidance = removed_adapter_message(cli_name)
        if guidance is None:
            closest = closest_adapter_name(cli_name)
            guidance = f"Did you mean {closest!r}? " if closest else ""
            guidance += f"Available adapters: {', '.join(sorted(selectable_adapter_names()))}."
        logger.error(
            "spawn refused: configured cli=%r does not name a known adapter",
            cli_name,
        )
        raise AdapterNotConfiguredError(
            f"cli={cli_name!r} does not name a known adapter. It was configured for this "
            f"spawn (role_model_policy.<role>.cli or a task's `cli:` field) and cannot be "
            f"honoured, so the spawn is refused rather than run on a different adapter. "
            f"{guidance}",
            provider=cli_name,
        )

    def _resolve_routing(
        self,
        tasks: list[Task],
        model_config: ModelConfig,
        role_policy: dict[str, Any],
        preferred_provider: str | None,
    ) -> tuple[ModelConfig, str | None, str]:
        """Select provider and model via router or operator config."""
        provider_name: str | None = None
        # Tier-aware routing (#6554): when a task declares a non-local
        # dispatch tier and the spawner has a mapping for it, inject the
        # tier's adapter as a cli override (same mechanism as per-step cli:).
        # Fallback: unmapped tiers silently fall through to the run-level
        # adapter (backward compatible — AC3/AC4).
        dispatch_tier = getattr(tasks[0], "dispatch_tier", None)
        tier_cli: str | None = None
        if dispatch_tier is not None and dispatch_tier.value != "local" and self._tier_adapters:
            tier_cli = self._tier_adapters.get(dispatch_tier.value)
            if tier_cli:
                logger.info(
                    "Tier-aware routing: task %s tier=%s -> adapter %s",
                    tasks[0].id,
                    dispatch_tier.value,
                    tier_cli,
                )
        # A task's `auto` is also passed in as the preferred provider.
        # Treat it like an omitted CLI so role and tier choices still apply.
        task_cli = tasks[0].cli
        if task_cli and task_cli.strip() == _AUTO_CLI_SENTINEL:
            task_cli = None
            preferred_provider = role_policy.get("provider")
        # The seed parser mirrors the role CLI into the provider field.
        if preferred_provider == _AUTO_CLI_SENTINEL and role_policy.get("cli") == _AUTO_CLI_SENTINEL:
            preferred_provider = None
        # Per-step `cli:` is treated as a synthetic pinned adapter so the
        # router-skip decision matches the role_model_policy cli case.
        effective_role_policy: dict[str, Any] = role_policy.copy()
        effective_cli = task_cli or tier_cli
        if effective_cli and "cli" not in effective_role_policy:
            effective_role_policy["cli"] = effective_cli
        configured_cli = self._resolve_configured_cli(effective_role_policy.get("cli"))
        use_router = _should_use_router(
            role_policy=effective_role_policy,
            adapter_name=self._adapter.name(),
            has_router=self._router is not None and bool(self._router.state.providers),
        )
        if not use_router:
            # An explicitly configured `cli:` carries the spawn when nothing
            # else supplied a provider. The seed parser mirrors `cli` onto
            # `provider` (so `preferred_provider` usually already holds it),
            # but policies assembled anywhere else - team manifests,
            # availability chains, a plan file's per-step `cli:` - carry only
            # `cli`, and dropping it here left the spawn on the run-level
            # adapter (issue #4134).
            provider_name = preferred_provider or configured_cli
            routing_source = "operator-config" if role_policy.get("model") else "heuristic"
            # Adapter-aware heuristic (issue #2743): the batch/heuristic
            # selectors and role templates emit Claude tier names
            # (opus/sonnet/haiku) with no adapter awareness. When the
            # run-level adapter is authoritative (no provider redirection)
            # and no operator pin is in play, resolve the adapter's own
            # default_model here so the routing decision - and the log line
            # below - never proposes an unpinned tier name a non-Claude
            # adapter cannot run. Claude-compatible adapters and non-tier
            # models pass through byte-identical; a tier name with no
            # default anywhere still refuses (ModelNotConfiguredError),
            # same as the downstream guard it front-runs.
            if routing_source == "heuristic" and provider_name is None:
                _task_metadata = tasks[0].metadata or {}
                _model_unpinned = not _task_metadata.get("pinned_model") and (
                    not tasks[0].model or tasks[0].model in _CLAUDE_TIER_MODELS
                )
                if _model_unpinned:
                    model_config = _coerce_model_for_non_claude_adapter(
                        model_config,
                        adapter_name=self._adapter.name(),
                        adapter_default_model=self._default_model or getattr(self._adapter, "default_model", None),
                    )
            logger.info(
                "Router skipped for role=%s (adapter=%s): using %s/%s (source=%s)",
                tasks[0].role,
                role_policy.get("cli", self._adapter.name()),
                model_config.model,
                model_config.effort,
                routing_source,
            )
            return model_config, provider_name, routing_source

        assert self._router is not None
        try:
            decision = self._router.select_provider_for_task(
                tasks[0],
                base_config=model_config,
                preferred_provider=preferred_provider,
            )
            logger.info(
                "Router selected provider for role=%s: provider=%s model=%s/%s (preferred_provider=%s)",
                tasks[0].role,
                decision.provider,
                decision.model_config.model,
                decision.model_config.effort,
                preferred_provider,
            )
            return decision.model_config, decision.provider, "router"
        except RouterError as exc:
            if preferred_provider:
                logger.warning(
                    "Role policy provider override for role=%s could not be honored (%s); "
                    "falling back to normal routing",
                    tasks[0].role,
                    exc,
                )
                try:
                    decision = self._router.select_provider_for_task(tasks[0], base_config=model_config)
                    return decision.model_config, decision.provider, "router-fallback"
                except RouterError as fallback_exc:
                    logger.warning("Router failed to select provider, using fallback: %s", fallback_exc)
            else:
                logger.warning("Router failed to select provider, using fallback: %s", exc)
        return model_config, provider_name, "heuristic"

    def _notify_cost_anomaly_spawn(self, tasks: list[Task], model_config: ModelConfig) -> None:
        """Report the resolved model without changing routing or task pins."""
        observer = getattr(self, "_cost_anomaly_spawn_observer", None)
        if observer is not None:
            observer(tasks, model_config)

    def _spawn_for_tasks_internal(self, tasks: list[Task], model_override: str | None = None) -> AgentSession:
        """Actual spawn implementation."""
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            logger.info(
                "spawn refused: shutdown_event is set - role=%s task_count=%d task_ids=%s",
                tasks[0].role if tasks else "<empty>",
                len(tasks),
                [t.id for t in tasks],
            )
            raise ShutdownInProgress("Orchestrator shutting down - refusing new spawn")

        # Sovereign posture drift gate (issue #2518): when the run activated
        # --profile sovereign, recompute the residency posture from the live
        # config and refuse the spawn if it diverges from the attested hash.
        # A hard stop -- ``PostureDriftRefusal`` is not a ``SpawnError`` so the
        # provider-failover loop never retries it.
        self._preflight_posture_drift()

        # Disk space check: refuse to spawn if less than 1 GB free.
        # Worktree creation + agent output can consume significant disk.
        try:
            usage = shutil.disk_usage(self._workdir)
            free_gb = usage.free / (1024**3)
            if free_gb < SPAWN.disk_free_threshold_gb:
                logger.error("Disk space critical: %.1f GB free, skipping spawn", free_gb)
                threshold = SPAWN.disk_free_threshold_gb
                raise SpawnError(f"Disk space critical: {free_gb:.1f} GB free (need >= {threshold} GB)")
        except OSError as exc:
            logger.warning("Could not check disk space: %s", exc)

        # 5min cooldown check (legacy) + per-adapter health monitor
        now = time.time()
        adapter_name = self._adapter.name()
        last_fail = self._agent_failure_timestamps.get(adapter_name, 0.0)
        if now - last_fail < SPAWN.spawn_failure_cooldown_s:
            logger.info(
                "Agent %s in cooldown (%.1fs remaining) - skipping spawn",
                adapter_name,
                SPAWN.spawn_failure_cooldown_s - (now - last_fail),
            )
            raise AdapterCooldownError(f"Agent {adapter_name} is in cooldown after recent failure")
        if not self._adapter_health.is_healthy(adapter_name):
            stats = self._adapter_health.get_stats(adapter_name)
            rate = stats.failure_rate if stats is not None else 0.0
            logger.info(
                "Adapter %s disabled by health monitor (failure_rate=%.0f%%) - skipping spawn",
                adapter_name,
                rate * 100,
            )
            raise AdapterCooldownError(
                f"Adapter {adapter_name} is disabled by health monitor (failure rate {rate:.0%})"
            )

        if not tasks:
            raise ValueError("Cannot spawn agent with empty task list")

        roles = {t.role for t in tasks}
        if len(roles) > 1:
            raise ValueError(f"All tasks in a batch must share the same role, got: {roles}")

        # Issue #1109: opt-in fresh-context retry.  When a task carries
        # ``agent_restart_between_retries=True`` AND ``retry_count > 0``
        # we must spawn a brand-new agent with no log carryover and no
        # failure-context replay.  Strip the carry-over annotations from
        # the in-memory task so prompt rendering treats it like attempt #1,
        # disable warm-pool reuse, and audit the restart for traceability.
        primary_task = tasks[0]
        fresh_restart_on_retry = self._is_fresh_restart_retry(primary_task)
        if fresh_restart_on_retry:
            cleaned_description, cleaned_meta_messages = self._strip_failure_context_for_fresh_retry(primary_task)
            primary_task.description = cleaned_description
            primary_task.meta_messages = cleaned_meta_messages
            self._emit_fresh_restart_on_retry_audit(
                task_id=primary_task.id,
                retry_n=primary_task.retry_count,
                reason=primary_task.terminal_reason or "",
            )
            logger.info(
                "Fresh-context retry for task %s (retry_n=%d): dropped failure replay, skipping warm pool",
                primary_task.id,
                primary_task.retry_count,
            )

        # ---------------------------------------------------------------
        # Model selection precedence (highest wins):
        #
        #   1. Operator config: role_model_policy has cli+model for this role
        #      → use exactly that adapter and model.  The router's
        #      arms (haiku/sonnet/opus) are Claude-specific and meaningless
        #      for non-Claude adapters like qwen, gemini, codex, etc.
        #
        #   2. Router suggestion: bandit/cascade router picks a model from
        #      its Claude-specific arm set.  Only consulted when the adapter
        #      is Claude-compatible (i.e. the router's arms match the
        #      adapter's model names).
        #
        #   3. Default heuristic: _select_batch_config picks model/effort
        #      based on task complexity, scope, and role templates.
        # ---------------------------------------------------------------
        metrics_dir = self._workdir / ".sdd" / "metrics"
        # role_model_policy may pin this role's model below; feed that pin to
        # the heuristic selector as the default so a role-policy-only config
        # (no run-level default_model) does not fail heuristic routing before
        # the pin is applied.
        _policy_preview = self._role_model_policy.get(tasks[0].role) or self._role_model_policy.get("default") or {}
        base_config = _select_batch_config(
            tasks,
            templates_dir=self._templates_dir,
            metrics_dir=metrics_dir if metrics_dir.exists() else None,
            workdir=self._workdir,
            default_model=self._default_model or _policy_preview.get("model"),
        )
        if model_override:
            base_config = ModelConfig(
                model=model_override,
                effort=base_config.effort,
                max_tokens=base_config.max_tokens,
                is_batch=base_config.is_batch,
            )
        model_config = base_config
        provider_name: str | None = None
        role_name = tasks[0].role
        role_policy = self._role_model_policy.get(role_name)
        role_policy_match = "exact"
        if role_policy is None:
            role_policy = self._role_model_policy.get("default")
            role_policy_match = "default"
        if role_policy is None:
            if self._role_model_policy:
                # role_model_policy IS configured (non-empty) but neither this
                # role nor a "default" key exists in it - this is an operator
                # misconfiguration, not "no policy at all". Fail loudly rather
                # than silently falling through to code-level defaults.
                role_policy_match = "HARD FAIL"
                logger.info(
                    "role_model_policy resolution for role=%r: match=%s, resolved=None, available_keys=%s",
                    role_name,
                    role_policy_match,
                    sorted(self._role_model_policy.keys()),
                )
                raise ModelNotConfiguredError(
                    f"No model configured for role={role_name!r}: role_model_policy is "
                    f"non-empty but has neither an entry for {role_name!r} nor a 'default' "
                    f"entry. Available role_model_policy keys: "
                    f"{sorted(self._role_model_policy.keys())}. Add a role entry or a "
                    "'default' entry to role_model_policy in the YAML config."
                )
            # role_model_policy itself is empty/not configured at all - other
            # mechanisms downstream (router, adapter defaults, seed config)
            # may still supply a model, so it's OK to fall through with {}.
            role_policy = {}
            role_policy_match = "none"
        logger.info(
            "role_model_policy resolution for role=%r: match=%s, resolved=%s, available_keys=%s",
            role_name,
            role_policy_match,
            role_policy,
            sorted(self._role_model_policy.keys()),
        )
        # Issue #2355: when the role declares a provider fallback chain, the
        # chain (evaluated against recorded health probes) decides which
        # adapter/model this dispatch pins - and the decision is receipted
        # into the audit chain before the spawn proceeds.
        role_policy = self._apply_provider_availability(role_name, tasks[0].id, role_policy)
        # Per-step CLI override (plan-file `cli:` field) wins over role-level
        # role_model_policy.provider, which in turn wins over the default
        # adapter. The string is treated as a provider/adapter identifier and
        # resolved via _infer_adapter_name_for_provider downstream.
        preferred_provider = tasks[0].cli or role_policy.get("provider")

        # Retry escalation (task_lifecycle._choose_retry_escalation) stamps
        # Claude tier names ("opus"/"sonnet"/"haiku") onto ``task.model``.
        # Those are escalation labels, NOT operator pins - when the operator
        # pinned this role's model via role_model_policy, a tier-stamped
        # retry model must not shadow the pin, or the retry is spawned with
        # e.g. model="opus" against a MiniMax endpoint (400 "unknown model
        # 'opus'", run-9 attempt-8). The ab-test escape hatch
        # (metadata["pinned_model"]) still marks a tier name as a genuine
        # pin. ``metadata`` may be ``None`` on older/partial constructions.
        task_metadata = tasks[0].metadata or {}
        task_model_is_pinned = bool(task_metadata.get("pinned_model"))
        task_model_is_tier_name = tasks[0].model in _CLAUDE_TIER_MODELS
        task_model_blocks_role_policy = bool(tasks[0].model) and (task_model_is_pinned or not task_model_is_tier_name)

        # Opt-in task-tier model map (#4854). Zero extraction when unset.
        effective_role_model, tier_decision_record = self._resolve_tier_model(tasks[0], role_policy)
        self._pending_tier_decision = tier_decision_record

        if not task_model_blocks_role_policy and effective_role_model:
            if tasks[0].model and tasks[0].model != effective_role_model:
                logger.info(
                    "Retry model decision for task %s (role=%s, retry_count=%s): "
                    "keeping operator role_model_policy model=%r, ignoring "
                    "tier-stamped task.model=%r (escalation label, not an operator pin)",
                    tasks[0].id,
                    tasks[0].role,
                    getattr(tasks[0], "retry_count", None),
                    effective_role_model,
                    tasks[0].model,
                )
            model_config = ModelConfig(
                model=effective_role_model,
                effort=role_policy.get("effort", base_config.effort),
                max_tokens=base_config.max_tokens,
                is_batch=base_config.is_batch,
            )
        elif not tasks[0].effort and role_policy.get("effort"):
            model_config = ModelConfig(
                model=base_config.model,
                effort=role_policy["effort"],
                max_tokens=base_config.max_tokens,
                is_batch=base_config.is_batch,
            )

        model_config, provider_name, routing_source = self._resolve_routing(
            tasks,
            model_config,
            role_policy,
            preferred_provider,
        )

        # Resolve an unpinned Claude tier against the run model or adapter
        # default before recording the selection. A step that repeats the
        # run adapter must keep the same run pin for role-template tiers.
        #
        # ``tasks[0].model`` is normally an operator pin and must be left
        # alone. But retry escalation (see defaults.py's escalation map) and
        # manager-created child tasks both stamp internal Claude tier names
        # ("opus"/"sonnet"/"haiku") onto ``task.model`` - those are not
        # operator pins, they're meaningless tier labels for a non-Claude
        # adapter. Treat a tier-named ``tasks[0].model`` as coercible too;
        # any other value (e.g. "MiniMax-M3") is a genuine pin and is left
        # untouched.
        #
        # Exception: callers that explicitly pin a tier name as a genuine
        # comparison point (e.g. ``bernstein ab-test --model-a opus
        # --model-b sonnet``) stamp ``metadata["pinned_model"] = True`` on
        # the task. Coercing both sides of an A/B test to the same adapter
        # default would silently collapse the comparison into A-vs-A, so
        # honor the pin and skip coercion. (``task_model_is_pinned`` /
        # ``task_model_is_tier_name`` are computed above, before the
        # role-policy model application.)
        if (
            not role_policy.get("model")
            and (not tasks[0].model or task_model_is_tier_name)
            and not task_model_is_pinned
            and (
                provider_name is None
                or (
                    self._default_model
                    and self._adapter_registry_name is not None
                    and adapter_name_for_provider(provider_name, "") == self._adapter_registry_name
                )
            )
        ):
            model_config = _coerce_model_for_non_claude_adapter(
                model_config,
                adapter_name=self._adapter.name(),
                adapter_default_model=self._default_model or getattr(self._adapter, "default_model", None),
            )
        elif (
            provider_name is not None
            and not role_policy.get("model")
            and task_model_is_tier_name
            and not task_model_is_pinned
        ):
            # role_model_policy pinned a *provider* for this role but no
            # *model* (e.g. ``role_model_policy: {backend: {provider:
            # qwen}}``). ``provider_name`` is therefore non-None here, which
            # made the branch above a no-op - the tier name stamped by the
            # heuristic selector or retry escalation (task_lifecycle stamps
            # "opus"/"sonnet" unconditionally, see task_lifecycle.py's retry
            # escalation) would otherwise reach a non-Claude adapter
            # literally (e.g. ``qwen -m opus``). Resolve which adapter this
            # provider actually maps to (read-only name lookup, no adapter
            # instantiation / role-policy enforcement side effects - see
            # ``_primary_adapter_supports_sampling``'s docstring for why
            # ``_get_adapter_by_name`` is avoided at this point in the spawn
            # path) and coerce against ITS default model, not
            # ``self._adapter``'s (the two can differ, e.g.
            # ``self._adapter=claude``, ``role_policy.provider=qwen``).
            resolved_adapter_name = self._infer_adapter_name_for_provider(provider_name, model_config.model)
            before_model = model_config.model
            model_config = _coerce_model_for_non_claude_adapter(
                model_config,
                adapter_name=resolved_adapter_name,
                adapter_default_model=self._default_model,
            )
            logger.info(
                "Provider-only role_policy coercion for role=%s: provider=%s -> "
                "resolved_adapter=%s, tier-stamped model=%r %s (task_model=%r, "
                "role_policy_provider=%r, role_policy_model=%r)",
                tasks[0].role,
                provider_name,
                resolved_adapter_name,
                before_model,
                f"coerced to {model_config.model!r}" if model_config.model != before_model else "left unchanged",
                tasks[0].model,
                role_policy.get("provider"),
                role_policy.get("model"),
            )

        logger.info(
            "Model selection for role=%s: model=%s effort=%s provider=%s source=%s "
            "role_policy_model=%s task_model=%s base_config_model=%s",
            tasks[0].role,
            model_config.model,
            model_config.effort,
            provider_name or self._adapter.name(),
            routing_source,
            role_policy.get("model"),
            tasks[0].model,
            base_config.model,
        )

        effective_adapter_name = self._infer_adapter_name_for_provider(provider_name, model_config.model)
        runtime_bridge = getattr(self, "_runtime_bridge", None)
        if runtime_bridge is not None:
            _enforce_spawner_role_policy(self, role=tasks[0].role, adapter_name=runtime_bridge.name())
        else:
            _enforce_spawner_role_policy(self, role=tasks[0].role, adapter_name=effective_adapter_name)
            in_process_mgr = getattr(self, "_in_process", None)
            if in_process_mgr is not None and getattr(self, "_backend", None) == AgentBackend.IN_PROCESS:
                in_proc_adapter = getattr(in_process_mgr, "_adapter", self._adapter)
                in_proc_name = _resolve_adapter_policy_name(self, in_proc_adapter)
                _enforce_spawner_role_policy(
                    self,
                    role=tasks[0].role,
                    adapter_name=in_proc_name,
                    adapter=in_proc_adapter,
                )
        if runtime_bridge is None:
            self._notify_cost_anomaly_spawn(tasks, model_config)
        provider_for_rate_limit = provider_name or effective_adapter_name
        # Local mock spawns simulate orchestration without calling external APIs;
        # only skip burst rate limiting when the resolved spawn target itself is mock.
        if effective_adapter_name != "mock" and provider_for_rate_limit != "mock":
            try:
                self._spawn_rate_limiter.acquire(provider_for_rate_limit)
            except SpawnRateLimitExceeded as exc:
                logger.warning(
                    "Spawn rate limit exceeded for provider '%s' -- retry in %.1fs",
                    exc.provider,
                    exc.retry_after_s,
                )
                raise SpawnError(
                    f"Spawn rate limit exceeded for provider '{exc.provider}'. Retry after {exc.retry_after_s:.1f}s."
                ) from exc

        # Check catalog for a specialist agent before building from templates
        role = tasks[0].role
        task_description = " ".join(t.description for t in tasks)
        catalog_agent: CatalogAgent | None = None
        if self._catalog is not None:
            catalog_agent = self._catalog.match(role, task_description)

        # Build session ID early so we can inject it into the prompt for signal checks
        session_id = f"{role}-{uuid.uuid4().hex[:8]}"

        # Lethal-trifecta structural check (orchestration-time).  See
        # bernstein.core.security.capability_matrix.  The adapter envelope
        # plus any catalog-declared tools form the chain we evaluate.
        self._enforce_lethal_trifecta(session_id, role, catalog_agent)

        # Build catalog system prompt, appending tool preferences when present
        catalog_system_prompt: str | None = None
        if catalog_agent and catalog_agent.system_prompt:
            catalog_system_prompt = catalog_agent.system_prompt
            if catalog_agent.tools:
                tools_hint = "\n\n## Preferred tools\nUse these tools when available: " + ", ".join(
                    f"`{t}`" for t in catalog_agent.tools
                )
                catalog_system_prompt = catalog_system_prompt + tools_hint

        # Compute per-task token budget from scope (use highest scope in batch)
        _scope_order = {"small": 0, "medium": 1, "large": 2}
        max_scope = max((t.scope.value for t in tasks), key=lambda s: _scope_order.get(s, 1))
        task_token_budget = self._max_tokens_per_task.get(max_scope, 0)

        # Batch execution mode: single task delegates to Claude Code /batch skill.
        # The outer agent handles decomposition, parallel subagent spawning, and
        # PR-per-unit creation internally, so Bernstein only needs one process.
        is_batch_mode = any(t.execution_mode == "batch" for t in tasks)

        # Render prompt (catalog system_prompt replaces role template when matched)
        bulletin_summary = self._bulletin.summary() if self._bulletin is not None else ""
        meta_messages = list(tasks[0].meta_messages)
        mailbox_section = self._render_mailbox_section(tasks)

        # Best-effort max_turns resolution for the turn-budget prompt nudge
        # (work/bernstein/m27-nudge-plan.md, Approach C MINIMAL). The
        # AUTHORITATIVE value for openai_agents spawns is resolved later,
        # inside OpenAIAgentsAdapter._build_manifest() (mcp_config override >
        # _resolve_max_turns()), which runs after this prompt is already
        # built - there is no Bernstein-owned hook to inject text into an
        # already-rendered prompt from there. So we mirror that same
        # precedence HERE, at prompt-build time, using a plain read (no
        # mutation of task/adapter state): explicit per-task override first,
        # then the same env-var/tuning-default resolver the runner itself
        # uses. This can diverge from the adapter's final value only if a
        # per-spawn mcp_config override is injected between here and the
        # adapter call (not done anywhere in this codebase today - see grep
        # for "mcp_config...max_turns" - so in practice they match for every
        # current call path).
        #
        # Explicit values follow the same max-over-tasks rule as the
        # explicit_max_turns threading in the spawn loop below, so the
        # prompt describes the same cap the adapter is handed. The
        # env/tuning fallback mirrors a resolver that ONLY the
        # openai_agents runner enforces; other adapters compute their own
        # turn budgets (e.g. the claude adapter's effort/scope-based
        # computation in _build_command), so applying the fallback there
        # would state a cap the adapter never enforces and would add the
        # budget section to every default spawn's prompt. Gate the
        # fallback to spawns resolved to the openai_agents adapter;
        # everything else renders the section only for an explicit
        # Task.max_turns. Default spawns on other adapters keep a
        # byte-identical prompt.
        _effective_max_turns = max((t.max_turns for t in tasks if t.max_turns is not None), default=None)
        _max_turns_source = "task.max_turns (explicit per-task override)"
        if _effective_max_turns is None:
            _budget_adapter_name = adapter_name_for_provider(provider_name, model_config.model)
            if _budget_adapter_name is None:
                from bernstein.adapters.openai_agents import OpenAIAgentsAdapter

                _spawns_turn_capped_runner = isinstance(self._adapter, OpenAIAgentsAdapter)
            else:
                _spawns_turn_capped_runner = _budget_adapter_name == "openai_agents"
            if _spawns_turn_capped_runner:
                try:
                    from bernstein.adapters.openai_agents_runner import _resolve_max_turns

                    _effective_max_turns = _resolve_max_turns()
                    _max_turns_source = (
                        "openai_agents_runner._resolve_max_turns "
                        "(env BERNSTEIN_MAX_TURNS / tuning.agent.max_turns / SDK default)"
                    )
                except Exception as exc:
                    logger.debug(
                        "Turn-budget prompt injection: _resolve_max_turns() unavailable for session=%s (%s); "
                        "prompt will omit the turn-budget section",
                        session_id,
                        exc,
                    )
                    _effective_max_turns = None
                    _max_turns_source = "unresolved (import/call failed)"
            else:
                _max_turns_source = "skipped (adapter does not enforce the openai_agents turn-cap resolver)"
        logger.info(
            "Turn-budget max_turns resolution for session=%s: value=%r source=%s",
            session_id,
            _effective_max_turns,
            _max_turns_source,
        )

        if is_batch_mode:
            # Use the first batch task as the primary task for the /batch prompt.
            # Multi-task batches with mode=batch are unusual but we handle them by
            # using the first task's goal as the primary directive.
            prompt = _render_batch_prompt(tasks[0])
            receipt = None
            logger.info(
                "Batch execution mode: spawning single agent with /batch prompt for task %s",
                tasks[0].id,
            )
        else:
            file_ownership = self._file_ownership_provider() if self._file_ownership_provider is not None else None
            prompt, receipt = _render_prompt_with_receipt(
                tasks,
                self._templates_dir,
                self._workdir,
                self._agency_catalog,
                spawner_config=getattr(self, "_config", None),
                catalog_system_prompt=catalog_system_prompt,
                context_builder=self._context_builder,
                session_id=session_id,
                bulletin_summary=bulletin_summary,
                token_budget=task_token_budget,
                meta_messages=meta_messages,
                max_turns=_effective_max_turns,
                mailbox_section=mailbox_section,
                file_ownership=file_ownership,
                model=model_config.model,
                context_policy=self._context_policy,
                agent_sees_host_paths=self._agent_sees_host_paths(),
            )

        agent_source = catalog_agent.source if catalog_agent else "built-in"
        if catalog_agent:
            logger.info(
                "Catalog agent '%s' (source=%s) selected for role '%s'",
                catalog_agent.name,
                catalog_agent.source,
                role,
            )
        # Determine isolation mode
        isolation_mode = IsolationMode.NONE
        if self._container_mgr is not None:
            isolation_mode = IsolationMode.CONTAINER
        elif self._use_worktrees:
            isolation_mode = IsolationMode.WORKTREE

        # Resolve the per-spawn response-style profile.
        # Resolution is deterministic (task metadata > role policy > seed
        # default > "balanced") and the rendered addendum flows to the
        # adapter via ``system_addendum`` - the rendered prompt itself is
        # untouched, so a spawn whose resolution lands on the neutral
        # "balanced" style (empty addendum) is byte-identical to a
        # pre-change spawn. The profile name and addendum hash are stamped
        # on the session and task metadata so the completion-time cost
        # ledger entry and the audit trail can attribute spend per profile.
        style_resolution = resolve_response_style(
            task_metadata=task_metadata,
            role_policy=role_policy,
            default_policy=self._role_model_policy.get("default") or {},
        )
        try:
            style_addendum = render_style_addendum(style_resolution.style, workdir=self._workdir)
        except ResponseStyleTemplateError as exc:
            raise SpawnError(
                f"Response-style profile {style_resolution.style!r} for role {role!r} "
                f"(source={style_resolution.source}) cannot be rendered: {exc}"
            ) from exc
        profile_content_sha = addendum_sha256(style_addendum)
        for _t in tasks:
            if isinstance(_t.metadata, dict):
                self._maybe_record_profile_transition(
                    task_id=_t.id,
                    session_id=session_id,
                    prev_profile=str(_t.metadata.get("response_profile") or ""),
                    prev_sha=str(_t.metadata.get("profile_content_sha256") or ""),
                    new_profile=style_resolution.style,
                    new_sha=profile_content_sha,
                )
                _t.metadata["response_profile"] = style_resolution.style
                _t.metadata["profile_content_sha256"] = profile_content_sha
        logger.info(
            "Response-style profile for role=%s: style=%s source=%s addendum_sha256=%s",
            role,
            style_resolution.style,
            style_resolution.source,
            profile_content_sha,
        )
        self._emit_response_profile_audit(
            task_ids=[t.id for t in tasks],
            style=style_resolution.style,
            source=style_resolution.source,
            profile_content_sha256=profile_content_sha,
        )

        # Capture endpoint identity at spawn time (issue #4908):
        # - adapter: the adapter that actually served this spawn
        # - model: the model that actually served this spawn
        # - base_url: the normalized endpoint base_url (api_key_env value excluded)
        # - endpoint_profile_name: the local_endpoints profile name when one applied
        # Role-model policy may specify endpoint overrides (base_url/api_key_env).
        # The model resolved here is the one the adapter actually runs.
        role_policy = self._role_model_policy.get(tasks[0].role) or {}
        endpoint_profile_name = role_policy.get("endpoint", "")
        endpoint_base_url = role_policy.get("base_url", "")
        # Strip the api_key_env value - only the variable name is acceptable, never its value
        api_key_env = role_policy.get("api_key_env", "")
        if api_key_env:
            # We keep the env var name reference but not its value
            pass
        # If profile is set, base_url from profile takes precedence; otherwise use resolved model's base_url
        resolved_endpoint_base_url = endpoint_base_url
        resolved_endpoint_profile_name = endpoint_profile_name
        resolved_endpoint_adapter_name = self._adapter.name()
        resolved_endpoint_model = model_config.model
        if (
            self._runtime_bridge is None
            and self._infer_adapter_name_for_provider(provider_name, model_config.model).lower() == "openclaw"
        ):
            resolved_endpoint_adapter_name = "openclaw"
            resolved_endpoint_base_url = self._openclaw_host_endpoint(model_config, endpoint_base_url)

        # Model-registry gate: the final model choice (router, role policy,
        # operator pin, override) is fully resolved here and no process has
        # started yet. A router failover inside the spawn loop below re-checks
        # whatever model it switches to.
        _registry_gated: set[tuple[str, str]] = set()
        _registry_provider_key = provider_name or self._adapter.name()
        self._enforce_model_registry_gate(
            session_id=session_id,
            tasks=tasks,
            model_config=model_config,
            provider_name=provider_name,
            adapter=self._adapter,
            routing_path="spawner",
        )
        _registry_gated.add((_registry_provider_key, model_config.model))

        # Executor admission (#4907).  The gate runs here rather than
        # beside the lethal-trifecta check above because the executor
        # identity it judges is sufficient for the legacy native preflight.
        # An injected registry instead needs the actual per-attempt subject
        # below, before the adapter action and outside its retry handlers.
        if self._policy_hook_registry is None:
            # Preserve the existing native-only preflight. Injected registries
            # use this same gate below once the actual attempt is fully bound;
            # the primary adapter must not refuse an authorized selected target.
            self._enforce_admission_policy(
                session_id=session_id,
                subject=AdmissionSubject(
                    role=role,
                    adapter=resolved_endpoint_adapter_name,
                    model=resolved_endpoint_model,
                    endpoint=resolved_endpoint_base_url,
                    sandbox=self._admission_sandbox_tier(isolation_mode),
                    task_type=getattr(tasks[0].task_type, "value", str(tasks[0].task_type)),
                ),
            )
        elif (unbound_transport := self._attachment_routing_refusal()) is not None:
            # These paths either own another backend or may fall back to a
            # different confinement boundary. Their execution subject is not
            # bound by the direct-adapter contract, so never bypass the hook.
            raise SpawnError(f"external admission cannot bind executor subject for {unbound_transport}")

        session = AgentSession(
            id=session_id,
            role=role,
            task_ids=[t.id for t in tasks],
            model_config=model_config,
            status="starting",
            provider=provider_name,
            agent_source=agent_source,
            isolation=isolation_mode.value,
            token_budget=task_token_budget,
            timeout_s=self._resolve_spawn_timeout(tasks),
            meta_messages=meta_messages,
            response_profile=style_resolution.style,
            profile_content_sha256=profile_content_sha,
            context_receipt=receipt.to_dict()["entries"] if receipt else [],
            # Endpoint identity fields (issue #4908)
            endpoint_adapter_name=resolved_endpoint_adapter_name,
            endpoint_model=resolved_endpoint_model,
            endpoint_base_url=resolved_endpoint_base_url,
            endpoint_profile_name=resolved_endpoint_profile_name,
        )

        # Zero-trust: issue a short-lived, task-scoped JWT for this agent.
        prompt = self._authenticate_agent(session, prompt)

        # Prompt size pre-check: estimate token count and reject or
        # truncate before spending a worktree + adapter spawn on an oversized prompt.
        from bernstein.core.prompt_precheck import PromptAction, check_prompt_size, truncate_prompt

        _precheck = check_prompt_size(prompt, model=model_config.model)
        if _precheck.action == PromptAction.REJECT:
            logger.error("Prompt too large for session %s: %s", session_id, _precheck.message)
            raise SpawnError(f"Prompt size pre-check failed: {_precheck.message}")
        elif _precheck.action == PromptAction.TRUNCATE:
            logger.warning(
                "Prompt exceeds 80%% of context window for session %s; truncating. %s",
                session_id,
                _precheck.message,
            )
            prompt = truncate_prompt(prompt, _precheck.safe_char_limit)

        # Determine working directory: repo-specific > worktree > shared workdir
        spawn_cwd = self._workdir
        worktree_repo_root = self._workdir.resolve()

        # If the task targets a specific repo in a multi-repo workspace,
        # use that repo's path as the working directory.
        task_repo = tasks[0].repo
        if task_repo is not None and self._workspace is not None:
            try:
                spawn_cwd = self._workspace.resolve_repo(task_repo)
                worktree_repo_root = spawn_cwd.resolve()
                logger.info("Task targets repo '%s', spawn cwd: %s", task_repo, spawn_cwd)
            except KeyError:
                logger.warning(
                    "Task repo '%s' not found in workspace, falling back to workdir",
                    task_repo,
                )

        worktree_mgr = self._worktree_manager_for_repo(worktree_repo_root)
        if self._use_worktrees and worktree_mgr is not None and not needs_git_worktree(tasks):
            # Artifact-mode batch (issue #2996): every task in it completes on
            # a signed lineage receipt, never a commit, so the session gets an
            # isolated plain directory instead of a git worktree - no checkout,
            # no agent branch, nothing to merge back. The warm pool is skipped
            # too: its slots are pre-provisioned git worktrees. The decision
            # itself lives in ``needs_git_worktree`` next to the completion
            # path's mode resolver, so allocation and completion cannot drift.
            try:
                spawn_cwd = create_artifact_workspace(worktree_repo_root, session_id)
            except OSError as exc:
                raise SpawnError(
                    f"Cannot create artifact workspace for agent {session_id}: {exc}. "
                    "Fix: remove the stale directory under .sdd/workspaces/ and retry"
                ) from exc
            self._artifact_workdirs[session_id] = spawn_cwd
        elif self._use_worktrees and worktree_mgr is not None:
            # Try acquiring a pre-provisioned worktree from the warm pool first.
            # This avoids the 5-15s ``git worktree add`` overhead on hot paths.
            #
            # Issue #1109: fresh-context retries bypass the warm pool so any
            # state baked into a pre-warmed worktree (cached prompt prefixes,
            # half-installed deps, leftover indexes) cannot leak across the
            # restart boundary.
            warm_pool = self._warm_pool
            warm_entry = warm_pool.claim_slot(role) if warm_pool is not None and not fresh_restart_on_retry else None
            # A slot with no worktree is not provisioned. `prepare_speculative_warm_pool`
            # (core/tasks/task_lifecycle.py) adds slots with `worktree_path=""`, and
            # `Path("")` is the orchestrator's cwd, i.e. the repository root: the agent
            # then runs at the root, switches the operator checkout to `agent/<session>`
            # and merges back into whatever branch that leaves checked out. Release the
            # slot and take the cold path, which the warm-pool design calls the safe
            # default.
            if warm_pool is not None and warm_entry is not None and not warm_entry.worktree_path:
                logger.warning(
                    "Warm pool slot %s for role=%s has no worktree; releasing it and spawning cold",
                    warm_entry.slot_id,
                    role,
                )
                warm_pool.release_slot(warm_entry.slot_id)
                warm_entry = None
            if warm_entry is not None:
                spawn_cwd = Path(warm_entry.worktree_path)
                self._worktree_paths[session_id] = spawn_cwd
                self._worktree_roots[session_id] = worktree_repo_root
                self._warm_pool_entries[session_id] = warm_entry
                logger.info(
                    "Using warm pool slot %s for session %s (role=%s)",
                    warm_entry.slot_id,
                    session_id,
                    role,
                )
            else:
                try:
                    spawn_cwd = worktree_mgr.create(session_id)
                    self._worktree_paths[session_id] = spawn_cwd
                    self._worktree_roots[session_id] = worktree_repo_root
                except WorktreeError as exc:
                    logger.warning(
                        "Worktree creation failed for session %s (%s), falling back to main workdir: %s",
                        session_id,
                        exc,
                        self._workdir,
                    )
                    spawn_cwd = self._workdir
                    self._worktree_paths[session_id] = self._workdir
                    self._worktree_roots[session_id] = worktree_repo_root

        # Leak guard (issue #2996): from here to the success return, any
        # exception that escapes this spawn - a sampling-params refusal, a
        # security-floor or admission refusal, a write-boundary error, an
        # adapter failure that exhausts its retries - must not orphan the
        # artifact-mode workspace allocated above. The cleanup pops the
        # session from its tracking map, so it is idempotent and a no-op
        # for sessions that allocated a git worktree (or nothing at all).
        try:
            # Manager/planning write-boundary preflight (#2793). Once the working
            # directory is resolved, refuse a planning agent that would run directly
            # in the operator checkout with no OS sandbox: prompt text is not a
            # boundary, and an ungated CLI adapter that ignores it writes straight
            # into the operator tree. A per-session worktree or an OS sandbox both
            # satisfy the boundary, so the default (worktree) flow is unaffected.
            _boundary_error = manager_write_boundary_error(
                role,
                spawn_cwd,
                self._workdir,
                has_os_sandbox=(
                    self._sandbox is not None or self._container_mgr is not None or self._sandbox_backend is not None
                ),
            )
            if _boundary_error is not None:
                raise SpawnError(_boundary_error)

            # Second write-boundary layer (#2793): a worktree cwd confines only
            # relative writes, so snapshot the operator checkout's untracked set
            # before the planning agent runs. Any untracked path that appears by
            # reap time (an absolute/`..` write an ungated adapter made past its
            # worktree) is swept in _sweep_manager_write_boundary. Snapshot only
            # for the write-boundary roles and never let it block a spawn.
            if role in _WRITE_BOUNDARY_ROLES:
                with suppress(Exception):
                    self._manager_write_baselines[session_id] = operator_tree_untracked(self._workdir)

            # Install the in-process verification-gate policy for this session so a
            # gate-capable adapter (Claude Code) can refuse a failing completion or
            # an out-of-scope write in-session (#2360). Fail-open: installing the
            # policy must never block a spawn, and the authoritative scheduler-side
            # gate runs regardless. The task's owned_files become the write
            # allowlist and its required evidence_producers the completion check.
            with suppress(Exception):
                from bernstein.core.security.hook_gate import policy_from_task_fields, write_policy

                gate_owned: list[str] = []
                gate_producers: list[dict[str, Any]] = []
                for gate_task in tasks:
                    gate_owned.extend(getattr(gate_task, "owned_files", []) or [])
                    gate_producers.extend(getattr(gate_task, "evidence_producers", []) or [])
                gate_policy = policy_from_task_fields(
                    session_id, owned_files=gate_owned, evidence_producers=gate_producers
                )
                if gate_policy.is_active:
                    write_policy(spawn_cwd, session_id, gate_policy)

            # Build per-task MCP config: auto-detected servers merged with base config
            effective_mcp = self._mcp_config
            if self._mcp_registry is not None:
                effective_mcp = self._mcp_registry.resolve_for_tasks(tasks, base_config=self._mcp_config)

            # Layer MCPManager servers on top (task-requested MCP servers)
            if self._mcp_manager is not None:
                # Collect MCP server names requested by tasks in this batch
                task_server_names: list[str] = []
                for t in tasks:
                    task_server_names.extend(t.mcp_servers)
                # Deduplicate while preserving order
                seen: set[str] = set()
                unique_names: list[str] = []
                for n in task_server_names:
                    if n not in seen:
                        seen.add(n)
                        unique_names.append(n)
                # Pass None to get all servers when no specific ones requested
                requested = unique_names or None
                effective_mcp = self._mcp_manager.build_mcp_config_for_task(
                    task_mcp_servers=requested,
                    base_config=effective_mcp,
                )
                # Validate that MCP servers are ready before spawning the agent.
                # A non-ready server is logged as a warning but does not block spawn
                # so that a single failing optional server does not halt all work.
                try:
                    from bernstein.core.mcp_readiness import validate_mcp_readiness

                    validate_mcp_readiness(
                        self._mcp_manager,
                        server_names=unique_names or None,
                        fail_on_error=False,
                    )
                except Exception:
                    logger.warning("MCP readiness probe raised unexpectedly (non-fatal)", exc_info=True)

            # Layer per-role endpoint overrides and mode-profile sampling params
            # onto the per-spawn config. Both feed the same ``SAMPLING_PARAM_KEYS``
            # slots the adapter manifest reads, and both are opt-in: absent config
            # leaves ``effective_mcp`` byte-identical to today. An explicit value
            # already present in ``mcp_config`` always wins over these derived
            # defaults, so operator-set overrides are never silently replaced.
            effective_mcp = self._apply_sampling_overrides(
                effective_mcp,
                role_policy=role_policy,
                model_config=model_config,
                tasks=tasks,
                provider_name=provider_name,
            )

            log_dir = spawn_cwd / ".sdd" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            preferred_log_path = log_dir / f"{session_id}.log"

            # Write a task-specific CLAUDE.md at the worktree root so the agent
            # inherits its assigned tasks, role constraints, owned file paths,
            # and context files instead of only the generic project CLAUDE.md
            # . The helper also marks the file as skip-worktree so
            # the override never lands in merge commits.
            _task_context_files = self._resolve_and_stamp_context_files(session, tasks, spawn_cwd)
            try:
                write_claude_md(
                    spawn_cwd,
                    tasks,
                    session_id=session_id,
                    role=role,
                    workdir=self._workdir,
                    context_files=_task_context_files or None,
                )
            except Exception as exc:  # pragma: no cover - best-effort, never blocks spawn
                logger.warning("Failed to write task-specific CLAUDE.md for %s: %s", session_id, exc)

            # Issue #1797: store, attest, and pin the operator's attachments
            # before the process launches. Unlike the context-file stamp above
            # this is not best-effort: an attachment that reaches the model
            # with no CAS bytes and no chain event behind it is precisely the
            # provenance gap the dispatch exists to close, so a failure here
            # aborts the spawn instead of running the worker unattested.
            _attachments = self._resolve_and_stamp_attachments(session, tasks, spawn_cwd)

            # Inject role-specific skills into the worktree before spawn so the
            # agent picks up orchestration protocol and role-specific instructions.
            # Skills survive context compaction and reduce prompt boilerplate.
            injected_skills_audit: list[dict[str, str]] = inject_skills(
                workdir=spawn_cwd,
                role=role,
                tasks=tasks,
                session_id=session_id,
                templates_dir=self._templates_dir,
                signals_workdir=self._workdir if self._agent_sees_host_paths() else None,
            )
            audit_snapshot: list[dict[str, str]] = injected_skills_audit or []
            session.injected_skills = copy.deepcopy(audit_snapshot)
            for _t in tasks:
                if isinstance(_t.metadata, dict):
                    _t.metadata["injected_skills"] = copy.deepcopy(audit_snapshot)
            _inject_scheduled_tasks(
                workdir=spawn_cwd,
                session_id=session_id,
                health_interval_minutes=_health_check_interval(tasks),
            )

            # Export a composition snapshot before any backend launch. The
            # optional callback supplies declarations, signing and storage;
            # no exported manifest is read as scheduling authority.
            if self._agent_manifest_exporter is not None:
                try:
                    session.agent_manifest_references = self._agent_manifest_exporter(session_id, prompt)
                except BaseException:
                    # No worker will be returned to reap this reservation.
                    # Claimed slots do not expire through the pool's TTL.
                    self._release_warm_pool_slot(session_id)
                    raise

            remote_spawned = False
            if self._runtime_bridge is not None:
                try:
                    self._bind_permission_rules(self._adapter)
                except SpawnError:
                    self._release_warm_pool_slot(session_id)
                    raise
                # Same capability gate as the local adapter loop below: the
                # bridge spawn request has no way to carry sampling/endpoint
                # overrides, so requesting them alongside a configured bridge
                # must fail loudly instead of running the task remotely with
                # provider defaults.
                _bridge_sampling_keys = tuple(
                    key
                    for key in SAMPLING_PARAM_KEYS
                    if effective_mcp is not None and effective_mcp.get(key) is not None
                )
                if _bridge_sampling_keys:
                    self._release_warm_pool_slot(session_id)
                    raise SamplingParamsRefusal(self._runtime_bridge.name(), _bridge_sampling_keys)
                try:
                    _enforce_spawner_role_policy(self, role=session.role, adapter_name=self._runtime_bridge.name())
                    remote_spawned = self._spawn_via_runtime_bridge(
                        session=session,
                        tasks=tasks,
                        prompt=prompt,
                        spawn_cwd=spawn_cwd,
                        model_config=model_config,
                        preferred_log_path=preferred_log_path,
                    )
                except RoleAdapterDenied:
                    self._release_warm_pool_slot(session_id)
                    raise
                except BridgeError as exc:
                    fallback_allowed = bool(self._runtime_bridge.config.extra.get("fallback_to_local", True))
                    if not fallback_allowed:
                        self._release_warm_pool_slot(session_id)
                        raise SpawnError(f"OpenClaw bridge rejected spawn for {session_id}: {exc}") from exc
                    logger.warning(
                        "OpenClaw bridge failed before acceptance for %s, falling back to local adapter: %s",
                        session_id,
                        exc,
                    )

            # Spawn via adapter with runtime provider/adapter failover.
            # This is critical for real-world rate-limit handling where a chosen
            # provider may fail at process-start time.
            #
            # In unattended mode, wrap the spawn with persistent retry
            # (exponential backoff + heartbeats) for rate-limit errors.
            from bernstein.core.rate_limit_tracker import (
                UnattendedRetryPolicy,
                is_unattended_mode,
            )

            _unattended_policy: UnattendedRetryPolicy | None = None
            if is_unattended_mode():
                _unattended_policy = UnattendedRetryPolicy()
                logger.info("Unattended mode: retry rate-limit errors with backoff")

            _unattended_max = _unattended_policy.max_retries if _unattended_policy is not None else 1
            _unattended_attempt = 0
            result: SpawnResult | None = None

            self._touch_prespawn_heartbeat(session_id)

            while True:
                # Remote spawn already succeeded - skip the local adapter loop entirely
                if remote_spawned:
                    break
                attempt_errors: list[str] = []
                disabled_providers: dict[str, bool] = {}
                attempted: set[tuple[str | None, str, str]] = set()
                max_attempts = max(1, len(self._router.state.providers) if self._router is not None else 1) + 2
                try:
                    while len(attempted) < max_attempts:
                        adapter_name = self._infer_adapter_name_for_provider(provider_name, model_config.model)
                        attempt_key = (provider_name, adapter_name, model_config.model)
                        if attempt_key in attempted:
                            break
                        attempted.add(attempt_key)

                        try:
                            target_adapter = self._get_adapter_by_name(adapter_name, role=session.role)
                            _enforce_spawner_role_policy(
                                self,
                                role=session.role,
                                adapter_name=adapter_name,
                                adapter=target_adapter,
                            )
                        except RoleAdapterDenied:
                            self._release_warm_pool_slot(session_id)
                            raise
                        except Exception as exc:
                            attempt_errors.append(f"{adapter_name}: {exc}")
                            break

                        # A failover that switched provider/model after the gate
                        # above must pass the registry too: refuse rather than
                        # start a model nobody admitted.
                        _registry_key = (provider_name or self._adapter.name(), model_config.model)
                        if _registry_key not in _registry_gated:
                            try:
                                self._enforce_model_registry_gate(
                                    session_id=session_id,
                                    tasks=tasks,
                                    model_config=model_config,
                                    provider_name=provider_name,
                                    adapter=target_adapter,
                                    routing_path="spawner_failover",
                                )
                            except SpawnError:
                                self._release_warm_pool_slot(session_id)
                                raise
                            _registry_gated.add(_registry_key)

                        # Fail loudly when sampling/endpoint overrides are
                        # requested for an adapter that does not declare the
                        # SUPPORTS_SAMPLING_PARAMS capability.  Silently
                        # dropping them would run the task with parameters the
                        # operator did not ask for, so this raises instead of
                        # falling through to provider failover.
                        openclaw_endpoint = None
                        sampling_config = effective_mcp
                        if target_adapter.name().lower() == "openclaw":
                            sampling_config = dict(effective_mcp or {})
                            configured_endpoint = sampling_config.pop("base_url", "")
                            credential = sampling_config.pop("api_key_env", None)
                            if not isinstance(configured_endpoint, str) or credential not in (
                                None,
                                OPENCLAW_API_KEY_ENV,
                            ):
                                raise SpawnError("OpenClaw requires its dedicated gateway credential and endpoint")
                            openclaw_endpoint = self._openclaw_host_endpoint(model_config, configured_endpoint)
                        ensure_sampling_params_supported(target_adapter, sampling_config)

                        # Security-floor spawn preflight (#2515): refuse a
                        # below-floor adapter binary before it receives task
                        # context, sealing a chain-anchored receipt for the
                        # verdict. Placed outside the inner spawn try/except so a
                        # refusal raises out of the spawn (hard stop) instead of
                        # falling through to alternate-provider failover.
                        self._preflight_adapter_security_floor(adapter_name)

                        # Receipt-gated admission (#2610): re-derive the adapter's
                        # conformance evidence and refuse one that cannot present
                        # a fresh, matching admission receipt, sealing a chain-
                        # anchored receipt for the decision either way. Same
                        # placement rationale as the floor preflight above.
                        self._preflight_adapter_admission(self._adapter_admission_key(adapter_name, provider_name))

                        # Capability-aware routing (#2663): anchor the profile hash
                        # the resolved adapter presents at dispatch so replay detects
                        # profile drift, and refuse with a signed receipt when the
                        # task's declared capability requirements outrun that profile.
                        # Same placement rationale as the floor preflight above: a
                        # refusal is a hard stop, not an alternate-adapter failover.
                        self._record_adapter_capability_selection(adapter_name, tasks)

                        # Per-attempt config so a failover to a different
                        # adapter never inherits another adapter's extras.
                        attempt_mcp = self._mcp_config_for_adapter(target_adapter, effective_mcp)
                        if openclaw_endpoint is not None:
                            attempt_mcp = {**(attempt_mcp or {}), "base_url": openclaw_endpoint}

                        # Wave 3 (per-agent instrumentation): tell the
                        # openai_agents runner subprocess which task it is
                        # working so its RunInstrumenter writes to
                        # .sdd/runs/<run_id>/tasks/<task_id>/agents/<agent_id>/
                        # instead of an "unknown" task bucket. Scoped to the
                        # openai_agents adapter only: other adapters pass
                        # mcp_config through to their own CLI flags verbatim,
                        # and a stray top-level "task_id" key there is an
                        # unnecessary risk for no benefit (those adapters are
                        # not instrumented in this wave).
                        if "openai_agents" in adapter_name and tasks:
                            attempt_mcp = dict(attempt_mcp or {})
                            attempt_mcp.setdefault("task_id", tasks[0].id)
                            # Bug fix (instrumentation audit, bug 3 - "4 of 9
                            # implement tasks have zero instrumentation"): this
                            # spawn can carry MULTIPLE tasks in one agent
                            # process (role-batched spawns / spawn_for_resume
                            # with a multi-task batch). Only tagging tasks[0].id
                            # meant every OTHER task in the batch got no
                            # instrumentation directory at all - the runner's
                            # singleton RunInstrumenter only ever knew about the
                            # first task. Pass the FULL id list so the runner
                            # can fan its JSONL writes out to every task's own
                            # agents/<agent_id>/ directory, not just the first.
                            all_task_ids = [t.id for t in tasks if getattr(t, "id", None)]
                            if len(all_task_ids) > 1:
                                attempt_mcp.setdefault("task_ids", all_task_ids)
                            logger.info(
                                "instrumentation task-id injection: adapter=%s primary_task_id=%s "
                                "batch_size=%d all_task_ids=%s",
                                adapter_name,
                                tasks[0].id,
                                len(tasks),
                                all_task_ids,
                            )

                        # Inline per-role council block
                        # (``role_model_policy.<role>.council``, parsed and
                        # validated by ``seed_parser._parse_council``): forward
                        # it so the runner manifest gets the same ``council``
                        # payload the ``model: councils/<name>.yaml`` file
                        # convention produces via ``_load_council_config``.
                        # Scoped to the openai_agents adapter only - its runner
                        # is the sole consumer of ``manifest.council``, and
                        # other adapters treat unknown top-level mcp_config
                        # keys as MCP server entries (see claude.py's
                        # bare-servers fallback). An operator-set
                        # ``mcp_config["council"]`` always wins (setdefault).
                        if "openai_agents" in adapter_name:
                            role_council = role_policy.get("council")
                            if isinstance(role_council, dict) and role_council:
                                attempt_mcp = dict(attempt_mcp or {})
                                attempt_mcp.setdefault("council", role_council)
                                logger.info(
                                    "spawn_for_tasks: role=%r inline role_model_policy council block "
                                    "forwarded into the runner manifest (candidates=%d)",
                                    tasks[0].role if tasks else None,
                                    len(role_council.get("candidates") or ()),
                                )

                        if self._policy_hook_registry is not None or openclaw_endpoint is not None:
                            endpoint = (
                                openclaw_endpoint
                                if openclaw_endpoint is not None
                                else (attempt_mcp or {}).get("base_url", "")
                            )
                            if not isinstance(endpoint, str):
                                raise SpawnError("external admission cannot bind a non-string endpoint")
                            try:
                                self._enforce_admission_policy(
                                    session_id=session_id,
                                    subject=AdmissionSubject(
                                        role=session.role,
                                        adapter="openclaw" if openclaw_endpoint is not None else target_adapter.name(),
                                        model=model_config.model,
                                        endpoint=endpoint,
                                        sandbox=self._admission_sandbox_tier(isolation_mode),
                                        task_type=getattr(tasks[0].task_type, "value", str(tasks[0].task_type)),
                                    ),
                                )
                            except SpawnError:
                                self._release_warm_pool_slot(session_id)
                                raise

                        # Policy refusal is outside every adapter retry handler:
                        # failure to authorize or audit B cannot select C instead.
                        spawned_in_process = self._in_process is not None and self._backend == AgentBackend.IN_PROCESS
                        direct_spawn = not (
                            spawned_in_process
                            or self._sandbox_session_routing_active()
                            or self._sandbox is not None
                            or self._container_mgr is not None
                        )
                        # Only direct subprocess spawns currently consume retry budgets.
                        _budget_mult = (
                            max(float(t.metadata.get("budget_multiplier", 1.0)) for t in tasks) if direct_spawn else 1.0
                        )
                        recording_adapter = target_adapter
                        recording_name = adapter_name
                        local_options = direct_spawn or spawned_in_process
                        _resolved_spawn_params: dict[str, Any] = {
                            "effort": model_config.effort,
                            "timeout_seconds": session.timeout_s or DEFAULT_TIMEOUT_SECONDS,
                        }
                        if spawned_in_process:
                            recording_adapter = getattr(self._in_process, "_adapter", self._adapter)
                            recording_name = _resolve_adapter_policy_name(self, recording_adapter)
                        elif direct_spawn:
                            _resolved_spawn_params.update(task_scope=max_scope, budget_multiplier=_budget_mult)
                        if local_options:
                            _resolved_spawn_params.update(_numeric_sampling(attempt_mcp))
                        if direct_spawn:
                            cap = _task_turn_override(target_adapter, tasks)
                            if cap is not None:
                                _resolved_spawn_params["explicit_max_turns"] = cap
                        # Before the ledger record: a refusal launches nothing.
                        try:
                            self._bind_permission_rules(recording_adapter)
                        except SpawnError:
                            self._release_warm_pool_slot(session_id)
                            raise
                        _spawn_call_record = (
                            self._begin_spawn_model_call(
                                session,
                                adapter=recording_adapter,
                                adapter_id=recording_name,
                                model=model_config.model,
                                parameters=_resolved_spawn_params,
                                input_text=prompt,
                                check_dispatch=partial(
                                    _check_dispatch_options, recording_adapter, _resolved_spawn_params
                                )
                                if local_options
                                else partial(_check_fixed_dispatch, _resolved_spawn_params),
                            )
                            if isinstance(getattr(self, "_workdir", None), Path)
                            else None
                        )
                        session.model_call_id = _spawn_call_record.id if _spawn_call_record is not None else ""
                        execution_options = (
                            _spawn_call_record.parameters
                            if local_options and _spawn_call_record is not None
                            else _resolved_spawn_params
                        )
                        attempt_model = (
                            replace(model_config, effort=execution_options["effort"]) if local_options else model_config
                        )
                        try:
                            # Apply OS-level resource limits to non-sandboxed spawns.
                            spawned_in_process = (
                                self._in_process is not None and self._backend == AgentBackend.IN_PROCESS
                            )
                            if spawned_in_process:
                                assert self._in_process is not None
                                in_proc_adapter = getattr(self._in_process, "_adapter", self._adapter)
                                in_proc_name = _resolve_adapter_policy_name(self, in_proc_adapter)
                                _enforce_spawner_role_policy(
                                    self,
                                    role=session.role,
                                    adapter_name=in_proc_name,
                                    adapter=in_proc_adapter,
                                )
                            self._notify_cost_anomaly_spawn(tasks, attempt_model)
                            target_adapter.set_resource_limits(self._resource_limits)
                            spawn_start = time.perf_counter()
                            if spawned_in_process:
                                assert self._in_process is not None
                                # In-process: run the adapter's subprocess via
                                # a thread inside the current Python process
                                fake_pid, actual_log_path = self._in_process.run(
                                    prompt=prompt,
                                    workdir=spawn_cwd,
                                    model_config=attempt_model,
                                    session_id=session_id,
                                    mcp_config=_dispatch_sampling(attempt_mcp, execution_options),
                                    timeout_seconds=execution_options["timeout_seconds"],
                                )
                                result = SpawnResult(pid=fake_pid, log_path=actual_log_path)
                            elif self._sandbox_session_routing_active():
                                # oai-002 phase 2: route exec through a
                                # SandboxSession (Docker, E2B, Modal,
                                # plugin) - either the shared session
                                # attached at construction or a per-spawn
                                # session provisioned from the attached
                                # backend (issue #2162).  The local-worktree
                                # backend is intentionally excluded so the
                                # existing direct-subprocess path keeps
                                # worker-wrapper / PID semantics intact.
                                result = self._spawn_via_sandbox_session(
                                    session_id=session_id,
                                    prompt=prompt,
                                    spawn_cwd=spawn_cwd,
                                    model_config=model_config,
                                    mcp_config=attempt_mcp,
                                    session=session,
                                    adapter=target_adapter,
                                    system_addendum=style_addendum,
                                )
                            elif self._sandbox is not None:
                                result = self._spawn_in_sandbox(
                                    session_id=session_id,
                                    prompt=prompt,
                                    spawn_cwd=spawn_cwd,
                                    model_config=model_config,
                                    mcp_config=attempt_mcp,
                                    session=session,
                                    adapter=target_adapter,
                                    task_scope=max_scope,
                                    system_addendum=style_addendum,
                                )
                            elif self._container_mgr is not None:
                                result = self._spawn_in_container(
                                    session_id=session_id,
                                    prompt=prompt,
                                    spawn_cwd=spawn_cwd,
                                    model_config=model_config,
                                    mcp_config=attempt_mcp,
                                    session=session,
                                    adapter=target_adapter,
                                    task_scope=max_scope,
                                    system_addendum=style_addendum,
                                )
                            else:
                                _extra_spawn_kwargs: dict[str, Any] = {}
                                _spawn_params = inspect.signature(target_adapter.spawn).parameters
                                if "explicit_max_turns" in execution_options:
                                    _extra_spawn_kwargs["explicit_max_turns"] = execution_options["explicit_max_turns"]
                                # Task identity for adapters that brand their
                                # output per task (log attribution, per-task
                                # behaviour). Grouped spawns are led by their
                                # first task, the same order the prompt lists
                                # them in.
                                if "task_id" in _spawn_params:
                                    _extra_spawn_kwargs["task_id"] = tasks[0].id
                                if "task_title" in _spawn_params:
                                    _extra_spawn_kwargs["task_title"] = tasks[0].title
                                if "task_titles" in _spawn_params:
                                    _extra_spawn_kwargs["task_titles"] = [t.title for t in tasks]
                                # Issue #1797: hand the attested attachments to the
                                # adapter. Only passed when something was declared,
                                # so an unattached spawn calls exactly the argument
                                # list it always did. A capable adapter inlines the
                                # bytes; an incapable one raises CapabilityRefusal
                                # from its own spawn() before launching a process.
                                # An adapter whose spawn() predates the parameter
                                # cannot carry them at all, and dropping them
                                # silently is the failure this wiring exists to
                                # remove - so that refuses here instead.
                                if _attachments is not None:
                                    if "multimodal_context" not in _spawn_params:
                                        raise AttachmentDispatchError(
                                            f"adapter {adapter_name!r} cannot carry attachments: its spawn() "
                                            "does not accept multimodal_context. Use a multimodal-capable "
                                            "adapter (claude, gemini) or drop the attachments."
                                        )
                                    _extra_spawn_kwargs["multimodal_context"] = _attachments.context
                                _owned_files = [f for t in tasks for f in t.owned_files]
                                if _owned_files and accepts_keyword(_spawn_params, "owned_files"):
                                    _extra_spawn_kwargs["owned_files"] = _owned_files
                                # Cacheable prefix extraction is deferred to adapters
                                # that support provider-specific caching.
                                result = target_adapter.spawn(
                                    prompt=prompt,
                                    workdir=spawn_cwd,
                                    model_config=attempt_model,
                                    session_id=session_id,
                                    mcp_config=_dispatch_sampling(attempt_mcp, execution_options),
                                    timeout_seconds=execution_options["timeout_seconds"],
                                    task_scope=execution_options["task_scope"],
                                    budget_multiplier=execution_options["budget_multiplier"],
                                    system_addendum=style_addendum,
                                    **_extra_spawn_kwargs,
                                )
                            spawn_duration = time.perf_counter() - spawn_start
                            agent_spawn_duration.labels(adapter=provider_name or adapter_name).observe(spawn_duration)
                            self._adapter_health.record_success(adapter_name, latency_ms=spawn_duration * 1000)
                            if provider_name is not None:
                                session.provider = provider_name
                            elif self._router and self._router.state.providers:
                                session.provider = adapter_name
                            else:
                                session.provider = None
                            session.model_vendor = getattr(recording_adapter, "model_vendor", "") or ""
                            session.model_config = attempt_model
                            if local_options:
                                session.timeout_s = execution_options["timeout_seconds"]
                            if openclaw_endpoint is not None:
                                session.endpoint_adapter_name = "openclaw"
                                session.endpoint_model = model_config.model
                                session.endpoint_base_url = openclaw_endpoint
                            break
                        except RateLimitError as exc:
                            self._finalize_failed_spawn_call(_spawn_call_record, session, exc)
                            attempt_errors.append(f"{adapter_name}: {exc}")
                            self._adapter_health.record_failure(adapter_name)
                            logger.warning(
                                "Rate-limit detected for provider=%s adapter=%s; retrying with alternate provider",
                                provider_name or adapter_name,
                                adapter_name,
                            )
                            if self._router is None or provider_name is None:
                                continue
                            provider_cfg = self._router.state.providers.get(provider_name)
                            if provider_cfg is not None:
                                provider_cfg.health.status = ProviderHealthStatus.RATE_LIMITED
                                if provider_name not in disabled_providers:
                                    disabled_providers[provider_name] = provider_cfg.available
                                provider_cfg.available = False
                            try:
                                decision = self._router.select_provider_for_task(tasks[0], base_config=model_config)
                                provider_name = decision.provider
                                model_config = decision.model_config
                            except RouterError:
                                provider_name = None
                        except (RoleAdapterDenied, WorkspaceProtectionError) as exc:
                            # Nothing was started, so this is no failure of the
                            # adapter or provider, and another one would not help.
                            if isinstance(exc, WorkspaceProtectionError):
                                self._finalize_failed_spawn_call(_spawn_call_record, session, exc)
                            self._release_warm_pool_slot(session_id)
                            raise
                        except Exception as exc:
                            self._finalize_failed_spawn_call(_spawn_call_record, session, exc)
                            categorized = classify_spawn_error(exc, provider=provider_name)
                            # Re-derive the failure reason from the runner's own
                            # per-session log instead of trusting str(exc), which
                            # for fast-exit-probe failures (adapters/base.py)
                            # only ever embeds the log's LAST LINE - see
                            # extract_error_aware_reason()'s module docstring
                            # and work/bernstein/proofs/d2/minimax/FAIL-NOTE.md.
                            diagnosed_reason = _diagnose_spawn_failure(session_id, spawn_cwd, adapter_name, exc)
                            attempt_errors.append(f"{adapter_name}: {diagnosed_reason}")

                            # Fail-fast for permanent and operator-fix errors - no
                            # point trying alternate providers when the binary is
                            # missing or credentials are invalid.
                            if categorized.retry_strategy in (
                                RetryStrategy.NO_RETRY,
                                RetryStrategy.RETRY_AFTER_FIX,
                            ):
                                logger.warning(
                                    "Spawn failure is non-retryable (strategy=%s session=%s adapter=%s): %s",
                                    categorized.retry_strategy.value,
                                    session_id,
                                    adapter_name,
                                    diagnosed_reason,
                                )
                                self._adapter_health.record_failure(adapter_name)
                                break

                            self._adapter_health.record_failure(adapter_name)
                            logger.warning(
                                "Agent spawn failed (session=%s provider=%s adapter=%s strategy=%s): %s",
                                session_id,
                                provider_name,
                                adapter_name,
                                categorized.retry_strategy.value,
                                diagnosed_reason,
                            )
                            if self._router is None or provider_name is None:
                                continue
                            provider_cfg = self._router.state.providers.get(provider_name)
                            if provider_cfg is not None:
                                self._router.update_provider_health(provider_name, success=False)
                                if provider_name not in disabled_providers:
                                    disabled_providers[provider_name] = provider_cfg.available
                                provider_cfg.available = False
                            try:
                                decision = self._router.select_provider_for_task(tasks[0], base_config=model_config)
                                provider_name = decision.provider
                                model_config = decision.model_config
                            except RouterError:
                                provider_name = None
                finally:
                    for prov, was_available in disabled_providers.items():
                        provider_cfg = self._router.state.providers.get(prov) if self._router is not None else None
                        if provider_cfg is not None:
                            provider_cfg.available = was_available

                if result is None:
                    error_text = "; ".join(attempt_errors) or "no viable spawn attempts"
                    if _unattended_policy is not None:
                        _unattended_attempt += 1
                        if _unattended_attempt < _unattended_max:
                            delay = _unattended_policy.next_delay(_unattended_attempt)
                            signals_dir = spawn_cwd / ".sdd" / "runtime" / "signals"
                            logger.warning(
                                "Unattended retry: cycle %d/%d, sleeping %.0fs",
                                _unattended_attempt,
                                _unattended_max,
                                delay,
                            )
                            _unattended_policy.wait_with_heartbeats(
                                session_id,
                                _unattended_attempt,
                                f"429 rate limit ({error_text})",
                                signals_dir=signals_dir,
                            )
                            # Reset provider availability for the retry
                            if self._router is not None:
                                for _p, _was_available in disabled_providers.items():
                                    _pcfg = self._router.state.providers.get(_p)
                                    if _pcfg is not None:
                                        _pcfg.available = _was_available
                            # Re-select provider for the retry
                            if self._router is not None and self._router.state.providers:
                                with suppress(RouterError):
                                    _decision = self._router.select_provider_for_task(
                                        tasks[0], base_config=model_config
                                    )
                                    provider_name = _decision.provider
                                    model_config = _decision.model_config
                            continue
                    # Release warm pool slot before raising so the pre-provisioned
                    # worktree is not permanently leaked (BUG-19). An
                    # artifact-mode session's plain workspace is removed by
                    # the surrounding leak guard as this raise propagates.
                    self._release_warm_pool_slot(session_id)
                    raise RuntimeError(f"All spawn attempts failed for session {session_id}: {error_text}")
                # Success - exit the retry loop
                break

            # Post-spawn session setup
            if result is not None:
                session.pid = result.pid
                session.pgid = None if spawned_in_process else _leader_pgid(result.pid)
                session.abort_reason = result.abort_reason
                session.abort_detail = result.abort_detail
                session.finish_reason = result.finish_reason
                if result.timeout_timer is not None:
                    session.timeout_timer = result.timeout_timer
                if result.log_path:
                    session.log_path = str(result.log_path)

            if session.status != "working":
                transition_agent(
                    session,
                    "working",
                    actor="spawner",
                    reason="agent process started",
                )
            if result is not None and result.proc is not None:
                self._procs[session_id] = result.proc  # type: ignore[assignment]
                # Register stdin pipe for real-time IPC (if available)
                proc_stdin = getattr(result.proc, "stdin", None)
                if proc_stdin is not None:
                    from bernstein.core.agents.agent_ipc import register_stdin_pipe

                    register_stdin_pipe(session_id, proc_stdin)

            if not remote_spawned and session.container_id is None and session.id not in self._sandbox_exec_handles:
                self._capture_session_execution(
                    session, in_process=spawned_in_process, adapter=target_adapter, spawn_result=result
                )

            self._persist_initial_trace(session, tasks)

            # Record persistent-agent step for each task if adapter is persistent
            for _t in tasks:
                record_persistent_agent_step(self._workdir / ".sdd", _t.id, adapter_name)

            get_plugin_manager().fire_agent_spawned(
                session_id=session.id, role=session.role, model=session.model_config.model
            )
            return session
        except BaseException:
            cleanup_artifact_workspace(session_id, artifact_workdirs=self._artifact_workdirs)
            raise

    def _resolve_and_stamp_context_files(
        self,
        session: AgentSession,
        tasks: list[Task],
        root: Path,
    ) -> list[str]:
        """Content-address declared context files at dispatch onto *session*.

        Issue #3375: shared by the fresh-spawn and crash-resume paths so a
        resumed worker's declared context is recorded exactly like a fresh
        one's - resume goes straight to the adapter and previously bypassed
        this flow entirely, silently dropping the declaration from the run
        record. Resolution runs against *root*, the worktree the worker
        actually reads the files from; on resume that pins the bytes as they
        exist after the crashed agent's edits. An unresolvable path is
        recorded in its declared position with a reason code and a log
        warning - never skipped, and never a spawn abort. The stamped
        entries are what ``_record_spawned_events`` journals as the
        ``context.files_attached`` event next to ``agent_spawned``.

        Returns the declared list so both paths can hand it to
        ``write_claude_md``.
        """
        declared = collect_declared_context_files(tasks)
        if declared:
            session.context_attachments = resolve_context_attachments(root=root, declared=declared)
            for entry in session.context_attachments:
                if entry["reason_code"]:
                    logger.warning(
                        "Context file %s for session %s did not resolve (%s); recorded with reason code",
                        entry["path"],
                        session.id,
                        entry["reason_code"],
                    )
        return declared

    def _attachment_routing_refusal(self) -> str | None:
        """Name the active execution path that cannot carry attachments.

        Only the direct-subprocess path reaches ``adapter.spawn()`` with a
        ``multimodal_context``; the capable adapters inline the encoded bytes
        into the prompt from inside that call. Every other route either
        renders its own command from a prompt file (container, sandbox) or
        speaks a protocol with no attachment slot (runtime bridge,
        in-process), so an attachment handed to them would be dropped
        between the audit-chain event and the model. Returns ``None`` when
        the spawn is on the path that carries them.
        """
        if self._in_process is not None and self._backend == AgentBackend.IN_PROCESS:
            return "the in-process backend"
        if self._runtime_bridge is not None:
            return f"the {self._runtime_bridge.name()} runtime bridge"
        if self._sandbox_session_routing_active():
            return "a sandbox session"
        if self._sandbox is not None:
            return "a Docker/Podman sandbox"
        if self._container_mgr is not None:
            return "a container"
        return None

    def _bind_permission_rules(self, adapter: CLIAdapter, *, direct: bool = False) -> None:
        """Give *adapter* the project's ``permission_rules:``, or refuse the spawn.

        A deny or ask rule the spawn path cannot apply to a tool call stops the
        spawn: running would let the operator believe in a rule that is not
        there.

        Args:
            adapter: The adapter that will launch the agent.
            direct: The caller launches through ``adapter.spawn`` itself, so a
                configured container, sandbox or bridge does not apply.

        Raises:
            SpawnError: When a rule is malformed or cannot be applied.
        """
        workdir = getattr(self, "_workdir", None)
        if not isinstance(workdir, Path):
            return
        try:
            rules = require_permission_rules(workdir)
        except PermissionRulesError as exc:
            raise SpawnError(str(exc)) from exc
        capable = getattr(adapter, "enforces_permission_rules", False) is True
        blocking = blocking_rule_ids(rules)
        if blocking:
            route: str | None = None
            if not direct:
                if self._runtime_bridge is not None:
                    route = f"the {self._runtime_bridge.name()} runtime bridge"
                elif self._sandbox_session_routing_active():
                    route = "a sandbox session"
                elif self._sandbox is not None:
                    route = "a Docker/Podman sandbox"
                elif self._container_mgr is not None:
                    route = "a container"
            if route is not None or not capable:
                raise SpawnError(
                    f"Cannot apply {workdir / '.bernstein' / 'rules.yaml'}: permission rule "
                    f"'{blocking[0]}' needs a tool call to be stopped, and "
                    f"{route or f'adapter {adapter.name()!r}'} cannot do that. Use the claude "
                    "adapter without container or sandbox isolation, or remove the deny and ask rules."
                )
        if capable:
            adapter.set_permission_rules(rules, workdir)

    def _resolve_and_stamp_attachments(
        self,
        session: AgentSession,
        tasks: list[Task],
        worktree_path: Path,
    ) -> DispatchedAttachments | None:
        """Dispatch declared attachments for this spawn (issue #1797).

        Collects the run-level ``--attach`` list and any plan-declared
        ``Task.attachments``, stores the bytes in the run's CAS, appends a
        ``multimodal.attach`` event pinned to *worktree_path*, and stamps the
        resulting digests onto the session and its tasks so the completion
        path can carry them into the artefact's lineage receipt and the resume
        path can resolve the same bytes back.

        Returns the dispatch record, or ``None`` when nothing was declared -
        in which case no CAS directory, no chain event, and no adapter
        argument are produced, leaving an unattached spawn exactly as it was.

        Raises:
            AttachmentDispatchError: Attachments were declared but this
                spawn is routed through an execution path that cannot carry
                them (see :meth:`_attachment_routing_refusal`). The check
                runs before anything is written, so a refused spawn leaves
                no orphan blob or attach event behind.
        """
        declared = collect_declared_attachments(tasks)
        if not declared:
            return None

        refusal = self._attachment_routing_refusal()
        if refusal is not None:
            raise AttachmentDispatchError(
                f"--attach is not supported when agents run via {refusal}: that path builds its own "
                "command instead of calling the adapter's spawn(), so the attachment bytes would "
                "never reach the model. Re-run without the attachments, or without that isolation mode."
            )

        dispatched = dispatch_for_spawn(
            declared=declared,
            session_id=session.id,
            worktree_path=worktree_path,
            run_root=self._workdir,
        )
        stamp_dispatch(session, tasks, dispatched)
        return dispatched

    def _resolve_and_stamp_injected_skills(self, session: AgentSession, tasks: list[Task]) -> None:
        """Carry the injected-skill audit set forward on resume (issue #3382).

        inject_skills() is never called again on resume - the preserved
        worktree already has .claude/skills/ written by the original spawn
        (only the protocol skills are re-rendered, after this call).
        The audit trail is therefore carried from the crashed session's
        task metadata (stamped there by _spawn_for_tasks_internal, see
        :4173) rather than recomputed.

        Known limitation: if the orchestrator process itself restarts
        between the original spawn and this resume call (not just the
        crashed agent), task.metadata is only as fresh as the last
        persisted write - the same limitation context_attachments has.
        We degrade to an explicit 'unknown_provenance' record rather than
        silently claiming an empty set, since the skill files are still
        physically present in the worktree even if we've lost the record
        of exactly which digests they correspond to.
        """
        source_record = tasks[0].metadata.get("injected_skills") if tasks else None
        if not source_record:
            logger.warning(
                "No injected_skills provenance found on resume for tasks %s; "
                "worktree may still contain skill files from the original spawn",
                [t.id for t in tasks],
            )
            session.injected_skills = [
                {
                    "template_name": "",
                    "version": "",
                    "pre_render_digest": "",
                    "rendered_digest": "",
                    "trigger_source": "unknown",
                    "source": "resume-preserved",
                    "status": "unknown_provenance",
                }
            ]
            return

        carried = copy.deepcopy(source_record)
        for record in carried:
            record["source"] = "resume-preserved"

        session.injected_skills = carried
        for t in tasks:
            if isinstance(t.metadata, dict):
                t.metadata["injected_skills"] = copy.deepcopy(carried)

    def _refresh_resumed_skills(self, session: AgentSession, tasks: list[Task], worktree_path: Path) -> None:
        """Point the inherited protocol skills at the resuming session and tasks.

        The earlier session's signal files are left alone: its process may
        still be reading them.
        """
        records = refresh_protocol_skills(
            workdir=worktree_path,
            session_id=session.id,
            tasks=tasks,
            templates_dir=self._templates_dir,
            # A resumed agent is always started on the host.
            signals_workdir=self._workdir,
        )
        if not records:
            return
        rewritten = {r["template_name"] for r in records}
        session.injected_skills = [
            r for r in session.injected_skills if r.get("template_name") not in rewritten
        ] + records
        for t in tasks:
            if isinstance(t.metadata, dict):
                t.metadata["injected_skills"] = copy.deepcopy(session.injected_skills)

    def _refresh_resumed_claude_md(
        self, session: AgentSession, tasks: list[Task], worktree_path: Path, context_files: list[str]
    ) -> None:
        """Rewrite an inherited task CLAUDE.md for the resuming session.

        It names the session's tasks and the only branch to work on, and the
        hand-over renames that branch. Only a file that is still exactly what
        ``write_claude_md`` made is replaced. Best-effort: never stops a resume.
        """
        try:
            if claude_md_origin(worktree_path / "CLAUDE.md") != "generated":
                return
            write_claude_md(
                worktree_path,
                tasks,
                session_id=session.id,
                role=session.role,
                workdir=self._workdir,
                context_files=context_files or None,
            )
        except Exception as exc:
            logger.warning("Failed to rewrite task-specific CLAUDE.md for %s: %s", session.id, exc)

    @agent_token_scope()
    def spawn_for_resume(
        self,
        tasks: list[Task],
        *,
        worktree_path: Path,
        changed_files: list[str],
    ) -> AgentSession:
        """Spawn a new agent to resume work in a crashed agent's worktree.

        Builds a prompt that includes context about the previous crash and the
        files already modified, then spawns the agent in the preserved worktree
        directory instead of creating a new one.

        Args:
            tasks: Batch of tasks (same role) to resume.
            worktree_path: Path to the preserved worktree from the crashed agent.
            changed_files: Files already modified by the crashed agent.

        Returns:
            AgentSession with PID and metadata populated.
        """
        if not tasks:
            raise ValueError("Cannot resume with empty task list")
        if getattr(self, "_policy_hook_registry", None) is not None:
            raise SpawnError("external admission cannot bind executor subject for crash resume")

        # Sovereign posture drift gate (#2518): the resume path goes straight to
        # the adapter without ``_spawn_for_tasks_internal``, so it must apply the
        # same gate or a sovereign run could resume an agent after the posture
        # drifted. A hard stop (``PostureDriftRefusal``), same as the main path.
        self._preflight_posture_drift()
        resume_adapter = self._adapter
        resume_adapter_name = getattr(self, "_adapter_registry_name", None) or resume_adapter.name()
        for resume_role in dict.fromkeys(t.role for t in tasks):
            _enforce_spawner_role_policy(
                self,
                role=resume_role,
                adapter_name=resume_adapter_name,
                adapter=resume_adapter,
            )

        self._bind_permission_rules(resume_adapter, direct=True)

        # Build resume context prefix
        files_list = "\n".join(f"  - {f}" for f in changed_files) if changed_files else "  (none)"
        resume_header = (
            "## Crash recovery\n"
            "The previous agent assigned to this task crashed. "
            "Continue from where it left off.\n"
            f"Files already modified by the previous agent:\n{files_list}\n\n"
        )

        metrics_dir = self._workdir / ".sdd" / "metrics"
        # Same role-policy fallback as the main spawn path: a role-policy-only
        # config (no run-level default_model) must not fail heuristic routing.
        _policy_preview = self._role_model_policy.get(tasks[0].role) or self._role_model_policy.get("default") or {}
        model_config = _select_batch_config(
            tasks,
            templates_dir=self._templates_dir,
            metrics_dir=metrics_dir if metrics_dir.exists() else None,
            workdir=self._workdir,
            default_model=self._default_model or _policy_preview.get("model"),
        )
        # Mirror the model-resolution step from the fresh-spawn path so that
        # role_model_policy.model overrides (tier-model resolution, effort
        # mapping) are applied to the resume session's model_config too.
        _task_metadata = tasks[0].metadata or {}
        _task_model_is_pinned = bool(_task_metadata.get("pinned_model"))
        # Resume uses the run adapter even if the original task selected a
        # different CLI. Keep the resume role model in that case unless the
        # task carries an explicit metadata pin.
        _task_cli = (tasks[0].cli or "").strip()
        _same_adapter = (
            _task_cli in ("", _AUTO_CLI_SENTINEL) or adapter_name_for_provider(_task_cli, "") == resume_adapter_name
        )
        _task_model_blocks_role_policy = bool(tasks[0].model) and (
            _task_model_is_pinned or (_same_adapter and tasks[0].model not in _CLAUDE_TIER_MODELS)
        )
        _effective_role_model, _tier_decision_record = self._resolve_tier_model(tasks[0], _policy_preview)
        if not _task_model_blocks_role_policy and _effective_role_model:
            model_config = ModelConfig(
                model=_effective_role_model,
                effort=_policy_preview.get("effort", model_config.effort),
                max_tokens=model_config.max_tokens,
                is_batch=model_config.is_batch,
            )
        elif not tasks[0].effort and _policy_preview.get("effort"):
            model_config = ModelConfig(
                model=model_config.model,
                effort=_policy_preview["effort"],
                max_tokens=model_config.max_tokens,
                is_batch=model_config.is_batch,
            )
        # Resolve a retry or template tier against the run pin before the
        # session and model-call ledger capture it, just as on first spawn.
        if self._default_model and not _effective_role_model and not _task_model_is_pinned:
            model_config = _coerce_model_for_non_claude_adapter(
                model_config,
                adapter_name=resume_adapter_name,
                adapter_default_model=self._default_model,
            )
        self._notify_cost_anomaly_spawn(tasks, model_config)
        role = tasks[0].role
        session_id = f"{role}-resume-{uuid.uuid4().hex[:8]}"

        # Resume goes straight to ``resume_adapter``; gate its model like the
        # fresh-spawn path does, before any process starts.
        self._enforce_model_registry_gate(
            session_id=session_id,
            tasks=tasks,
            model_config=model_config,
            provider_name=None,
            adapter=resume_adapter,
            routing_path="spawner_resume",
        )

        meta_messages = ["This is a crash recovery session. Continue from where the previous agent left off."]

        # Same best-effort max_turns resolution as spawn_for_tasks() above
        # (work/bernstein/m27-nudge-plan.md) - crash-recovery sessions are
        # exactly the kind of short, tightly-budgeted resume where a model
        # exploring instead of finishing is most costly.
        #
        # Resume spawns go straight to ``resume_adapter`` (no provider
        # routing below), so the env/tuning fallback - which only the
        # openai_agents runner enforces - applies only when that adapter
        # is the openai_agents one. See the matching gate and rationale in
        # spawn_for_tasks() above.
        _resume_max_turns = max((t.max_turns for t in tasks if t.max_turns is not None), default=None)
        if _resume_max_turns is None:
            from bernstein.adapters.openai_agents import OpenAIAgentsAdapter

            if isinstance(resume_adapter, OpenAIAgentsAdapter):
                try:
                    from bernstein.adapters.openai_agents_runner import _resolve_max_turns

                    _resume_max_turns = _resolve_max_turns()
                except Exception as exc:
                    logger.debug(
                        "Turn-budget prompt injection: _resolve_max_turns() unavailable for resume session=%s (%s)",
                        session_id,
                        exc,
                    )
                    _resume_max_turns = None
        logger.info(
            "Turn-budget max_turns resolution for resume session=%s: value=%r",
            session_id,
            _resume_max_turns,
        )

        prompt, receipt = _render_prompt_with_receipt(
            tasks,
            self._templates_dir,
            self._workdir,
            self._agency_catalog,
            spawner_config=getattr(self, "_config", None),
            context_builder=self._context_builder,
            session_id=session_id,
            meta_messages=meta_messages,
            max_turns=_resume_max_turns,
            mailbox_section=self._render_mailbox_section(tasks),
            model=model_config.model,
            context_policy=self._context_policy,
        )
        # Prepend crash recovery context
        prompt = resume_header + prompt

        session = AgentSession(
            id=session_id,
            role=role,
            task_ids=[t.id for t in tasks],
            model_config=model_config,
            model_vendor=getattr(resume_adapter, "model_vendor", "") or "",
            status="starting",
            timeout_s=self._resolve_spawn_timeout(tasks),
            context_receipt=receipt.to_dict()["entries"],
            # Endpoint identity fields (issue #4908) - resume resolves the
            # same way the primary spawn path does: role policy overrides
            # the adapter and model that actually serve this spawn.
            endpoint_adapter_name=resume_adapter.name(),
            endpoint_model=model_config.model,
            endpoint_base_url=_policy_preview.get("base_url", ""),
            endpoint_profile_name=_policy_preview.get("endpoint", ""),
        )
        prompt = self._authenticate_agent(session, prompt)

        # Record declared context on resume exactly like a fresh spawn
        # (#3375): the resumed worker reads its context from the preserved
        # worktree, so the attachment set must be re-resolved against it for
        # the run journal to pin the bytes this session actually sees,
        # including any edits the crashed agent made to the declared files.
        context_files = self._resolve_and_stamp_context_files(session, tasks, worktree_path)
        self._resolve_and_stamp_injected_skills(session, tasks)
        # Issue #1797: rebuild the attachment context from CAS rather than
        # re-reading the operator's files. The crashed agent may have edited
        # or deleted them, and the bytes the chain attests -- not whatever is
        # on disk now -- are what the original turn sent. The read goes
        # through the worktree-pinned, authenticated resolver, so a resume
        # that somehow lands in another worktree gets nothing.
        _resume_attachments = rebuild_context_for_resume(
            tasks=tasks,
            worktree_path=worktree_path,
            run_root=self._workdir,
        )

        _scope_order = {"small": 0, "medium": 1, "large": 2}
        resume_scope = max((t.scope.value for t in tasks), key=lambda s: _scope_order.get(s, 1))
        # Same task-identity forwarding as the primary spawn path: a resumed
        # agent must attribute its output to the task it continues.
        _resume_extra: dict[str, Any] = {}
        _resume_params = inspect.signature(resume_adapter.spawn).parameters
        accepts_extra = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _resume_params.values())
        resume_options: dict[str, Any] = {
            "effort": model_config.effort,
            "timeout_seconds": session.timeout_s or DEFAULT_TIMEOUT_SECONDS,
            "task_scope": resume_scope,
        }
        if accepts_extra or "budget_multiplier" in _resume_params:
            resume_options["budget_multiplier"] = 1.0
        cap = _task_turn_override(resume_adapter, tasks)
        if cap is not None:
            resume_options["explicit_max_turns"] = cap
        if "task_id" in _resume_params:
            _resume_extra["task_id"] = tasks[0].id
        if "task_title" in _resume_params:
            _resume_extra["task_title"] = tasks[0].title
        if "task_titles" in _resume_params:
            _resume_extra["task_titles"] = [t.title for t in tasks]
        _owned_files = [f for t in tasks for f in t.owned_files]
        if _owned_files and accepts_keyword(_resume_params, "owned_files"):
            _resume_extra["owned_files"] = _owned_files
        if _resume_attachments is not None:
            if "multimodal_context" not in _resume_params:
                raise AttachmentDispatchError(
                    f"adapter {resume_adapter.name()!r} cannot carry attachments on resume: its "
                    "spawn() does not accept multimodal_context."
                )
            _resume_extra["multimodal_context"] = _resume_attachments
        # Issue #3565: a resumed agent goes straight to ``resume_adapter``
        # (no ``_spawn_for_tasks_internal``), so it used to skip the
        # response-style resolution that path performs and the resumed
        # process never received ``system_addendum`` - the channel that
        # carries the completion/heartbeat instructions. A crashed-then-
        # resumed agent could therefore run to completion but never be
        # seen to finish. Resolve the same way the primary spawn path
        # does (task metadata > role policy > seed default > "balanced")
        # so a resumed spawn gets the same protocol instructions a fresh
        # one would.
        _resume_style = resolve_response_style(
            task_metadata=tasks[0].metadata or {},
            role_policy=_policy_preview,
            default_policy=self._role_model_policy.get("default") or {},
        )
        try:
            _resume_addendum = render_style_addendum(_resume_style.style, workdir=self._workdir)
        except ResponseStyleTemplateError as exc:
            raise SpawnError(
                f"Response-style profile {_resume_style.style!r} for role {role!r} "
                f"(source={_resume_style.source}) cannot be rendered on resume: {exc}"
            ) from exc
        # The resumed agent continues the replaced agent's worktree under this
        # session's own name: the merge, the merge gates and cleanup look for
        # a session's work at ``.sdd/worktrees/<session_id>`` on
        # ``agent/<session_id>``, so a worktree left under the old name would
        # be gated against the repository root and merged from a branch that
        # does not exist. Everything above read the worktree under its old
        # name (the attachment pin is that path), so the hand-over happens
        # only now, and is undone if the agent does not start so the next
        # resume still finds the worktree where it was preserved.
        if self._agent_manifest_exporter is not None:
            session.agent_manifest_references = self._agent_manifest_exporter(session_id, prompt)

        preserved_path = worktree_path
        owner = next((m for m in self._worktree_managers.values() if m.owns(preserved_path)), None)
        if owner is not None:
            try:
                worktree_path = owner.adopt(preserved_path, session_id)
            except WorktreeError as exc:
                raise SpawnError(
                    f"Cannot hand preserved worktree {preserved_path} to resume session {session_id}: {exc}"
                ) from exc
        self._refresh_resumed_skills(session, tasks, worktree_path)
        self._refresh_resumed_claude_md(session, tasks, worktree_path, context_files)
        from bernstein.core.cost.model_call_ledger import begin_adapter_call, finalize_session_model_call_on_cleanup

        try:
            record = begin_adapter_call(
                self._workdir / ".sdd",
                adapter=resume_adapter,
                capability_id=f"agent.{session.role}" if session.role else "agent.spawn",
                adapter_id=resume_adapter.name(),
                model=model_config.model,
                parameters=resume_options,
                check_dispatch=lambda normalized: _check_dispatch_options(
                    resume_adapter,
                    resume_options,
                    normalized,
                    accepts_sampling=accepts_extra or "mcp_config" in _resume_params,
                ),
                input_text=prompt,
            )
            session.model_call_id = record.id
            execution_options = record.parameters
            attempt_model = replace(model_config, effort=execution_options["effort"])
            for key in ("budget_multiplier", "explicit_max_turns"):
                if key in execution_options:
                    _resume_extra[key] = execution_options[key]
            sampling = _numeric_sampling(execution_options)
            if sampling:
                _resume_extra["mcp_config"] = sampling
            result = resume_adapter.spawn(
                prompt=prompt,
                workdir=worktree_path,
                model_config=attempt_model,
                session_id=session_id,
                timeout_seconds=execution_options["timeout_seconds"],
                task_scope=execution_options["task_scope"],
                system_addendum=_resume_addendum,
                **_resume_extra,
            )
            session.model_config = attempt_model
            session.timeout_s = execution_options["timeout_seconds"]
        except BaseException as exc:
            finalize_session_model_call_on_cleanup(
                self._workdir / ".sdd", session, error=f"{type(exc).__name__}: {exc}"
            )
            if owner is not None and worktree_path != preserved_path:
                try:
                    owner.adopt(worktree_path, preserved_path.name)
                except WorktreeError as undo_exc:
                    logger.error(
                        "Resume session %s did not start and its worktree %s could not be handed back to %s: %s",
                        session_id,
                        worktree_path,
                        preserved_path,
                        undo_exc,
                    )
            raise
        if owner is not None:
            self._worktree_roots[session_id] = owner.repo_root
        session.pid = result.pid
        session.pgid = _leader_pgid(result.pid)
        session.abort_reason = result.abort_reason
        session.abort_detail = result.abort_detail
        session.finish_reason = result.finish_reason
        if result.timeout_timer is not None:
            session.timeout_timer = result.timeout_timer

        # Touch heartbeat on resume spawn (same rationale as main spawn path)
        self._touch_prespawn_heartbeat(session_id)

        transition_agent(session, "working", actor="spawner", reason="agent process started in worktree")
        if result.log_path:
            session.log_path = str(result.log_path)
        if result.proc is not None:
            self._procs[session_id] = result.proc  # type: ignore[assignment]

        self._capture_session_execution(session, in_process=False, adapter=resume_adapter, spawn_result=result)
        self._persist_initial_trace(session, tasks)

        # Track worktree so reap_completed_agent can merge+clean up
        self._worktree_paths[session_id] = worktree_path

        # Record persistent-agent step for each task if adapter is persistent
        for _t in tasks:
            record_persistent_agent_step(self._workdir / ".sdd", _t.id, resume_adapter.name())

        return session

    def _spawn_in_container(
        self,
        *,
        session_id: str,
        prompt: str,
        spawn_cwd: Path,
        model_config: ModelConfig,
        mcp_config: dict[str, Any] | None,
        session: AgentSession,
        adapter: CLIAdapter,
        task_scope: str = "medium",
        system_addendum: str = "",
    ) -> SpawnResult:
        """Spawn an agent inside a container.

        Builds the adapter command, then runs it inside a container
        managed by the ContainerManager.  Falls back to direct subprocess
        spawn if container creation fails, but not when the workspace must not
        be given to a container: :class:`WorkspaceProtectionError` passes on.

        Args:
            session_id: Agent session ID.
            prompt: Rendered agent prompt.
            spawn_cwd: Working directory for the agent.
            model_config: Model and effort configuration.
            mcp_config: MCP server configuration.
            session: AgentSession to update with container metadata.
            adapter: Adapter selected for this spawn attempt.
            task_scope: Task scope for max_turns scaling.
            system_addendum: Rendered response-style addendum, carried on
                both branches (issue #3565). The direct-subprocess fallback
                passes it to ``adapter.spawn()``; the container path never
                reaches ``adapter.spawn()``, so it is folded into the prompt
                file by :func:`_prompt_with_addendum` instead. Either way a
                container that fails to start, and one that starts fine, both
                carry the completion/heartbeat instructions.

        Returns:
            SpawnResult with PID and log path.
        """
        assert self._container_mgr is not None
        _enforce_spawner_role_policy(self, role=session.role, adapter_name=adapter.name(), adapter=adapter)

        from bernstein.core.agents.spawner_env import build_spawner_env

        container_env = build_spawner_env(adapter.name())

        # Write the prompt to a temp file inside the workspace so the
        # container can read it
        prompt_file = spawn_cwd / ".sdd" / "runtime" / "prompts" / f"{session_id}.md"
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(_prompt_with_addendum(prompt, system_addendum), encoding="utf-8")

        # Build the CLI command the adapter would normally run
        log_dir = spawn_cwd / ".sdd" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{session_id}.log"

        # --- Two-phase sandbox (Codex-style) ---
        # Phase 1: run dependency installation with network access.
        # Phase 2: run the agent with network disabled.
        from bernstein.core.agents.container import NetworkMode, _detect_setup_commands

        two_phase_cfg = self._container_mgr.config.two_phase_sandbox
        phase2_network_override: NetworkMode | None = None

        if two_phase_cfg is not None:
            setup_cmds = list(two_phase_cfg.setup_commands) or _detect_setup_commands(spawn_cwd)
            if setup_cmds:
                ok = self._container_mgr.run_phase1_setup(
                    session_id=session_id,
                    setup_cmds=setup_cmds,
                    env=container_env,
                    workspace_override=spawn_cwd,
                    timeout_s=two_phase_cfg.phase1_timeout_s,
                )
                if not ok:
                    logger.warning(
                        "Phase 1 setup failed for %s - proceeding to Phase 2 anyway",
                        session_id,
                    )
            phase2_network_override = two_phase_cfg.phase2_network_mode

        try:
            handle = self._container_mgr.spawn_in_container(
                session_id=session_id,
                cmd=self._adapter_cmd_for_container(
                    prompt_file=prompt_file,
                    model_config=model_config,
                    session_id=session_id,
                    mcp_config=mcp_config,
                    adapter=adapter,
                ),
                env=container_env,
                workspace_override=spawn_cwd,
                log_path=log_path,
                network_mode_override=phase2_network_override,
                extra_mounts=self._signal_mounts(session_id, spawn_cwd),
            )
            session.container_id = handle.container_id
            session.isolation = IsolationMode.CONTAINER.value
            return SpawnResult(pid=handle.pid or 0, log_path=log_path)
        except ContainerError as exc:
            logger.warning(
                "Container spawn failed for %s, falling back to subprocess: %s",
                session_id,
                exc,
            )
            session.isolation = IsolationMode.NONE.value
            # Issue #3039: this legacy ``--container`` path dropped straight to
            # IsolationMode.NONE behind a bare WARNING - the widest downgrade in
            # the spawner and the only one outside the surfaced-and-audited path
            # from #3014. Record it the same way so the run summary shows
            # container -> none and the audit chain carries the reason. The
            # ``--sandbox`` flag never reaches here (it builds a sandbox config,
            # which suppresses the container manager), so this is always a
            # non-explicit request and still degrades rather than refusing.
            self._record_isolation_downgrade(
                session_id=session_id,
                requested=IsolationMode.CONTAINER.value,
                actual=IsolationMode.NONE.value,
                reason=str(exc),
            )
            return adapter.spawn(
                prompt=prompt,
                workdir=spawn_cwd,
                model_config=model_config,
                session_id=session_id,
                mcp_config=mcp_config,
                timeout_seconds=session.timeout_s or DEFAULT_TIMEOUT_SECONDS,
                task_scope=task_scope,
                system_addendum=system_addendum,
            )

    def _spawn_in_sandbox(
        self,
        *,
        session_id: str,
        prompt: str,
        spawn_cwd: Path,
        model_config: ModelConfig,
        mcp_config: dict[str, Any] | None,
        session: AgentSession,
        adapter: CLIAdapter,
        task_scope: str = "medium",
        system_addendum: str = "",
    ) -> SpawnResult:
        """Spawn an agent in a per-session Docker or Podman sandbox.

        Args:
            session_id: Agent session identifier.
            prompt: Rendered system prompt.
            spawn_cwd: Worktree or workspace path mounted into the sandbox.
            model_config: Model and effort configuration.
            mcp_config: Optional MCP configuration for the adapter.
            session: Mutable session record to update.
            adapter: Adapter selected for this spawn attempt.
            task_scope: Task scope for max_turns scaling.
            system_addendum: Rendered response-style addendum, forwarded to
                the direct-subprocess fallback so a sandbox that fails to
                start doesn't also drop the completion/heartbeat
                instructions (issue #3565).

        Returns:
            Spawn result for the sandboxed process.

        Raises:
            SandboxSelectionError: When the runtime cannot start a sandbox
                and the operator pinned a container runtime with
                ``--sandbox`` (issue #3039). A non-explicit request keeps
                the graceful, surfaced-and-audited downgrade instead.
        """
        assert self._sandbox is not None
        _enforce_spawner_role_policy(self, role=session.role, adapter_name=adapter.name(), adapter=adapter)

        from bernstein.core.agents.spawner_env import build_spawner_env

        adapter_name = adapter.name().lower()
        sandbox_env = build_spawner_env(adapter_name)

        prompt_file = spawn_cwd / ".sdd" / "runtime" / "prompts" / f"{session_id}.md"
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(_prompt_with_addendum(prompt, system_addendum), encoding="utf-8")

        log_dir = spawn_cwd / ".sdd" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{session_id}.log"

        try:
            manager, handle = spawn_in_sandbox(
                sandbox=self._sandbox,
                session_id=session_id,
                adapter_name=adapter_name,
                cmd=self._adapter_cmd_for_container(
                    prompt_file=prompt_file,
                    model_config=model_config,
                    session_id=session_id,
                    mcp_config=mcp_config,
                    adapter=adapter,
                ),
                env=sandbox_env,
                workdir=spawn_cwd,
                log_path=log_path,
                extra_mounts=self._signal_mounts(session_id, spawn_cwd),
            )
        except ContainerError as exc:
            explicit_runtime = self._explicit_container_runtime()
            if explicit_runtime is not None:
                # Issue #3039: this is the route an explicit ``--sandbox
                # podman`` takes - podman has no first-party SandboxBackend,
                # so it never reaches the refusal in
                # _spawn_via_sandbox_session and used to degrade here with
                # only a WARNING. An explicitly requested container boundary
                # fails closed for every runtime, not just the one the old
                # gate happened to name.
                raise SandboxSelectionError(
                    f"Explicit '--sandbox {explicit_runtime}' could not start a sandbox for "
                    f"agent {session_id}: {exc} Refusing to fall back to worktree or host "
                    f"execution because container isolation was explicitly requested. "
                    f"Re-run without --sandbox to allow automatic fallback, or install "
                    f"{explicit_runtime} and make sure it is running.",
                    attempted=(explicit_runtime,),
                ) from exc
            logger.warning(
                "Sandbox runtime unavailable for %s, falling back to worktree isolation: %s",
                session_id,
                exc,
            )
            actual = IsolationMode.WORKTREE.value if self._use_worktrees else IsolationMode.NONE.value
            session.isolation = actual
            # Issue #3014: the operator configured container isolation and got
            # a weaker boundary. Record the downgrade so it lands in the run
            # summary and the audit chain instead of only this WARNING.
            self._record_isolation_downgrade(
                session_id=session_id,
                requested=IsolationMode.CONTAINER.value,
                actual=actual,
                reason=str(exc),
            )
            return adapter.spawn(
                prompt=prompt,
                workdir=spawn_cwd,
                model_config=model_config,
                session_id=session_id,
                mcp_config=mcp_config,
                timeout_seconds=session.timeout_s or DEFAULT_TIMEOUT_SECONDS,
                task_scope=task_scope,
                system_addendum=system_addendum,
            )

        self._sandbox_managers[session_id] = manager
        session.container_id = handle.container_id
        session.isolation = IsolationMode.CONTAINER.value
        return SpawnResult(pid=handle.pid or 0, log_path=log_path)

    def _spawn_via_sandbox_session(
        self,
        *,
        session_id: str,
        prompt: str,
        spawn_cwd: Path,
        model_config: ModelConfig,
        mcp_config: dict[str, Any] | None,
        session: AgentSession,
        adapter: CLIAdapter,
        system_addendum: str = "",
    ) -> SpawnResult:
        """Route adapter exec through a :class:`SandboxSession`.

        Phase 2 of ``oai-002``. When the spawner has been wired with a
        non-worktree :class:`SandboxBackend` (Docker, E2B, Modal,
        custom plugin), the adapter command is run via
        :meth:`SandboxSession.exec` and the prompt is injected via
        :meth:`SandboxSession.write` instead of mutating the host
        worktree directly. Issue #2162: when a backend plus manifest
        factory are attached (production wiring), a dedicated session
        is provisioned for this spawn and destroyed when the exec
        future resolves; a shared session attached at construction is
        used as-is for back-compat. The local-worktree backend is intentionally
        excluded: keeping it on the legacy direct-subprocess path
        preserves the worker-wrapper, process-group, and timeout-watchdog
        bookkeeping that production tooling depends on, and matches the
        ticket's "byte-identical behaviour for worktree-only configs"
        acceptance criterion.

        Args:
            session_id: Agent session identifier.
            prompt: Rendered system prompt.
            spawn_cwd: Worktree path on the host. Reserved for log
                output and for adapters that still read host paths.
            model_config: Model and effort configuration.
            mcp_config: Optional MCP configuration.
            session: Mutable session record updated with isolation
                metadata.
            adapter: The adapter selected for this spawn attempt.
            system_addendum: Rendered response-style addendum, forwarded to
                the direct-subprocess fallback so a session that fails to
                provision doesn't also drop the completion/heartbeat
                instructions (issue #3565).

        Returns:
            A :class:`SpawnResult`. ``pid`` is ``0`` because the
            command lives inside the backend; liveness is tracked via
            the :class:`SandboxExecHandle` stored in
            ``_sandbox_exec_handles``.
        """
        _enforce_spawner_role_policy(self, role=session.role, adapter_name=adapter.name(), adapter=adapter)
        sbx_session: SandboxSession
        owned = False
        if self._sandbox_session is not None:
            # Back-compat: a single shared session attached at
            # construction. Its lifecycle belongs to whoever built it.
            sbx_session = self._sandbox_session
        else:
            # Issue #2162: one session per spawn. Provisioning failure
            # falls back to the direct adapter spawn, mirroring the
            # ContainerError fallback in _spawn_in_sandbox.
            try:
                sbx_session = self._provision_sandbox_session(session_id, task_ids=session.task_ids)
            except Exception as exc:
                explicit_runtime = self._explicit_container_runtime()
                if explicit_runtime is not None:
                    # Issue #2809 (second fallback): the operator explicitly
                    # requested container isolation with ``--sandbox
                    # <runtime>``. A live daemon whose
                    # ``bernstein-agent:latest`` image is missing passes the
                    # wiring-time availability probe (SDK import + daemon
                    # ping) but fails here when containers.run raises
                    # ImageNotFound. Falling back to a host spawn would
                    # silently drop the isolation boundary the operator asked
                    # for, exactly the degradation #2809 reports, so the
                    # failure is raised instead of swallowed. Auto-selected
                    # sandboxes still degrade gracefully below.
                    #
                    # Issue #3039: the refusal names whichever runtime the
                    # operator pinned. It used to fire only for docker, so a
                    # podman request took the graceful path below and lost
                    # the boundary without a signal.
                    image = self._sandbox_options.get("image") or "the configured image"
                    raise SandboxSelectionError(
                        f"Explicit '--sandbox {explicit_runtime}' could not provision a sandbox for "
                        f"agent {session_id}: {exc}. Refusing to fall back to host "
                        f"execution because container isolation was explicitly requested "
                        f"(is the '{image}' image built and available to the {explicit_runtime} "
                        f"daemon?). Re-run without --sandbox to allow automatic fallback, "
                        f"or build/pull the image and retry.",
                        attempted=(explicit_runtime,),
                    ) from exc
                logger.warning(
                    "Sandbox session provisioning failed for %s, falling back to direct spawn: %s",
                    session_id,
                    exc,
                )
                actual = IsolationMode.WORKTREE.value if self._use_worktrees else IsolationMode.NONE.value
                session.isolation = actual
                # Issue #3014: a non-explicit container isolation request that
                # could not be provisioned degrades gracefully (the explicit
                # --sandbox path above refuses instead). Surface and audit the
                # downgrade so it is visible in the run outcome.
                self._record_isolation_downgrade(
                    session_id=session_id,
                    requested=IsolationMode.CONTAINER.value,
                    actual=actual,
                    reason=str(exc),
                )
                return adapter.spawn(
                    prompt=prompt,
                    workdir=spawn_cwd,
                    model_config=model_config,
                    session_id=session_id,
                    mcp_config=mcp_config,
                    timeout_seconds=session.timeout_s or DEFAULT_TIMEOUT_SECONDS,
                    system_addendum=system_addendum,
                )
            owned = True
            self._sandbox_owned_sessions[session_id] = sbx_session
            self._sandbox_work[session_id] = SandboxWork()

        log_dir = spawn_cwd / ".sdd" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{session_id}.log"

        # 1) Inject the prompt through the session's file primitive.
        write_prompt_to_session(
            session=sbx_session,
            prompt=_prompt_with_addendum(prompt, system_addendum),
            session_id=session_id,
        )

        # 2) Build the command using the existing container-shaped
        #    helper.  It reads the prompt from a relative path inside
        #    the workspace, which is exactly what session.exec needs.
        prompt_file = spawn_cwd / ".sdd" / "runtime" / "prompts" / f"{session_id}.md"
        cmd = self._adapter_cmd_for_container(
            prompt_file=prompt_file,
            model_config=model_config,
            session_id=session_id,
            mcp_config=mcp_config,
            adapter=adapter,
        )

        # 2b) Forward API keys to the sandbox so adapters can authenticate.
        #     IMPORTANT: do NOT use build_filtered_env() here -- it copies
        #     PATH and other host-specific vars that OVERRIDE the container's
        #     own env when passed to Docker exec_run(environment=...).
        #     Only forward the specific API keys the adapter needs.
        import os as _os

        adapter_name_lc = adapter.name().lower()
        _env_keys: list[str] = []
        if "claude" in adapter_name_lc:
            _env_keys.append("ANTHROPIC_API_KEY")
        elif "gemini" in adapter_name_lc:
            _env_keys.extend(["GOOGLE_API_KEY", "GEMINI_API_KEY"])
        else:
            # OpenAI-compatible adapters (codex, qwen, generic) only.
            # Claude/Gemini sandboxes must not receive OpenAI credentials
            # they never use (least-privilege, same per-adapter gating as
            # the legacy container env allowlists).
            _env_keys.extend(["OPENAI_API_KEY", "OPENAI_BASE_URL"])
        sandbox_env = {k: v for k in _env_keys if (v := _os.environ.get(k)) is not None}

        # 2c) Audit the exec submission (issue #2162). The argv embeds
        #     prompt paths and model names, so only its hash is chained.
        import hashlib as _hashlib

        from bernstein.core.security.audit import SANDBOX_EXEC_START

        self._emit_sandbox_audit(
            SANDBOX_EXEC_START,
            resource_id=sbx_session.session_id,
            details={
                "session_id": sbx_session.session_id,
                "adapter": adapter.name(),
                "cmd_hash": _hashlib.sha256(" ".join(cmd).encode("utf-8")).hexdigest(),
                "agent_session_id": session_id,
            },
        )

        # 3) Submit the exec on a dedicated thread; the future drives
        #    liveness checks via SandboxSession-aware paths.
        handle = submit_session_exec(
            session=sbx_session,
            cmd=cmd,
            session_id=session_id,
            log_path=log_path,
            env=sandbox_env,
            workdir=self._workdir,
            timeout=self._sandbox_exec_limit(sbx_session, session),
        )
        self._sandbox_exec_handles[session_id] = handle

        # When the future resolves we increment the per-exit-code
        # counter, chain the exec_end audit event, sync committed work
        # back to the host, and (for per-spawn sessions) destroy the
        # session so no container outlives its agent (issue #2162).
        def _record_exit(_h: SandboxExecHandle = handle, _owned: bool = owned) -> None:
            try:
                if _h.future.cancelled():
                    code = "cancelled"
                elif _h.future.exception() is not None:
                    code = "error"
                else:
                    code = str(_h.future.result().exit_code)
            except Exception:  # pragma: no cover - defensive
                code = "error"
            sandbox_exec_count_total.labels(backend=_h.backend_name, exit_code=code).inc()
            from bernstein.core.security.audit import SANDBOX_EXEC_END

            self._emit_sandbox_audit(
                SANDBOX_EXEC_END,
                resource_id=sbx_session.session_id,
                details={
                    "session_id": sbx_session.session_id,
                    "exit_code": code,
                    "agent_session_id": session_id,
                },
            )
            if _owned and not _h.teardown_claim.acquire(blocking=False):
                return  # the kill path retrieves the work and destroys
            # Retrieve committed work from the sandbox-local clone
            # before the session goes away. Skipped for cancelled or
            # crashed execs where the container state is undefined. A
            # timeout is not one of those for a per-spawn session, which can
            # be restarted because it is destroyed right afterwards. A shared
            # session stays stopped.
            try:
                timed_out = _owned and getattr(sbx_session, "stopped_by_timeout", False) is True
                if timed_out or code not in ("cancelled", "error"):
                    self._sync_back_sandbox_work(sbx_session, session_id)
                elif (work := self._sandbox_work.get(session_id)) is not None:
                    work.failure = "the sandbox command did not end normally"
            finally:
                if _owned:
                    self._destroy_sandbox_session(session_id)

        handle.future.add_done_callback(lambda _f: _record_exit())

        session.isolation = IsolationMode.CONTAINER.value
        session.runtime_backend = handle.backend_name
        return SpawnResult(pid=0, log_path=log_path)

    @staticmethod
    def _explicit_container_runtime() -> str | None:
        """The container runtime the operator pinned with ``--sandbox``, if any.

        ``BERNSTEIN_SANDBOX_RUNTIME`` is set only by the ``--sandbox`` CLI
        flag (see ``run_bootstrap`` and ``orchestrator``); an auto-selected
        sandbox never sets it.

        Returns:
            The named runtime when it is one of
            :data:`~bernstein.core.sandbox.explicit_attach.CONTAINER_SANDBOX_RUNTIMES`,
            otherwise ``None``. ``worktree`` and the cloud backends return
            ``None``: they have no container boundary for a provisioning
            failure to drop, so they keep their graceful fallback.
        """
        import os

        from bernstein.core.sandbox.explicit_attach import CONTAINER_SANDBOX_RUNTIMES

        runtime = os.environ.get("BERNSTEIN_SANDBOX_RUNTIME", "").strip().lower()
        return runtime if runtime in CONTAINER_SANDBOX_RUNTIMES else None

    @staticmethod
    def _sandbox_explicitly_requested() -> bool:
        """Whether the operator pinned a container runtime with ``--sandbox``.

        Issue #2809: this is the intent signal that turns a per-spawn
        provisioning failure from a graceful host fallback into a loud
        :class:`SandboxSelectionError`, while leaving auto-selection's
        fallback intact.

        Issue #3039: the signal keys on "the operator named a container
        runtime", not on the literal string ``docker``. Hardcoding one
        runtime meant ``--sandbox podman`` returned ``False`` here and so
        failed *open* - an explicit isolation request silently degraded to
        worktree or host execution - while the identical docker request
        failed closed.
        """
        return AgentSpawner._explicit_container_runtime() is not None

    def _provision_sandbox_session(self, session_id: str, *, task_ids: Sequence[str] = ()) -> SandboxSession:
        """Provision a dedicated sandbox session for one spawn (issue #2162).

        One session per agent means one container per agent: an exec
        timeout that kills a container only kills that agent, and
        concurrent agents no longer share a single workspace clone.

        Args:
            session_id: Agent session identifier, recorded in the audit
                event for correlation. The backend allocates its own
                sandbox session id.
            task_ids: Tasks this spawn runs. Recorded in the create event
                so a session that is never destroyed can be traced to the
                task that owned it (``bernstein sandbox leaks``, #5112).

        Returns:
            The freshly created :class:`SandboxSession`.

        Raises:
            Exception: Whatever the backend raised; the caller falls
                back to a direct adapter spawn.
        """
        assert self._sandbox_backend is not None
        assert self._sandbox_manifest_factory is not None
        manifest = self._sandbox_manifest_factory()
        sbx_session = asyncio.run(self._sandbox_backend.create(manifest, options=self._sandbox_options.copy()))
        self._sandbox_manifest_limits[session_id] = manifest.timeout_seconds
        backend_name = getattr(sbx_session, "backend_name", "unknown")
        sandbox_session_created_total.labels(backend=backend_name).inc()
        logger.info(
            "Provisioned sandbox session %s for agent %s (backend=%s)",
            sbx_session.session_id,
            session_id,
            backend_name,
        )
        from bernstein.core.security.audit import SANDBOX_SESSION_CREATE

        create_details: dict[str, Any] = {
            "session_id": sbx_session.session_id,
            "image": self._sandbox_options.get("image"),
            "backend": backend_name,
            "agent_session_id": session_id,
            "task_ids": list(task_ids),
        }
        # Optional plugin evidence must not turn a successful create into a
        # provisioning failure or prevent the leak sweep seeing the session.
        try:
            removal_evidence = getattr(sbx_session, "removal_evidence", None)
            if removal_evidence is not None:
                if not isinstance(removal_evidence, Mapping):
                    raise TypeError("removal evidence must be a mapping")
                evidence_copy = dict(removal_evidence)
                if not all(isinstance(key, str) and isinstance(value, str) for key, value in evidence_copy.items()):
                    raise TypeError("removal evidence keys and values must be strings")
                create_details["removal_evidence"] = evidence_copy
        except Exception:
            logger.warning(
                "Invalid sandbox removal evidence for %s; omitting it from the create audit event",
                sbx_session.session_id,
            )
        self._emit_sandbox_audit(
            SANDBOX_SESSION_CREATE,
            resource_id=sbx_session.session_id,
            details=create_details,
        )
        self._check_task_server_reachability(sbx_session)
        return sbx_session

    def _sandbox_exec_limit(self, sbx_session: SandboxSession, session: AgentSession) -> int | None:
        """Exec limit for the agent command in a per-spawn Docker sandbox.

        The orchestrator stops an agent that outlives its runtime budget, and
        may extend that budget while the agent runs, which an exec already
        under way cannot follow. The exec limit is therefore set one extension
        step past the most the orchestrator can grant, so it only ends a
        command that nothing else stopped.

        ``None`` keeps the session's own default: when the driver of this
        spawner has not said that it enforces runtime budgets, for a shared
        session, for a manifest that sets its own limit, and for other
        backends, some of which also bound the sandbox's lifetime by the
        manifest.

        Args:
            sbx_session: The session the command will run in.
            session: The agent session, carrying its runtime budget.

        Returns:
            The limit in seconds, or ``None``.
        """
        from bernstein.core.agents.agent_lifecycle import RUNTIME_EXTENSION_S, RUNTIME_HARD_CAP_S
        from bernstein.core.sandbox.manifest import WorkspaceManifest

        manifest_limit = self._sandbox_manifest_limits.pop(session.id, None)
        if not self._runtime_budget_enforced:
            return None
        if manifest_limit != WorkspaceManifest().timeout_seconds or sbx_session.backend_name != "docker":
            return None
        budget_s = session.timeout_s if session.timeout_s is not None else self._max_agent_runtime_s
        return max(budget_s, RUNTIME_HARD_CAP_S) + RUNTIME_EXTENSION_S

    def _destroy_sandbox_session(self, session_id: str) -> None:
        """Destroy the per-spawn sandbox session owned by *session_id*.

        Idempotent and race-safe: the owned-session map is popped
        first, so a :meth:`kill` racing the exec-done callback destroys
        the session exactly once. Failures log a warning, never raise.

        Args:
            session_id: Agent session whose sandbox session should go.
        """
        sbx_session = self._sandbox_owned_sessions.pop(session_id, None)
        if sbx_session is None:
            return
        # Every path retrieves before it destroys, so this is all there will be.
        if (work := self._sandbox_work.get(session_id)) is not None:
            work.retrieval_over.set()
        try:
            if self._sandbox_backend is not None:
                asyncio.run(self._sandbox_backend.destroy(sbx_session))
            else:  # pragma: no cover - owned sessions always have a backend
                asyncio.run(sbx_session.shutdown())
        except Exception as exc:
            logger.warning(
                "Failed to destroy sandbox session %s for agent %s: %s",
                sbx_session.session_id,
                session_id,
                exc,
            )
            return
        logger.info("Destroyed sandbox session %s for agent %s", sbx_session.session_id, session_id)
        from bernstein.core.security.audit import SANDBOX_SESSION_DESTROY

        self._emit_sandbox_audit(
            SANDBOX_SESSION_DESTROY,
            resource_id=sbx_session.session_id,
            details={"session_id": sbx_session.session_id, "agent_session_id": session_id},
        )

    def settle_sandbox_work(self, session: AgentSession) -> str:
        """Put the commits of *session*'s own sandbox on its host branch.

        Call it once the agent's work is over and before anything judges it. A
        sandbox command that is still running is stopped, as for any completed
        agent. Repeated calls give the first answer.

        Args:
            session: The agent session.

        Returns:
            Why the commits cannot be merged, or ``""``: also for an agent that
            ran in no sandbox of its own.
        """
        work = self._sandbox_work.get(session.id)
        if work is None:
            return ""
        if work.problem is None:
            self._stop_completed_sandbox_exec(session.id)
            if work.retrieval_over.wait(_SANDBOX_RETRIEVAL_LIMIT_S):
                work.problem = land_sandbox_work(
                    session, work, workdir=self._workdir, worktree=self.get_worktree_path(session.id)
                )
            else:
                work.problem = "the commits of its sandbox are still being retrieved"
            if work.problem:
                logger.error("Work of agent %s is not merged: %s", session.id, work.problem)
        return work.problem

    def _note_sandbox_merge_failure(self, session_id: str, result: MergeResult) -> None:
        """Keep the task of a sandboxed agent from counting while its commits are not merged.

        An agent whose command has ended is merged before its task is judged,
        and the judgement only sees the worktree, which the cleanup removes.
        """
        work = self._sandbox_work.get(session_id)
        if work is None:
            return
        why = result.error or f"conflicts in {', '.join(result.conflicting_files)}"
        work.problem = f"merging them failed ({why}); they wait in refs/remotes/sandbox/{session_id}/"

    def _stop_completed_sandbox_exec(self, session_id: str) -> None:
        """Stop the per-spawn sandbox of a completed agent that has not exited.

        An agent that exits within the grace is left to the exec-done
        callback, which keeps its log and all of its commits. One that does
        not is stopped like a killed agent, since nothing would watch it once
        its session is marked dead. A shared session is not touched.

        Args:
            session_id: Agent session identifier.
        """
        handle = self._sandbox_exec_handles.get(session_id)
        sbx_session = self._sandbox_owned_sessions.get(session_id)
        if handle is None or sbx_session is None:
            return
        concurrent.futures.wait([handle.future], timeout=_COMPLETION_EXIT_GRACE_S)
        if handle.future.done() or not handle.teardown_claim.acquire(blocking=False):
            return
        logger.warning(
            "Sandbox agent %s is still running %d s after its task completed; stopping it",
            session_id,
            _COMPLETION_EXIT_GRACE_S,
        )
        try:
            cancel_session_exec(handle)
            self._sync_back_killed_sandbox(sbx_session, session_id)
        finally:
            self._destroy_sandbox_session(session_id)

    def _sync_back_killed_sandbox(self, sbx_session: SandboxSession, session_id: str) -> None:
        """Retrieve a killed agent's new commits, waiting only a short time.

        Cancelling the exec leaves the sandbox itself running, so its clone
        is readable until the session is destroyed. The work runs on its own
        thread because a backend call may ignore its timeout; the kill goes
        ahead when the limit is reached.

        Args:
            sbx_session: The session about to be destroyed.
            session_id: Agent session identifier.
        """
        worker = threading.Thread(
            target=self._sync_back_sandbox_work,
            args=(sbx_session, session_id),
            kwargs={"timeout_s": _KILL_SYNC_BACK_LIMIT_S, "new_commits_only": True},
            name=f"sandbox-sync-back-{session_id}",
            daemon=True,
        )
        worker.start()
        worker.join(_KILL_SYNC_BACK_LIMIT_S)
        if worker.is_alive():
            logger.warning(
                "Sandbox sync-back for %s did not finish within %d s; destroying the sandbox anyway",
                session_id,
                _KILL_SYNC_BACK_LIMIT_S,
            )

    def _sync_back_sandbox_work(
        self,
        sbx_session: SandboxSession,
        session_id: str,
        *,
        timeout_s: int = 120,
        new_commits_only: bool = False,
    ) -> None:
        """Best-effort sync of sandbox-local commits back to the host.

        Agent commits land in the sandbox's own clone (e.g.
        ``/workspace`` inside a Docker container) and would vanish with
        the session. Bundle every ref inside the sandbox, copy the
        bundle to ``.sdd/runtime/sandbox/<session_id>.bundle`` on the
        host, then fetch it into ``refs/remotes/sandbox/<session_id>/*``
        (issue #2162). :meth:`settle_sandbox_work` takes it from there.

        Failures log a warning and never crash the run.

        Args:
            sbx_session: The session holding the agent's clone.
            session_id: Agent session identifier; used as the bundle
                basename and the remote-ref namespace.
            timeout_s: Limit for each of the bundle and fetch commands.
            new_commits_only: Leave out history the clone got from the
                host, which keeps the bundle small in a large repository.
        """
        import subprocess as _subprocess

        work = self._sandbox_work.get(session_id)
        bundle_in_sandbox = f"/tmp/{session_id}.bundle"
        revisions = ["--branches", "--not", "--remotes"] if new_commits_only else ["--all"]
        try:
            owned = session_id in self._sandbox_owned_sessions
            if owned and getattr(sbx_session, "stopped_by_timeout", False) is True:
                # Only sessions that can be restarted set this flag. A shared
                # one is not destroyed here, so it is not started either.
                asyncio.run(sbx_session.restart_after_timeout())  # pyright: ignore[reportAttributeAccessIssue,reportUnknownArgumentType,reportUnknownMemberType]
            if work is not None:
                work.head_branch = self._sandbox_head_branch(sbx_session, timeout_s)
            bundle_result = asyncio.run(
                sbx_session.exec(["git", "bundle", "create", bundle_in_sandbox, *revisions], timeout=timeout_s)
            )
            if new_commits_only and b"empty bundle" in bundle_result.stderr:
                logger.debug("Sandbox sync-back for %s: no new commits", session_id)
                if work is not None:
                    work.retrieved = True
                return
            if bundle_result.exit_code != 0:
                logger.warning(
                    "Sandbox sync-back for %s: git bundle create failed (exit %d): %s",
                    session_id,
                    bundle_result.exit_code,
                    bundle_result.stderr[:500].decode("utf-8", errors="replace"),
                )
                if work is not None:
                    work.failure = "git bundle create failed in the sandbox"
                return
            bundle_bytes = asyncio.run(sbx_session.read(bundle_in_sandbox))
            bundle_dir = self._workdir / ".sdd" / "runtime" / "sandbox"
            bundle_dir.mkdir(parents=True, exist_ok=True)
            bundle_path = bundle_dir / f"{session_id}.bundle"
            bundle_path.write_bytes(bundle_bytes)

            refspec = f"refs/heads/*:refs/remotes/sandbox/{session_id}/*"
            fetch = _subprocess.run(
                ["git", "fetch", str(bundle_path), refspec],
                cwd=self._workdir,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if fetch.returncode != 0:
                logger.warning(
                    "Sandbox sync-back for %s: git fetch from bundle failed: %s",
                    session_id,
                    fetch.stderr.strip()[:500],
                )
                if work is not None:
                    work.failure = f"git fetch from {bundle_path} failed"
                return
            if work is not None:
                work.retrieved = True
            refs_result = _subprocess.run(
                ["git", "for-each-ref", "--format=%(refname)", f"refs/remotes/sandbox/{session_id}/"],
                cwd=self._workdir,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            fetched_refs = [line for line in refs_result.stdout.splitlines() if line]
            logger.info(
                "Synced sandbox work for %s: bundle at %s, fetched refs: %s",
                session_id,
                bundle_path,
                ", ".join(fetched_refs) or "(none)",
            )
        except Exception as exc:
            logger.warning("Sandbox sync-back for %s failed: %s", session_id, exc)
            if work is not None and not work.retrieved:
                work.failure = str(exc)

    def _sandbox_head_branch(self, sbx_session: SandboxSession, timeout_s: int) -> str:
        """Name the branch the sandbox is on, making one for a detached HEAD."""
        head = asyncio.run(sbx_session.exec(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], timeout=timeout_s))
        if head.exit_code == 0:
            return head.stdout.decode("utf-8", errors="replace").strip()
        made = asyncio.run(sbx_session.exec(["git", "branch", "-f", DETACHED_BRANCH, "HEAD"], timeout=timeout_s))
        return DETACHED_BRANCH if made.exit_code == 0 else ""

    def _check_task_server_reachability(self, sbx_session: SandboxSession) -> None:
        """Warn once when the sandbox cannot reach the host task server.

        Some Docker Desktop configurations do not support host
        networking, so agents inside the container cannot POST to the
        task server on 127.0.0.1. This probe surfaces the condition as
        an explicit warning instead of a silent run stall; the run
        proceeds and relies on the legacy path behavior (issue #2162).
        Never fails the run.

        Args:
            sbx_session: A freshly provisioned session to probe from.
        """
        port = self._sandbox_server_port
        if port is None or self._sandbox_reachability_checked:
            return
        self._sandbox_reachability_checked = True
        probe = f'import socket; socket.create_connection(("127.0.0.1", {int(port)}), timeout=3).close()'
        try:
            result = asyncio.run(sbx_session.exec(["python3", "-c", probe], timeout=15))
        except Exception as exc:
            logger.warning(
                "Could not probe task server reachability from sandbox session %s: %s",
                sbx_session.session_id,
                exc,
            )
            return
        if result.exit_code != 0:
            logger.warning(
                "Sandbox session %s cannot reach the task server on 127.0.0.1:%d; "
                "agents inside containers on this Docker daemon will not reach the "
                "task server (some Docker Desktop configurations do not support "
                "host networking). The run will rely on the legacy path behavior.",
                sbx_session.session_id,
                port,
            )

    @property
    def isolation_downgrades(self) -> list[IsolationDowngrade]:
        """Return the isolation downgrades recorded during this run.

        Issue #3014: each entry is a spawn whose requested container isolation
        could not be provided and fell back to a weaker boundary. The
        orchestrator drains this into the end-of-run summary so an operator who
        asked for stronger isolation sees, at run level, that they got a weaker
        one.
        """
        return list(self._isolation_downgrades)

    def _record_isolation_downgrade(
        self,
        *,
        session_id: str,
        requested: str,
        actual: str,
        reason: str,
    ) -> None:
        """Record - and audit - a requested-vs-actual isolation downgrade.

        Issue #3014: a container isolation request that cannot be honoured used
        to leave only a log WARNING, so an operator who configured ``sandbox:
        docker`` silently ran on a weaker boundary. This makes the downgrade a
        first-class, surfaced decision: it
        is appended to :attr:`_isolation_downgrades` for the run summary and
        written to the HMAC-chained audit log. Audit emission is best-effort and
        never blocks the spawn (see :meth:`_emit_sandbox_audit`).

        Args:
            session_id: Agent session whose isolation was downgraded.
            requested: Requested isolation mode (an :class:`IsolationMode`
                value, e.g. ``"container"``).
            actual: Isolation mode actually provided (e.g. ``"worktree"``).
            reason: Human-readable cause (typically the runtime error).
        """
        self._isolation_downgrades.append(
            IsolationDowngrade(
                session_id=session_id,
                requested=requested,
                actual=actual,
                reason=reason,
            )
        )
        from bernstein.core.security.audit import SANDBOX_ISOLATION_DOWNGRADE

        self._emit_sandbox_audit(
            SANDBOX_ISOLATION_DOWNGRADE,
            resource_id=session_id,
            details={
                "session_id": session_id,
                "requested_isolation": requested,
                "actual_isolation": actual,
                "reason": reason,
            },
        )

    def _emit_sandbox_audit(self, event_type: str, *, resource_id: str, details: dict[str, Any]) -> None:
        """Append a sandbox lifecycle event to the HMAC-chained audit log.

        Best-effort by design (issue #2162): audit failures (key
        permission, disk full) are logged at warning level and never
        block the spawn or teardown paths that emit them.

        All emissions are serialized through ``_SANDBOX_AUDIT_LOCK``:
        exec_end/session_destroy fire from exec-done callback threads
        while the spawn thread emits session_create/exec_start for other
        agents, and AuditLog's tail-recover-then-append sequence is not
        concurrency-safe (overlapping writers fork the HMAC chain).

        Args:
            event_type: One of the ``sandbox.*`` event-type constants
                from :mod:`bernstein.core.security.audit`.
            resource_id: Audit resource identifier (sandbox session id).
            details: Structured event payload.
        """
        try:
            from bernstein.core.security.audit import AuditLog

            with _SANDBOX_AUDIT_LOCK:
                audit = AuditLog(audit_dir=self._workdir / ".sdd" / "audit")
                audit.log(
                    event_type=event_type,
                    actor="spawner",
                    resource_type="sandbox_session",
                    resource_id=resource_id,
                    details=details,
                )
        except Exception as exc:  # audit must never block execution
            logger.warning("Could not emit %s audit event for %s: %s", event_type, resource_id, exc)

    def _openclaw_host_endpoint(self, model_config: ModelConfig, configured_endpoint: str) -> str:
        """Bind the CLI route before it can enter a different execution backend."""
        if (
            self._sandbox_session_routing_active()
            or self._sandbox is not None
            or self._container_mgr is not None
            or self._backend == AgentBackend.IN_PROCESS
        ):
            raise SpawnError("OpenClaw CLI requires the direct subprocess backend")
        try:
            endpoint, _key = resolve_openclaw_route(model_config)
        except ValueError as exc:
            raise SpawnError(str(exc)) from exc
        if configured_endpoint and configured_endpoint != endpoint:
            raise SpawnError("OpenClaw gateway endpoint conflicts with role configuration")
        return endpoint

    def _adapter_cmd_for_container(
        self,
        *,
        prompt_file: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None,
        adapter: CLIAdapter,
    ) -> list[str]:
        """Build the CLI command to run inside the container.

        The generated command reads the prompt from the mounted session file
        at execution time.

        Args:
            prompt_file: Path to the prompt file (part of interface;
                the container path is reconstructed from session_id).
            model_config: Model and effort config.
            session_id: Session ID for the worker wrapper.
            mcp_config: MCP configuration dict (part of interface).

        Returns:
            Command argument list.
        """
        import shlex

        _ = prompt_file  # Part of interface; container path is reconstructed from session_id
        _ = mcp_config  # Part of interface; not used in container command
        # Map container path: host workspace is mounted at /workspace
        container_prompt = f"/workspace/.sdd/runtime/prompts/{session_id}.md"

        # Build a generic shell command that reads the prompt and pipes it
        # to the adapter CLI. This works across all adapters.
        adapter_name = adapter.name().lower()
        if adapter_name == "openclaw":
            raise SandboxSelectionError("OpenClaw CLI requires the direct subprocess backend")

        # Resolve the actual CLI binary name. adapter.name() may return a
        # display name like "Qwen CLI" which is not a valid command. Map
        # known adapters to their binary names.
        _ADAPTER_BINARY_MAP: dict[str, str] = {
            "qwen cli": "qwen",
            "claude code": "claude",
            "codex cli": "codex",
            "gemini cli": "gemini",
            "aider": "aider",
        }
        cli_binary = _ADAPTER_BINARY_MAP.get(adapter_name, adapter_name.split()[0])

        # Shell-quote every interpolated value. ``model`` and the role
        # segment of ``session_id`` originate from task-server payloads
        # (length-checked only), so unquoted interpolation into ``sh -c``
        # would let a crafted task run arbitrary commands at container
        # startup, outside the adapter's own tool-approval gate.
        q_prompt = shlex.quote(container_prompt)
        q_model = shlex.quote(str(model_config.model))
        q_effort = shlex.quote(str(model_config.effort))
        q_binary = shlex.quote(cli_binary)

        if "claude" in adapter_name:
            cmd = [
                "sh",
                "-c",
                f"claude --model {q_model} "
                f"--effort {q_effort} "
                f"--max-turns 50 "
                f"--dangerously-skip-permissions "
                f"--output-format stream-json "
                f'-p "$(cat {q_prompt})"',
            ]
        elif "qwen" in adapter_name:
            # Qwen CLI uses positional arg for prompt, -y for auto-approve.
            # Inside containers, --auth-type openai is required because the
            # default qwen auth config is not present.
            cmd = [
                "sh",
                "-c",
                f'{q_binary} -y --auth-type openai --model {q_model} "$(cat {q_prompt})"',
            ]
        else:
            # Generic: assume the adapter CLI reads from stdin or -p flag
            cmd = [
                "sh",
                "-c",
                f'cat {q_prompt} | {q_binary} -p "$(cat {q_prompt})"',
            ]
        return cmd

    def _container_manager_for_session(self, session_id: str) -> ContainerManager | None:
        """Return the container manager responsible for a session."""
        return self._sandbox_managers.get(session_id, self._container_mgr)

    def _check_alive_openclaw(self, session: AgentSession) -> bool:
        """Check liveness for an OpenClaw remote-bridge session."""
        try:
            bridge_status = self._bridge_status(session)
        except BridgeError as exc:
            logger.warning("OpenClaw status check failed for %s, treating as still alive: %s", session.id, exc)
            return True
        session.exit_code = bridge_status.exit_code
        session.bridge_session_key = bridge_status.metadata.get("session_key") or session.bridge_session_key
        session.bridge_run_id = bridge_status.metadata.get("run_id") or session.bridge_run_id
        return bridge_status.state in {AgentState.PENDING, AgentState.RUNNING}

    def _check_alive_container(self, session: AgentSession) -> bool | None:
        """Check liveness via container manager. Returns None if not container-based."""
        container_mgr = self._container_manager_for_session(session.id)
        if not (session.container_id and container_mgr is not None):
            return None
        handle = container_mgr.get_handle(session.id)
        if handle is None:
            return False
        alive = container_mgr.is_alive(handle)
        if not alive:
            session.exit_code = container_mgr.get_exit_code(handle)
        return alive

    def session_process_groups(self) -> dict[str, int | None]:
        """Return each live session's process group id, for a quiescence check.

        Adapters spawn with ``start_new_session=True``, so the stored
        ``Popen.pid`` is the group id. A session with no stored process
        contributes ``None``: there is nothing to probe, which is different
        from a group that was probed and found empty (#5272).
        """
        return {session_id: (proc.pid if proc is not None else None) for session_id, proc in self._procs.items()}

    def _check_alive_process(self, session: AgentSession) -> bool | None:
        """Check liveness via stored subprocess. Returns None if no proc stored.

        Adapters spawn with ``start_new_session=True``, so the wrapper leads
        its own process group (pgid == pid) and a grandchild it forks (the
        real CLI tool, or a fork of it) can survive the wrapper's own exit.
        Polling only the wrapper reports the session dead the moment it
        exits even when the group is not empty, letting
        ``drain_before_cleanup`` seal the run's journal while a grandchild
        is still writing to the worktree. Report alive until the whole
        group is gone, matching the group-aware check already used on the
        escalation-kill path (``process_group_alive``, issue #2643).
        """
        proc = self._procs.get(session.id)
        if proc is None:
            return None
        exit_code = proc.poll()
        if exit_code is not None:
            from bernstein.core.config.platform_compat import process_group_alive

            if process_group_alive(proc.pid):
                return True
            session.exit_code = exit_code
            return False
        return True

    def _check_alive_sandbox_session(self, session: AgentSession) -> bool | None:
        """Liveness for agents whose exec runs via :meth:`SandboxSession.exec`.

        Returns ``None`` when the session was not routed through a
        sandbox session (so the next checker in the chain runs).
        """
        handle = self._sandbox_exec_handles.get(session.id)
        if handle is None:
            return None
        if not handle.future.done():
            return True
        if handle.future.cancelled():
            session.exit_code = -1
            return False
        exc = handle.future.exception()
        if exc is not None:
            session.exit_code = -1
            return False
        try:
            session.exit_code = handle.future.result().exit_code
        except Exception:  # pragma: no cover - already inspected above
            session.exit_code = -1
        return False

    def _check_alive_in_process(self, session: AgentSession) -> bool | None:
        """Check liveness via InProcessAgent. Returns None if not applicable."""
        if self._in_process is None:
            return None
        alive = self._in_process.is_alive(session.id)
        if not alive:
            exit_code_val = self._in_process.wait(session.id, timeout=0.1)
            if exit_code_val is not None:
                session.exit_code = exit_code_val
        return alive

    def check_alive(self, session: AgentSession) -> bool:
        """Check if the agent process is still running.

        Args:
            session: Agent session to check.

        Returns:
            True if the process is alive, False otherwise.
        """
        execution = self._session_executions.get(session.id)
        if execution is not None:
            return execution.observe() if execution.session is session else True
        if session.runtime_backend == "openclaw":
            return self._check_alive_openclaw(session)

        for checker in (
            self._check_alive_sandbox_session,
            self._check_alive_container,
            self._check_alive_process,
            self._check_alive_in_process,
        ):
            result = checker(session)
            if result is not None:
                return result

        if session.pid is None:
            return False
        return self._adapter.is_alive(session.pid)

    def _capture_session_execution(
        self, session: AgentSession, *, in_process: bool, adapter: CLIAdapter, spawn_result: SpawnResult | None = None
    ) -> None:
        """Capture an actual dispatch once; record identity acts as its epoch."""
        owner = self._in_process
        handle = owner.active_sessions.get(session.id) if in_process and owner is not None else None
        proc = self._procs.get(session.id)
        pid, pgid = session.pid, session.pgid

        def current() -> bool:
            return self._session_executions.get(session.id) is record

        def request() -> None:
            if not current() or record.completed:
                return
            if in_process:
                if handle is not None and owner is not None:
                    # Set the captured handle even after registry retirement.
                    handle.stop_requested = True
                    registered = owner.active_sessions.get(session.id)
                    if registered is None or registered is handle:
                        owner.stop(session.id)
            elif pid is not None:
                receipt = adapter.kill(pid)
                emit_process_reap_receipt(self._workdir, session.id, receipt, reason="stop_requested")

        def observe() -> bool:
            if not current():
                return True  # stale callbacks cannot confirm another dispatch
            if record.completed:
                return False
            if in_process:
                if handle is None or handle.thread.is_alive():
                    return True
                if handle.exit_code is not None:
                    session.exit_code = handle.exit_code
                session.log_path = str(handle.log_path)
                return False
            if proc is not None:
                code = proc.poll()
                if code is not None:
                    session.exit_code = code
                if pgid is not None:
                    return platform_compat.process_group_alive(pgid)
                return code is None
            if pgid is not None:
                return platform_compat.process_group_alive(pgid)
            return adapter.is_alive(pid) if pid is not None else True

        def cleanup() -> None:
            if in_process and handle is not None and owner is not None:
                owner._cleanup_observed(session.id, handle)
            if proc is not None and self._procs.get(session.id) is proc:
                self._procs.pop(session.id)

        record = _SessionExecution(
            session, in_process, pgid, request, observe, cleanup, spawn_result=spawn_result, thread_result=handle
        )
        self._session_executions[session.id] = record

    def _cooperative_group_sender(self, session: AgentSession) -> Callable[[int, int], bool]:
        """Bind every escalation signal to the captured dispatch and group."""
        record = self._session_executions.get(session.id)

        def send(pgid: int, sig: int) -> bool:
            if (
                record is None
                or self._session_executions.get(session.id) is not record
                or record.session is not session
                or record.completed
                or record.in_process
                or record.pgid != pgid
            ):
                return False
            return platform_compat.kill_process_group(pgid, sig)

        return send

    def _cooperative_stop_finalizer(self, session: AgentSession) -> Callable[[], None]:
        """Pin finalization to the same dispatch epoch as stop observation."""
        record = self._session_executions.get(session.id)

        def finalize() -> None:
            if self._session_executions.get(session.id) is not record:
                raise RuntimeError("Cannot finalize a replaced execution")
            self._finalize_cooperative_stop(session)

        return finalize

    def _finalize_cooperative_stop(self, session: AgentSession) -> None:
        """Retire observed-dead execution metadata without targeting any process."""
        record = self._session_executions.get(session.id)
        if record is not None:
            if record.session is not session:
                raise RuntimeError("Cannot finalize a replaced execution")
            if record.completed:
                return
            if record.observe():
                raise RuntimeError("Cannot finalize a live execution")
            record.cleanup()
        if session.timeout_timer is not None:
            session.timeout_timer.cancel()
        from bernstein.core.agents.agent_ipc import unregister_stdin_pipe

        unregister_stdin_pipe(session.id)
        self._transition_to_dead(session, "stop confirmed", "execution observed dead by cooperative reaper")
        if record is not None:
            record.completed = True
            # Retain identity, discard strong execution handles and callbacks.
            record.request = lambda: None
            record.observe = lambda: False
            record.cleanup = lambda: None

    def _cooperative_stop_callbacks(self, session: AgentSession) -> tuple[Callable[[], None], Callable[[], bool]]:
        """Bind stop intent and observation to this session's actual execution handle."""
        execution = self._session_executions.get(session.id)
        if execution is not None:
            if execution.session is session:
                return execution.request, execution.observe
            return lambda: None, lambda: True
        in_process = self._in_process
        observe_thread = _in_process_observer(self, session)
        if observe_thread is not None:
            # Keep the real thread observable even if unrelated legacy cleanup
            # removes its registry entry. A stop request never joins or cleans it.
            assert in_process is not None
            return lambda: in_process.stop(session.id), observe_thread

        local_process = (
            session.runtime_backend == "local"
            and session.container_id is None
            and session.id not in self._sandbox_exec_handles
        )
        if local_process:
            if session.id in self._procs or session.pgid is not None:
                self._capture_session_execution(session, in_process=False, adapter=self._adapter)
                execution = self._session_executions[session.id]
                return execution.request, execution.observe
            # Missing provenance must not turn a possible synthetic identifier
            # into an OS target, nor turn an unknown worker into observed death.
            if session.pid is None or (
                in_process is not None and session.id not in self._procs and session.pgid is None
            ):
                return lambda: None, lambda: True

            def request_process_stop() -> None:
                assert session.pid is not None
                receipt = self._adapter.kill(session.pid)
                emit_process_reap_receipt(self._workdir, session.id, receipt, reason="stop_requested")

            def process_alive() -> bool:
                observed = self._check_alive_process(session)
                if observed is not None:
                    return observed
                if session.pgid is not None:
                    return platform_compat.process_group_alive(session.pgid)
                assert session.pid is not None
                return self._adapter.is_alive(session.pid)

            return request_process_stop, process_alive
        # Preserve existing policies for remote/container/sandbox runtimes.
        return lambda: self.kill(session), lambda: self.check_alive(session)

    def kill(self, session: AgentSession) -> None:
        """Terminate the agent process and mark session dead.

        Args:
            session: Agent session to kill.
        """
        if session.status == "dead" and session.model_call_id and session.finish_reason in _STOP_FINISH_REASONS:
            # The previous stop completed even if its ledger write failed.
            # Recover a retained result without signaling the old PID again.
            marker = self._workdir / ".sdd" / "runtime" / "completed" / session.id
            outcome = self.completion_marker_outcome(session, marker)
            if outcome is not None:
                if self._finalize_cleanup_call(session, outcome=outcome):
                    with suppress(OSError):
                        marker.unlink()
                return
        self.kill_with_model_call_outcome(session, None)

    def kill_with_model_call_outcome(self, session: AgentSession, outcome: _CompletionMarkerOutcome | None) -> bool:
        """Stop the session and report whether a supplied provider result was persisted."""
        if session.runtime_backend == "openclaw":
            return self._kill_openclaw(session, model_call_outcome=outcome)
        return self._kill_local(session, model_call_outcome=outcome)

    def _kill_openclaw(
        self, session: AgentSession, *, model_call_outcome: _CompletionMarkerOutcome | None = None
    ) -> bool:
        """Kill an agent running on the OpenClaw remote bridge."""
        try:
            self._bridge_cancel(session)
        except BridgeError as exc:
            logger.warning("OpenClaw cancellation failed for %s: %s", session.id, exc)
        return self._transition_to_dead(
            session,
            "remote bridge kill requested",
            "remote runtime cancellation requested by orchestrator",
            model_call_outcome=model_call_outcome,
        )

    def _kill_local(self, session: AgentSession, *, model_call_outcome: _CompletionMarkerOutcome | None = None) -> bool:
        """Kill a locally-running agent (container, in-process, or PID)."""
        # Sandbox-session-routed agents have no local PID; cancel the
        # future on its owning loop instead.
        sbx_handle = self._sandbox_exec_handles.get(session.id)
        if sbx_handle is not None:
            self._sandbox_exec_handles.pop(session.id, None)
            owned_session = self._sandbox_owned_sessions.get(session.id)
            if owned_session is None:
                cancel_session_exec(sbx_handle)
            # Issue #2162: per-spawn sessions are destroyed on kill so a
            # cancelled agent never leaves its container behind. Claimed
            # before the cancel, which sets off the exec-done callback.
            elif sbx_handle.teardown_claim.acquire(blocking=False):
                try:
                    cancel_session_exec(sbx_handle)
                    self._sync_back_killed_sandbox(owned_session, session.id)
                finally:
                    self._destroy_sandbox_session(session.id)
            # Otherwise the agent has exited and the callback is still
            # retrieving its commits. It destroys the session when done;
            # doing so here would lose them.
            return self._transition_to_dead(
                session,
                "kill requested",
                "sandbox session exec cancellation requested by orchestrator",
                model_call_outcome=model_call_outcome,
            )
        container_mgr = self._container_manager_for_session(session.id)
        if session.container_id and container_mgr is not None:
            handle = container_mgr.get_handle(session.id)
            if handle is not None:
                container_mgr.destroy(handle)
            self._sandbox_managers.pop(session.id, None)
        elif self._in_process is not None and self._backend == AgentBackend.IN_PROCESS:
            self._in_process.stop(session.id)
            exit_code_val = self._in_process.wait(session.id, timeout=5.0)
            if exit_code_val is not None:
                session.exit_code = exit_code_val
            self._in_process.cleanup(session.id)
        elif session.pid is not None:
            receipt = self._adapter.kill(session.pid)
            emit_process_reap_receipt(
                self._workdir,
                session.id,
                receipt,
                reason="kill_requested",
            )
        return self._transition_to_dead(
            session,
            "kill requested",
            "local process kill requested by orchestrator",
            model_call_outcome=model_call_outcome,
        )

    def _transition_to_dead(
        self,
        session: AgentSession,
        reason: str,
        detail: str,
        *,
        model_call_outcome: _CompletionMarkerOutcome | None = None,
    ) -> bool:
        """Transition session to dead and update team state."""
        self.collect_adapter_outcome(session, outcome=model_call_outcome)
        if session.status != "dead":
            transition_agent(
                session,
                "dead",
                actor="spawner",
                reason=reason,
                transition_reason=TransitionReason.ABORTED,
                abort_reason=session.abort_reason or AbortReason.SHUTDOWN_SIGNAL,
                abort_detail=(session.abort_detail or str(session.abort_reason)) if session.abort_reason else detail,
                finish_reason="kill_requested_after_abort" if session.abort_reason else "kill_requested",
            )
        self.revoke_agent_token(session.id)
        recorded = self._finalize_cleanup_call(
            session, outcome=model_call_outcome, error=session.abort_detail or detail
        )
        try:
            TeamStateStore(self._workdir / ".sdd").on_kill(session.id)
        except Exception as _ts_exc:
            logger.debug("Team state on_kill failed: %s", _ts_exc)
        return recorded
