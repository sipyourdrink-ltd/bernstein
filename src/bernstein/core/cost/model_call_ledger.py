"""One durable record per adapter invocation, joinable from the cost side.

``bernstein.core.cost.model_prices`` prices a call's tokens and nothing
else: :func:`~bernstein.core.cost.model_prices.price_model_usage` never
sees the capability that made the call, the adapter it went to, the
resolved parameters, or the payload that went in and came back. Task
records and dead-letter entries each replay their own kind of row, and
neither is a model call. So "we spent $40 yesterday" has never been
answerable as "we spent $40 on these 30 calls, here is what each one sent
and got back."

This module holds the missing row. :class:`ModelCallRecord` carries the
whole call - capability id, adapter id, model identifier with version,
resolved parameters and the schema version they were validated against,
input, output, status, the three instants, and the journal entry id that
ties the call back to the work ledger. :class:`ModelCallLedger` appends
those records to ``.sdd/runtime/model_calls.jsonl`` and owns the three
operations over them: the guarded status graph, the opt-in short circuit
for an identical call, and operator-invoked replay.

Where the record lives. It is its own append-only JSONL store rather than
a new entry kind on the hash-chained work ledger
(``core/persistence/work_ledger.py``). The record already carries a
``journal_entry_id`` field, so the join to the chain exists without
putting a per-call, per-token-payload row into a per-task chain whose
growth rate is orders of magnitude lower. Reuse lookup compares request
digests in the model-call records.

Usage::

    ledger = ModelCallLedger(sdd_dir=Path(".sdd"))
    record = ledger.invoke(
        capability_id="review.summarise",
        adapter_id="claude",
        model="claude-opus-4",
        parameters={"temperature": 0.0},
        input_text=prompt,
        call=lambda: adapter.complete(prompt),
    )
    priced = price_model_usage(record.model, n_in, n_out, model_call_id=record.id)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast, get_args

from bernstein.core.persistence.file_locks import cross_process_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

logger = logging.getLogger(__name__)

MODEL_CALL_SCHEMA_VERSION = 2
"""Schema version stamped on every row this module writes."""

InvocationKind = Literal["callback", "direct", "spawn", "async", "unknown"]


ModelCallStatus = Literal["pending", "running", "succeeded", "failed"]

_ALLOWED_TRANSITIONS: dict[ModelCallStatus, frozenset[ModelCallStatus]] = {
    "pending": frozenset({"running"}),
    "running": frozenset({"succeeded", "failed"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
}
"""The whole status graph, in one place.

``succeeded`` and ``failed`` have no outgoing edges: a finished call is a
fact, not a snapshot a later message may overwrite. Every transition goes
through :meth:`ModelCallLedger.transition`, which consults this mapping;
nothing else is allowed to set a status.
"""

_ROW_KIND_RECORD = "model_call"
_ROW_KIND_REFUSAL = "transition_refused"


class InvalidStatusTransitionError(RuntimeError):
    """A status transition outside :data:`_ALLOWED_TRANSITIONS` was attempted.

    Attributes:
        record_id: The record whose status the caller tried to change.
        from_status: The status the record actually holds.
        to_status: The status the caller asked for.
    """

    def __init__(
        self,
        record_id: str,
        from_status: ModelCallStatus,
        to_status: ModelCallStatus,
    ) -> None:
        super().__init__(f"model call {record_id}: refused transition {from_status} -> {to_status}")
        self.record_id = record_id
        self.from_status = from_status
        self.to_status = to_status


def _as_object(value: Any) -> dict[str, Any]:
    """Return *value* as a str-keyed dict, or ``{}`` when it is not a mapping.

    Rows reach the reader from a file other processes append to, so a row
    that is not a JSON object is skipped rather than raising: one bad line
    must not cost an operator the rest of the ledger.
    """
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in cast("dict[Any, Any]", value).items()}


def _canonical(value: Any) -> Any:
    """Return a JSON-encodable projection of *value*.

    Parameters and payloads reach the record from adapter call sites, so
    they may hold objects ``json`` cannot encode. Anything outside the
    JSON scalar/container set is projected to its ``repr`` rather than
    raising: a record that cannot be hashed is worse than one whose exotic
    parameter is recorded as text.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in cast("dict[Any, Any]", value).items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in cast("list[Any] | tuple[Any, ...]", value)]
    return repr(value)


