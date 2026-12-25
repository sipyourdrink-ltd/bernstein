"""Embedded workspace orchestrator runner and approval-gate bridge for ACP v1.

Enables ``bernstein acp serve --stdio`` to execute governed workspace turns
in-process without requiring an external ``--server-url`` task server:

1. Persists tasks in ``<cwd>/.sdd/runtime/tasks.jsonl`` (:class:`TaskStore`)
   with authoritative lifecycle transitions (``open`` -> ``claimed`` ->
   ``done`` / ``failed`` / ``cancelled``) flushed to disk, and records every
   step in ``<cwd>/.sdd/runs/<run_id>/journal.jsonl`` (:class:`EventJournal`).
2. Streams live ``session/update`` notifications projected from the canonical
   :class:`EventJournal` via :class:`JournalACPProjector`.
3. Bridges :func:`bernstein.core.approval.gate.await_tool_call` (:class:`ApprovalQueue`)
   onto outbound ACP v1 ``session/request_permission`` RPCs, attributing decisions
   with a structured :class:`ApprovalPrincipal` and single-use nonce, and draining
   pending approvals cleanly on ``session/cancel`` or transport shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from bernstein.adapters.base import WaitableProcess, observe_fast_exit_probe
from bernstein.core.approval.gate import ApprovalConfig, ApprovalTimeoutError, await_tool_call, load_approval_config
from bernstein.core.approval.models import (
    ApprovalDecision,
    ApprovalNonceExpired,
    ApprovalPrincipal,
    PendingApproval,
    PrincipalKind,
    ResolvedApproval,
    internal_principal,
)
from bernstein.core.approval.queue import ApprovalQueue, QueueLockTimeout, settle_within_limit
from bernstein.core.config.platform_compat import IS_WINDOWS, kill_process_group, reap_process_group
from bernstein.core.protocols.acp.handlers import (
    ACPHandlerRegistry,
    PromptResult,
    PromptRunOutcome,
    extract_prompt_text,
    is_http_peer,
)
from bernstein.core.protocols.acp.projection import (
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    JournalACPProjector,
    infer_tool_kind,
)
from bernstein.core.protocols.acp.schema import INTERNAL_ERROR, ACPSchemaError
from bernstein.core.protocols.acp.session import resolve_session_journal_target
from bernstein.core.replay.journal import EventJournal, JournalPathError, UnsafeJournalError
from bernstein.core.tasks.models import ModelConfig
from bernstein.core.tasks.task_store_core import TaskStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from bernstein.adapters.base import SpawnResult
    from bernstein.core.protocols.acp.session import ACPSession

logger = logging.getLogger(__name__)

_PROBE_CLI_ADAPTERS: tuple[str, ...] = ("claude", "codex", "gemini", "agy", "qwen", "aider")
_NON_CLI_RUNTIME_ADAPTERS: frozenset[str] = frozenset({"generic", "openai_agents", "python_runtime"})
_MAX_DIFF_SNAPSHOT_BYTES: int = 2 * 1024 * 1024
_FILE_HINT_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})\b")
_CANCEL_PRINCIPAL = internal_principal("acp-runner/session-cancel")
_TRANSPORT_DENY_PRINCIPAL = internal_principal("acp-runner/transport-permission-unavailable")
TURN_APPROVAL_TOOL: Final[str] = "run_agent_turn"
_TURN_PERMISSION_OPTIONS: Final[tuple[dict[str, str], ...]] = (
    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
)
_UNSUPPORTED_TRANSPORT_PERMISSION_REASON: str = (
    "Interactive permission prompt ('session/request_permission') is unavailable on stateless HTTP "
    "transport (client_requester is None); use 'bernstein acp serve --stdio'."
)


@dataclass
class _ActiveWorker:
    """Live spawned worker process and its owning adapter for idempotent group reaping."""

    adapter: Any
    proc: subprocess.Popen[bytes] | None
    pid: int
    _reap_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _reaped: bool = field(default=False, init=False, repr=False)

    def reap(self) -> None:
        """Idempotently reap the worker process group without zombie-leader stalls."""
        with self._reap_lock:
            if self._reaped:
                return
            self._reaped = True

            proc = self.proc
            if self.pid > 0 and not IS_WINDOWS:
                with contextlib.suppress(OSError):
                    kill_process_group(self.pid, signal.SIGTERM)
            if proc is not None and proc.poll() is None:
                if self.pid <= 0 or proc.pid != self.pid:
                    with contextlib.suppress(OSError):
                        proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=0.2)

            if self.pid > 0:
                kill_fn = getattr(self.adapter, "kill", None)
                if callable(kill_fn):
                    with contextlib.suppress(Exception):
                        kill_fn(self.pid)
                else:
                    with contextlib.suppress(Exception):
                        reap_process_group(self.pid)

            _terminate_and_reap(proc)


def _terminate_and_reap(proc: subprocess.Popen[bytes] | None) -> None:
    """Terminate *proc* and guarantee it has exited before returning."""
    if proc is None or proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=0.5)


def _reap_worker(worker: _ActiveWorker | None) -> None:
    """Idempotently reap an entire worker process group without zombie-leader stalls."""
    if worker is not None:
        worker.reap()


def _read_utf8_text_if_valid(path: Path | None) -> str | None:
    """Return UTF-8 text content of *path*, or ``None`` for missing/oversized/binary/non-UTF-8 files."""
    if path is None or not path.is_file():
        return None
    try:
        if path.stat().st_size > _MAX_DIFF_SNAPSHOT_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _which_in_env(binary: str, env: Mapping[str, str] | None) -> str | None:
    if not binary:
        return None
    if env is not None:
        return shutil.which(binary, path=env.get("PATH", ""))
    return shutil.which(binary)


def adapter_binary_name(adapter_name: str) -> str:
    """Resolve the CLI executable name on ``PATH`` for a registered adapter key."""
    from bernstein.adapters.capability_profile import profile_binary_for
    from bernstein.adapters.report import _BINARY_OVERRIDES  # pyright: ignore[reportPrivateUsage]

    key = adapter_name.strip().lower()
    if key == "generic":
        return "generic-cli"
    override = _BINARY_OVERRIDES.get(key)
    if override is not None:
        return override
    return profile_binary_for(key) or key


def find_installed_cli_adapters(env: Mapping[str, str] | None = None) -> list[str]:
    """Return selectable CLI-backed adapter names whose binaries resolve on ``PATH``."""
    from bernstein.adapters.registry import selectable_adapter_names

    selectable = selectable_adapter_names()
    ordered_candidates: list[str] = [
        *[name for name in _PROBE_CLI_ADAPTERS if name in selectable],
        *sorted(selectable - set(_PROBE_CLI_ADAPTERS) - _NON_CLI_RUNTIME_ADAPTERS),
    ]
    found: list[str] = []
    for name in ordered_candidates:
        binary = adapter_binary_name(name)
        if binary and _which_in_env(binary, env) is not None:
            found.append(name)
    return found


def is_adapter_usable(
    explicit: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return ``True`` when the pinned adapter (or at least one selectable CLI adapter) is usable."""
    from bernstein.adapters.registry import selectable_adapter_names

    eff_env = env if env is not None else os.environ
    pinned = (explicit or eff_env.get("BERNSTEIN_DEFAULT_CLI") or "").strip().lower()
    if pinned == "mock":
        return True
    if pinned and pinned != "auto":
        if pinned not in selectable_adapter_names():
            return False
        if pinned in {"openai_agents", "python_runtime"}:
            return (_which_in_env("python3", eff_env) or _which_in_env("python", eff_env)) is not None
        binary = adapter_binary_name(pinned)
        return bool(binary) and _which_in_env(binary, eff_env) is not None
    return bool(find_installed_cli_adapters(eff_env))


