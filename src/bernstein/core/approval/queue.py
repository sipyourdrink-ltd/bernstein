"""File-backed queue of pending tool-call approvals.

Persists :class:`PendingApproval` entries under
``.sdd/runtime/approvals/*.json`` using atomic writes (``os.replace``).
An in-process :class:`asyncio.Event` per approval id wakes the
security-layer gate as soon as this process resolves the request. A decision
another process publishes (web UI, CLI) sets no event here, so a waiter also
re-reads the resolution file every :data:`PUBLISHED_POLL_SECONDS`. Agents
can write to that directory, so a resolution counts only when its signature
verifies (:mod:`bernstein.core.approval.resolution_file`).

Resolvers take a lock file in the queue directory while they check for an
earlier decision, append the audit record and publish, so the first decision
stands across processes.

The default TTL is 10 minutes; callers may override it per-push or via
``bernstein.yaml :: approvals.timeout_seconds``.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
from concurrent.futures import Future
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from bernstein.core.approval.config import DEFAULT_TTL_SECONDS, SETTLE_LIMIT_SECONDS  # noqa: F401 - re-export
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
from bernstein.core.approval.resolution_file import (
    MAX_FILE_BYTES,
    UnverifiedResolutionError,
    VerificationKeyUnavailableError,
    argument_digest,
    build_resolution_record,
    read_resolution_file,
    sign_resolution_record,
    signing_key,
    verification_key,
    verify_resolution,
)
from bernstein.core.security.approval_decision import (
    UNVERIFIED_SOURCE,
    quarantine_decision_file,
    read_regular_file,
)
from bernstein.core.security.sanitize import sanitize_log

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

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

#: Principal of the rejection that stands in for a resolution file whose
#: signature does not verify, including every file written before resolutions
#: were signed. Whatever name such a file carries, nobody is known to have
#: decided.
UNVERIFIED_FILE_PRINCIPAL: ApprovalPrincipal = internal_principal("approval-queue/unverified-file")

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

#: How long a resolver waits for that lock before it gives up.
LOCK_WAIT_SECONDS: float = 10.0

#: Pause between two attempts to take the lock.
_LOCK_RETRY_SECONDS = 0.05


class QueueLockTimeout(TimeoutError):
    """Raised when the queue's lock file stays busy. Nothing was recorded."""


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


def _try_lock_fd(fd: int) -> bool:
    """Try to lock *fd* exclusively; the OS drops the lock if this process dies.

    Returns:
        ``False`` when another holder has the lock.
    """
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


def _is_file_at(path: Path, fd: int) -> bool:
    """Return whether *path* still names the file open as *fd*.

    A lock on a file that was deleted or replaced excludes nobody who opens
    the path later. Windows does not delete a file that is open here.
    """
    if sys.platform == "win32":
        return True
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except FileNotFoundError:
        return False


def _unlock_fd(fd: int) -> None:
    """Release the lock taken by :func:`_try_lock_fd`."""
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _exclusive(lock_path: Path) -> Generator[None]:
    """Hold *lock_path* against every other process and queue instance.

    Raises:
        QueueLockTimeout: When it is not free within :data:`LOCK_WAIT_SECONDS`.
    """
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if _try_lock_fd(fd) and _is_file_at(lock_path, fd):
                break
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        if time.monotonic() >= deadline:
            raise QueueLockTimeout(f"{lock_path.name} is held by another process")
        time.sleep(_LOCK_RETRY_SECONDS)
    try:
        yield
    finally:
        # Closing the file releases the lock as well.
        with contextlib.suppress(OSError):
            _unlock_fd(fd)
        os.close(fd)


