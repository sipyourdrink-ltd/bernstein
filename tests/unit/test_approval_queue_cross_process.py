"""Decisions made on one approval by more than one process.

A second :class:`ApprovalQueue` on the same directory stands in for another
process: it shares the files and nothing in memory. One test uses a real
subprocess.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from bernstein.cli.commands.approval_cmd import approve_tool_cmd
from bernstein.core.approval import queue as queue_module
from bernstein.core.approval.models import (
    ApprovalDecision,
    ApprovalNonceExpired,
    ApprovalPrincipal,
    ApprovalTimeoutError,
    PendingApproval,
    ResolvedApproval,
)
from bernstein.core.approval.queue import UNVERIFIED_FILE_PRINCIPAL, ApprovalQueue, promote_to_always_allow
from bernstein.core.approval.resolution_file import (
    UnverifiedResolutionError,
    VerificationKeyUnavailableError,
    build_resolution_record,
    sign_resolution_record,
    signing_key,
    verification_key,
    verify_resolution,
)
from bernstein.core.security.audit import AuditLog

_ALICE = ApprovalPrincipal(identifier="alice@example.test", auth_method="scoped-token")
_BOB = ApprovalPrincipal(identifier="bob@example.test", auth_method="scoped-token")

#: Resolves one approval from a separate interpreter.
_RESOLVE_SCRIPT = """
import sys
from pathlib import Path
from bernstein.core.approval.models import ApprovalDecision, ApprovalPrincipal
from bernstein.core.approval.queue import ApprovalQueue

queue = ApprovalQueue(Path(sys.argv[1]))
pending = queue.get(sys.argv[2])
queue.resolve(
    pending.id,
    ApprovalDecision.ALLOW,
    principal=ApprovalPrincipal(identifier="alice@example.test", auth_method="scoped-token"),
    nonce=pending.nonce,
)
"""


#: Holds the queue lock until its standard input closes.
_HOLD_LOCK_SCRIPT = """
import sys
from pathlib import Path
from bernstein.core.approval.queue import _exclusive

