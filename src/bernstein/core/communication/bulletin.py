"""Append-only bulletin board for cross-agent communication.

The bulletin board is the shared communication channel between cells.
Agents post messages (alerts, blockers, findings, status updates, dependency
declarations) and read messages posted since their last check.

Also provides the MessageBoard for agent-to-agent delegation - structured
requests where one agent asks another (by role/capability) to perform work
and optionally waits for a response.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

logger = logging.getLogger(__name__)

MessageType = Literal["alert", "blocker", "finding", "status", "dependency"]


class SignalActionFailure(RuntimeError):
    """Typed refusal raised when a bulletin post hook fails (#2648).

    The board is append-only, so the message itself is retained, but the post
    is not acknowledged as successful: a ``blocker`` whose clearance gate only
    partially materialized must not be reported to its poster as handled. The
    offending message is carried on the exception and queued in the board's
    retry outbox.
    """

    def __init__(self, message: BulletinMessage) -> None:
        super().__init__(f"post hook failed for {message.type} signal from {message.agent_id}")
        self.message = message


# ---------------------------------------------------------------------------
# Task/notification protocol for agent terminal status reports
# ---------------------------------------------------------------------------


# Shared cast-type constants to avoid string duplication (Sonar S1192).
type _CAST_STR_NONE = str | None
# JSON-derived scalar shape accepted by float()/int() (values loaded from
# a loosely-typed dict; the "or 0" fallback already guards falsy values).
type _CAST_NUMERIC = str | float | int


@dataclass
class AgentStatusNotification:
    """Structured terminal status report from an agent.

    Posted when an agent reaches a terminal state (completed, failed, killed)
    so the orchestrator lifecycle and observability layers stay consistent.

    Attributes:
        agent_id: Unique agent session identifier.
        task_id: Task the agent was working on.
        status: Terminal status - "completed", "failed", or "killed".
        summary: Human-readable outcome text.
        result: Optional machine-readable result payload (JSON serialisable).
        usage_tokens: Total tokens consumed during the run.
        usage_cost_usd: Estimated cost in USD.
        timestamp: Unix seconds when the notification was posted.
    """

    agent_id: str
    task_id: str
    status: str
    summary: str = ""
    result: dict[str, object] | None = None
    usage_tokens: int = 0
    usage_cost_usd: float = 0.0
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, object]:
        """Serialise to a JSON-safe dict."""
        return {
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "status": self.status,
            "summary": self.summary,
            "result": self.result,
            "usage_tokens": self.usage_tokens,
            "usage_cost_usd": self.usage_cost_usd,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, d: dict[str, object]) -> AgentStatusNotification:
        """Deserialise from a dict."""
        return cls(
            agent_id=str(d.get("agent_id", "")),
            task_id=str(d.get("task_id", "")),
            status=str(d.get("status", "")),
            summary=str(d.get("summary", "")),
            result=cast("dict[str, object] | None", d.get("result")),
            usage_tokens=int(cast(_CAST_NUMERIC, d.get("usage_tokens", 0)) or 0),
            usage_cost_usd=float(cast(_CAST_NUMERIC, d.get("usage_cost_usd", 0.0)) or 0.0),
            timestamp=float(cast(_CAST_NUMERIC, d.get("timestamp", 0.0)) or 0.0),
        )


# ---------------------------------------------------------------------------
# Agent-to-agent delegation
# ---------------------------------------------------------------------------


class DelegationStatus(Enum):
    """Lifecycle states for a delegation request."""

    PENDING = "pending"  # Waiting for a capable agent to claim
    CLAIMED = "claimed"  # An agent has accepted the delegation
    COMPLETED = "completed"  # Result posted by the handler
    EXPIRED = "expired"  # Deadline passed without completion


@dataclass
class Delegation:
    """A structured request from one agent to another.

    Attributes:
        id: Unique delegation identifier.
        origin_agent: ID of the agent making the request.
        target_role: Role or capability required to handle this (e.g. "reviewer", "qa").
        description: What needs to be done.
        deadline: Unix timestamp after which the delegation expires.
        status: Current lifecycle state.
        claimed_by: Agent ID that accepted the delegation, if any.
        result: Response posted by the handling agent, if completed.
        created_at: Unix timestamp when the delegation was created.
        cell_id: Optional cell scope for the delegation.
    """

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    origin_agent: str = ""
    target_role: str = ""
    description: str = ""
    deadline: float = 0.0
    status: DelegationStatus = DelegationStatus.PENDING
    claimed_by: str | None = None
    result: str | None = None
    created_at: float = field(default_factory=time.time)
    cell_id: str | None = None

    def is_expired(self) -> bool:
        """Check if the delegation has passed its deadline."""
        return self.deadline > 0 and time.time() > self.deadline

    def to_dict(self) -> dict[str, object]:
        """Serialise to a JSON-safe dict."""
        return {
            "id": self.id,
            "origin_agent": self.origin_agent,
            "target_role": self.target_role,
            "description": self.description,
            "deadline": self.deadline,
            "status": self.status.value,
            "claimed_by": self.claimed_by,
            "result": self.result,
            "created_at": self.created_at,
            "cell_id": self.cell_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, object]) -> Delegation:
        """Deserialise from a dict."""
        status_val = str(d.get("status", "pending"))
        try:
            status = DelegationStatus(status_val)
        except ValueError:
            status = DelegationStatus.PENDING
        return cls(
            id=str(d.get("id", uuid.uuid4().hex[:12])),
            origin_agent=str(d.get("origin_agent", "")),
            target_role=str(d.get("target_role", "")),
            description=str(d.get("description", "")),
            deadline=float(cast(_CAST_NUMERIC, d.get("deadline", 0.0)) or 0.0),
            status=status,
            claimed_by=cast(_CAST_STR_NONE, d.get("claimed_by")),
            result=cast(_CAST_STR_NONE, d.get("result")),
            created_at=float(cast(_CAST_NUMERIC, d.get("created_at", 0.0)) or 0.0),
            cell_id=cast(_CAST_STR_NONE, d.get("cell_id")),
        )


class MessageBoard:
    """Agent-to-agent delegation board.

    Stores delegation requests indexed by target role/capability.
    Agents post delegation requests specifying a target role, and agents
    with matching capabilities can claim and respond to them.

    Thread-safe. Stale delegations are cleaned up on access.
    """

    def __init__(self) -> None:
        self._delegations: dict[str, Delegation] = {}  # id -> Delegation
        self._by_role: dict[str, list[str]] = {}  # role -> [delegation_ids]
        self._status_notifications: list[AgentStatusNotification] = []
        self._lock = threading.Lock()

    def post_delegation(
        self,
        origin_agent: str,
        target_role: str,
        description: str,
        deadline: float = 0.0,
        cell_id: str | None = None,
    ) -> Delegation:
        """Create a new delegation request.

        Args:
            origin_agent: ID of the requesting agent.
            target_role: Role or capability needed (e.g. "reviewer").
            description: What the target agent should do.
            deadline: Unix timestamp for expiry (0 = no deadline).
            cell_id: Optional cell scope.

        Returns:
            The created Delegation.
        """
        d = Delegation(
            origin_agent=origin_agent,
            target_role=target_role,
            description=description,
            deadline=deadline,
            cell_id=cell_id,
        )
        with self._lock:
            self._delegations[d.id] = d
            self._by_role.setdefault(target_role, []).append(d.id)
        return d

    def query_by_role(self, role: str) -> list[Delegation]:
        """Find pending delegations that match a role/capability.

        Args:
            role: The role to search for.

        Returns:
            List of pending delegations for this role.
        """
        self._cleanup_expired()
        with self._lock:
            ids = self._by_role.get(role, [])
            return [
                self._delegations[did]
                for did in ids
                if did in self._delegations and self._delegations[did].status == DelegationStatus.PENDING
            ]

    def claim(self, delegation_id: str, agent_id: str) -> Delegation | None:
        """Claim a pending delegation.

        Args:
            delegation_id: ID of the delegation to claim.
            agent_id: ID of the agent claiming it.

        Returns:
            The updated Delegation, or None if not found/already claimed.
        """
        with self._lock:
            d = self._delegations.get(delegation_id)
            if d is None or d.status != DelegationStatus.PENDING:
                return None
            if d.is_expired():
                d.status = DelegationStatus.EXPIRED
                return None
            d.status = DelegationStatus.CLAIMED
            d.claimed_by = agent_id
            return d

    def post_result(self, delegation_id: str, agent_id: str, result: str) -> Delegation | None:
        """Post a result for a claimed delegation.

        Args:
            delegation_id: ID of the delegation.
            agent_id: ID of the agent posting the result (must be the claimer).
            result: The result text.

        Returns:
            The updated Delegation, or None if not found or wrong agent.
        """
        with self._lock:
            d = self._delegations.get(delegation_id)
            if d is None or d.claimed_by != agent_id:
                return None
            d.status = DelegationStatus.COMPLETED
            d.result = result
            return d

    def get_delegation(self, delegation_id: str) -> Delegation | None:
        """Get a single delegation by ID.

        Args:
            delegation_id: The delegation identifier.

        Returns:
            The Delegation, or None if not found.
        """
        with self._lock:
            return self._delegations.get(delegation_id)

    def get_by_origin(self, agent_id: str) -> list[Delegation]:
        """Get all delegations created by a specific agent.

        Args:
            agent_id: The origin agent's ID.

        Returns:
            List of delegations from this agent.
        """
        with self._lock:
            return [d for d in self._delegations.values() if d.origin_agent == agent_id]

    @property
    def count(self) -> int:
        """Total number of delegations on the board."""
        with self._lock:
            return len(self._delegations)

    def _cleanup_expired(self) -> int:
        """Mark expired delegations and return count cleaned.

        Returns:
            Number of delegations marked as expired.
        """
        cleaned = 0
        with self._lock:
            for d in self._delegations.values():
                if d.status == DelegationStatus.PENDING and d.is_expired():
                    d.status = DelegationStatus.EXPIRED
                    cleaned += 1
        return cleaned

    def flush_to_disk(self, path: Path) -> int:
        """Append all delegations to a JSONL file.

        Args:
            path: JSONL file path to write to.

        Returns:
            Number of delegations written.
        """
        with self._lock:
            delegations = list(self._delegations.values())

        if not delegations:
            return 0

        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(d.to_dict(), default=str) + "\n" for d in delegations)
        return len(delegations)

    def load_from_disk(self, path: Path) -> int:
        """Load delegations from a JSONL file.

        Args:
            path: JSONL file to read from.

        Returns:
            Number of new delegations loaded.
        """
        if not path.exists():
            return 0

        loaded = 0
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                data: dict[str, object] = json.loads(line)
            except json.JSONDecodeError:
                continue
            did = str(data.get("id", ""))
            with self._lock:
                if did in self._delegations:
                    continue
            d = Delegation.from_dict(data)
            with self._lock:
                self._delegations[d.id] = d
                self._by_role.setdefault(d.target_role, []).append(d.id)
            loaded += 1
        return loaded


@dataclass(frozen=True)
class BulletinMessage:
    """A single message on the bulletin board.

    Args:
        agent_id: ID of the posting agent.
        type: Category of message.
        content: Free-text message body.
        timestamp: Unix epoch when posted (auto-filled if zero).
        cell_id: Optional cell the message pertains to.
    """

    agent_id: str
    type: MessageType
    content: str
    timestamp: float = 0.0
    cell_id: str | None = None


@dataclass
class AgentActivitySummary:
    """Activity summary broadcast by an agent for cross-agent visibility.

    Attributes:
        agent_id: Unique agent session identifier.
        summary: 3-5 word description of current activity state.
        timestamp: Unix seconds when the summary was posted.
    """

    agent_id: str
    summary: str
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, object]:
        """Serialise to a JSON-safe dict."""
        return {
            "agent_id": self.agent_id,
            "summary": self.summary,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, d: dict[str, object]) -> AgentActivitySummary:
        """Deserialise from a dict."""
        return cls(
            agent_id=str(d.get("agent_id", "")),
            summary=str(d.get("summary", "")),
            timestamp=float(cast(_CAST_NUMERIC, d.get("timestamp", 0.0)) or 0.0),
        )


DEFAULT_MESSAGE_TYPE_WEIGHTS: dict[str, float] = {
    "blocker": 5.0,
    "alert": 4.0,
    "finding": 3.0,
    "dependency": 2.0,
    "status": 1.0,
}


@dataclass
class BulletinBoard:
    """Append-only message log for cross-agent communication.

    Thread-safe. Messages are ordered by insertion time.  The board can
    be flushed to a JSONL file for persistence / debugging.
    """

    _messages: list[BulletinMessage] = field(default_factory=list)  # type: ignore[reportUnknownVariableType]
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _status_notifications: list[AgentStatusNotification] = field(default_factory=list)
    _activity_summaries: dict[str, AgentActivitySummary] = field(default_factory=dict)
    # Optional per-type action hook (#2556). When set via ``set_post_hook``, it
    # is invoked with each stored message after the append + lock release, so a
    # typed signal (e.g. ``blocker``) can drive deterministic scheduler state.
    # Default ``None`` keeps existing observe-only behaviour unchanged.
    _post_hook: Callable[[BulletinMessage], None] | None = field(default=None, repr=False)
    # Durable retry outbox for messages whose action hook failed (#2648). A
    # blocker whose clearance gate did not materialize is never acknowledged as
    # posted; it lands here (and, when an outbox path is configured, on disk)
    # so the action can be replayed instead of silently lost.
    _pending_actions: list[BulletinMessage] = field(default_factory=list, repr=False)
    _outbox_path: Path | None = field(default=None, repr=False)

    def set_post_hook(
        self,
        hook: Callable[[BulletinMessage], None] | None,
        *,
        outbox_path: Path | None = None,
    ) -> None:
        """Register (or clear) a per-message action hook invoked after ``post``.

        The hook receives every stored message (timestamp filled in) and may
        dispatch a typed-signal action such as materializing a clearance gate.

        A hook failure is no longer swallowed. The message stays on the
        append-only board, but it is recorded in the retry outbox and the
        failure is propagated to the caller as
        :class:`SignalActionFailure`, so a blocker whose gate only partially
        materialized is never acknowledged as successfully posted (#2648).

        Args:
            hook: Callable invoked with each stored message, or ``None`` to clear.
            outbox_path: Optional JSONL path. When set, every failed action is
                durably appended there before the failure is raised, and any
                actions already recorded there are loaded back into the pending
                queue, so a pending action survives a crash and is replayed by
                :meth:`retry_pending_actions`.
        """
        self._post_hook = hook
        self._outbox_path = outbox_path
        if outbox_path is not None:
            self._load_outbox(outbox_path)

    def _load_outbox(self, path: Path) -> None:
        """Hydrate the pending queue from a durable outbox file.

        Without this the outbox would be write-only: a crash would leave the
        failed action on disk with nothing ever reading it back (#2648).
        """
        if not path.is_file():
            return
        loaded: list[BulletinMessage] = []
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            logger.exception("failed to read pending signal actions from %s", path)
            return
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                loaded.append(BulletinMessage(**json.loads(line)))
            except (json.JSONDecodeError, TypeError, ValueError):
                logger.exception("skipping malformed pending signal action in %s", path)
        if not loaded:
            return
        with self._lock:
            known = {(m.agent_id, m.type, m.content, m.timestamp) for m in self._pending_actions}
            self._pending_actions.extend(m for m in loaded if (m.agent_id, m.type, m.content, m.timestamp) not in known)

    def _rewrite_outbox(self) -> None:
        """Rewrite the outbox so drained entries are not replayed again."""
        path = self._outbox_path
        if path is None:
            return
        with self._lock:
            remaining = self._pending_actions.copy()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as handle:
                for msg in remaining:
                    handle.write(json.dumps(asdict(msg), sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            logger.exception("failed to compact pending signal actions in %s", path)

    @property
    def pending_actions(self) -> list[BulletinMessage]:
        """Messages whose action hook failed and has not yet been replayed."""
        with self._lock:
            return self._pending_actions.copy()

    def _record_pending_action(self, msg: BulletinMessage) -> None:
        """Record *msg* in the retry outbox, durably when a path is configured."""
        with self._lock:
            self._pending_actions.append(msg)
        path = self._outbox_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(msg), sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            # The in-memory outbox entry and the raised failure still prevent a
            # false acknowledgement; only the durable copy is lost.
            logger.exception("failed to persist pending signal action to %s", path)

    def retry_pending_actions(self) -> int:
        """Replay every pending action through the current hook.

        Returns:
            The number of pending actions that were successfully replayed and
            cleared from the outbox. Entries whose replay fails stay pending.
        """
        hook = self._post_hook
        if hook is None:
            return 0
        with self._lock:
            queued = self._pending_actions.copy()
        drained: list[BulletinMessage] = []
        for msg in queued:
            try:
                hook(msg)
            except Exception:
                logger.exception("bulletin action replay failed for %s signal from %s", msg.type, msg.agent_id)
                continue
            drained.append(msg)
        if drained:
            drained_ids = {id(m) for m in drained}
            with self._lock:
                self._pending_actions[:] = [m for m in self._pending_actions if id(m) not in drained_ids]
            # Compact the durable copy too, so a later load does not replay an
            # action that already succeeded.
            self._rewrite_outbox()
        return len(drained)

    def post(self, msg: BulletinMessage) -> BulletinMessage:
        """Append a message to the board.

        If the message timestamp is zero, the current time is used.

        Args:
            msg: Message to post.

        Returns:
            The stored message (with timestamp filled in).

        Raises:
            SignalActionFailure: If a registered post hook raised. The message
                is still on the board and is queued in the retry outbox, but the
                post is not acknowledged as successful (#2648).
        """
        if msg.timestamp == 0:
            msg = BulletinMessage(
                agent_id=msg.agent_id,
                type=msg.type,
                content=msg.content,
                timestamp=time.time(),
                cell_id=msg.cell_id,
            )
        with self._lock:
            self._messages.append(msg)
        hook = self._post_hook
        if hook is not None:
            try:
                hook(msg)
            except Exception as exc:
                logger.exception("bulletin post hook failed for %s signal from %s", msg.type, msg.agent_id)
                self._record_pending_action(msg)
                raise SignalActionFailure(msg) from exc
        return msg

    def snapshot(self) -> list[BulletinMessage]:
        """Return an ordered copy of every message currently on the board.

        Used by the clearance-gate coordinator to derive the ordered journal
        prefix a blocker projection is computed against (#2556).
        """
        with self._lock:
            return self._messages.copy()

    def read_since(self, ts: float) -> list[BulletinMessage]:
        """Return all messages with timestamp strictly greater than *ts*.

        Args:
            ts: Unix epoch lower bound (exclusive).

        Returns:
            List of messages posted after *ts*, in insertion order.
        """
        with self._lock:
            return [m for m in self._messages if m.timestamp > ts]

    def read_by_type(self, msg_type: MessageType) -> list[BulletinMessage]:
        """Return all messages of a specific type.

        Args:
            msg_type: Message category to filter on.

        Returns:
            All matching messages in insertion order.
        """
        with self._lock:
            return [m for m in self._messages if m.type == msg_type]

    def read_by_cell(self, cell_id: str) -> list[BulletinMessage]:
        """Return all messages for a specific cell.

        Args:
            cell_id: Cell identifier to filter on.

        Returns:
            All matching messages in insertion order.
        """
        with self._lock:
            return [m for m in self._messages if m.cell_id == cell_id]

    @property
    def count(self) -> int:
        """Total number of messages on the board."""
        with self._lock:
            return len(self._messages)

    def flush_to_disk(self, path: Path) -> int:
        """Append all messages to a JSONL file on disk.

        Each message becomes one JSON line. The file is opened in append
        mode so previous flushes are preserved.

        Args:
            path: JSONL file path to write to.

        Returns:
            Number of messages written.
        """
        with self._lock:
            messages = self._messages.copy()

        if not messages:
            return 0

        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(asdict(msg), default=str) + "\n" for msg in messages)
        return len(messages)

    def summary(
        self,
        limit: int = 10,
        *,
        horizon: int | None = None,
        max_per_author: int | None = None,
        per_author_cap: int | None = None,
        step_size: int = 5,
        step_decay: float = 0.1,
        type_weights: Mapping[str, float] | None = None,
        current_sequence: int | None = None,
        current_tick: int | None = None,
    ) -> str:
        """Return a formatted summary of recent messages with age bounding and weighting.

        Filters messages within a configurable horizon (measured in sequence
        distance / tick offset), weights messages stepwise by age and message type,
        applies an optional per-author cap to avoid single-agent starvation, and
        returns the top *limit* messages ordered by (weight, recency).

        Args:
            limit: Maximum number of messages to include in the summary.
            horizon: Maximum sequence age (ticks/sequence distance) to consider.
                Messages older than this horizon are excluded. If ``None``, all
                messages are eligible.
            max_per_author: Maximum number of messages from a single agent.
            per_author_cap: Alias for *max_per_author*.
            step_size: Number of sequence steps per age degradation step.
            step_decay: Weight reduction per age step.
            type_weights: Mapping of message type to base weight. Defaults to
                :data:`DEFAULT_MESSAGE_TYPE_WEIGHTS`.
            current_sequence: Explicit current sequence counter. Defaults to the
                total number of messages on the board.
            current_tick: Alias for *current_sequence*.

        Returns:
            Multi-line string with one formatted message per line, or an empty
            string if no messages match.
        """
        if limit <= 0:
            return ""

        effective_cap = max_per_author if max_per_author is not None else per_author_cap
        if effective_cap is not None and effective_cap <= 0:
            return ""

        if horizon is not None and horizon <= 0:
            return ""

        with self._lock:
            messages = list(self._messages)

        if not messages:
            return ""

        total = len(messages)
        cur_seq = (
            current_sequence if current_sequence is not None else (current_tick if current_tick is not None else total)
        )
        if cur_seq < total:
            cur_seq = total

        weights_map = type_weights if type_weights is not None else DEFAULT_MESSAGE_TYPE_WEIGHTS
        step_sz = max(1, step_size)

        candidates: list[tuple[float, int, BulletinMessage]] = []
        for i, msg in enumerate(messages):
            age = cur_seq - 1 - i
            if age < 0:
                continue
            if horizon is not None and age >= horizon:
                continue
            step = age // step_sz
            base_w = weights_map.get(msg.type, 1.0)
            weight = base_w - (step * step_decay)
            candidates.append((weight, i, msg))

        if not candidates:
            return ""

        # Order by (weight, recency/sequence_index) descending
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

        author_counts: dict[str, int] = {}
        selected: list[BulletinMessage] = []
        for _, _, msg in candidates:
            if effective_cap is not None:
                count = author_counts.get(msg.agent_id, 0)
                if count >= effective_cap:
                    continue
            selected.append(msg)
            author_counts[msg.agent_id] = author_counts.get(msg.agent_id, 0) + 1
            if len(selected) >= limit:
                break

        if not selected:
            return ""

        lines = [f"- {m.agent_id}: {m.content}" for m in selected]
        return "\n".join(lines)

    def post_file_created(
        self,
        agent_id: str,
        file_path: str,
        classes: list[str] | None = None,
    ) -> BulletinMessage:
        """Post a status message announcing a newly created file.

        Args:
            agent_id: ID of the agent that created the file.
            file_path: Path of the file relative to the project root.
            classes: Optional list of top-level class/function names defined.

        Returns:
            The stored BulletinMessage.
        """
        content = f"created {file_path} with classes: {', '.join(classes)}" if classes else f"created {file_path}"
        return self.post(BulletinMessage(agent_id=agent_id, type="status", content=content))

    def post_api_endpoint(
        self,
        agent_id: str,
        method: str,
        route: str,
        response: str | None = None,
    ) -> BulletinMessage:
        """Post a finding message announcing a new API endpoint definition.

        Args:
            agent_id: ID of the agent that defined the endpoint.
            method: HTTP method (GET, POST, etc.).
            route: URL path (e.g. "/auth/login").
            response: Optional description of the response shape.

        Returns:
            The stored BulletinMessage.
        """
        content = f"added {method} {route} returning {response}" if response else f"added {method} {route}"
        return self.post(BulletinMessage(agent_id=agent_id, type="finding", content=content))

    def load_from_disk(self, path: Path) -> int:
        """Load messages from a JSONL file, adding them to the board.

        Duplicate-safe: skips messages whose timestamp already exists in
        the board (exact float match).

        Args:
            path: JSONL file to read from.

        Returns:
            Number of new messages loaded.
        """
        if not path.exists():
            return 0

        with self._lock:
            existing_ts: set[float] = {m.timestamp for m in self._messages}

        loaded = 0
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                data: dict[str, object] = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = cast("float", data.get("timestamp", 0.0))
            if ts in existing_ts:
                continue
            msg = BulletinMessage(
                agent_id=str(data.get("agent_id", "")),
                type=cast("MessageType", data.get("type", "status")),
                content=str(data.get("content", "")),
                timestamp=ts,
                cell_id=cast(_CAST_STR_NONE, data.get("cell_id")),
            )
            with self._lock:
                self._messages.append(msg)
            existing_ts.add(ts)
            loaded += 1
        return loaded

    # -- Agent status notifications --------------------------------------------

    def post_status_notification(self, notification: AgentStatusNotification) -> None:
        """Record a structured terminal status report from an agent.

        Args:
            notification: The typed status notification from the agent.
        """
        with self._lock:
            self._status_notifications.append(notification)

    def consume_status_notifications(self) -> list[AgentStatusNotification]:
        """Drain all pending status notifications.

        Returns:
            List of AgentStatusNotification objects (FIFO).
            The internal list is cleared after this call.
        """
        with self._lock:
            result = self._status_notifications.copy()
            self._status_notifications.clear()
        return result

    # -- Agent activity summaries ---------------------------------------------

    def post_activity_summary(self, activity_summary: AgentActivitySummary) -> None:
        """Record the latest activity summary for an agent.

        Only the most-recent summary per agent_id is retained.

        Args:
            activity_summary: The summary to record.
        """
        with self._lock:
            self._activity_summaries[activity_summary.agent_id] = activity_summary

    def get_latest_activity_summary(self, agent_id: str) -> AgentActivitySummary | None:
        """Return the latest activity summary for a specific agent.

        Args:
            agent_id: The agent whose summary to retrieve.

        Returns:
            The most recent AgentActivitySummary, or None if not found.
        """
        with self._lock:
            return self._activity_summaries.get(agent_id)

    def get_all_activity_summaries(self) -> dict[str, AgentActivitySummary]:
        """Return the latest activity summary for every agent that has posted one.

        Returns:
            Mapping of agent_id -> AgentActivitySummary.
        """
        with self._lock:
            return self._activity_summaries.copy()


# ---------------------------------------------------------------------------
# Agent-to-agent direct communication channel
# ---------------------------------------------------------------------------


@dataclass
class ChannelQuery:
    """A structured query from one agent to another.

    Attributes:
        id: Unique query identifier.
        sender_agent: ID of the agent asking the question.
        topic: Short topic tag for grouping related queries.
        content: The question text.
        target_agent: Specific agent ID this query is directed at (optional).
        target_role: Role this query is directed at (optional).
        timestamp: Unix seconds when the query was posted.
        expires_at: Unix seconds when the query expires.
        resolved: Whether a response has been posted.
    """

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    sender_agent: str = ""
    topic: str = ""
    content: str = ""
    target_agent: str | None = None
    target_role: str | None = None
    timestamp: float = field(default_factory=time.time)
    expires_at: float = 0.0
    resolved: bool = False
    tenant_id: str = "default"

    def is_expired(self) -> bool:
        """Check if the query has passed its expiry time."""
        return self.expires_at > 0 and time.time() > self.expires_at

    def to_dict(self) -> dict[str, object]:
        """Serialise to a JSON-safe dict."""
        return {
            "id": self.id,
            "sender_agent": self.sender_agent,
            "topic": self.topic,
            "content": self.content,
            "target_agent": self.target_agent,
            "target_role": self.target_role,
            "timestamp": self.timestamp,
            "expires_at": self.expires_at,
            "resolved": self.resolved,
            "tenant_id": self.tenant_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, object]) -> ChannelQuery:
        """Deserialise from a dict."""
        return cls(
            id=str(d.get("id", uuid.uuid4().hex[:12])),
            sender_agent=str(d.get("sender_agent", "")),
            topic=str(d.get("topic", "")),
            content=str(d.get("content", "")),
            target_agent=cast(_CAST_STR_NONE, d.get("target_agent")),
            target_role=cast(_CAST_STR_NONE, d.get("target_role")),
            timestamp=float(cast(_CAST_NUMERIC, d.get("timestamp", 0.0)) or 0.0),
            expires_at=float(cast(_CAST_NUMERIC, d.get("expires_at", 0.0)) or 0.0),
            resolved=bool(d.get("resolved", False)),
            tenant_id=str(d.get("tenant_id", "default") or "default"),
        )


@dataclass
class ChannelResponse:
    """A response to a ChannelQuery.

    Attributes:
        id: Unique response identifier.
        query_id: ID of the query being answered.
        responder_agent: ID of the agent providing the answer.
        content: The answer text.
        timestamp: Unix seconds when the response was posted.
    """

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    query_id: str = ""
    responder_agent: str = ""
    content: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, object]:
        """Serialise to a JSON-safe dict."""
        return {
            "id": self.id,
            "query_id": self.query_id,
            "responder_agent": self.responder_agent,
            "content": self.content,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, d: dict[str, object]) -> ChannelResponse:
        """Deserialise from a dict."""
        return cls(
            id=str(d.get("id", uuid.uuid4().hex[:12])),
            query_id=str(d.get("query_id", "")),
            responder_agent=str(d.get("responder_agent", "")),
            content=str(d.get("content", "")),
            timestamp=float(cast(_CAST_NUMERIC, d.get("timestamp", 0.0)) or 0.0),
        )


class DirectChannel:
    """Lightweight query/response channel for agent-to-agent coordination.

    Agents post structured questions targeted at a specific agent or role,
    and other agents can respond. Unlike delegation, this is for information
    exchange (e.g. "What schema did you use?"), not work assignment.

    Thread-safe. Expired queries are cleaned up on access.
    """

    def __init__(self) -> None:
        self._queries: dict[str, ChannelQuery] = {}
        self._responses: dict[str, list[ChannelResponse]] = {}  # query_id -> responses
        self._lock = threading.Lock()

    def post_query(
        self,
        sender_agent: str,
        topic: str,
        content: str,
        target_agent: str | None = None,
        target_role: str | None = None,
        ttl_seconds: float = 300,
        *,
        tenant_id: str = "default",
    ) -> ChannelQuery:
        """Post a coordination query targeted at an agent or role.

        Args:
            sender_agent: ID of the agent asking.
            topic: Short topic tag for grouping.
            content: The question text.
            target_agent: Specific agent ID to target (optional).
            target_role: Role to target (optional).
            ttl_seconds: Seconds until the query expires.
            tenant_id: Owning tenant for scope isolation.

        Returns:
            The created ChannelQuery.
        """
        now = time.time()
        q = ChannelQuery(
            sender_agent=sender_agent,
            topic=topic,
            content=content,
            target_agent=target_agent,
            target_role=target_role,
            timestamp=now,
            expires_at=now + ttl_seconds,
            tenant_id=tenant_id or "default",
        )
        with self._lock:
            self._queries[q.id] = q
            self._responses[q.id] = []
        return q

    def get_query(self, query_id: str) -> ChannelQuery | None:
        """Return the query with *query_id*, or None if not found."""
        with self._lock:
            return self._queries.get(query_id)

    def post_response(
        self,
        query_id: str,
        responder_agent: str,
        content: str,
        *,
        tenant_id: str | None = None,
    ) -> ChannelResponse | None:
        """Post a response to an existing query.

        Marks the query as resolved on first response.

        Args:
            query_id: ID of the query being answered.
            responder_agent: ID of the responding agent.
            content: The answer text.
            tenant_id: When provided, refuse responding to queries outside this tenant.

        Returns:
            The created ChannelResponse, or None if the query was not found.
        """
        with self._lock:
            q = self._queries.get(query_id)
            if q is None:
                return None
            if tenant_id is not None and q.tenant_id != tenant_id:
                return None
            r = ChannelResponse(
                query_id=query_id,
                responder_agent=responder_agent,
                content=content,
            )
            self._responses.setdefault(query_id, []).append(r)
            q.resolved = True
            return r

    def get_pending_queries(
        self,
        agent_id: str | None = None,
        role: str | None = None,
        *,
        tenant_id: str | None = None,
    ) -> list[ChannelQuery]:
        """Find unresolved, non-expired queries relevant to an agent or role.

        A query matches if it targets the given agent_id, the given role,
        or has no specific target (broadcast).

        Args:
            agent_id: Filter for queries targeting this agent.
            role: Filter for queries targeting this role.
            tenant_id: When provided, return only queries owned by this tenant.

        Returns:
            List of matching pending queries.
        """
        self.cleanup_expired()
        with self._lock:
            results: list[ChannelQuery] = []
            for q in self._queries.values():
                if q.resolved or q.is_expired():
                    continue
                if tenant_id is not None and q.tenant_id != tenant_id:
                    continue
                matches_agent = agent_id and q.target_agent == agent_id
                matches_role = role and q.target_role == role
                matches_broadcast = q.target_agent is q.target_role is None
                if matches_agent or matches_role or matches_broadcast:
                    results.append(q)
            return results

    def get_responses(self, query_id: str, *, tenant_id: str | None = None) -> list[ChannelResponse]:
        """Get all responses for a query.

        Args:
            query_id: The query to look up responses for.
            tenant_id: When provided, return responses only if the query belongs to this tenant.

        Returns:
            List of responses, in posting order.
        """
        with self._lock:
            if tenant_id is not None:
                q = self._queries.get(query_id)
                if q is not None and q.tenant_id != tenant_id:
                    return []
            return list(self._responses.get(query_id, []))

    def get_conversation(self, topic: str) -> list[ChannelQuery]:
        """Find all queries on a given topic.

        Args:
            topic: The topic tag to search for.

        Returns:
            List of queries with this topic, in posting order.
        """
        with self._lock:
            return [q for q in self._queries.values() if q.topic == topic]

    def cleanup_expired(self) -> int:
        """Remove expired, unresolved queries and their responses.

        Returns:
            Number of queries removed.
        """
        removed = 0
        with self._lock:
            expired_ids = [qid for qid, q in self._queries.items() if q.is_expired() and not q.resolved]
            for qid in expired_ids:
                del self._queries[qid]
                self._responses.pop(qid, None)
                removed += 1
        return removed

    def pending_summary(self, agent_id: str | None = None, role: str | None = None, limit: int = 5) -> str:
        """Return a human-readable summary of pending queries for prompt injection.

        Args:
            agent_id: Filter for queries targeting this agent.
            role: Filter for queries targeting this role.
            limit: Maximum number of queries to include.

        Returns:
            Formatted string, or empty string if no pending queries.
        """
        pending = self.get_pending_queries(agent_id=agent_id, role=role)
        if not pending:
            return ""
        lines = ["Pending questions for you:"]
        for q in pending[:limit]:
            source = f"from {q.sender_agent}" if q.sender_agent else ""
            lines.append(f"  - [{q.topic}] {q.content} {source} (id: {q.id})")
        return "\n".join(lines)

    def flush_to_disk(self, path: Path) -> int:
        """Append all queries and responses to a JSONL file.

        Args:
            path: JSONL file path to write to.

        Returns:
            Number of records written (queries + responses).
        """
        with self._lock:
            queries = list(self._queries.values())
            responses = list(itertools.chain.from_iterable(self._responses.values()))

        if not queries and not responses:
            return 0

        path.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        with path.open("a", encoding="utf-8") as f:
            for q in queries:
                record = {
                    "_type": "query",
                } | q.to_dict()
                f.write(json.dumps(record, default=str) + "\n")
                count += 1
            for r in responses:
                record = {
                    "_type": "response",
                } | r.to_dict()
                f.write(json.dumps(record, default=str) + "\n")
                count += 1
        return count

    def load_from_disk(self, path: Path) -> int:
        """Load queries and responses from a JSONL file.

        Args:
            path: JSONL file to read from.

        Returns:
            Number of new records loaded.
        """
        if not path.exists():
            return 0

        loaded = 0
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                data: dict[str, object] = json.loads(line)
            except json.JSONDecodeError:
                continue
            record_type = str(data.pop("_type", ""))
            if record_type == "query":
                qid = str(data.get("id", ""))
                with self._lock:
                    if qid in self._queries:
                        continue
                q = ChannelQuery.from_dict(data)
                with self._lock:
                    self._queries[q.id] = q
                    self._responses.setdefault(q.id, [])
                loaded += 1
            elif record_type == "response":
                rid = str(data.get("id", ""))
                qid = str(data.get("query_id", ""))
                with self._lock:
                    existing = self._responses.get(qid, [])
                    if any(r.id == rid for r in existing):
                        continue
                r = ChannelResponse.from_dict(data)
                with self._lock:
                    self._responses.setdefault(qid, []).append(r)
                loaded += 1
        return loaded

    @property
    def count(self) -> int:
        """Total number of queries on the channel."""
        with self._lock:
            return len(self._queries)