@dataclass(slots=True)
class _ACPTaskRequest:
    """Minimal ``TaskCreateRequest``-compatible payload for embedded ACP turns."""

    title: str
    description: str
    role: str
    priority: int = 1
    scope: str = "small"
    complexity: str = "medium"
    task_type: str = "standard"
    estimated_minutes: int | None = None
    parent_task_id: str | None = None
    depends_on_repo: str | None = None
    tenant_id: str = "default"
    cell_id: str | None = None
    repo: str | None = None
    model: str | None = None
    effort: str | None = None
    batch_eligible: bool = False
    approval_required: bool = False
    eu_ai_act_risk: str = "minimal"
    risk_level: str = "low"
    parent_session_id: str | None = None
    parent_context: str | None = None
    retry_count: int | None = None
    max_retries: int | None = None
    retry_delay_s: float | None = None
    terminal_reason: str | None = None
    max_output_tokens: int | None = None

    @property
    def depends_on(self) -> tuple[str, ...]:
        return ()

    @property
    def owned_files(self) -> tuple[str, ...]:
        return ()

    @property
    def upgrade_details(self) -> None:
        return None

    @property
    def completion_signals(self) -> tuple[object, ...]:
        return ()

    @property
    def slack_context(self) -> None:
        return None

    @property
    def meta_messages(self) -> tuple[str, ...] | None:
        return None