with _exclusive(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.read()
"""


def _open(root: Path) -> ApprovalQueue:
    return ApprovalQueue(root / ".sdd" / "runtime" / "approvals")


def _push(queue: ApprovalQueue) -> PendingApproval:
    return queue.push(PendingApproval(session_id="S-1", tool_name="Bash", tool_args={"command": "make deploy"}))


def _resolved_file(queue: ApprovalQueue, pending: PendingApproval) -> Path:
    return queue.base_dir / f"{pending.id}.resolved.json"


def _audited(queue: ApprovalQueue) -> list[tuple[str, str]]:
    """Return (principal, decision) for every decision in the audit log."""
    events = AuditLog(audit_dir=queue.audit_dir).query(event_type="human_approval_decision")
    return [(e.details["principal"], e.details["decision"]) for e in events]


def _signed(pending: PendingApproval, *, key: bytes | None = None) -> dict[str, Any]:
    """Return the record a resolver publishes when Alice allows *pending*."""
    resolution = ResolvedApproval(approval_id=pending.id, decision=ApprovalDecision.ALLOW, principal=_ALICE)
    record = build_resolution_record(resolution, pending, resolution_id="0" * 32)
    return sign_resolution_record(record, signing_key() if key is None else key)


def _unsigned(pending: PendingApproval) -> dict[str, Any]:
    """Return a complete ALLOW record as written before records were signed."""
    record = _signed(pending)
    for name in ("schema", "nonce_sha256", "mac"):
        del record[name]
    return record


# ---------------------------------------------------------------------------
# A waiter sees a decision made elsewhere
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ApprovalDecision)
async def test_waiter_returns_a_decision_from_another_queue(tmp_path: Path, decision: ApprovalDecision) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    waiter = asyncio.create_task(waiting.wait_for(pending.id, timeout_seconds=30))
    await asyncio.sleep(0.05)
    assert not waiter.done()

    other = _open(tmp_path)
    decided = other.resolve(pending.id, decision, principal=_ALICE, reason="seen", nonce=pending.nonce)

    assert await asyncio.wait_for(waiter, timeout=10) == decided
    assert _audited(waiting) == [(_ALICE.identifier, decision.value)]


@pytest.mark.asyncio
async def test_waiter_returns_a_decision_from_the_command_line(tmp_path: Path) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    waiter = asyncio.create_task(waiting.wait_for(pending.id, timeout_seconds=30))
    await asyncio.sleep(0.05)

    args = ["--workdir", str(tmp_path), "--id", pending.id]
    result = await asyncio.to_thread(CliRunner().invoke, approve_tool_cmd, args)

    assert result.exit_code == 0, result.output
    assert (await asyncio.wait_for(waiter, timeout=10)).decision is ApprovalDecision.ALLOW


@pytest.mark.asyncio
async def test_waiter_returns_a_decision_from_a_real_process(tmp_path: Path) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    waiter = asyncio.create_task(waiting.wait_for(pending.id, timeout_seconds=60))

    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _RESOLVE_SCRIPT, str(waiting.base_dir), pending.id, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()

    resolution = await asyncio.wait_for(waiter, timeout=10)
    assert resolution.decision is ApprovalDecision.ALLOW
    assert resolution.principal == _ALICE
    assert _audited(waiting) == [(_ALICE.identifier, "allow")]


def test_a_request_decided_elsewhere_is_no_longer_pending(tmp_path: Path) -> None:
    first = _open(tmp_path)
    pending = _push(first)
    other = _open(tmp_path)
    decided = other.resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE)

    assert first.list_pending() == []
    assert first.get_resolution(pending.id) == decided


# ---------------------------------------------------------------------------
# The first decision stands
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [ApprovalDecision.ALLOW, ApprovalDecision.REJECT])
async def test_timeout_does_not_replace_a_published_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: ApprovalDecision
) -> None:
    """The decision lands after the waiter's last look and before its rejection."""
    waiting = _open(tmp_path)
    pending = _push(waiting)
    operator = _open(tmp_path)
    reject = waiting.resolve
    published: list[tuple[ResolvedApproval, bytes]] = []

    def decide_first(*args: Any, **kwargs: Any) -> ResolvedApproval:
        decided = operator.resolve(pending.id, decision, principal=_ALICE, reason="operator")
        published.append((decided, _resolved_file(waiting, pending).read_bytes()))
        return reject(*args, **kwargs)

    monkeypatch.setattr(waiting, "resolve", decide_first)
    returned = await waiting.wait_for(pending.id, timeout_seconds=0)

    assert published == [(returned, _resolved_file(waiting, pending).read_bytes())]
    assert _audited(waiting) == [(_ALICE.identifier, decision.value)]


def test_sweeper_does_not_replace_a_published_decision(tmp_path: Path) -> None:
    sweeping = _open(tmp_path)
    pending = _push(sweeping)
    lapsed = _push(sweeping)
    _open(tmp_path).resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE)
    published = _resolved_file(sweeping, pending).read_bytes()

    assert sweeping.evict_expired(now=time.time() + 3600) == [lapsed.id]

    assert _resolved_file(sweeping, pending).read_bytes() == published
    assert (_ALICE.identifier, "allow") in _audited(sweeping)
    assert len(_audited(sweeping)) == 2


def test_later_resolver_gets_the_first_decision(tmp_path: Path) -> None:
    first = _open(tmp_path)
    pending = _push(first)
    second, third = _open(tmp_path), _open(tmp_path)
    decided = first.resolve(pending.id, ApprovalDecision.REJECT, principal=_ALICE, nonce=pending.nonce)

    assert second.resolve(pending.id, ApprovalDecision.ALLOW, principal=_BOB) == decided
    with pytest.raises(ApprovalNonceExpired):
        third.resolve(pending.id, ApprovalDecision.ALLOW, principal=_BOB, nonce=pending.nonce)

    assert _audited(first) == [(_ALICE.identifier, "reject")]