@dataclass(frozen=True)
class ModelCallRecord:
    """One adapter invocation, in full.

    Attributes:
        id: Unique record id; the join key the cost row references.
        capability_id: The capability that made the call.
        adapter_id: The adapter the call went to.
        model: Model identifier as the adapter names it.
        model_version: Provider version string for ``model``, or ``""``.
        parameters: Resolved parameters as sent to the adapter.
        parameter_schema_version: Version of the adapter's declared
            parameter schema the parameters were validated against.
        input_text: What was sent.
        output_text: What came back; ``""`` until the call finishes.
        status: One of :data:`ModelCallStatus`; see
            :data:`_ALLOWED_TRANSITIONS` for the legal graph.
        error: Failure message when ``status`` is ``"failed"``.
        created_at: Unix instant the record was created.
        started_at: Unix instant of ``pending`` -> ``running``, or ``0.0``.
        finished_at: Unix instant of the terminal transition, or ``0.0``.
        journal_entry_id: Work-ledger entry this call belongs to, if any.
        reused_from: Id of the record whose stored output served this call
            under ``--reuse-identical``; ``""`` when the adapter ran.
        replay_of: Id of the record this one replays; ``""`` otherwise.
        schema_version: :data:`MODEL_CALL_SCHEMA_VERSION` at write time.
        invocation_kind: Operation that produced the request, or unknown in older rows.
        adapter_binding: Registry or local implementation identity for direct calls.
    """

    id: str
    capability_id: str
    adapter_id: str
    model: str
    model_version: str = ""
    parameters: dict[str, Any] = field(default_factory=dict[str, Any])
    parameter_schema_version: str = ""
    input_text: str = ""
    output_text: str = ""
    status: ModelCallStatus = "pending"
    error: str = ""
    created_at: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    journal_entry_id: str = ""
    reused_from: str = ""
    replay_of: str = ""
    schema_version: int = MODEL_CALL_SCHEMA_VERSION
    prompt_tokens: int = 0
    completion_tokens: int = 0
    invocation_kind: InvocationKind = "unknown"
    adapter_binding: str = ""

    @classmethod
    def new(
        cls,
        *,
        capability_id: str,
        adapter_id: str,
        model: str,
        model_version: str = "",
        parameters: Mapping[str, Any] | None = None,
        parameter_schema_version: str = "",
        input_text: str = "",
        journal_entry_id: str = "",
        replay_of: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        invocation_kind: InvocationKind = "callback",
        adapter_binding: str = "",
    ) -> ModelCallRecord:
        """Build a ``pending`` record with a fresh id and ``created_at``.

        Args:
            capability_id: The capability making the call.
            adapter_id: The adapter the call goes to.
            model: Model identifier as the adapter names it.
            model_version: Provider version string for ``model``.
            parameters: Resolved parameters for the call.
            parameter_schema_version: Version of the adapter's declared
                parameter schema these parameters satisfy.
            input_text: What is being sent.
            journal_entry_id: Work-ledger entry this call belongs to.
            replay_of: Id of the record this one replays.
            prompt_tokens: Number of prompt tokens for hosted inference.
            completion_tokens: Number of completion tokens for hosted inference.

        Returns:
            A new ``pending`` record.
        """
        return cls(
            id=uuid.uuid4().hex[:16],
            capability_id=capability_id,
            adapter_id=adapter_id,
            model=model,
            model_version=model_version,
            parameters=dict(_canonical(dict(parameters or {}))),
            parameter_schema_version=parameter_schema_version,
            input_text=input_text,
            journal_entry_id=journal_entry_id,
            replay_of=replay_of,
            created_at=time.time(),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            invocation_kind=invocation_kind,
            adapter_binding=adapter_binding,
        )

    @property
    def model_identifier(self) -> str:
        """Model and version as one string, e.g. ``"claude-opus-4@20260501"``."""
        return f"{self.model}@{self.model_version}" if self.model_version else self.model

    @property
    def reused(self) -> bool:
        """Whether a stored record's output served this call."""
        return bool(self.reused_from)

    def content_hash(self) -> str:
        """Return the SHA-256 digest over this call's identity.

        The public digest preserves the original encoding of the capability,
        model identifier, parameters, input and historical token counters.
        Adapter registration, operation kind and schema are checked separately
        when deciding whether to serve a previous result.

        Returns:
            Hex digest of the recorded request.
        """
        document = {
            "capability_id": self.capability_id,
            "input": self.input_text,
            "model": self.model_identifier,
            "parameters": _canonical(self.parameters),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }
        encoded = json.dumps(document, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the record."""
        return {
            "id": self.id,
            "capability_id": self.capability_id,
            "adapter_id": self.adapter_id,
            "model": self.model,
            "model_version": self.model_version,
            "parameters": self.parameters,
            "parameter_schema_version": self.parameter_schema_version,
            "input_text": self.input_text,
            "output_text": self.output_text,
            "status": self.status,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "journal_entry_id": self.journal_entry_id,
            "reused_from": self.reused_from,
            "replay_of": self.replay_of,
            "schema_version": self.schema_version,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "content_hash": self.content_hash(),
            "invocation_kind": self.invocation_kind,
            "adapter_binding": self.adapter_binding,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModelCallRecord:
        """Rebuild a record from a deserialised row.

        Args:
            data: One decoded JSONL row.

        Returns:
            The record. An unrecognised ``status`` degrades to
            ``"failed"`` rather than widening the status set.
        """
        status = str(data.get("status", "pending"))
        if status not in get_args(ModelCallStatus):
            logger.warning("model call ledger: unknown status %r; reading as failed", status)
            status = "failed"
        params: Any = data.get("parameters")
        schema_version = int(data.get("schema_version", 1))
        kind = data.get("invocation_kind")
        if schema_version != MODEL_CALL_SCHEMA_VERSION or kind not in get_args(InvocationKind):
            kind = "unknown"
        return cls(
            id=str(data.get("id", "")),
            capability_id=str(data.get("capability_id", "")),
            adapter_id=str(data.get("adapter_id", "")),
            model=str(data.get("model", "")),
            model_version=str(data.get("model_version", "")),
            parameters=_as_object(params),
            parameter_schema_version=str(data.get("parameter_schema_version", "")),
            input_text=str(data.get("input_text", "")),
            output_text=str(data.get("output_text", "")),
            status=status,  # type: ignore[arg-type]
            error=str(data.get("error", "")),
            created_at=float(data.get("created_at", 0.0)),
            started_at=float(data.get("started_at", 0.0)),
            finished_at=float(data.get("finished_at", 0.0)),
            journal_entry_id=str(data.get("journal_entry_id", "")),
            reused_from=str(data.get("reused_from", "")),
            replay_of=str(data.get("replay_of", "")),
            schema_version=schema_version,
            invocation_kind=cast("InvocationKind", kind),
            adapter_binding=str(data.get("adapter_binding", "")),
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
        )


def _reuse_provenance(record: ModelCallRecord) -> tuple[int, InvocationKind, str, str, str, str, str]:
    """Fields that must agree before a matching request can serve prior output."""
    return (
        record.schema_version,
        record.invocation_kind,
        record.adapter_id,
        record.adapter_binding,
        record.model,
        record.model_version,
        record.parameter_schema_version,
    )


@dataclass(frozen=True)
class TransitionRefusal:
    """A refused status transition, journaled next to the records.

    Attributes:
        record_id: Record whose status the caller tried to change.
        from_status: Status the record actually held.
        to_status: Status the caller asked for.
        at: Unix instant of the refusal.
    """

    record_id: str
    from_status: str
    to_status: str
    at: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the refusal."""
        return {
            "record_id": self.record_id,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "at": self.at,
        }


_FileStamp = tuple[int, int, int, int, int]
_ANCHOR_BYTES = 128


def _file_stamp(info: os.stat_result) -> _FileStamp:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class ModelCallLedger:
    """Append-only store of :class:`ModelCallRecord` rows.

    Backed by ``<sdd_dir>/runtime/model_calls.jsonl``. Rows are never
    rewritten: a replay appends a new record pointing at the original with
    ``replay_of`` instead of editing the original in place, so an operator
    reading a record sees what that invocation actually sent and received,
    forever.

    Args:
        sdd_dir: Path to the ``.sdd`` state directory.
    """

    def __init__(self, sdd_dir: Path) -> None:
        self._sdd_dir = sdd_dir
        self._path = sdd_dir / "runtime" / "model_calls.jsonl"
        self._lock_path = self._path.with_suffix(".lock")
        self._records: dict[str, ModelCallRecord] = {}
        self._local_adapters: dict[int, tuple[object, str]] = {}
        self._stamp: _FileStamp | None = None
        self._anchor = b""
        self._refusals: list[TransitionRefusal] = []
        self._loaded = False

    @property
    def path(self) -> Path:
        """Path of the JSONL file backing this ledger."""
        return self._path

    # -- reading ---------------------------------------------------------

    def _current_stamp(self) -> _FileStamp | None:
        try:
            return _file_stamp(self._path.stat())
        except FileNotFoundError:
            return None

    def _ensure_loaded(self) -> None:
        """Read a committed snapshot, including from existing read-only copies."""
        if self._loaded and self._stamp == self._current_stamp():
            return
        # Normal writers create the sidecar before touching the data. A fresh
        # reader waits for the row sync (or rollback) before caching it.
        if not os.access(self._lock_path, os.W_OK):
            self._reload()
            # A first writer may have created the sidecar while this older
            # snapshot was being read. If so, wait for its committed view.
            if not os.access(self._lock_path, os.W_OK):
                return
        with cross_process_lock(self._lock_path):
            self._reload()

    def _reload(self) -> None:
        """Reload the snapshot. A writer calls this with the sidecar locked."""
        stamp = self._current_stamp()
        if self._loaded and self._stamp == stamp:
            return
        records: dict[str, ModelCallRecord] = {}
        refusals: list[TransitionRefusal] = []
        append_only = False
        anchor = b""
        try:
            with self._path.open("rb") as handle:
                stamp = _file_stamp(os.fstat(handle.fileno()))
                previous = self._stamp
                if (
                    self._loaded
                    and previous is not None
                    and previous[1] != 0
                    and previous[:2] == stamp[:2]  # same device and inode
                    and previous[2] < stamp[2]
                    and self._anchor.endswith(b"\n")
                ):
                    # Confirm the previous row boundary before consuming just
                    # the new suffix. Truncation, replacement, and an unfinished
                    # final row all fall back to a complete rebuild.
                    handle.seek(previous[2] - len(self._anchor))
                    append_only = handle.read(len(self._anchor)) == self._anchor
                    if not append_only:
                        handle.seek(0)
                for line in handle:
                    anchor = line[-_ANCHOR_BYTES:]
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        parsed: Any = json.loads(stripped)
                    except json.JSONDecodeError as exc:
                        logger.debug("model call ledger: skipping malformed row: %s", exc)
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    row = _as_object(parsed)
                    kind = row.get("kind")
                    if kind == _ROW_KIND_RECORD:
                        record = ModelCallRecord.from_dict(_as_object(row.get("record")))
                        records[record.id] = record
                    elif kind == _ROW_KIND_REFUSAL:
                        refusals.append(
                            TransitionRefusal(
                                record_id=str(row.get("record_id", "")),
                                from_status=str(row.get("from_status", "")),
                                to_status=str(row.get("to_status", "")),
                                at=float(row.get("at", 0.0)),
                            )
                        )
        except FileNotFoundError:
            stamp = None
        # Only publish a completely parsed snapshot. Dict assignment retains
        # the first recorded order even when a later row finalizes the same ID.
        if append_only:
            self._records.update(records)
            self._refusals.extend(refusals)
        else:
            self._records, self._refusals = records, refusals
        self._stamp, self._anchor, self._loaded = stamp, anchor, True

    def list_records(self, *, limit: int = 100) -> list[ModelCallRecord]:
        """Return records in write order, oldest first.

        Args:
            limit: Maximum records to return.

        Returns:
            Up to *limit* records.
        """
        self._ensure_loaded()
        return list(self._records.values())[:limit]

    def get_record(self, record_id: str) -> ModelCallRecord | None:
        """Return the record with *record_id*, or ``None``.

        Args:
            record_id: Record id, e.g. a cost row's ``model_call_id``.

        Returns:
            The matching record, or ``None`` when unknown.
        """
        self._ensure_loaded()
        return self._records.get(record_id)

    def refusals(self) -> list[TransitionRefusal]:
        """Return every journaled transition refusal, oldest first."""
        self._ensure_loaded()
        return list(self._refusals)

    def replays_of(self, record_id: str) -> list[str]:
        """Return the ids of records that replay *record_id*.

        Args:
            record_id: The original record's id.

        Returns:
            Replay record ids in write order.
        """
        self._ensure_loaded()
        return [r.id for r in list(self._records.values()) if r.replay_of == record_id]

    def find_reusable(self, content_hash: str, *, for_call: ModelCallRecord | None = None) -> ModelCallRecord | None:
        """Find the newest successful request, optionally requiring execution compatibility.

        Args:
            content_hash: Public digest from :meth:`ModelCallRecord.content_hash`.
            for_call: Intended call for execution reuse. Its operation, adapter,
                resolved model and parameter schema must match. A digest-only
                lookup returns the most recent successful request with that hash.
        """
        self._ensure_loaded()
        expected = _reuse_provenance(for_call) if for_call is not None else None
        for record in reversed(list(self._records.values())):
            if record.status != "succeeded" or (expected is not None and _reuse_provenance(record) != expected):
                continue
            if record.content_hash() == content_hash:
                return record
        return None

    # -- transitions -----------------------------------------------------

    def transition(self, record: ModelCallRecord, to_status: ModelCallStatus) -> ModelCallRecord:
        """Return *record* moved to *to_status*, or refuse the move.

        The only way a record's status changes. ``pending`` -> ``running``
        stamps ``started_at``; ``running`` -> ``succeeded``/``failed``
        stamps ``finished_at``. Any other pair - including any edge out of
        a terminal status - is journaled to the ledger file and raised, so
        a refusal survives the process that attempted it.

        Args:
            record: The record to move.
            to_status: The status asked for.

        Returns:
            A new record at *to_status*; *record* itself is unchanged.

        Raises:
            InvalidStatusTransitionError: *to_status* is not reachable
                from ``record.status``.
        """
        with cross_process_lock(self._lock_path):
            self._reload()
            current = self._records.get(record.id) or record
            return self._transition(current, to_status)

    def _transition(self, record: ModelCallRecord, to_status: ModelCallStatus) -> ModelCallRecord:
        """Apply the status graph while the caller holds the ledger lock."""
        if to_status not in _ALLOWED_TRANSITIONS[record.status]:
            refusal = TransitionRefusal(
                record_id=record.id,
                from_status=record.status,
                to_status=to_status,
                at=time.time(),
            )
            stamp, anchor = self._append_row({"kind": _ROW_KIND_REFUSAL, **refusal.to_dict()})
            self._refusals.append(refusal)
            self._stamp, self._anchor = stamp, anchor
            logger.warning(
                "model call ledger: refused transition %s -> %s on record %s",
                record.status,
                to_status,
                record.id,
            )
            raise InvalidStatusTransitionError(record.id, record.status, to_status)

        now = time.time()
        if to_status == "running":
            return replace(record, status=to_status, started_at=now)
        return replace(record, status=to_status, finished_at=now)

    # -- writing ---------------------------------------------------------

    def invoke(
        self,
        *,
        capability_id: str,
        adapter_id: str,
        model: str,
        call: Callable[[], str],
        model_version: str = "",
        parameters: Mapping[str, Any] | None = None,
        parameter_schema_version: str = "",
        input_text: str = "",
        journal_entry_id: str = "",
        reuse_identical: bool = False,
    ) -> ModelCallRecord:
        """Run one adapter invocation and write the record for it.

        Args:
            capability_id: The capability making the call.
            adapter_id: The adapter the call goes to.
            model: Model identifier as the adapter names it.
            call: Zero-argument callable that performs the invocation and
                returns the adapter's output.
            model_version: Provider version string for ``model``.
            parameters: Resolved parameters for the call.
            parameter_schema_version: Version of the adapter's declared
                parameter schema these parameters satisfy.
            input_text: What is being sent.
            journal_entry_id: Work-ledger entry this call belongs to.
            reuse_identical: When ``True`` and a succeeded record with the
                same content hash exists, serve that record's output
                instead of calling the adapter. Off by default: reuse
                changes what an invocation means, so it is opt-in.

        Returns:
            The written record. ``reused`` is ``True`` when the adapter
            was not called.

        Raises:
            Exception: Whatever *call* raised, after the failed record has
                been written.
        """
        record = ModelCallRecord.new(
            capability_id=capability_id,
            adapter_id=adapter_id,
            model=model,
            model_version=model_version,
            parameters=parameters,
            parameter_schema_version=parameter_schema_version,
            input_text=input_text,
            journal_entry_id=journal_entry_id,
        )

        return self._invoke(record, call, reuse_identical=reuse_identical)

    def _invoke(self, record: ModelCallRecord, call: Callable[[], str], *, reuse_identical: bool) -> ModelCallRecord:
        """Reuse only an identical recorded operation or run the supplied call."""
        if reuse_identical:
            source = self.find_reusable(record.content_hash(), for_call=record)
            if source is not None:
                now = time.time()
                reused = replace(
                    record,
                    status="succeeded",
                    output_text=source.output_text,
                    reused_from=source.id,
                    started_at=now,
                    finished_at=now,
                )
                self._store(reused)
                logger.info(
                    "model call ledger: %s reused output of %s (%s)",
                    reused.id,
                    source.id,
                    record.capability_id,
                )
                return reused

        return self._run(record, call)

    def replay(self, record_id: str, *, call: Callable[[], str]) -> ModelCallRecord | None:
        """Re-execute a stored call and write a new record linked to it.

        The original is not touched: the replay is a separate record whose
        ``replay_of`` names the original, so both invocations keep the
        payload they actually saw. Operator-invoked - this is not a retry
        policy.

        Args:
            record_id: Id of the record to replay.
            call: Zero-argument callable that performs the re-execution
                with the original's stored parameters.

        Returns:
            The new record, or ``None`` when *record_id* is unknown.

        Raises:
            Exception: Whatever *call* raised, after the failed replay
                record has been written.
        """
        original = self.get_record(record_id)
        if original is None:
            logger.warning("model call ledger: replay of unknown record %s", record_id)
            return None

        if original.invocation_kind != "callback":
            raise ValueError("Incompatible exact replay: callback replay requires a recorded callback operation")
        return self._replay_record(original, call)

    def _replay_record(self, original: ModelCallRecord, call: Callable[[], str]) -> ModelCallRecord:
        record = ModelCallRecord.new(
            capability_id=original.capability_id,
            adapter_id=original.adapter_id,
            model=original.model,
            model_version=original.model_version,
            parameters=original.parameters,
            parameter_schema_version=original.parameter_schema_version,
            input_text=original.input_text,
            journal_entry_id=original.journal_entry_id,
            replay_of=original.id,
            invocation_kind=original.invocation_kind,
            adapter_binding=original.adapter_binding,
        )
        return self._run(record, call)

    def begin_call(
        self,
        *,
        capability_id: str,
        adapter_id: str,
        model: str,
        model_version: str = "",
        parameters: Mapping[str, Any] | None = None,
        parameter_schema_version: str = "",
        input_text: str = "",
        journal_entry_id: str = "",
        invocation_kind: Literal["async", "spawn"] = "async",
    ) -> ModelCallRecord:
        """Start an asynchronous call lifecycle and persist the ``running`` record.

        Intended for subprocess/agent spawns where execution completes out of
        band and is finalized later via :meth:`finalize_call` or
        :meth:`finish_call`.
        """
        if invocation_kind not in ("async", "spawn"):
            raise ValueError("An out-of-band model call requires an async or spawn operation")
        record = ModelCallRecord.new(
            capability_id=capability_id,
            adapter_id=adapter_id,
            model=model,
            model_version=model_version,
            parameters=parameters,
            parameter_schema_version=parameter_schema_version,
            input_text=input_text,
            journal_entry_id=journal_entry_id,
            invocation_kind=invocation_kind,
        )
        return self._start_call(record)

    def _start_call(self, record: ModelCallRecord) -> ModelCallRecord:
        """Commit admission before publishing the ID or invoking the adapter."""
        with cross_process_lock(self._lock_path):
            self._reload()
            running = self._transition(self._records.get(record.id) or record, "running")
            self._store_locked(running)
            return running

    def finish_call(
        self,
        running: ModelCallRecord,
        *,
        output_text: str = "",
        error: str = "",
    ) -> ModelCallRecord:
        """Finalize a running call, refusing stale terminal snapshots."""
        with cross_process_lock(self._lock_path):
            self._reload()
            current = self._records.get(running.id) or running
            return self._finish_call(current, output_text=output_text, error=error)

    def _finish_call(
        self,
        running: ModelCallRecord,
        *,
        output_text: str,
        error: str,
    ) -> ModelCallRecord:
        """Check and persist a terminal transition under the ledger lock."""
        terminal = replace(
            self._transition(running, "failed" if error else "succeeded"),
            output_text=output_text,
            error=error,
        )
        try:
            self._store_locked(terminal)
        except OSError as exc:
            exc.add_note(f"Model call {running.id}: check the stored status before retrying finalization by ID")
            raise
        return terminal

    def finalize_call(
        self,
        record_id: str,
        *,
        output_text: str = "",
        error: str = "",
    ) -> ModelCallRecord | None:
        """Idempotently finalize ``record_id`` if it is still ``running``.

        Returns the terminal record, or ``None`` if ``record_id`` is unknown.
        If the record is already terminal (``succeeded`` or ``failed``),
        returns it unchanged without raising a transition refusal.
        """
        if not record_id:
            return None
        with cross_process_lock(self._lock_path):
            self._reload()
            current = self._records.get(record_id)
            if current is None:
                return None
            if current.status in ("succeeded", "failed"):
                return current
            return self._finish_call(current, output_text=output_text, error=error)

    def invoke_adapter(
        self,
        *,
        adapter: Any,
        capability_id: str,
        model: str,
        input_text: str,
        parameters: Mapping[str, Any] | None = None,
        adapter_id: str = "",
        model_version: str | None = None,
        parameter_schema_version: str | None = None,
        journal_entry_id: str = "",
        reuse_identical: bool = False,
    ) -> ModelCallRecord:
        """Validate *parameters* against *adapter*, invoke, and record the call."""
        canonical_id, binding = _direct_adapter_identity(adapter, self._local_adapters, adapter_id)
        resolved_version = _resolve_model_version(adapter, model)
        schema_version = str(getattr(adapter, "parameter_schema_version", "") or "")
        if model_version is not None and model_version != resolved_version:
            raise ValueError("The requested model version differs from the adapter's resolved version")
        if parameter_schema_version is not None and parameter_schema_version != schema_version:
            raise ValueError("The requested parameter schema version differs from the adapter's declared version")
        validated_params = _validate_adapter_parameters(adapter, parameters)
        record = ModelCallRecord.new(
            capability_id=capability_id,
            adapter_id=canonical_id,
            adapter_binding=binding,
            invocation_kind="direct",
            model=model,
            model_version=resolved_version,
            parameters=validated_params,
            parameter_schema_version=schema_version,
            input_text=input_text,
            journal_entry_id=journal_entry_id,
        )
        return self._invoke(
            record,
            lambda: str(adapter.invoke(model=model, input_text=input_text, parameters=validated_params)),
            reuse_identical=reuse_identical,
        )

    def replay_adapter(self, record_id: str, *, adapter: Any) -> ModelCallRecord | None:
        """Re-execute stored *record_id* against *adapter*, validating parameters."""
        original = self.get_record(record_id)
        if original is None:
            logger.warning("model call ledger: replay of unknown record %s", record_id)
            return None
        if original.invocation_kind != "direct" or not original.adapter_binding:
            raise ValueError("Incompatible exact replay: the record does not identify a direct adapter operation")
        canonical_id, binding = _direct_adapter_identity(adapter, self._local_adapters)
        if canonical_id != original.adapter_id or binding != original.adapter_binding:
            raise ValueError("Incompatible exact replay: the supplied adapter differs from the recorded adapter")
        validated_params = _validate_adapter_parameters(adapter, original.parameters)
        current_schema = str(getattr(adapter, "parameter_schema_version", "") or "")
        if (
            _resolve_model_version(adapter, original.model) != original.model_version
            or current_schema != original.parameter_schema_version
            or validated_params != original.parameters
        ):
            raise ValueError(
                "Incompatible exact replay: model version, parameter schema, or resolved parameters changed"
            )
        return self._replay_record(
            original,
            lambda: str(
                adapter.invoke(
                    model=original.model,
                    input_text=original.input_text,
                    parameters=validated_params,
                )
            ),
        )

    def _run(self, record: ModelCallRecord, call: Callable[[], str]) -> ModelCallRecord:
        """Drive *record* through the status graph around *call*."""
        running = self._start_call(record)
        try:
            output = call()
        except BaseException as exc:
            try:
                self.finish_call(running, error=f"{type(exc).__name__}: {exc}")
            except Exception:
                exc.add_note(f"Model call {running.id}: terminal persistence failed")
                logger.exception("Could not finalize failed model call %s; retry finalization by ID", running.id)
            raise
        return self.finish_call(running, output_text=output)

    def _store(self, record: ModelCallRecord) -> None:
        """Serialize record appends with terminal load/check/write operations."""
        with cross_process_lock(self._lock_path):
            self._reload()
            self._store_locked(record)

    def _store_locked(self, record: ModelCallRecord) -> None:
        """Append a row while the caller holds the ledger lock."""
        stamp, anchor = self._append_row({"kind": _ROW_KIND_RECORD, "record": record.to_dict()})
        self._records[record.id] = record
        self._stamp, self._anchor = stamp, anchor

    def _append_row(self, row: dict[str, Any]) -> tuple[_FileStamp, bytes]:
        """Commit a private JSONL row under the sidecar lock before publishing it."""
        payload = (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError(f"Model call ledger must be a regular, singly linked file: {self._path}")
            if hasattr(os, "fchmod") and stat.S_IMODE(info.st_mode) & 0o077:
                os.fchmod(fd, stat.S_IMODE(info.st_mode) & 0o600)
            if info.st_size:
                # An older copy or interrupted append may end without a
                # newline. Keep that last physical row apart from the new one.
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    payload = b"\n" + payload
            try:
                if os.write(fd, payload) != len(payload):
                    raise OSError(f"Short write to model call ledger {self._path}")
                os.fsync(fd)
                if info.st_size == 0 and os.name == "posix":
                    # The sidecar may have created .sdd/runtime on first use.
                    # Sync the directory entries from the ledger to the workspace.
                    for parent in (self._path.parent, self._sdd_dir, self._sdd_dir.parent):
                        directory = os.open(parent, os.O_RDONLY)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                return _file_stamp(os.fstat(fd)), payload[-_ANCHOR_BYTES:]
            except BaseException as exc:
                # The writer lock covers append, sync, and rollback. Even an
                # observed sync failure can leave the new bytes visible.
                try:
                    os.ftruncate(fd, info.st_size)
                    os.fsync(fd)
                except OSError as rollback_error:
                    self._loaded = False
                    exc.add_note(f"Could not confirm ledger rollback for {self._path}: {rollback_error}")
                raise
        finally:
            os.close(fd)


def _direct_adapter_identity(
    adapter: Any, local_adapters: dict[int, tuple[object, str]], requested: str = ""
) -> tuple[str, str]:
    """Resolve the actual registry entry without instantiating a second adapter."""
    from bernstein.adapters.base import supports_direct_invoke
    from bernstein.adapters.caching_adapter import CachingAdapter
    from bernstein.adapters.registry import adapter_name_for_provider, iter_adapter_specs

    if not supports_direct_invoke(adapter):
        raise NotImplementedError("This adapter does not implement direct invocation")

    def underlying(entry: Any) -> Any:
        while isinstance(entry, CachingAdapter):
            entry = entry.__wrapped__
        return entry

    adapter = underlying(adapter)
    implementation_type = type(cast("object", adapter))
    specs = dict(iter_adapter_specs())
    # An explicitly registered, configured instance is more specific than a
    # class registered under a separate key. Only share true instance aliases.
    keys = [name for name, entry in specs.items() if underlying(entry) is adapter]
    if not keys:
        keys = [name for name, entry in specs.items() if entry is implementation_type]
    if keys:
        # Multiple aliases can reference exactly the same registered instance or
        # class. Separately configured instances of one class remain distinct.
        # get_adapter writes the last requested alias onto the instance. Only
        # the class declaration and provider aliases are stable across lookups.
        declared = (getattr(implementation_type, "registry_name", ""), *getattr(adapter, "provides", ()))
        canonical = next((name for name in declared if name in keys), keys[0])
        if (
            requested
            and requested not in keys
            and (requested in specs or adapter_name_for_provider(requested, "") not in keys)
        ):
            raise ValueError(f"Requested adapter {requested!r} differs from the executing adapter {canonical!r}")
        return canonical, f"registry:{canonical}:{implementation_type.__module__}.{implementation_type.__qualname__}"

    # A local adapter has no durable registry identity. Retain the admitted
    # instance for the lifetime of this ledger so Python cannot recycle its ID.
    # A fresh instance or ledger must obtain a new binding even for the same class.
    name = adapter.name()
    if not isinstance(name, str) or not name.strip():
        raise ValueError("An unregistered direct adapter must supply a non-empty name")
    name = name.strip()
    if requested and requested != name:
        raise ValueError(f"Requested adapter {requested!r} differs from the executing adapter {name!r}")
    _, binding = local_adapters.setdefault(id(adapter), (adapter, uuid.uuid4().hex))
    return name, f"local:{binding}"


def _validate_adapter_parameters(adapter: Any, parameters: Mapping[str, Any] | None) -> dict[str, Any]:
    validator = getattr(adapter, "validate_parameters", None)
    if callable(validator):
        validated = validator(dict(parameters or {}))
        if isinstance(validated, dict):
            return dict(validated)
    return dict(parameters or {})


def _resolve_model_version(adapter: Any, model: str) -> str:
    resolver = getattr(adapter, "model_version_for", None)
    if callable(resolver):
        ver = resolver(model)
        if isinstance(ver, str):
            return ver
    raw = getattr(adapter, "model_version", "")
    return raw if isinstance(raw, str) else ""


def begin_adapter_call(
    sdd_dir: Path,
    *,
    adapter: Any,
    capability_id: str,
    adapter_id: str,
    model: str,
    parameters: Mapping[str, Any] | None = None,
    input_text: str = "",
    journal_entry_id: str = "",
    check_dispatch: Callable[[dict[str, Any]], None] | None = None,
) -> ModelCallRecord:
    """Validate once and check transport compatibility before persisting admission."""
    validated_params = _validate_adapter_parameters(adapter, parameters)
    if check_dispatch is not None:
        check_dispatch(validated_params)
    schema_raw = getattr(adapter, "parameter_schema_version", "")
    schema_version = schema_raw if isinstance(schema_raw, str) else ""
    model_version = _resolve_model_version(adapter, model)
    return ModelCallLedger(sdd_dir).begin_call(
        capability_id=capability_id,
        adapter_id=adapter_id,
        model=model,
        model_version=model_version,
        parameters=validated_params,
        parameter_schema_version=schema_version,
        input_text=input_text,
        journal_entry_id=journal_entry_id,
        invocation_kind="spawn",
    )


def _session_output_tail(log_path: str) -> str:
    """Read at most four UTF-8 bytes per retained character, normalizing newlines as in text mode."""
    max_chars = 4096
    path = Path(log_path)
    try:
        if path.is_file():
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                max_bytes = max_chars * 4
                stream.seek(max(0, size - max_bytes))
                tail = stream.read(max_bytes).decode("utf-8", errors="replace")
                return tail.replace("\r\n", "\n").replace("\r", "\n")[-max_chars:]
    except OSError:
        pass
    return ""


def finalize_session_model_call(
    sdd_dir: Path,
    session: Any,
    *,
    error: str = "",
    execution_succeeded: bool = False,
) -> ModelCallRecord | None:
    """Finalize a session, separating known success from process-stop metadata."""
    model_call_id = getattr(session, "model_call_id", "")
    if not isinstance(model_call_id, str) or not model_call_id:
        return None

    resolved_error = error
    exit_code = getattr(session, "exit_code", None)
    if not resolved_error and not execution_succeeded:
        abort_reason = getattr(session, "abort_reason", "")
        abort_detail = getattr(session, "abort_detail", "")
        if isinstance(abort_reason, str) and abort_reason:
            resolved_error = abort_detail if isinstance(abort_detail, str) and abort_detail else abort_reason
        elif isinstance(exit_code, int) and exit_code != 0:
            resolved_error = f"exit_code={exit_code}"

    output_text = ""
    if not resolved_error or (not error and isinstance(exit_code, int)):
        log_path_raw = getattr(session, "log_path", "")
        if isinstance(log_path_raw, str) and log_path_raw:
            output_text = _session_output_tail(log_path_raw)
    if not resolved_error and not output_text:
        finish_reason = getattr(session, "finish_reason", "")
        output_text = finish_reason if isinstance(finish_reason, str) and finish_reason else "completed"

    return ModelCallLedger(sdd_dir).finalize_call(
        model_call_id,
        output_text=output_text,
        error=resolved_error,
    )


def finalize_session_model_call_on_cleanup(
    sdd_dir: Path,
    session: Any,
    *,
    error: str = "",
    execution_succeeded: bool = False,
) -> None:
    """Keep cleanup and orphan recovery running if the terminal record cannot be stored."""
    try:
        finalize_session_model_call(sdd_dir, session, error=error, execution_succeeded=execution_succeeded)
    except Exception:
        logger.exception(
            "Could not finalize model call %s for session %s; retry finalization by ID",
            getattr(session, "model_call_id", ""),
            getattr(session, "id", ""),
        )