class _NotifyingApprovalQueue(ApprovalQueue):
    """``ApprovalQueue`` subclass signalling an ``asyncio.Event`` on in-process ``push``.

    Tracks approval IDs pushed in-process so ``refresh_from_disk()`` ignores
    unsigned ``*.resolved.json`` files forged in the workspace before the
    nonce-checked ACP client response arrives.
    """

    def __init__(self, base_dir: Path, *, workdir: Path, wake_event: asyncio.Event) -> None:
        self._in_process_ids: set[str] = set()
        super().__init__(base_dir=base_dir, workdir=workdir)
        self._wake_event = wake_event

    def push(self, approval: PendingApproval) -> PendingApproval:
        with self._lock:
            self._in_process_ids.add(approval.id)
        pushed = super().push(approval)
        self._wake_event.set()
        return pushed

    def resolve(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        principal: ApprovalPrincipal | None = None,
        reason: str = "",
        nonce: bytes | str | None = None,
        source: str = "cli",
        channel: str | None = None,
    ) -> ResolvedApproval:
        resolution = super().resolve(
            approval_id,
            decision,
            principal=principal,
            reason=reason,
            nonce=nonce,
            source=source,
            channel=channel,
        )
        with self._lock:
            # Keep the authoritative snapshot protected if publication fails,
            # or if the id was pushed again meanwhile.
            if approval_id not in self._pending:
                self._in_process_ids.discard(approval_id)
        return resolution

    def _read_published(self, pending: PendingApproval) -> ResolvedApproval | None:
        """Ignore disk decisions for in-process ids; only the ACP client answers those."""
        return None if pending.id in self._in_process_ids else super()._read_published(pending)

    def refresh_from_disk(self) -> None:
        """Reload out-of-process pending approvals without letting disk files override in-process items."""
        with self._lock:
            protected_pending = {aid: self._pending[aid] for aid in self._in_process_ids if aid in self._pending}
            protected_unsettled = {aid for aid in self._in_process_ids if aid not in self._resolved}
            self._load_from_disk()
            for aid, orig_pending in protected_pending.items():
                self._pending[aid] = orig_pending
            for aid in protected_unsettled:
                self._resolved.pop(aid, None)


