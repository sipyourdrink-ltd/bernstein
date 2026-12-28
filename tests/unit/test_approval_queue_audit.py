"""A person's approval decision must be as recorded as the classifier's.

Covers the audit-chain write added to ``ApprovalQueue.resolve``
(``src/bernstein/core/approval/queue.py``).

The classifier already recorded every auto-approve and auto-deny through
``gate.py``'s ``_record_classifier_decision``. ``resolve()`` -- the function
that applies a human's allow/reject/always -- contained no chain write at all.
So the least accountable decision source was the most durably recorded, and
the decision that most needs attribution, a person permitting a gated action,
left nothing in the tamper-evident chain (#4536).

The queue's own resolved files are nonce-protected, but they sit outside the
chain: they can be edited without breaking anything a verifier checks.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bernstein.core.approval.models import ApprovalDecision, ApprovalPrincipal, ApprovalTimeoutError, PendingApproval
from bernstein.core.approval.queue import ApprovalQueue
from bernstein.core.security.audit import AuditLog

#: Every resolve names the operator it is attributed to; the queue has no
#: default principal to fall back on (#5035).
_PRINCIPAL = ApprovalPrincipal(identifier="alice@example.test", auth_method="scoped-token")


def _queue(root: Path) -> ApprovalQueue:
    return ApprovalQueue(base_dir=root / ".sdd" / "runtime" / "approvals")


def _audit(root: Path) -> AuditLog:
    return AuditLog(audit_dir=root / ".sdd" / "audit")


def _events(root: Path, event_type: str) -> list:
    return [e for e in _audit(root).query() if e.event_type == event_type]


def _enqueue(queue: ApprovalQueue, tool: str = "Bash") -> tuple[str, bytes]:
    pending = queue.push(
        PendingApproval(
            session_id="S-1",
            agent_role="backend",
            tool_name=tool,
            tool_args={"command": "rm -rf /tmp/x"},
        )
    )
    return pending.id, pending.nonce


def test_human_allow_appends_audit_chain_event(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)

    queue.resolve(approval_id, ApprovalDecision.ALLOW, nonce=nonce, channel="cli", principal=_PRINCIPAL)

    events = _events(tmp_path, "human_approval_decision")
    assert events, "a human allow left no chain entry"
    assert events[0].details["approval_id"] == approval_id
    assert events[0].details["decision"] == "allow"
    assert events[0].details["channel"] == "cli"


def test_human_reject_is_recorded_too(tmp_path: Path) -> None:
    """A denial is the half an operator is most likely to be asked about."""
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)

    queue.resolve(approval_id, ApprovalDecision.REJECT, nonce=nonce, channel="http", principal=_PRINCIPAL)

    events = _events(tmp_path, "human_approval_decision")
    assert [e.details["decision"] for e in events] == ["reject"]


def test_the_chain_verifies_after_a_human_decision(tmp_path: Path) -> None:
    """The new entry must chain correctly, not merely be present."""
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)
    queue.resolve(approval_id, ApprovalDecision.ALLOW, nonce=nonce, principal=_PRINCIPAL)

    valid, errors = _audit(tmp_path).verify()

    assert valid, f"audit chain did not verify: {errors}"


def test_human_and_classifier_decisions_are_distinguishable(tmp_path: Path) -> None:
    """An auditor must be able to separate 'a person allowed this' from 'a rule did'."""
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)
    queue.resolve(approval_id, ApprovalDecision.ALLOW, nonce=nonce, principal=_PRINCIPAL)

    human = _events(tmp_path, "human_approval_decision")
    auto = _events(tmp_path, "auto_approve_decision")

    assert human and not auto
    assert human[0].details["decision_source"] == "human"
    # The actor is the principal that decided, not the literal word "human":
    # separating a person's allow from a rule's now means naming the person.
    assert human[0].actor == _PRINCIPAL.identifier
    assert human[0].details["principal_kind"] == "human"


def test_always_allow_promotion_is_its_own_event(tmp_path: Path) -> None:
    """ALWAYS changes future behaviour, so it is a separate recorded fact.

    Folding it into the allow as an adjective would mean the moment the
    queue stopped being consulted for a pattern is not itself a chain event.
    """
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)

    queue.resolve(approval_id, ApprovalDecision.ALWAYS, nonce=nonce, principal=_PRINCIPAL)

    decisions = _events(tmp_path, "human_approval_decision")
    promotions = _events(tmp_path, "always_allow_promotion")
    assert len(decisions) == 1
    assert len(promotions) == 1
    assert promotions[0].details["approval_id"] == approval_id


def test_a_plain_allow_creates_no_promotion_event(tmp_path: Path) -> None:
    """The pairing: promotion must mean promotion, not merely approval."""
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)

    queue.resolve(approval_id, ApprovalDecision.ALLOW, nonce=nonce, principal=_PRINCIPAL)

    assert _events(tmp_path, "always_allow_promotion") == []


def test_channel_is_unspecified_rather_than_invented(tmp_path: Path) -> None:
    """Attribution records what is known. A guessed identity would be worse
    than a quiet one, because the chain cannot mark it as a guess."""
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)

    queue.resolve(approval_id, ApprovalDecision.ALLOW, nonce=nonce, principal=_PRINCIPAL)

    details = _events(tmp_path, "human_approval_decision")[0].details
    assert details["channel"] == "unspecified"
    assert "user" not in details and "identity" not in details


@pytest.mark.asyncio
async def test_audit_initialization_failure_does_not_wake_a_waiter(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)
    waiter = asyncio.create_task(queue.wait_for(approval_id, timeout_seconds=5))
    await asyncio.sleep(0)
    with (
        patch.object(AuditLog, "__init__", side_effect=OSError("audit unavailable")),
        pytest.raises(OSError, match="audit unavailable"),
    ):
        queue.resolve(approval_id, ApprovalDecision.ALLOW, nonce=nonce, principal=_PRINCIPAL)

    await asyncio.sleep(0)
    assert not waiter.done()
    assert _queue(tmp_path).get_resolution(approval_id) is None
    result = queue.resolve(approval_id, ApprovalDecision.REJECT, nonce=nonce, principal=_PRINCIPAL)
    assert await waiter == result
    assert result.decision is ApprovalDecision.REJECT


@pytest.mark.asyncio
async def test_timeout_remains_a_denial_when_its_record_cannot_be_written(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    approval_id, _ = _enqueue(queue)
    with patch.object(AuditLog, "log", side_effect=OSError("disk full")), pytest.raises(ApprovalTimeoutError) as error:
        await queue.wait_for(approval_id, timeout_seconds=0)
    assert isinstance(error.value.__cause__, OSError)
    assert queue.get_resolution(approval_id) is None
    assert _queue(tmp_path).get(approval_id) is not None


@pytest.mark.parametrize("fault", ["promotion", "publication"])
def test_partial_write_is_not_a_resolution_and_a_retry_is_distinguishable(tmp_path: Path, fault: str) -> None:
    queue = _queue(tmp_path)
    approval_id, nonce = _enqueue(queue)
    sentinel = queue.base_dir / f"{approval_id}.resolved.json"
    append, replace = AuditLog.log, os.replace

    def fail_promotion(log: AuditLog, **kwargs: Any) -> object:
        assert not sentinel.exists()
        assert queue.get_resolution(approval_id) is None
        assert _queue(tmp_path).get(approval_id) is not None
        if fault == "promotion" and kwargs["event_type"] == "always_allow_promotion":
            raise OSError("promotion")
        return append(log, **kwargs)

    def fail_publication(src: Path, dst: Path) -> None:
        if fault == "publication" and dst == sentinel:
            raise OSError("publication")
        replace(src, dst)

    with (
        patch.object(AuditLog, "log", fail_promotion),
        patch.object(os, "replace", fail_publication),
        pytest.raises(OSError, match=fault),
    ):
        queue.resolve(approval_id, ApprovalDecision.ALWAYS, nonce=nonce, principal=_PRINCIPAL)

    assert not sentinel.exists()
    assert queue.get_resolution(approval_id) is None
    reopened = _queue(tmp_path)
    assert reopened.get(approval_id) is not None
    assert reopened.get_resolution(approval_id) is None
    [attempt] = _events(tmp_path, "human_approval_decision")
    assert len(_events(tmp_path, "always_allow_promotion")) == (0 if fault == "promotion" else 1)

    reopened.resolve(approval_id, ApprovalDecision.ALWAYS, nonce=nonce, principal=_PRINCIPAL)
    published = json.loads(sentinel.read_text(encoding="utf-8"))["resolution_id"]
    assert attempt.details["resolution_id"] != published
    for kind in ("human_approval_decision", "always_allow_promotion"):
        assert [e.details["resolution_id"] for e in _events(tmp_path, kind)].count(published) == 1
    assert _audit(tmp_path).verify() == (True, [])