def test_overlapping_resolvers_record_one_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second resolver starts while the first is between check and publish."""
    first = _open(tmp_path)
    pending = _push(first)
    second = _open(tmp_path)
    recording = threading.Event()
    record = queue_module._record_human_approval_decision

    def slow_record(*args: Any, **kwargs: Any) -> None:
        recording.set()
        time.sleep(0.3)
        record(*args, **kwargs)

    monkeypatch.setattr(queue_module, "_record_human_approval_decision", slow_record)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(first.resolve, pending.id, ApprovalDecision.REJECT, principal=_ALICE)
        assert recording.wait(timeout=10)
        two = pool.submit(second.resolve, pending.id, ApprovalDecision.ALLOW, principal=_BOB)
        assert two.result(timeout=20) == one.result(timeout=20)

    assert one.result().principal == _ALICE
    assert _audited(first) == [(_ALICE.identifier, "reject")]
    assert json.loads(_resolved_file(first, pending).read_text())["decision"] == "reject"


# ---------------------------------------------------------------------------
# Nothing on disk proves a decision before it is audited
# ---------------------------------------------------------------------------


def test_nothing_verifies_on_disk_when_the_audit_append_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = _open(tmp_path)
    pending = _push(queue)
    signing_key()
    key = verification_key()
    assert key is not None
    staged: list[Path] = []

    def verified() -> list[Path]:
        found: list[Path] = []
        for path in queue.base_dir.rglob("*"):
            if path.is_file() and path.name != queue_module._LOCK_NAME:
                try:
                    verify_resolution(path.read_bytes(), pending.id, pending=pending, key=key)
                except UnverifiedResolutionError:
                    continue
                found.append(path)
        return found

    def fail(*_args: Any, **_kwargs: Any) -> None:
        staged.extend(queue.base_dir.rglob("decision"))
        assert verified() == []
        raise OSError("audit log is unavailable")

    monkeypatch.setattr(queue_module, "_record_human_approval_decision", fail)
    with pytest.raises(OSError, match="audit log is unavailable"):
        queue.resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE)

    assert len(staged) == 1
    assert verified() == []
    assert queue.get(pending.id) is not None


def test_slot_that_cannot_be_cleared_fails_before_the_audit_append(tmp_path: Path) -> None:
    queue = _open(tmp_path)
    pending = _push(queue)
    signing_key()
    slot = _resolved_file(queue, pending)
    slot.mkdir()
    aside = slot.with_name(slot.name + ".unverified")
    aside.mkdir()
    (aside / "kept").touch()

    with pytest.raises(OSError):
        queue.resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE)

    assert _audited(queue) == []
    assert queue.get(pending.id) is not None


# ---------------------------------------------------------------------------
# A lock that is not free
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_denies_while_another_process_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    lock = waiting.base_dir / queue_module._LOCK_NAME
    holder = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _HOLD_LOCK_SCRIPT,
        str(lock),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert holder.stdin is not None and holder.stdout is not None
    try:
        assert (await asyncio.wait_for(holder.stdout.readline(), timeout=60)).strip() == b"held"
        monkeypatch.setattr(queue_module, "LOCK_WAIT_SECONDS", 0.2)
        with pytest.raises(ApprovalTimeoutError) as error:
            await asyncio.wait_for(waiting.wait_for(pending.id, timeout_seconds=0), timeout=10)
    finally:
        holder.stdin.close()
        await holder.wait()

    assert isinstance(error.value.__cause__, OSError)
    assert _audited(waiting) == []


@pytest.mark.asyncio
async def test_timeout_denies_while_the_rejection_cannot_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any other lock on the way, such as the audit log's, is bounded as well."""
    waiting = _open(tmp_path)
    pending = _push(waiting)
    release = threading.Event()
    lock_wait_over = threading.Event()
    record = queue_module._record_human_approval_decision

    def stuck(*args: Any, **kwargs: Any) -> None:
        release.wait(timeout=30)
        lock_wait_over.set()
        record(*args, **kwargs)

    monkeypatch.setattr(queue_module, "_record_human_approval_decision", stuck)
    monkeypatch.setattr(queue_module, "SETTLE_LIMIT_SECONDS", 0.2)
    try:
        with pytest.raises(ApprovalTimeoutError):
            await asyncio.wait_for(waiting.wait_for(pending.id, timeout_seconds=0), timeout=10)
        # The denial came first. On the event loop it would come after the wait.
        assert not lock_wait_over.is_set()
        # Readers do not wait for the thread, and see no decision yet.
        assert waiting.get_resolution(pending.id) is None
        assert [item.id for item in waiting.list_pending()] == [pending.id]
    finally:
        release.set()
    # The next resolver does wait, and gets the decision that came first.
    resolution = await asyncio.to_thread(waiting.resolve, pending.id, ApprovalDecision.ALLOW, principal=_ALICE)
    assert resolution.decision is ApprovalDecision.REJECT
    assert waiting.get_resolution(pending.id) == resolution
    assert [decision for _, decision in _audited(waiting)] == ["reject"]