def _unverified_rejection(approval_id: str, cause: UnverifiedResolutionError) -> ResolvedApproval:
    """Return the rejection that an unverified resolution file stands for."""
    return ResolvedApproval(
        approval_id=approval_id,
        decision=ApprovalDecision.REJECT,
        principal=UNVERIFIED_FILE_PRINCIPAL,
        reason=f"The resolution file for approval {approval_id} could not be verified: {cause}.",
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


def _log_late_failure(name: str, outcome: Future[Any]) -> None:
    """Log that the recording thread *name* failed after its waiter had left."""
    error = outcome.exception()
    if error is not None:
        logger.warning("%s failed after the wait for it had ended (%s)", sanitize_log(name), type(error).__name__)


async def settle_within_limit[T](record: Callable[[], T], *, name: str) -> T:
    """Run *record*, but stop waiting for it after :data:`SETTLE_LIMIT_SECONDS`.

    The queue lock and the audit log's own lock can both be held by another
    process. A daemon thread called *name* waits for them, so that neither the
    event loop nor the exit of a hook process does. It goes on after the limit,
    and a failure from then on is logged.

    Raises:
        TimeoutError: When the limit passes first. *record* can raise one too.
    """
    outcome: Future[T] = Future()
    # From here on a cancelled wait leaves the outcome to the thread.
    outcome.set_running_or_notify_cancel()

    def run() -> None:
        try:
            result = record()
        except BaseException as exc:
            outcome.set_exception(exc)
        else:
            outcome.set_result(result)

    threading.Thread(target=run, name=name, daemon=True).start()
    waiting = asyncio.wrap_future(outcome)
    try:
        await asyncio.wait({waiting}, timeout=SETTLE_LIMIT_SECONDS)
    finally:
        if not waiting.done():
            waiting.cancel()
            outcome.add_done_callback(partial(_log_late_failure, name))
    if waiting.cancelled():
        raise TimeoutError(f"{name} is still running")
    return waiting.result()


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
        #: Guards the state in memory. Event loops take it, so never wait for
        #: another process while holding it.
        self._lock = threading.RLock()
        #: Held by one resolver from its check to its publication. Take it
        #: before ``_lock``, never after.
        self._resolving = threading.Lock()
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
        # Links are not followed: the path must name the queue's own entry,
        # not whatever a link planted under that name points to.
        candidate = os.path.normpath(os.path.join(base, f"{approval_id}{suffix}"))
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
            # One bad file must not keep the queue from opening for every other
            # request, whatever its content does to the parser.
            try:
                approval = PendingApproval.from_dict(json.loads(read_regular_file(entry, max_bytes=MAX_FILE_BYTES)))
                if f"{approval.id}{_PENDING_SUFFIX}" != entry.name:
                    raise ValueError("the file names another approval")
            except Exception as exc:
                logger.warning("Skipping unusable approval %s: %s", sanitize_log(entry.name), sanitize_log(str(exc)))
                continue
            self._pending[approval.id] = approval

        resolved_files = sorted(self._base_dir.glob(f"*{_RESOLVED_SUFFIX}"))
        key = verification_key() if resolved_files else None
        unverified = 0
        for entry in resolved_files:
            approval_id = entry.name.removesuffix(_RESOLVED_SUFFIX)
            if approval_id not in self._resolved:
                try:
                    resolution = verify_resolution(
                        read_resolution_file(entry), approval_id, pending=self._pending.get(approval_id), key=key
                    )
                except UnverifiedResolutionError as exc:
                    # Refused, as in the task approval gates. The request must
                    # not reopen, and the file is left as it is.
                    unverified += 1
                    logger.debug("Resolution %s is unverified: %s", sanitize_log(entry.name), exc)
                    resolution = _unverified_rejection(approval_id, exc)
                except OSError as exc:
                    logger.warning("Skipping unreadable resolution %s: %s", sanitize_log(entry.name), exc)
                    continue
                self._resolved[approval_id] = resolution
            # A crash after publishing the resolution can leave its pending file behind.
            self._pending.pop(approval_id, None)
        if unverified:
            logger.warning("Treating %d unverified resolution file(s) as rejections", unverified)

    @contextlib.contextmanager
    def _decision_lock(self, approval_id: str) -> Generator[bool]:
        """Exclude resolvers in other processes while *approval_id* is decided.

        Call with ``self._resolving`` held. An id that is not pending here has
        nothing to publish, so no lock file is touched for it.

        Yields:
            Whether other processes are excluded. If not, nothing may be
            decided, even when the id is pushed in the meantime.
        """
        with self._lock:
            pending = approval_id in self._pending
        if not pending:
            yield False
            return
        with _exclusive(self._base_dir / _LOCK_NAME):
            yield True

    def _read_published(self, pending: PendingApproval) -> ResolvedApproval | None:
        """Return the decision on disk for *pending*, or ``None`` if there is none.

        Raises:
            VerificationKeyUnavailableError: When there is a file but no key
                to check it with.
            UnverifiedResolutionError: When the file is not an authentic
                decision on this request.
            OSError: When the file exists but cannot be read, so whether a
                decision was published is unknown.
        """
        slot = self._resolved_path(pending.id)
        if not os.path.lexists(slot):
            return None
        key = verification_key()
        try:
            content = b"" if key is None else read_resolution_file(slot)
        except FileNotFoundError:
            return None
        return verify_resolution(content, pending.id, pending=pending, key=key)

    def _adopt_published(self, approval_id: str) -> ResolvedApproval | None:
        """Return the known decision, taking over one another process published.

        Raises:
            UnverifiedResolutionError: See :meth:`_read_published`.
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
            # A decision on an earlier request under this id does not carry over.
            if self._resolved.pop(approval.id, None) is not None:
                self._events.pop(approval.id, None)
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
        A file that does not verify is not a decision: it is set aside as
        ``<id>.resolved.json.unverified`` and this decision is published.

        Audit and publication errors propagate to the resolver, as does a
        :class:`QueueLockTimeout` when another process keeps the lock. Until
        publication succeeds the request and its nonce remain pending.
        The wait for the audit log's own lock has no limit, so on an event
        loop call this through :func:`settle_within_limit`.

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
            KeyError: When *approval_id* had neither a pending entry nor
                an already-resolved record as the call began.
            ApprovalNonceMismatch: When *nonce* was supplied but does
                not match the pending approval's nonce.
            ApprovalNonceExpired: When *nonce* was supplied for an
                expired, already-resolved or evicted approval.
            VerificationKeyUnavailableError: When there is a resolution file
                but no key to check it with.
        """
        if principal is None:
            raise ApprovalPrincipalRequired(
                f"resolving approval {approval_id!r} requires a principal; "
                f"source={source!r} names a channel, not who decided",
            )
        with self._resolving, self._decision_lock(approval_id) as exclusive:
            # An unreadable file raises here: it may hold a decision, so
            # neither the audit log nor the file may be written.
            with self._lock:
                try:
                    existing = self._adopt_published(approval_id)
                except VerificationKeyUnavailableError:
                    # Not known to be a decision or not, as with an unreadable file.
                    raise
                except UnverifiedResolutionError:
                    existing = None
                pending = self._pending.get(approval_id) if exclusive else None
            if existing is not None:
                # Idempotent for nonce-less internal callers; nonce
                # replay attempts against an already-resolved approval
                # are rejected as expired to foreclose stale-button
                # double-tap on superseded prompts.
                if nonce is not None:
                    raise ApprovalNonceExpired(f"Approval {approval_id} is already resolved; nonce replay rejected.")
                return existing
            if pending is None:
                raise KeyError(f"Unknown approval id: {approval_id}")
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
            # Stage the private evidence first, to find out whether it can be
            # written. The signed one reaches the disk only after every required
            # audit append, so no file proves a decision that is not in the log.
            # An append-only log can retain a partial attempt. Give each
            # attempt its own id so a retry is unambiguous to a reviewer.
            resolved_path = self._resolved_path(approval_id)
            resolution_id = secrets.token_hex(16)
            record = build_resolution_record(resolution, pending, resolution_id=resolution_id)
            signed = json.dumps(sign_resolution_record(record, signing_key()), indent=2, sort_keys=True)
            # Nothing in the slot is a decision by now. Keep it as evidence.
            if os.path.lexists(resolved_path):
                logger.warning("Setting aside the resolution file found for %s", sanitize_log(approval_id))
                quarantine_decision_file(resolved_path)
                if os.path.lexists(resolved_path):
                    raise FileExistsError(errno.EEXIST, "cannot set aside the file in the way", resolved_path.name)
            with tempfile.TemporaryDirectory(dir=resolved_path.parent, ignore_cleanup_errors=True) as staging:
                staged = Path(staging) / "decision"
                _atomic_write(staged, json.dumps(record, indent=2, sort_keys=True))
                _record_human_approval_decision(
                    self._audit_dir,
                    approval=pending,
                    resolution_id=resolution_id,
                    # Compare it with the private record when reviewing.
                    args_sha256=argument_digest(pending.tool_args),
                    decision=decision,
                    principal=principal,
                    reason=reason,
                    source=source,
                    channel=channel,
                )
                _atomic_write(staged, signed)
                os.replace(staged, resolved_path)
            with self._lock:
                current = self._pending.get(approval_id)
                if current is not None and not _nonces_equal(current.nonce, pending.nonce):
                    # A new request took this id meanwhile. It is still open.
                    return resolution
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
        pending here. A file that cannot be read or verified is not a decision.
        """
        try:
            return self._adopt_published(approval_id)
        except (OSError, UnverifiedResolutionError) as exc:
            logger.debug("No usable resolution of %s: %s", sanitize_log(approval_id), exc)
            return None

    async def wait_for(
        self,
        approval_id: str,
        *,
        timeout_seconds: float | None = None,
    ) -> ResolvedApproval:
        """Block until the approval is resolved or its TTL expires.

        A decision published by another process counts, including one that
        lands as the wait runs out. A resolution file that does not verify
        ends the wait at once with a rejection by
        :data:`UNVERIFIED_FILE_PRINCIPAL`, as in the task approval gates.
        That rejection is not recorded when there is no key to check the
        file with, because it may be somebody's decision.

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
            try:
                resolved = self._adopt_published(approval_id)
            except VerificationKeyUnavailableError as exc:
                return _unverified_rejection(approval_id, exc)
            except UnverifiedResolutionError as exc:
                return await self._refuse_unverified(pending, exc)
            except OSError as exc:
                # It may be a decision that is readable a moment later.
                logger.debug("Could not read the resolution of %s: %s", sanitize_log(approval_id), exc)
                resolved = None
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
            resolved = await self._reject_wait(pending, principal=TTL_EXPIRY_PRINCIPAL, reason=reason)
        except Exception as persist_error:
            # Callers must still observe a timeout denial even when the
            # rejection cannot be recorded. Keep the cause for diagnosis.
            raise ApprovalTimeoutError(f"{reason} Could not record the rejection.") from persist_error
        # An operator who decided first wins the race, whatever they decided.
        if resolved.principal not in (TTL_EXPIRY_PRINCIPAL, SWEEPER_PRINCIPAL):
            return resolved
        raise ApprovalTimeoutError(reason)

    async def _reject_wait(
        self,
        pending: PendingApproval,
        *,
        principal: ApprovalPrincipal,
        reason: str,
        source: str = "human",
    ) -> ResolvedApproval:
        """Record the rejection that ends a wait, within :data:`SETTLE_LIMIT_SECONDS`.

        If the rejection is recorded after the limit, it is still the same
        rejection. Until then the request is pending for other users of this
        instance, and other resolvers wait.

        Raises:
            TimeoutError: When the limit passes first.
        """
        reject = partial(
            self.resolve, pending.id, ApprovalDecision.REJECT, principal=principal, reason=reason, source=source
        )
        return await settle_within_limit(reject, name=f"reject-{pending.id}")

    async def _refuse_unverified(self, pending: PendingApproval, cause: UnverifiedResolutionError) -> ResolvedApproval:
        """Reject *pending* because of the file in its resolution slot.

        :meth:`resolve` looks again under the lock, so a decision that an
        operator published in the meantime still wins.

        Raises:
            ApprovalTimeoutError: When the rejection cannot be recorded. The
                call is denied all the same.
        """
        reason = _unverified_rejection(pending.id, cause).reason
        try:
            return await self._reject_wait(
                pending, principal=UNVERIFIED_FILE_PRINCIPAL, reason=reason, source=UNVERIFIED_SOURCE
            )
        except Exception as persist_error:
            raise ApprovalTimeoutError(f"{reason} Could not record the rejection.") from persist_error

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
