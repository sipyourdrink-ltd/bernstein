"""Durable evidence for a resolved interactive tool-call approval (#8303)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from bernstein.core.approval import queue as queue_module
from bernstein.core.approval.models import ApprovalDecision, ApprovalPrincipal, PendingApproval
from bernstein.core.approval.queue import ApprovalQueue
from bernstein.core.security.audit import AuditLog

_OPERATOR = ApprovalPrincipal(identifier="reviewer", auth_method="local-shell")


def _digest(arguments: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


@pytest.mark.parametrize("decision", ApprovalDecision)
def test_resolved_call_can_be_reconstructed_and_checked(tmp_path: Path, decision: ApprovalDecision) -> None:
    queue = ApprovalQueue(tmp_path)
    args = {"file_path": "notes/é.txt", "edit": {"lines": ["private fixture line", "line two"]}}
    pending = queue.push(PendingApproval(tool_name="Write", tool_args=args))
    expected = json.loads((tmp_path / f"{pending.id}.json").read_text())["tool_args"]

    # Neither the producer's nested values nor a view of the queue owns the snapshot.
    args["edit"]["lines"].append("producer change")
    queue.list_pending()[0].tool_args["edit"]["lines"].clear()
    view = queue.get(pending.id)
    assert view is not None
    view.tool_args.clear()

    resolution = queue.resolve(pending.id, decision, nonce=pending.nonce, principal=_OPERATOR)
    path = tmp_path / f"{pending.id}.resolved.json"
    raw = path.read_text()
    record = json.loads(raw)
    assert record["tool_name"] == "Write"
    assert record["tool_args"] == expected
    assert not (tmp_path / f"{pending.id}.json").exists()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "nonce" not in record and pending.nonce_hex not in raw
    assert "tool_args" not in resolution.to_dict()

    audit = AuditLog(audit_dir=queue.audit_dir)
    events = audit.query(event_type="human_approval_decision")
    assert len(events) == 1
    details = events[0].details
    assert details["approval_id"] == pending.id and details["tool"] == record["tool_name"]
    assert details["tool_args_sha256"] == _digest(record["tool_args"])
    assert "private fixture line" not in json.dumps(details)
    assert pending.nonce_hex not in json.dumps(details)
    record["tool_args"]["edit"]["lines"].append("changed later")
    assert details["tool_args_sha256"] != _digest(record["tool_args"])

    reopened = ApprovalQueue(tmp_path)
    assert reopened.list_pending() == []
    assert reopened.resolve(pending.id, ApprovalDecision.REJECT, principal=_OPERATOR) == resolution
    assert path.read_text() == raw
    assert len(audit.query(event_type="human_approval_decision")) == 1


def test_sentinel_write_failure_preserves_pending_evidence_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = ApprovalQueue(tmp_path)
    pending = queue.push(PendingApproval(tool_name="Write", tool_args={"path": "example"}))

    def fail_write(_path: Path, _payload: str) -> None:
        raise OSError("simulated sentinel failure")

    with monkeypatch.context() as patch:
        patch.setattr(queue_module, "_atomic_write", fail_write)
        with pytest.raises(OSError, match="simulated sentinel failure"):
            queue.resolve(pending.id, ApprovalDecision.ALLOW, principal=_OPERATOR, nonce=pending.nonce)

    assert queue.get_resolution(pending.id) is None
    assert queue.get(pending.id) == pending
    assert AuditLog(audit_dir=queue.audit_dir).query(event_type="human_approval_decision") == []
    queue.resolve(pending.id, ApprovalDecision.ALLOW, principal=_OPERATOR, nonce=pending.nonce)
    assert json.loads((tmp_path / f"{pending.id}.resolved.json").read_text())["tool_args"] == pending.tool_args


def test_reopen_legacy_decision_with_leftover_pending_file(tmp_path: Path) -> None:
    queue = ApprovalQueue(tmp_path)
    pending = queue.push(PendingApproval(tool_name="Write", tool_args={"path": "old"}))
    # Older versions wrote only the decision. A crash can leave both files.
    path = tmp_path / f"{pending.id}.resolved.json"
    legacy = {"approval_id": pending.id, "decision": "reject", "resolved_at": 1.0}
    path.write_text(json.dumps(legacy))

    reopened = ApprovalQueue(tmp_path)
    assert reopened.list_pending() == []
    assert reopened.get(pending.id) is None
    assert reopened.resolve(pending.id, ApprovalDecision.ALLOW, principal=_OPERATOR).decision == ApprovalDecision.REJECT
    assert json.loads(path.read_text()) == legacy
    assert AuditLog(audit_dir=queue.audit_dir).query(event_type="human_approval_decision") == []


def test_digest_covers_strings_and_numbers_accepted_by_legacy_queue(tmp_path: Path) -> None:
    queue = ApprovalQueue(tmp_path)
    pending = queue.push(PendingApproval(tool_name="Write", tool_args={"text": "\ud800", "legacy": float("inf")}))
    reopened = ApprovalQueue(tmp_path)
    reopened.resolve(pending.id, ApprovalDecision.REJECT, principal=_OPERATOR)
    args = json.loads((tmp_path / f"{pending.id}.resolved.json").read_text())["tool_args"]
    assert args == pending.tool_args
    [event] = AuditLog(audit_dir=reopened.audit_dir).query(event_type="human_approval_decision")
    assert event.details["tool_args_sha256"] == _digest(args)


def test_acp_refresh_keeps_local_snapshot_until_resolution_is_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bernstein.core.protocols.acp.runner import _NotifyingApprovalQueue

    queue = _NotifyingApprovalQueue(tmp_path / "approvals", workdir=tmp_path, wake_event=asyncio.Event())
    pending = queue.push(PendingApproval(tool_name="Write", tool_args={"path": "fixture"}))
    snapshot = queue._pending[pending.id]

    def fail_write(_path: Path, _payload: str) -> None:
        raise OSError("simulated sentinel failure")

    with monkeypatch.context() as patch:
        patch.setattr(queue_module, "_atomic_write", fail_write)
        with pytest.raises(OSError, match="simulated sentinel failure"):
            queue.resolve(pending.id, ApprovalDecision.ALLOW, nonce=pending.nonce, principal=_OPERATOR)

    queue.refresh_from_disk()
    assert queue._pending[pending.id] is snapshot
    queue.resolve(pending.id, ApprovalDecision.ALLOW, nonce=pending.nonce, principal=_OPERATOR)
    assert pending.id not in queue._in_process_ids