@pytest.mark.asyncio
async def test_a_recording_that_fails_after_the_limit_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    release = threading.Event()

    def fail_late() -> None:
        release.wait(timeout=30)
        raise PermissionError("audit log")

    monkeypatch.setattr(queue_module, "SETTLE_LIMIT_SECONDS", 0.1)
    with caplog.at_level(logging.WARNING, logger=queue_module.__name__):
        with pytest.raises(TimeoutError):
            await queue_module.settle_within_limit(fail_late, name="late-recording")
        assert caplog.text == ""
        threads = [thread for thread in threading.enumerate() if thread.name == "late-recording"]
        release.set()
        for thread in threads:
            await asyncio.to_thread(thread.join, 30)

    assert len(threads) == 1
    assert "late-recording failed after the wait for it had ended (PermissionError)" in caplog.text


def test_a_request_pushed_during_a_recording_does_not_inherit_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _open(tmp_path)
    earlier = _push(queue)
    later = replace(earlier, nonce=b"n" * 16)
    record = queue_module._record_human_approval_decision

    def push_then_record(*args: Any, **kwargs: Any) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(queue.push, later).result(timeout=20)
        record(*args, **kwargs)

    monkeypatch.setattr(queue_module, "_record_human_approval_decision", push_then_record)
    queue.resolve(earlier.id, ApprovalDecision.ALLOW, principal=_ALICE, nonce=earlier.nonce)

    assert queue.get_resolution(later.id) is None
    assert queue.get(later.id) == later


