"""Decisions made on one approval by more than one process.

A second :class:`ApprovalQueue` on the same directory stands in for another
process: it shares the files and nothing in memory. One test uses a real
subprocess.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
)
from bernstein.core.approval.queue import TTL_EXPIRY_PRINCIPAL, ApprovalQueue, promote_to_always_allow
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


def _record(pending: PendingApproval, **changes: Any) -> dict[str, Any]:
    """Return a complete ALLOW record for *pending*, with *changes* applied."""
    record: dict[str, Any] = {
        "approval_id": pending.id,
        "decision": "allow",
        "principal": _ALICE.to_dict(),
        "reason": "",
        "resolved_at": time.time(),
        "tool_name": pending.tool_name,
        "tool_args": pending.tool_args,
        "resolution_id": "0" * 32,
    }
    record.update(changes)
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
    decided = _open(tmp_path).resolve(pending.id, decision, principal=_ALICE, reason="operator")
    published = _resolved_file(waiting, pending).read_bytes()
    monkeypatch.setattr(waiting, "get_resolution", lambda _approval_id: None)

    assert await waiting.wait_for(pending.id, timeout_seconds=0) == decided

    assert _resolved_file(waiting, pending).read_bytes() == published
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
# A file that is not a decision on this call is never an approval
# ---------------------------------------------------------------------------

_NOT_A_DECISION: dict[str, Any] = {
    "empty": b"",
    "truncated": b'{"decision": "allow", "approval_',
    "not-utf8": b"\xff\xfe\x00",
    "null": b"null",
    "list": b"[]",
    "too-deep": b"[" * 200_000,
    "other-approval": {"approval_id": "ap-000000000000"},
    "other-arguments": {"tool_args": {"command": "make clean"}},
    "other-tool": {"tool_name": "Write"},
    "unknown-decision": {"decision": "approved"},
    "bad-time": {"resolved_at": "yesterday"},
}


def _write(path: Path, pending: PendingApproval, content: Any) -> None:
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(json.dumps(_record(pending, **content)), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("content", _NOT_A_DECISION.values(), ids=_NOT_A_DECISION.keys())
async def test_unusable_file_is_not_an_approval(tmp_path: Path, content: Any) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    _write(_resolved_file(waiting, pending), pending, content)

    reopened = _open(tmp_path)
    assert reopened.get_resolution(pending.id) is None
    assert [a.id for a in reopened.list_pending()] == [pending.id]
    with pytest.raises(ApprovalTimeoutError):
        await waiting.wait_for(pending.id, timeout_seconds=0.05)

    assert json.loads(_resolved_file(waiting, pending).read_text())["decision"] == "reject"
    assert _audited(waiting) == [(TTL_EXPIRY_PRINCIPAL.identifier, "reject")]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["principal", "tool_args"])
async def test_incomplete_record_does_not_release_a_waiter(tmp_path: Path, missing: str) -> None:
    waiting = _open(tmp_path)
    pending = _push(waiting)
    record = _record(pending)
    del record[missing]
    _resolved_file(waiting, pending).write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(ApprovalTimeoutError):
        await waiting.wait_for(pending.id, timeout_seconds=0.05)


@pytest.mark.asyncio
async def test_unreadable_file_denies_without_a_second_audit_record(tmp_path: Path) -> None:
    """The file may hold a decision, so nothing may be recorded against it."""
    waiting = _open(tmp_path)
    pending = _push(waiting)
    # Reading a directory as a file fails with an OSError on every platform.
    _resolved_file(waiting, pending).mkdir()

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
    _write(_resolved_file(queue, pending), pending, {})

    assert queue.get_resolution(pending.id) is None
    assert [a.id for a in queue.list_pending()] == [pending.id]
    resolution = queue.resolve(pending.id, ApprovalDecision.REJECT, principal=_BOB, nonce=pending.nonce)
    assert resolution.decision is ApprovalDecision.REJECT
    assert json.loads(_resolved_file(queue, pending).read_text())["decision"] == "reject"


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