class ACPApprovalGateBridge:
    """Forwards pending :class:`ApprovalQueue` items to ACP ``session/request_permission``."""

    def __init__(
        self,
        *,
        workdir: Path,
        session: ACPSession,
        registry: ACPHandlerRegistry,
    ) -> None:
        self._workdir = workdir
        self._session = session
        self._registry = registry
        self._wake_event = asyncio.Event()
        self.queue = _NotifyingApprovalQueue(
            workdir / ".sdd" / "runtime" / "approvals",
            workdir=workdir,
            wake_event=self._wake_event,
        )
        self._handled_ids: set[str] = set()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        #: The turn's own wait for a decision, which also reads the queue.
        self.gate_task: asyncio.Task[ResolvedApproval | None] | None = None

    def start(self) -> None:
        """Start background watcher forwarding queued approvals to the ACP client."""
        self._task = asyncio.create_task(self._watch_loop())

    async def reject_all_pending(self, reason: str) -> None:
        """Reject any open pending approvals for this session as its turn ends.

        Stop the worker first: recording a rejection can wait for a lock that
        another process holds. This waits at most ``SETTLE_LIMIT_SECONDS``,
        and the recording goes on in its thread after that.
        """
        # The turn is over: nothing more is forwarded, and no decision that is
        # still being recorded can let the call through.
        self._stop_event.set()
        self._wake_event.set()
        if self.gate_task is not None:
            self.gate_task.cancel()
        # A late recording can run during the session's next turn, whose
        # requests it must leave alone.
        record = partial(self._record_rejections, reason, asked_until=time.time())
        try:
            await settle_within_limit(record, name=f"acp-reject-{self._session.session_id}")
        except TimeoutError:
            logger.warning("ACP cancel: the rejection of pending approvals is still waiting to be recorded")

    def _record_rejections(self, reason: str, *, asked_until: float) -> None:
        """Reject what this session asked up to *asked_until*, waiting for any lock on the way.

        A rejection that cannot be recorded is logged, not raised, so that the
        other requests are still tried. The request stays pending, and its
        timeout denies it.
        """
        try:
            self.queue.refresh_from_disk()
        except OSError as exc:
            logger.warning("ACP cancel: could not re-read pending approvals (%s)", type(exc).__name__)
        for pending in self.queue.list_pending(session_id=self._session.session_id):
            if pending.created_at > asked_until:
                continue
            try:
                self.queue.resolve(
                    pending.id,
                    ApprovalDecision.REJECT,
                    principal=_CANCEL_PRINCIPAL,
                    reason=reason,
                    source="acp-cancel",
                )
            except (KeyError, ApprovalNonceExpired):
                continue  # already decided or expired
            except (OSError, RuntimeError, ValueError) as exc:
                # The last two are an audit key that is missing or unusable.
                logger.warning("ACP cancel: approval %s was not rejected (%s)", pending.id, type(exc).__name__)

    async def _record_decision(
        self,
        pending: PendingApproval,
        decision: ApprovalDecision,
        *,
        principal: ApprovalPrincipal,
        reason: str,
        source: str,
        channel: str,
    ) -> None:
        """Record the answer to *pending* without waiting for a lock on the event loop.

        The gate allows the call only once the decision is recorded, and denies
        it when its own time runs out first. The client is asked only once, so
        a busy queue lock is tried again for as long as the gate waits.
        """
        resolve = partial(
            self.queue.resolve,
            pending.id,
            decision,
            principal=principal,
            reason=reason,
            nonce=pending.nonce,
            source=source,
            channel=channel,
        )

        def record() -> ResolvedApproval:
            while True:
                try:
                    return resolve()
                except QueueLockTimeout:
                    if pending.is_expired() or self._turn_is_ending():
                        raise

        try:
            await settle_within_limit(record, name=f"acp-resolve-{pending.id}")
        except (KeyError, ApprovalNonceExpired) as exc:  # no longer pending, already decided or expired
            logger.warning("ACP permission: the decision on %s was not recorded: %s", pending.id, exc)
        except QueueLockTimeout:
            logger.warning("ACP permission: the decision on %s was not recorded: the queue is locked", pending.id)
        except TimeoutError:
            logger.warning("ACP permission: the decision on %s is not recorded yet", pending.id)

    async def stop(self) -> None:
        """Stop background watcher cleanly, interrupting any in-flight permission RPC."""
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def _turn_is_ending(self) -> bool:
        """Return whether :meth:`reject_all_pending` settles whatever is still open."""
        cancel_event = self._session.active_cancel_event
        return self._stop_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    async def _watch_loop(self) -> None:
        while not self._turn_is_ending():
            self.queue.refresh_from_disk()
            for pending in self.queue.list_pending(session_id=self._session.session_id):
                if self._turn_is_ending():
                    return
                if pending.id in self._handled_ids:
                    continue
                self._handled_ids.add(pending.id)
                await self._forward_one(pending)

            self._wake_event.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=0.05)

    async def _forward_one(self, pending: PendingApproval) -> None:
        options: list[dict[str, Any]] | None
        if pending.tool_name == TURN_APPROVAL_TOOL:
            goal_summary = " ".join(str(pending.tool_args.get("goal") or "").split())[:120] or "(empty prompt)"
            detail = f"run agent turn: {goal_summary}"
            kind = "execute"
            locations = None
            options = [dict(opt) for opt in _TURN_PERMISSION_OPTIONS]
        else:
            operand = str(pending.tool_args.get("path") or pending.tool_args.get("file_path") or "")
            cmd = str(pending.tool_args.get("command") or "")
            detail = f"{pending.tool_name}: {operand or cmd}".strip(": ")
            kind = infer_tool_kind(pending.tool_name)
            locations = [{"path": operand}] if operand else None
            options = None

        decision_str, selected_kind = await self._registry.ask_permission_outcome(
            self._session.session_id,
            pending.tool_name,
            detail,
            tool_call_id=f"call-{pending.id[:12]}",
            kind=kind,
            locations=locations,
            options=options,
        )
        if self._turn_is_ending():
            return
        if selected_kind == "transport_unsupported":
            await self._record_decision(
                pending,
                ApprovalDecision.REJECT,
                principal=_TRANSPORT_DENY_PRINCIPAL,
                reason=_UNSUPPORTED_TRANSPORT_PERMISSION_REASON,
                source="acp-transport",
                channel="acp-http" if is_http_peer(self._session.peer) else "acp",
            )
            return

        if selected_kind == "allow_always":
            mapped = ApprovalDecision.ALWAYS
        elif decision_str == "approved":
            mapped = ApprovalDecision.ALLOW
        else:
            mapped = ApprovalDecision.REJECT

        # clientInfo.name is client-asserted during initialize (audit-attribution only).
        principal = ApprovalPrincipal(
            identifier=f"acp-client-asserted:{self._registry.client_name_for_peer(self._session.peer)}",
            auth_method="acp-v1",
            kind=PrincipalKind.HUMAN,
            grant=self._session.session_id,
        )
        channel = (
            "acp-stdio" if self._session.peer == "stdio" else "acp-http" if is_http_peer(self._session.peer) else "acp"
        )
        await self._record_decision(
            pending,
            mapped,
            principal=principal,
            reason=f"ACP permission outcome: {selected_kind}",
            source="acp",
            channel=channel,
        )


def resolve_embedded_adapter_name(explicit: str | None = None) -> str:
    """Resolve CLI adapter name for embedded execution."""
    candidate = (explicit or os.environ.get("BERNSTEIN_DEFAULT_CLI") or "").strip().lower()
    if candidate and candidate != "auto":
        return candidate
    installed = find_installed_cli_adapters()
    if installed:
        return installed[0]
    return "mock"


