"""File-backed queue of pending tool-call approvals.

Persists :class:`PendingApproval` entries under
``.sdd/runtime/approvals/*.json`` using atomic writes (``os.replace``).
An in-process :class:`asyncio.Event` per approval id wakes the
security-layer gate as soon as this process resolves the request. A decision
another process publishes (web UI, CLI) sets no event here, so a waiter also
re-reads the resolution file every :data:`PUBLISHED_POLL_SECONDS`.

Resolvers take a lock file in the queue directory while they check for an
earlier decision, append the audit record and publish, so the first decision
stands across processes.

The default TTL is 10 minutes; callers may override it per-push or via
``bernstein.yaml :: approvals.timeout_seconds``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import yaml

from bernstein.core.approval.models import (
    ApprovalDecision,
    ApprovalNonceExpired,
    ApprovalNonceMismatch,
    ApprovalPrincipal,
    ApprovalPrincipalRequired,
    ApprovalTimeoutError,
    PendingApproval,
    ResolvedApproval,
    internal_principal,
)
from bernstein.core.security.sanitize import sanitize_log

if TYPE_CHECKING:
    from collections.abc import Iterator

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

#: Default time-to-live for a queued approval, in seconds.
DEFAULT_TTL_SECONDS: int = 600

#: How often a waiter looks for a decision published by another process.
PUBLISHED_POLL_SECONDS: float = 0.25

#: Principal recorded when a queued approval times out with no decision. The
#: rejection is the server's, not a person's, and the record says so rather
#: than leaving the deciding party blank for a reader to guess at.
TTL_EXPIRY_PRINCIPAL: ApprovalPrincipal = internal_principal("approval-queue/ttl-expiry")

#: Principal recorded when :meth:`ApprovalQueue.evict_expired` sweeps a lapsed
#: approval. Distinct from the wait-side expiry so the chain says which of the
#: two server paths produced the rejection.
SWEEPER_PRINCIPAL: ApprovalPrincipal = internal_principal("approval-queue/sweeper")

#: Principal a resolution sentinel written before principals were captured
#: rehydrates with. Such a record is genuinely unattributable, so it is loaded
#: as synthetic rather than guessed at: the terminal state is preserved (an
#: already-decided approval must not reopen) while the record says plainly that
#: no principal was captured for it.
LEGACY_RECORD_PRINCIPAL: ApprovalPrincipal = internal_principal("approval-queue/legacy-record")

#: Relative directory used for on-disk persistence. All files live under
#: ``<workdir>/.sdd/runtime/approvals/`` so a single workdir hosts one
#: logical queue shared across the TUI, web, and CLI resolvers.
_RUNTIME_DIR = Path(".sdd") / "runtime" / "approvals"

#: Suffix for decision sentinels written next to the pending files.
_RESOLVED_SUFFIX = ".resolved.json"

#: Filename suffix for pending approval records.
_PENDING_SUFFIX = ".json"

#: Lock file that serialises resolvers in different processes.
_LOCK_NAME = ".resolve.lock"


def _coerce_nonce(value: bytes | bytearray | str) -> bytes | None:
    """Return *value* normalised to raw bytes, or ``None`` if unparseable.

    Accepts raw bytes (already in the right form) or a hex string (the
    wire form used over HTTP/SSE). Anything else, including the empty
    string, returns ``None`` so the caller surfaces a nonce mismatch
    rather than silently accepting the reply.
    """
    if isinstance(value, (bytes, bytearray)):
        return bytes(value) if value else None
    if isinstance(value, str) and value:
        try:
            return bytes.fromhex(value)
        except ValueError:
            return None
    return None


def _nonces_equal(a: bytes, b: bytes) -> bool:
    """Constant-time equality check for two nonce byte-strings."""
    import hmac

    return hmac.compare_digest(a, b)


def _lock_fd(fd: int) -> None:
    """Take an exclusive lock on *fd* that the OS drops if this process dies."""
    if sys.platform == "win32":
        # Retries for about ten seconds, then raises OSError.
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    """Release the lock taken by :func:`_lock_fd`."""
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _exclusive(lock_path: Path) -> Iterator[None]:
    """Hold *lock_path* against every other process and queue instance."""
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _lock_fd(fd)
        try:
            yield
        finally:
            # Closing the file releases the lock as well.
            with contextlib.suppress(OSError):
                _unlock_fd(fd)
    finally:
        os.close(fd)


def _argument_bytes(tool_args: Any) -> bytes:
    """Return the canonical encoding of *tool_args* used to digest and compare them.

    ASCII escapes preserve every string accepted by the queue's JSON reader,
    including legacy unpaired surrogates.
    """
    return json.dumps(tool_args, sort_keys=True, separators=(",", ":")).encode("ascii")


def _parse_resolution(raw: Any, approval_id: str, pending: PendingApproval | None) -> ResolvedApproval:
    """Build the resolution of *approval_id* from a decoded resolution file.

    Raises:
        ValueError: When the content is not a decision on this approval, or
            records a different tool call from the one in *pending*.
    """
    if not isinstance(raw, dict):
        raise ValueError("resolution is not a JSON object")
    record = cast("dict[str, Any]", raw)
    if record.get("approval_id") != approval_id:
        raise ValueError("resolution names another approval")
    # Older versions wrote only the decision, so there may be nothing to compare.
    if (
        pending is not None
        and "tool_args" in record
        and (
            record.get("tool_name") != pending.tool_name
            or _argument_bytes(record["tool_args"]) != _argument_bytes(pending.tool_args)
        )
    ):
        raise ValueError("resolution describes another tool call")
    principal_raw: Any = record.get("principal")
    try:
        principal = (
            ApprovalPrincipal.from_dict(cast("dict[str, Any]", principal_raw))
            if isinstance(principal_raw, dict)
            else LEGACY_RECORD_PRINCIPAL
        )
    except ValueError as exc:
        logger.warning("Resolution of %s has an unusable principal: %s", sanitize_log(approval_id), exc)
        principal = LEGACY_RECORD_PRINCIPAL
    return ResolvedApproval(
        approval_id=approval_id,
        decision=ApprovalDecision(str(record.get("decision", ""))),
        principal=principal,
        reason=str(record.get("reason", "")),
        resolved_at=float(record.get("resolved_at", 0.0)),
    )


def _atomic_write(path: Path, payload: str) -> None:
    """Write *payload* to *path* atomically via ``os.replace``.

    A temp file is created in the same directory so the rename stays on
    one filesystem (rename across filesystems is not atomic on POSIX).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        # Clean up temp on failure; swallow cleanup errors so the original
        # exception surfaces.
        with contextlib.suppress(OSError):
            Path(tmp_name).unlink()
        raise