def test_a_request_pushed_after_the_first_check_is_not_decided_without_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the lock file, another process could record a second decision on it."""
    queue = _open(tmp_path)
    request = PendingApproval(session_id="S-1", tool_name="Bash", tool_args={"command": "make deploy"})
    decision_lock = queue._decision_lock

    @contextmanager
    def push_after_the_check(approval_id: str) -> Iterator[bool]:
        with decision_lock(approval_id) as exclusive:
            queue.push(request)
            yield exclusive

    with monkeypatch.context() as patch:
        patch.setattr(queue, "_decision_lock", push_after_the_check)
        with pytest.raises(KeyError):
            queue.resolve(request.id, ApprovalDecision.ALLOW, principal=_ALICE)

    assert _audited(queue) == []
    assert queue.get(request.id) == request
    assert queue.resolve(request.id, ApprovalDecision.REJECT, principal=_BOB).principal == _BOB
    assert _audited(queue) == [(_BOB.identifier, "reject")]


@pytest.mark.skipif(sys.platform == "win32", reason="an open file cannot be deleted")
def test_lock_is_taken_again_when_its_file_was_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "lock"
    attempts: list[int] = []
    try_lock = queue_module._try_lock_fd

    def lock_then_lose_the_file(fd: int) -> bool:
        taken = try_lock(fd)
        attempts.append(fd)
        if len(attempts) == 1:
            lock.unlink()
        return taken

    monkeypatch.setattr(queue_module, "_try_lock_fd", lock_then_lose_the_file)
    monkeypatch.setattr(queue_module, "LOCK_WAIT_SECONDS", 5)
    with queue_module._exclusive(lock):
        assert len(attempts) == 2
        monkeypatch.setattr(queue_module, "_try_lock_fd", try_lock)
        monkeypatch.setattr(queue_module, "LOCK_WAIT_SECONDS", 0.2)
        with pytest.raises(TimeoutError), queue_module._exclusive(lock):
            pass


# ---------------------------------------------------------------------------
# A file that does not prove a decision on this request is never an approval
# ---------------------------------------------------------------------------

#: What a resolution slot can hold besides an authentic decision.
_UNVERIFIED: dict[str, Callable[[PendingApproval], bytes | dict[str, Any]]] = {
    "empty": lambda _: b"",
    "truncated": lambda p: json.dumps(_signed(p)).encode()[:-20],
    "not-utf8": lambda _: b"\xff\xfe\x00",
    "null": lambda _: b"null",
    "list": lambda _: b"[]",
    "too-deep": lambda _: b"[" * 200_000,
    "no-mac": _unsigned,
    "decision-only": lambda p: {"approval_id": p.id, "decision": "allow", "resolved_at": 1.0},
    "wrong-key": lambda p: _signed(p, key=b"k" * 32),
    "another-request": lambda p: _signed(PendingApproval(tool_name=p.tool_name, tool_args=p.tool_args)),
    "same-id-another-nonce": lambda p: _signed(replace(p, nonce=b"n" * 16)),
    "other-arguments": lambda p: _signed(replace(p, tool_args={"command": "make clean"})),
    "other-tool": lambda p: _signed(replace(p, tool_name="Write")),
}

_unverified = pytest.mark.parametrize("content", _UNVERIFIED.values(), ids=_UNVERIFIED.keys())


def _plant(path: Path, content: bytes | dict[str, Any]) -> bytes:
    raw = content if isinstance(content, bytes) else json.dumps(content).encode()
    path.write_bytes(raw)
    return raw


@pytest.mark.asyncio
@_unverified
async def test_unverified_file_refuses_the_waiting_call(tmp_path: Path, content: Callable[..., Any]) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    slot = _resolved_file(waiting, pending)
    signing_key()  # the refusal is recorded only when there is a key
    raw = _plant(slot, content(pending))
    assert waiting.get_resolution(pending.id) is None

    resolution = await asyncio.wait_for(waiting.wait_for(pending.id, timeout_seconds=60), timeout=10)

    assert resolution.decision is ApprovalDecision.REJECT
    assert resolution.principal == UNVERIFIED_FILE_PRINCIPAL
    assert "could not be verified" in resolution.reason
    assert _audited(waiting) == [(UNVERIFIED_FILE_PRINCIPAL.identifier, "reject")]
    # The refusal is published as a signed record, and the file is kept.
    assert _open(tmp_path).get_resolution(pending.id) == resolution
    assert slot.with_name(slot.name + ".unverified").read_bytes() == raw


@_unverified
def test_unverified_file_found_at_start_up_is_a_rejection(tmp_path: Path, content: Callable[..., Any]) -> None:
    """Covers files written before records were signed, whatever they say."""
    first = _open(tmp_path)
    pending = _push(first)
    raw = _plant(_resolved_file(first, pending), content(pending))

    reopened = _open(tmp_path)
    loaded = reopened.get_resolution(pending.id)

    assert loaded is not None
    assert (loaded.decision, loaded.principal) == (ApprovalDecision.REJECT, UNVERIFIED_FILE_PRINCIPAL)
    assert reopened.list_pending() == []
    assert reopened.resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE) == loaded
    assert _resolved_file(first, pending).read_bytes() == raw
    assert _audited(first) == []


@pytest.mark.asyncio
async def test_operator_can_decide_over_an_unverified_file(tmp_path: Path) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    operator = _open(tmp_path)
    slot = _resolved_file(waiting, pending)
    raw = _plant(slot, _unsigned(pending))

    assert [a.id for a in operator.list_pending()] == [pending.id]
    decided = operator.resolve(pending.id, ApprovalDecision.ALLOW, principal=_BOB, nonce=pending.nonce)

    assert await asyncio.wait_for(waiting.wait_for(pending.id, timeout_seconds=60), timeout=10) == decided
    assert _audited(waiting) == [(_BOB.identifier, "allow")]
    assert slot.with_name(slot.name + ".unverified").read_bytes() == raw


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("approval_id", "ap-000000000000"),
        ("decision", "always"),
        ("reason", "edited"),
        ("resolved_at", 1.0),
        ("principal", _BOB.to_dict()),
        ("tool_name", "Write"),
        ("tool_args", {"command": "make clean"}),
        ("resolution_id", "1" * 32),
        ("nonce_sha256", "0" * 64),
        ("extra", True),
    ],
)
def test_signature_covers_every_field(field: str, value: Any) -> None:
    pending = PendingApproval(tool_name="Bash", tool_args={"command": "make deploy"})
    record = _signed(pending)
    key = signing_key()
    assert verify_resolution(json.dumps(record).encode(), pending.id, pending=pending, key=key).principal == _ALICE

    record[field] = value
    with pytest.raises(UnverifiedResolutionError, match="bad signature"):
        verify_resolution(json.dumps(record).encode(), pending.id, pending=None, key=key)


@pytest.mark.asyncio
@pytest.mark.parametrize("key_file", [None, b"", b"\n"], ids=["missing", "empty", "blank"])
async def test_without_a_usable_key_a_decision_is_refused_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key_file: bytes | None
) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    late = _open(tmp_path)
    _open(tmp_path).resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE)
    key_dir = tmp_path / "other-key"
    key_dir.mkdir()
    if key_file is not None:
        (key_dir / "audit.key").write_bytes(key_file)
        (key_dir / "audit.key").chmod(0o600)

    def snapshot() -> dict[str, bytes]:
        roots = (waiting.base_dir, waiting.audit_dir, key_dir)
        return {
            str(path): path.read_bytes()
            for root in roots
            for path in root.rglob("*")
            if path.is_file() and not path.name.endswith(".lock")
        }

    before = snapshot()
    with monkeypatch.context() as patch:
        patch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(key_dir / "audit.key"))
        resolution = await asyncio.wait_for(waiting.wait_for(pending.id, timeout_seconds=60), timeout=10)
        with pytest.raises(VerificationKeyUnavailableError):
            late.resolve(pending.id, ApprovalDecision.REJECT, principal=_BOB)
        reloaded = _open(tmp_path).get_resolution(pending.id)

    assert snapshot() == before
    assert reloaded is not None
    for refused in (resolution, reloaded):
        assert (refused.decision, refused.principal) == (ApprovalDecision.REJECT, UNVERIFIED_FILE_PRINCIPAL)
        assert "BERNSTEIN_AUDIT_KEY_PATH" in refused.reason
        assert "XDG_STATE_HOME" in refused.reason


def test_empty_key_signs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = _open(tmp_path)
    pending = _push(queue)
    empty = tmp_path / "audit.key"
    empty.touch(mode=0o600)
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(empty))

    assert verification_key() is None
    with pytest.raises(RuntimeError, match="empty"):
        queue.resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE)

    assert not _resolved_file(queue, pending).exists()
    assert not queue.audit_dir.exists()
    assert queue.get(pending.id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["directory", "link", "fifo"])
async def test_slot_that_is_not_a_regular_file_refuses_the_call(tmp_path: Path, kind: str) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    slot = _resolved_file(waiting, pending)
    target = waiting.base_dir / "elsewhere"
    signing_key()
    if kind == "directory":
        slot.mkdir()
    elif sys.platform == "win32":
        pytest.skip("needs POSIX file types")
    elif kind == "link":
        target.write_text(json.dumps(_signed(pending)), encoding="utf-8")
        slot.symlink_to(target)
    else:
        os.mkfifo(slot)

    resolution = await asyncio.wait_for(waiting.wait_for(pending.id, timeout_seconds=60), timeout=10)

    assert resolution.principal == UNVERIFIED_FILE_PRINCIPAL
    assert slot.is_file() and not slot.is_symlink()
    assert target.exists() == (kind == "link")


@pytest.mark.asyncio
async def test_unreadable_file_denies_without_an_audit_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file may hold a decision, so nothing may be recorded against it."""
    waiting = _open(tmp_path)
    pending = _push(waiting)

    signing_key()
    _resolved_file(waiting, pending).touch()

    def deny(_path: Path) -> bytes:
        raise PermissionError("in use")

    monkeypatch.setattr(queue_module, "read_resolution_file", deny)
    with pytest.raises(ApprovalTimeoutError) as error:
        await waiting.wait_for(pending.id, timeout_seconds=0)

    assert isinstance(error.value.__cause__, OSError)
    assert _audited(waiting) == []