def _guess_target_file(workdir: Path, prompt_text: str) -> Path | None:
    for match in _FILE_HINT_RE.finditer(prompt_text):
        rel = match.group(1)
        candidate = (workdir / rel).resolve()
        try:
            candidate.relative_to(workdir.resolve())
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    app_py = workdir / "app.py"
    return app_py if app_py.is_file() else None


@dataclass
class EmbeddedOrchestratorRunner:
    """In-process workspace runner backing ``bernstein acp serve --stdio``."""

    registry: ACPHandlerRegistry
    adapter_name: str | None = None
    worker_executor: Callable[[ACPSession, str, Path, asyncio.Event], Awaitable[str]] | None = None
    _active_workers: dict[str, _ActiveWorker] = field(
        default_factory=dict[str, _ActiveWorker],
        init=False,
        repr=False,
    )
    _workers_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
    )
    _active_bridges: dict[str, ACPApprovalGateBridge] = field(
        default_factory=dict[str, ACPApprovalGateBridge],
        init=False,
        repr=False,
    )
    #: Keeps a reference to each running task, as the event loop does not.
    _rejecting: set[asyncio.Task[None]] = field(
        default_factory=set["asyncio.Task[None]"],
        init=False,
        repr=False,
    )

    def _pop_active_worker(self, session_id: str) -> _ActiveWorker | None:
        with self._workers_lock:
            return self._active_workers.pop(session_id, None)

    def _set_active_worker(self, session_id: str, worker: _ActiveWorker) -> None:
        with self._workers_lock:
            self._active_workers[session_id] = worker

    async def create_legacy_task(self, prompt: str, cwd: str, role: str) -> PromptResult:
        """Persist a task directly into ``<cwd>/.sdd/runtime/tasks.jsonl`` for legacy ``prompt``."""
        workdir = Path(cwd).resolve()
        if not workdir.is_dir():
            return PromptResult(session_id="", accepted=False, message=f"workspace {cwd!r} does not exist")
        tasks_path = workdir / ".sdd" / "runtime" / "tasks.jsonl"
        tasks_path.parent.mkdir(parents=True, exist_ok=True)
        store = TaskStore(tasks_path)
        store.replay_jsonl()
        task = await store.create(
            _ACPTaskRequest(title=prompt[:100] or "ACP task", description=prompt, role=role)  # type: ignore[arg-type]
        )
        await store.flush_buffer()
        return PromptResult(session_id=task.id, accepted=True)

    async def cancel_session(self, session_id: str, reason: str) -> bool:
        """Reap the entire active worker process group, then start rejecting pending approvals.

        The stdio transport reads no other frame until this returns, so it does
        not wait for the rejections. The cancelled turn does.
        """
        bridge = self._active_bridges.get(session_id)
        worker = self._pop_active_worker(session_id)
        if worker is not None:
            await asyncio.to_thread(_reap_worker, worker)
        if bridge is not None:
            rejecting = asyncio.create_task(bridge.reject_all_pending(reason))
            self._rejecting.add(rejecting)
            rejecting.add_done_callback(self._rejecting.discard)
        return True

    async def run_prompt(
        self,
        session: ACPSession,
        blocks: list[dict[str, Any]],
        cancel_event: asyncio.Event,
    ) -> PromptRunOutcome:
        """Execute one governed turn in ``session.cwd`` and stream ``EventJournal`` updates."""
        if cancel_event.is_set():
            return PromptRunOutcome(stop_reason="cancelled")

        workdir = Path(session.cwd).resolve()
        if not workdir.is_dir():
            raise ACPSchemaError(INTERNAL_ERROR, "workspace directory does not exist")

        prompt_text = extract_prompt_text(blocks).strip() or "(empty prompt)"
        title = prompt_text.splitlines()[0][:120]

        sdd_dir = workdir / ".sdd"
        _jpath, expected_inode, journal_ok = resolve_session_journal_target(sdd_dir, session.run_id)
        if not journal_ok:
            raise ACPSchemaError(
                INTERNAL_ERROR,
                f"refusing unsafe session journal for {session.session_id}",
            )
        expected_run_dir_inode: tuple[int, int] | None = None
        run_dir_candidate = sdd_dir / "runs" / session.run_id
        with contextlib.suppress(OSError):
            dir_st = run_dir_candidate.lstat()
            if dir_st.st_ino != 0:
                expected_run_dir_inode = (dir_st.st_dev, dir_st.st_ino)
        try:
            journal = EventJournal.resume(
                session.run_id,
                sdd_dir,
                expected_inode=expected_inode,
                expected_run_dir_inode=expected_run_dir_inode,
                must_not_exist=expected_inode is None,
                strict_identity=True,
            )
        except (UnsafeJournalError, JournalPathError, ValueError) as exc:
            logger.warning("acp.run_prompt rejected journal for %s: %s", session.session_id, exc)
            raise ACPSchemaError(
                INTERNAL_ERROR,
                f"refusing unsafe or invalid session journal for {session.session_id}",
            ) from exc

        session.set_active_task_id(session.session_id)
        (sdd_dir / "runtime").mkdir(parents=True, exist_ok=True)
        store = TaskStore(sdd_dir / "runtime" / "tasks.jsonl")
        store.replay_jsonl()

        projector = JournalACPProjector()
        pending_updates: list[dict[str, Any]] = []

        def _on_journal_entry(entry: dict[str, Any]) -> None:
            pending_updates.extend(projector.feed_raw_entry(entry, include_user_messages=False))

        async def _flush_updates() -> None:
            while pending_updates:
                batch = list(pending_updates)
                pending_updates.clear()
                for upd in batch:
                    await self.registry.emit_session_update(session.session_id, upd)

        def _cancel_reason() -> str:
            return session.cancel_reason or "cancelled by client"

        journal.set_observer(_on_journal_entry)
        bridge = ACPApprovalGateBridge(workdir=workdir, session=session, registry=self.registry)
        self._active_bridges[session.session_id] = bridge
        bridge.start()
        created_task_id: str | None = None
        settled = False

        async def _settle_cancelled(task_id: str, reason: str) -> PromptRunOutcome:
            nonlocal settled
            worker = self._pop_active_worker(session.session_id)
            if worker is not None:
                await asyncio.to_thread(_reap_worker, worker)
            await bridge.reject_all_pending(reason)
            with contextlib.suppress(KeyError, ValueError):
                await store.cancel(task_id, reason)
            await store.flush_buffer()
            settled = True
            journal.record("task_cancelled", task_id=task_id, reason=reason)
            await _flush_updates()
            return PromptRunOutcome(stop_reason="cancelled", usage=projector.usage_summary())

        try:
            journal.record("user_prompt", session_id=session.session_id, text=prompt_text)

            task = await store.create(
                _ACPTaskRequest(title=title, description=prompt_text, role=session.role)  # type: ignore[arg-type]
            )
            created_task_id = task.id
            await store.claim_by_id(task.id, claimed_by_session=session.session_id)
            await store.flush_buffer()

            journal.record(
                "plan.graph.full",
                goal=prompt_text,
                tasks=[{"id": task.id, "title": title, "role": session.role, "priority": 1, "depends_on": []}],
            )
            journal.record("agent_thought", text=f"Preparing governed execution for: {title}")
            await _flush_updates()

            target_file = _guess_target_file(workdir, prompt_text)
            rel_target = target_file.relative_to(workdir).as_posix() if target_file is not None else "."
            before_text = _read_utf8_text_if_valid(target_file)

            journal.record(
                "task_claimed",
                task_id=task.id,
                title=title,
                tool="edit_file",
                args={"path": rel_target},
            )
            await _flush_updates()

            if cancel_event.is_set():
                return await _settle_cancelled(task.id, _cancel_reason())

            # Gate workspace write/execution through core.approval.gate + ApprovalQueue,
            # racing against cancel_event so mid-permission cancel or EOF wakes immediately.
            prompt_summary = " ".join(prompt_text.split())[:120] or "(empty prompt)"
            ws_cfg = load_approval_config(workdir)
            effective_cfg = (
                ApprovalConfig(interactive=False, timeout_seconds=ws_cfg.timeout_seconds, smart_auto_approve=True)
                if session.mode == "auto" and not is_http_peer(session.peer)
                else ApprovalConfig(
                    interactive=True,
                    timeout_seconds=max(1, min(ws_cfg.timeout_seconds, int(self.registry.permission_timeout_s))),
                    smart_auto_approve=ws_cfg.smart_auto_approve,
                )
            )
            gate_task = asyncio.create_task(
                await_tool_call(
                    session_id=session.session_id,
                    agent_role=session.role,
                    tool_name=TURN_APPROVAL_TOOL,
                    tool_args={"goal": prompt_summary},
                    workdir=workdir,
                    queue=bridge.queue,
                    config=effective_cfg,
                )
            )
            bridge.gate_task = gate_task
            cancel_wait = asyncio.create_task(cancel_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {gate_task, cancel_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_wait in done or cancel_event.is_set():
                    if not gate_task.done():
                        gate_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, ApprovalTimeoutError):
                        await gate_task
                    return await _settle_cancelled(task.id, _cancel_reason())
                resolution = await gate_task
            except ApprovalTimeoutError as exc:
                await bridge.reject_all_pending("approval timeout")
                await bridge.stop()
                await store.fail(task.id, str(exc))
                await store.flush_buffer()
                settled = True
                journal.record("task_failed", task_id=task.id, reason=str(exc))
                journal.record("agent_message", text=f"Approval timed out: {exc}")
                await _flush_updates()
                return PromptRunOutcome(stop_reason="end_turn", usage=projector.usage_summary())
            finally:
                if not cancel_wait.done():
                    cancel_wait.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await cancel_wait

            if cancel_event.is_set():
                return await _settle_cancelled(task.id, _cancel_reason())

            if resolution is not None and resolution.decision is ApprovalDecision.REJECT:
                reason_msg = resolution.reason or "Tool execution rejected by client"
                await store.fail(task.id, reason_msg)
                await store.flush_buffer()
                settled = True
                journal.record("task_failed", task_id=task.id, reason=reason_msg)
                journal.record("agent_message", text=f"Action skipped: {reason_msg}")
                journal.record(
                    "usage_update",
                    input_tokens=max(1, len(prompt_text) // 4),
                    output_tokens=12,
                    size=DEFAULT_CONTEXT_WINDOW_TOKENS,
                )
                await _flush_updates()
                return PromptRunOutcome(stop_reason="end_turn", usage=projector.usage_summary())

            # Execute worker turn (custom executor or registered CLI adapter).
            summary_text, exit_code, was_cancelled = await self._execute_worker(
                session=session,
                task_id=task.id,
                task_title=title,
                prompt_text=prompt_text,
                workdir=workdir,
                journal=journal,
                cancel_event=cancel_event,
            )
            if was_cancelled:
                return await _settle_cancelled(task.id, _cancel_reason())

            in_tokens = max(1, len(prompt_text) // 4)
            out_tokens = max(1, len(summary_text) // 4)

            if exit_code != 0:
                fail_reason = f"Worker exited with code {exit_code}: {summary_text}"
                await store.fail(task.id, fail_reason)
                await store.flush_buffer()
                settled = True
                journal.record("task_failed", task_id=task.id, reason=fail_reason)
                journal.record(
                    "usage_update",
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    size=DEFAULT_CONTEXT_WINDOW_TOKENS,
                )
                journal.record("agent_message", text=fail_reason)
                await _flush_updates()
                return PromptRunOutcome(stop_reason="end_turn", usage=projector.usage_summary())

            after_text = _read_utf8_text_if_valid(target_file)
            if before_text is not None and after_text is not None and after_text != before_text:
                journal.record(
                    "task_diff_captured",
                    task_id=task.id,
                    path=rel_target,
                    old_text=before_text,
                    new_text=after_text,
                )

            await store.complete(task.id, summary_text)
            await store.flush_buffer()
            settled = True

            journal.record("task_completed", task_id=task.id, summary=summary_text)
            journal.record(
                "usage_update",
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                size=DEFAULT_CONTEXT_WINDOW_TOKENS,
            )
            journal.record("agent_message", text=summary_text)
            await _flush_updates()
            return PromptRunOutcome(stop_reason="end_turn", usage=projector.usage_summary())
        except asyncio.CancelledError:
            if created_task_id is not None and not settled:
                worker = self._pop_active_worker(session.session_id)
                if worker is not None:
                    _reap_worker(worker)
                await bridge.reject_all_pending("transport closed")
                with contextlib.suppress(KeyError, ValueError):
                    await store.cancel(created_task_id, "transport closed")
                await store.flush_buffer()
                settled = True
                with contextlib.suppress(UnsafeJournalError):
                    journal.record("task_cancelled", task_id=created_task_id, reason="transport closed")
            raise
        except Exception as exc:
            if created_task_id is not None and not settled:
                worker = self._pop_active_worker(session.session_id)
                if worker is not None:
                    await asyncio.to_thread(_reap_worker, worker)
                await bridge.reject_all_pending(str(exc))
                with contextlib.suppress(KeyError, ValueError):
                    await store.fail(created_task_id, str(exc))
                await store.flush_buffer()
                settled = True
                with contextlib.suppress(UnsafeJournalError):
                    journal.record("task_failed", task_id=created_task_id, reason=str(exc))
                with contextlib.suppress(Exception):
                    await _flush_updates()
            if isinstance(exc, (UnsafeJournalError, JournalPathError)):
                logger.warning("acp.run_prompt journal failure mid-turn for %s: %s", session.session_id, exc)
                raise ACPSchemaError(
                    INTERNAL_ERROR,
                    f"refusing unsafe session journal for {session.session_id}",
                ) from exc
            raise
        finally:
            self._active_bridges.pop(session.session_id, None)
            if not settled:
                with contextlib.suppress(Exception):
                    await store.flush_buffer()
            journal.set_observer(None)
            await bridge.stop()

    async def _execute_worker(
        self,
        *,
        session: ACPSession,
        task_id: str,
        task_title: str,
        prompt_text: str,
        workdir: Path,
        journal: EventJournal,
        cancel_event: asyncio.Event,
    ) -> tuple[str, int, bool]:
        """Run worker step and return ``(summary_text, exit_code, was_cancelled)``."""
        if self.worker_executor is not None:
            out = await self.worker_executor(session, prompt_text, workdir, cancel_event)
            return out, 0, cancel_event.is_set()

        chosen_adapter = resolve_embedded_adapter_name(self.adapter_name)
        from bernstein.adapters.mock import MockAgentAdapter
        from bernstein.adapters.registry import get_adapter

        adapter = get_adapter(chosen_adapter)
        model_name = str(getattr(adapter, "default_model", None) or "mock")
        model_cfg = ModelConfig(model=model_name, effort="medium")
        run_sess_id = f"{session.run_id}-{session.turn_count}"
        adapter_any: Any = adapter

        probe_worker: _ActiveWorker | None = None

        def _on_probe_start(proc_obj: WaitableProcess) -> None:
            nonlocal probe_worker
            pid_val = int(getattr(proc_obj, "pid", 0) or 0)
            raw_p = cast("subprocess.Popen[bytes]", proc_obj) if isinstance(proc_obj, subprocess.Popen) else None
            probe_worker = _ActiveWorker(adapter=adapter, proc=raw_p, pid=pid_val)
            self._set_active_worker(session.session_id, probe_worker)
            if cancel_event.is_set():
                _reap_worker(probe_worker)

        def _spawn_sync() -> SpawnResult:
            with observe_fast_exit_probe(_on_probe_start):
                if isinstance(adapter, MockAgentAdapter):
                    return adapter_any.spawn(
                        prompt=prompt_text,
                        workdir=workdir,
                        model_config=model_cfg,
                        session_id=run_sess_id,
                        timeout_seconds=120,
                        task_id=task_id,
                        task_title=task_title,
                    )
                return adapter_any.spawn(
                    prompt=prompt_text,
                    workdir=workdir,
                    model_config=model_cfg,
                    session_id=run_sess_id,
                    timeout_seconds=120,
                )

        spawn_res: SpawnResult
        try:
            spawn_res = await asyncio.to_thread(_spawn_sync)
        except Exception:
            if cancel_event.is_set():
                worker = self._pop_active_worker(session.session_id) or probe_worker
                if worker is not None:
                    await asyncio.to_thread(_reap_worker, worker)
                return "Cancelled", 0, True
            raise

        raw_proc = spawn_res.proc
        proc: subprocess.Popen[bytes] | None = (
            cast("subprocess.Popen[bytes]", raw_proc) if isinstance(raw_proc, subprocess.Popen) else None
        )
        worker_pid = spawn_res.pid or (proc.pid if proc is not None else 0)
        if probe_worker is not None:
            worker_handle = probe_worker
            if worker_handle.proc is None and proc is not None:
                worker_handle.proc = proc
            if worker_handle.pid <= 0 and worker_pid > 0:
                worker_handle.pid = worker_pid
        else:
            worker_handle = _ActiveWorker(adapter=adapter, proc=proc, pid=worker_pid)
        if not cancel_event.is_set():
            self._set_active_worker(session.session_id, worker_handle)
        if worker_pid > 0:
            journal.record("worker_spawned", task_id=task_id, pid=worker_pid, adapter=chosen_adapter)

        try:
            while proc is not None and proc.poll() is None:
                if cancel_event.is_set():
                    self._pop_active_worker(session.session_id)
                    await asyncio.to_thread(_reap_worker, worker_handle)
                    return "Cancelled", 0, True
                await asyncio.sleep(0.03)
        except asyncio.CancelledError:
            self._pop_active_worker(session.session_id)
            _reap_worker(worker_handle)
            raise
        finally:
            self._pop_active_worker(session.session_id)
            if spawn_res.timeout_timer is not None:
                spawn_res.timeout_timer.cancel()
            if cancel_event.is_set() and proc is not None and proc.poll() is None:
                _reap_worker(worker_handle)

        if cancel_event.is_set():
            await asyncio.to_thread(_reap_worker, worker_handle)
            return "Cancelled", 0, True

        exit_code = int(proc.returncode) if proc is not None and proc.returncode is not None else 0
        log_tail = ""
        if spawn_res.log_path.is_file():
            with contextlib.suppress(OSError):
                text = spawn_res.log_path.read_text(encoding="utf-8", errors="replace")
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                if lines:
                    log_tail = lines[-1]
        summary = log_tail or f"Completed task ({chosen_adapter}): {task_title}"
        return summary, exit_code, False


__all__ = [
    "ACPApprovalGateBridge",
    "EmbeddedOrchestratorRunner",
    "adapter_binary_name",
    "find_installed_cli_adapters",
    "is_adapter_usable",
    "resolve_embedded_adapter_name",
]