class ApprovalQueue:
    """Thread-safe, file-backed queue of pending tool-call approvals.

    The queue is intentionally lightweight: it holds FIFO order, wires
    one :class:`asyncio.Event` per approval id so an agent coroutine can
    ``await wait_for(id)``, and mirrors every state change to
    ``<base_dir>/*.json`` so out-of-process resolvers (the web UI and the
    ``bernstein approve`` CLI) decide the same requests.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        audit_dir: Path | None = None,
        workdir: Path | None = None,
    ) -> None:
        """Create a queue rooted at *base_dir* (defaults to cwd)."""
        if base_dir is None:
            base_dir = Path.cwd() / _RUNTIME_DIR
        self._base_dir = base_dir
        if audit_dir is not None:
            self._audit_dir = audit_dir
        elif workdir is not None:
            self._audit_dir = workdir / ".sdd" / "audit"
        else:
            sdd = None
            curr = base_dir.resolve()
            for parent in [curr, *curr.parents]:
                if parent.name == ".sdd":
                    sdd = parent
                    break
            self._audit_dir = (sdd / "audit") if sdd else (base_dir / "audit")
        self._lock = threading.RLock()
        self._pending: dict[str, PendingApproval] = {}
        self._resolved: dict[str, ResolvedApproval] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._load_from_disk()

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    @property
    def base_dir(self) -> Path:
        """Return the on-disk directory that backs this queue."""
        return self._base_dir

    @property
    def audit_dir(self) -> Path:
        """Return the audit log directory for chain-recorded resolutions."""
        return self._audit_dir

    def _member_path(self, approval_id: str, suffix: str) -> Path:
        """Return the queue-member path for *approval_id*, containment-checked.

        The id becomes a filename component; normalise the candidate and
        require it to stay inside ``base_dir`` so a hostile id (``../``,
        absolute path) cannot address files outside the queue directory.
        """
        base = os.path.realpath(self._base_dir)
        candidate = os.path.realpath(os.path.join(base, f"{approval_id}{suffix}"))
        if not candidate.startswith(base + os.sep):
            raise ValueError("approval id must resolve inside the queue directory")
        return Path(candidate)

    def _pending_path(self, approval_id: str) -> Path:
        """Return the pending-file path for *approval_id*."""
        return self._member_path(approval_id, _PENDING_SUFFIX)

    def _resolved_path(self, approval_id: str) -> Path:
        """Return the decision-sentinel path for *approval_id*."""
        return self._member_path(approval_id, _RESOLVED_SUFFIX)

    def _load_from_disk(self) -> None:
        """Rehydrate in-memory state from existing JSON files.

        Both pending and already-resolved entries are restored so that a
        fresh queue instance in a different process (the CLI, the web
        server, etc.) sees the same authoritative state as the producer.
        """
        if not self._base_dir.exists():
            return
        for entry in sorted(self._base_dir.glob(f"*{_PENDING_SUFFIX}")):
            if entry.name.endswith(_RESOLVED_SUFFIX):
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Skipping unreadable approval %s: %s", entry.name, exc)
                continue
            approval = PendingApproval.from_dict(data)
            self._pending[approval.id] = approval

        for entry in sorted(self._base_dir.glob(f"*{_RESOLVED_SUFFIX}")):
            approval_id = entry.name.removesuffix(_RESOLVED_SUFFIX)
            # Whatever the content does to the parser, it is not a decision. An
            # error escaping here would reach the hook gate, which lets a call
            # through when the queue itself fails.
            try:
                raw = json.loads(entry.read_text(encoding="utf-8"))
                resolution = _parse_resolution(raw, approval_id, self._pending.get(approval_id))
            except Exception as exc:
                logger.warning("Skipping unusable resolution %s: %s", entry.name, exc)
                continue
            self._resolved[approval_id] = resolution
            # A crash after publishing the resolution can leave its pending file behind.
            self._pending.pop(approval_id, None)

    def _decision_lock(self, approval_id: str) -> contextlib.AbstractContextManager[None]:
        """Exclude resolvers in other processes while *approval_id* is decided.

        Call with ``self._lock`` held. An id that is not pending here has
        nothing to publish, so no lock file is touched for it.
        """
        if approval_id not in self._pending:
            return contextlib.nullcontext()
        return _exclusive(self._base_dir / _LOCK_NAME)

    def _read_published(self, pending: PendingApproval) -> ResolvedApproval | None:
        """Return the decision on disk for *pending*, or ``None`` if there is none.

        Only a complete record of this exact tool call with a named principal
        counts. Anything else in the file is not a decision.

        Raises:
            OSError: When the file exists but cannot be read, so whether a
                decision was published is unknown.
        """
        try:
            raw = json.loads(self._resolved_path(pending.id).read_text(encoding="utf-8"))
            resolution = _parse_resolution(raw, pending.id, pending)
            if "tool_args" not in raw or resolution.principal == LEGACY_RECORD_PRINCIPAL:
                raise ValueError("resolution lacks the tool arguments or the principal")
        except FileNotFoundError:
            return None
        except OSError:
            raise
        except Exception as exc:
            logger.debug("Ignoring unusable resolution of %s: %s", sanitize_log(pending.id), exc)
            return None
        return resolution

    def _adopt_published(self, approval_id: str) -> ResolvedApproval | None:
        """Return the known decision, taking over one another process published.

        Raises:
            OSError: See :meth:`_read_published`.
        """
        with self._lock:
            known = self._resolved.get(approval_id)
            pending = self._pending.get(approval_id)
            if known is not None or pending is None:
                return known
            published = self._read_published(pending)
            if published is not None:
                self._resolved[approval_id] = published
                self._pending.pop(approval_id, None)
            return published

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def push(self, approval: PendingApproval) -> PendingApproval:
        """Enqueue *approval* and return it.

        The on-disk JSON is written atomically; the in-memory entry is
        added under the queue lock so concurrent ``push``/``resolve`` is
        safe. An :class:`asyncio.Event` is lazily prepared so a later
        :meth:`wait_for` call can observe the decision without races.
        """
        payload = json.dumps(approval.to_dict(), indent=2, sort_keys=True)
        # The producer still owns its nested argument values. Keep the same
        # detached JSON snapshot that a second process would read from disk.
        snapshot = PendingApproval.from_dict(json.loads(payload))
        with self._lock:
            _atomic_write(self._pending_path(approval.id), payload)
            self._pending[approval.id] = snapshot
            self._events.setdefault(approval.id, asyncio.Event())
        logger.info(
            "Queued approval %s for tool=%s session=%s ttl=%ss",
            approval.id,
            approval.tool_name,
            approval.session_id,
            approval.ttl_seconds,
        )
        return approval

    def list_pending(self, session_id: str | None = None, *, now: float | None = None) -> list[PendingApproval]:
        """Return pending approvals in FIFO order.

        Expired entries are filtered out of the returned list but remain
        on disk until a resolver (or the next :meth:`wait_for` timeout)
        evicts them. Requests another process has decided are left out.

        Args:
            session_id: When given, only return approvals for this
                session id.
            now: Optional injected timestamp for deterministic tests.
        """
        with self._lock:
            items = list(self._pending.values())
        items.sort(key=lambda a: a.created_at)
        if session_id is not None:
            items = [a for a in items if a.session_id == session_id]
        current = time.time() if now is None else now
        return [deepcopy(a) for a in items if not a.is_expired(now=current) and self.get_resolution(a.id) is None]

    def get(self, approval_id: str) -> PendingApproval | None:
        """Return the pending approval with *approval_id*, or ``None``."""
        with self._lock:
            return deepcopy(self._pending.get(approval_id))

    def resolve(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        principal: ApprovalPrincipal | None,
        reason: str = "",
        nonce: bytes | str | None = None,
        source: str = "human",
        channel: str | None = None,
    ) -> ResolvedApproval:
        """Record an operator decision for *approval_id*.

        Resolving the same id more than once is idempotent: the first
        call wins and subsequent calls return the original resolution
        unchanged. This holds across processes too (web UI + CLI
        acting on the same approval): a decision already published by
        another process stands, and no second audit record is appended.

        Audit and publication errors propagate to the resolver. Until
        publication succeeds the request and its nonce remain pending.

        Args:
            approval_id: Id of the pending approval to resolve.
            decision: Operator verdict.
            principal: The party the decision is attributed to. Required:
                ``source`` names the channel a decision arrived on, not who
                made it, so without this the record of human oversight does
                not exist and cannot be reconstructed afterwards. Annotated
                as optional only so an explicit ``None`` from a dynamic call
                site is refused here rather than accepted; there is no
                default. Server-internal callers pass an explicit synthetic
                principal (:data:`TTL_EXPIRY_PRINCIPAL`,
                :data:`SWEEPER_PRINCIPAL`).
            reason: Optional free-form note included in the sentinel.
            nonce: Single-use token issued when the approval was queued.
                Required for any human-channel reply path; only server-
                internal callers (TTL eviction, sweeper) may omit it.
                Mismatches raise :class:`ApprovalNonceMismatch`; replays
                or stale nonces against an already-resolved or expired
                approval raise :class:`ApprovalNonceExpired`.
            source: Resolving channel or identity attribution (e.g.
                ``cli``, ``http``, ``tui``, or ``human``).

        Returns:
            The authoritative :class:`ResolvedApproval`.

        Raises:
            ApprovalPrincipalRequired: When *principal* is ``None``.
            KeyError: When *approval_id* has neither a pending entry nor
                an already-resolved record.
            ApprovalNonceMismatch: When *nonce* was supplied but does
                not match the pending approval's nonce.
            ApprovalNonceExpired: When *nonce* was supplied for an
                expired, already-resolved or evicted approval.
        """
        if principal is None:
            raise ApprovalPrincipalRequired(
                f"resolving approval {approval_id!r} requires a principal; "
                f"source={source!r} names a channel, not who decided",
            )
        with self._lock, self._decision_lock(approval_id):
            # An unreadable file raises here: it may hold a decision, so
            # neither the audit log nor the file may be written.
            existing = self._adopt_published(approval_id)
            if existing is not None:
                # Idempotent for nonce-less internal callers; nonce
                # replay attempts against an already-resolved approval
                # are rejected as expired to foreclose stale-button
                # double-tap on superseded prompts.
                if nonce is not None:
                    raise ApprovalNonceExpired(f"Approval {approval_id} is already resolved; nonce replay rejected.")
                return existing
            if approval_id not in self._pending:
                raise KeyError(f"Unknown approval id: {approval_id}")
            pending = self._pending[approval_id]
            if nonce is not None:
                if pending.is_expired():
                    raise ApprovalNonceExpired(f"Approval {approval_id} has expired; refusing to resolve.")
                supplied = _coerce_nonce(nonce)
                if supplied is None or not _nonces_equal(supplied, pending.nonce):
                    raise ApprovalNonceMismatch(f"Approval {approval_id} nonce does not match; refusing to resolve.")
            resolution = ResolvedApproval(
                approval_id=approval_id,
                decision=decision,
                principal=principal,
                reason=reason,
            )
            # Compare the digest with this private record when reviewing the
            # decision.
            args_sha256 = hashlib.sha256(_argument_bytes(pending.tool_args)).hexdigest()
            # Stage the private evidence first. Only the final rename makes
            # it visible to queue readers, after every required audit append.
            # An append-only log can retain a partial attempt. Give each
            # attempt its own id so a retry is unambiguous to a reviewer.
            resolved_path = self._resolved_path(approval_id)
            resolution_id = secrets.token_hex(16)
            record = resolution.to_dict()
            record.update(tool_name=pending.tool_name, tool_args=pending.tool_args, resolution_id=resolution_id)
            with tempfile.TemporaryDirectory(dir=resolved_path.parent, ignore_cleanup_errors=True) as staging:
                staged = Path(staging) / "decision"
                _atomic_write(staged, json.dumps(record, indent=2, sort_keys=True))
                _record_human_approval_decision(
                    self._audit_dir,
                    approval=pending,
                    resolution_id=resolution_id,
                    args_sha256=args_sha256,
                    decision=decision,
                    principal=principal,
                    reason=reason,
                    source=source,
                    channel=channel,
                )
                if resolved_path.exists():
                    logger.warning("Replacing an unusable resolution file for %s", sanitize_log(approval_id))
                os.replace(staged, resolved_path)
            self._resolved[approval_id] = resolution
            event = self._events.setdefault(approval_id, asyncio.Event())
            self._pending.pop(approval_id, None)

        # Remove the pending sentinel so list_pending() on re-open is clean.
        try:
            self._pending_path(approval_id).unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Could not remove pending file for %s: %s", sanitize_log(approval_id), exc)

        # Signal any awaiting wait_for(). Event.set() is thread-safe but
        # must be scheduled on the loop that created the Event.
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(event.set)
        else:
            event.set()
        logger.info(
            "Resolved approval %s decision=%s",
            sanitize_log(approval_id),
            decision.value,
        )
        return resolution

    def get_resolution(self, approval_id: str) -> ResolvedApproval | None:
        """Return the resolution for *approval_id*, or ``None``.

        Includes a decision another process published for a request that is
        pending here. A file that cannot be read is not a decision.
        """
        try:
            return self._adopt_published(approval_id)
        except OSError as exc:
            logger.debug("Could not read the resolution of %s: %s", sanitize_log(approval_id), exc)
            return None

    async def wait_for(
        self,
        approval_id: str,
        *,
        timeout_seconds: float | None = None,
    ) -> ResolvedApproval:
        """Block until the approval is resolved or its TTL expires.

        A decision published by another process counts, including one that
        lands as the wait runs out.

        Args:
            approval_id: Id returned by :meth:`push`.
            timeout_seconds: Optional override for the wait timeout. When
                ``None`` the approval's ``ttl_seconds`` is used.

        Returns:
            The :class:`ResolvedApproval` produced by :meth:`resolve`.

        Raises:
            ApprovalTimeoutError: When the TTL passes before a decision
                is recorded. A failed write of the implicit rejection
                leaves the request unsettled and still denies the wait.
            KeyError: When *approval_id* was never pushed.
        """
        with self._lock:
            existing = self.get_resolution(approval_id)
            if existing is not None:
                return existing
            pending = self._pending.get(approval_id)
            if pending is None:
                raise KeyError(f"Unknown approval id: {approval_id}")
            event = self._events.setdefault(approval_id, asyncio.Event())
            self._loop = asyncio.get_running_loop()

        effective = float(pending.ttl_seconds) if timeout_seconds is None else float(timeout_seconds)
        remaining = max(0.0, pending.expires_at - time.time())
        wait = min(effective, remaining) if timeout_seconds is None else effective

        deadline = time.monotonic() + wait
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=min(remaining, PUBLISHED_POLL_SECONDS))
            resolved = self.get_resolution(approval_id)
            if resolved is not None:
                return resolved
            if time.monotonic() >= deadline:
                break

        # Persist an implicit reject so other resolvers see the terminal state.
        reason = (
            f"Approval {approval_id} for tool '{pending.tool_name}' "
            f"timed out after {pending.ttl_seconds}s without an operator decision."
        )
        try:
            resolved = self.resolve(
                approval_id,
                ApprovalDecision.REJECT,
                principal=TTL_EXPIRY_PRINCIPAL,
                reason=reason,
            )
        except Exception as persist_error:
            # Callers must still observe a timeout denial even when the
            # rejection cannot be recorded. Keep the cause for diagnosis.
            raise ApprovalTimeoutError(f"{reason} Could not record the rejection.") from persist_error
        # An operator who decided first wins the race, whatever they decided.
        if resolved.principal not in (TTL_EXPIRY_PRINCIPAL, SWEEPER_PRINCIPAL):
            return resolved
        raise ApprovalTimeoutError(reason)

    def evict_expired(self, *, now: float | None = None) -> list[str]:
        """Reject every approval whose TTL has lapsed.

        Returns the list of approval ids that were newly rejected. This
        is primarily useful for tests and for the watchdog-style sweeper
        that the server may run alongside the queue.
        """
        current = time.time() if now is None else now
        expired_ids: list[str] = []
        with self._lock:
            # Snapshot via tuple() so concurrent mutations to _pending can't
            # raise RuntimeError mid-iteration. tuple() is iterable without
            # the extra list() allocation Sonar flagged (python:S7504).
            for approval_id, approval in tuple(self._pending.items()):
                if approval.is_expired(now=current):
                    expired_ids.append(approval_id)
        evicted: list[str] = []
        for approval_id in expired_ids:
            try:
                resolution = self.resolve(
                    approval_id,
                    ApprovalDecision.REJECT,
                    principal=SWEEPER_PRINCIPAL,
                    reason="expired",
                )
            except KeyError:
                continue
            # resolve() returns an earlier decision unchanged. Only a new
            # rejection carries this very principal object.
            if resolution.principal is SWEEPER_PRINCIPAL:
                evicted.append(approval_id)
        return evicted


# ---------------------------------------------------------------------------
# Singleton accessor
# ---------------------------------------------------------------------------

_default_queue: ApprovalQueue | None = None
_default_queue_lock = threading.Lock()


def get_default_queue(base_dir: Path | None = None) -> ApprovalQueue:
    """Return the process-wide default :class:`ApprovalQueue`.

    The first call wins: passing a different *base_dir* later has no
    effect. Tests that need isolation should construct their own
    :class:`ApprovalQueue` instead of using the default.
    """
    global _default_queue
    with _default_queue_lock:
        if _default_queue is None:
            _default_queue = ApprovalQueue(base_dir=base_dir)
        return _default_queue


def reset_default_queue() -> None:
    """Drop the cached default queue. Intended for tests only."""
    global _default_queue
    with _default_queue_lock:
        _default_queue = None


# ---------------------------------------------------------------------------
# Always-allow promotion
# ---------------------------------------------------------------------------


def _derive_rule(approval: PendingApproval) -> dict[str, Any]:
    """Build an always-allow rule entry for *approval*.

    Picks the first string argument we recognise as an input field and
    uses its exact value as a literal glob. Operators can edit the rule
    file afterwards to broaden the pattern.
    """
    args = approval.tool_args
    for field_name in ("path", "file_path", "command", "query"):
        value = args.get(field_name)
        if isinstance(value, str) and value:
            return {
                "id": f"aa-{approval.tool_name.lower()}-{approval.id}",
                "tool": approval.tool_name,
                "input_field": field_name,
                "input_pattern": value,
                "description": (f"Promoted from interactive approval {approval.id} at {datetime.now(UTC).isoformat()}"),
            }
    return {
        "id": f"aa-{approval.tool_name.lower()}-{approval.id}",
        "tool": approval.tool_name,
        "input_field": "path",
        "input_pattern": "*",
        "description": (
            f"Promoted from interactive approval {approval.id}; "
            "no recognisable input field - review before relying on this rule."
        ),
    }


def promote_to_always_allow(
    approval: PendingApproval,
    *,
    workdir: Path | None = None,
    rules_path: Path | None = None,
) -> Path:
    """Append an always-allow rule derived from *approval* and return the path.

    The rule is written to the user's agent-writable rules file
    (``<workdir>/.bernstein/always_allow.yaml``) unless *rules_path* is
    given. A companion manifest is re-signed via
    :func:`bernstein.core.security.always_allow.write_always_allow_manifest`
    so the loader accepts the updated file on the next run.

    The resolver and the released waiter may both promote the same approval,
    from different processes. The rule is added once, and the rules file and
    its manifest are written under a lock so they stay in step.

    Args:
        approval: The approval being promoted.
        workdir: Project root; defaults to the current working directory.
        rules_path: Override for the target rules file.

    Returns:
        The path to the rules file that was updated.
    """
    root = workdir if workdir is not None else Path.cwd()
    target = rules_path if rules_path is not None else root / ".bernstein" / "always_allow.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_dir = root / _RUNTIME_DIR
    lock_dir.mkdir(parents=True, exist_ok=True)
    with _exclusive(lock_dir / _LOCK_NAME):
        _append_rule(approval, root, target)
    return target


def _append_rule(approval: PendingApproval, root: Path, target: Path) -> None:
    """Add the rule for *approval* to *target* and refresh its manifest."""
    from bernstein.core.security.always_allow import write_always_allow_manifest

    existing: list[dict[str, Any]] = []
    if target.exists():
        try:
            raw: Any = yaml.safe_load(target.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("Rules file %s unreadable; starting fresh: %s", target, exc)
            raw = None
        if isinstance(raw, dict) and "always_allow" in raw:
            section = raw.get("always_allow") or []
            if isinstance(section, list):
                existing = [item for item in section if isinstance(item, dict)]
        elif isinstance(raw, list):
            existing = [item for item in raw if isinstance(item, dict)]

    rule = _derive_rule(approval)
    if all(item.get("id") != rule["id"] for item in existing):
        existing.append(rule)
        payload = yaml.safe_dump({"always_allow": existing}, default_flow_style=False, sort_keys=False)
        _atomic_write(target, payload)

    # Refresh the manifest so the tamper check passes on reload.
    try:
        write_always_allow_manifest(root, target)
    except (OSError, ValueError) as exc:
        logger.warning("Wrote rule but could not refresh always-allow manifest: %s", exc)


def _record_human_approval_decision(
    audit_dir: Path,
    *,
    approval: PendingApproval,
    resolution_id: str,
    args_sha256: str,
    decision: ApprovalDecision,
    principal: ApprovalPrincipal,
    reason: str = "",
    source: str = "human",
    channel: str | None = None,
) -> None:
    """Record a human/operator approval resolution and any promotion to the audit chain.

    Both appends are required for an ALWAYS decision. Errors must reach
    the caller before it publishes the matching resolution file.

    The digest binds the private resolution file's arguments to this
    decision. Keep the existing shell command projection in the audit event.
    """
    from bernstein.core.security.audit import AuditLog

    cmd = str(approval.tool_args.get("command") or approval.tool_args.get("shell_cmd") or "")
    details: dict[str, Any] = {
        "approval_id": approval.id,
        "resolution_id": resolution_id,
        "tool_args_sha256": args_sha256,
        "decision": decision.value,
        "tool": approval.tool_name,
        "reason": reason,
        "decision_source": source,
        # The principal is the attribution; ``decision_source`` is only the
        # surface it arrived on. Both are recorded because a channel that
        # cannot name a person is exactly the gap this event closes.
        "principal": principal.identifier,
        "principal_auth_method": principal.auth_method,
        "principal_kind": principal.kind.value,
        "principal_grant": principal.grant,
        # An unnamed surface is recorded as unknown rather than defaulted to a
        # plausible one: an audit entry that guesses where a decision came from
        # is worse than one that says it does not know.
        "channel": channel or "unspecified",
        "session_id": approval.session_id,
        "agent_role": approval.agent_role,
    }
    if cmd:
        details["command"] = cmd
    log = AuditLog(audit_dir=audit_dir)
    with log.append_transaction():
        log.log(
            event_type="human_approval_decision",
            actor=principal.identifier,
            resource_type="tool_call",
            resource_id=approval.tool_name,
            details=details,
        )
        if decision is ApprovalDecision.ALWAYS:
            log.log(
                event_type="always_allow_promotion",
                actor=principal.identifier,
                resource_type="always_allow_rule",
                resource_id=approval.tool_name,
                details={
                    "approval_id": approval.id,
                    "resolution_id": resolution_id,
                    "tool": approval.tool_name,
                    "session_id": approval.session_id,
                    "agent_role": approval.agent_role,
                    "promoted_by": principal.identifier,
                    "promoted_via": source,
                },
            )