def test_acp_queue_still_ignores_a_complete_decision_on_disk(tmp_path: Path) -> None:
    from bernstein.core.protocols.acp.runner import _NotifyingApprovalQueue

    queue = _NotifyingApprovalQueue(
        tmp_path / ".sdd" / "runtime" / "approvals", workdir=tmp_path, wake_event=asyncio.Event()
    )
    pending = _push(queue)
    _plant(_resolved_file(queue, pending), _signed(pending))

    assert queue.get_resolution(pending.id) is None
    assert [a.id for a in queue.list_pending()] == [pending.id]
    resolution = queue.resolve(pending.id, ApprovalDecision.REJECT, principal=_BOB, nonce=pending.nonce)
    assert resolution.decision is ApprovalDecision.REJECT
    assert json.loads(_resolved_file(queue, pending).read_text())["decision"] == "reject"


# ---------------------------------------------------------------------------
# An unusable request file does not affect other requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"null",
        b"[]",
        b"{}",
        b"\xff\xfe\x00",
        b"[" * 200_000,
        b'{"id": "ap-bad", "ttl_seconds": "soon"}',
        b'{"id": "ap-bad", "tool_args": 1}',
        b'{"id": "../elsewhere"}',
    ],
    ids=["empty", "null", "list", "no-id", "not-utf8", "too-deep", "bad-ttl", "bad-args", "other-id"],
)
def test_unusable_request_file_is_skipped(tmp_path: Path, content: bytes) -> None:
    queue = _open(tmp_path)
    pending = _push(queue)
    (queue.base_dir / "ap-bad.json").write_bytes(content)

    reopened = _open(tmp_path)

    assert [a.id for a in reopened.list_pending()] == [pending.id]
    assert reopened.resolve(pending.id, ApprovalDecision.ALLOW, principal=_ALICE).decision is ApprovalDecision.ALLOW


# ---------------------------------------------------------------------------
# Always-allow
# ---------------------------------------------------------------------------


def test_resolver_and_waiter_promote_one_rule(tmp_path: Path) -> None:
    """Both sides promote once the waiter can see an ALWAYS from elsewhere."""
    pending = _push(_open(tmp_path))
    with ThreadPoolExecutor(max_workers=2) as pool:
        targets = list(pool.map(lambda _: promote_to_always_allow(pending, workdir=tmp_path), range(2)))

    rules = yaml.safe_load(targets[0].read_text())["always_allow"]
    assert [rule["input_pattern"] for rule in rules] == ["make deploy"]
