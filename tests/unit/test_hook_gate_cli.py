"""``bernstein hook-gate check`` in-process enforcement tests (issue #2360).

The CLI is what a gate-capable adapter wires its PreToolUse / Stop hooks to. It
reads the hook event JSON on stdin, evaluates the persisted policy, seals a
gate receipt into the audit chain, and exits ``2`` to block or ``0`` to allow.
These tests drive the CLI exactly as the worker's hook runner would, proving
AC1 (a failing completion blocks the turn) and AC2 (an out-of-scope write is
refused and appears as a gate receipt in the chain) without a live agent.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from bernstein.cli.commands import hook_gate_cmd
from bernstein.cli.commands.hook_gate_cmd import hook_gate_group
from bernstein.core.security.hook_gate import (
    HookGatePolicy,
    policy_from_task_fields,
    write_policy,
)

if TYPE_CHECKING:
    from pathlib import Path

#: Holds a lock file until its standard input closes, or for 30 seconds unless
#: told otherwise, so that a check without a limit fails its test instead of
#: hanging it.
_HOLD_LOCK_SCRIPT = """
import fcntl, os, select, sys

fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
select.select([sys.stdin], [], [], float(sys.argv[2]) if len(sys.argv) > 2 else 30)
"""

#: The ``bernstein`` command with a shorter limit for recording a decision.
_SHORT_LIMIT_CLI_SCRIPT = """
from bernstein.core.approval import config

config.SETTLE_LIMIT_SECONDS = 1

from bernstein.cli.main import cli

cli()
"""


def _isolate_audit_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))


def _run(tmp_path: Path, session: str, event: str, payload: dict[str, object]) -> tuple[int, str]:
    runner = CliRunner()
    result = runner.invoke(
        hook_gate_group,
        ["check", "--session", session, "--event", event, "--workdir", str(tmp_path), "--timestamp", "1700000000"],
        input=json.dumps(payload),
        catch_exceptions=False,
    )
    import contextlib

    combined = result.output or ""
    with contextlib.suppress(ValueError):
        combined += result.stderr or ""
    return result.exit_code, combined


def _logged_receipts(tmp_path: Path, session: str) -> list[str]:
    """Return the receipt that each decision in the session's hook log names."""
    sidecar = tmp_path / ".sdd" / "runtime" / "hooks" / f"{session}.jsonl"
    return [json.loads(line)["receipt_task_id"] for line in sidecar.read_text(encoding="utf-8").splitlines()]


def _recording_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == hook_gate_cmd._RECORD_THREAD]


def _events_in_chain(tmp_path: Path) -> list[dict[str, object]]:
    from bernstein.core.security.audit_chain import EVENT_EVIDENCE_BUNDLE, AuditChainStore

    chain = AuditChainStore(tmp_path / ".sdd" / "audit")
    return [dict(e.details) for e in chain.query(event_type=EVENT_EVIDENCE_BUNDLE)]


# ---------------------------------------------------------------------------
# AC2: out-of-scope write refused in-process + gate receipt in the chain
# ---------------------------------------------------------------------------


def test_out_of_scope_write_is_blocked_and_sealed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    policy = policy_from_task_fields("T-cli-1", owned_files=["src/**"], evidence_producers=[])
    write_policy(tmp_path, "qa-abc12345", policy)

    exit_code, out = _run(
        tmp_path,
        "qa-abc12345",
        "PreToolUse",
        {"tool_name": "Write", "tool_input": {"file_path": "infra/prod.tf", "content": "x"}},
    )
    assert exit_code == 2
    assert "out-of-scope" in out.lower()

    events = _events_in_chain(tmp_path)
    assert events
    assert any(e.get("gate_passed") is False for e in events)
    assert _logged_receipts(tmp_path, "qa-abc12345") == ["T-cli-1#gate:pretooluse:1700000000"]


def test_in_scope_write_is_allowed_without_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    policy = policy_from_task_fields("T-cli-2", owned_files=["src/**"], evidence_producers=[])
    write_policy(tmp_path, "qa-abc12345", policy)

    exit_code, _ = _run(
        tmp_path,
        "qa-abc12345",
        "PreToolUse",
        {"tool_name": "Edit", "tool_input": {"file_path": "src/pkg/mod.py"}},
    )
    assert exit_code == 0
    assert _events_in_chain(tmp_path) == []


# ---------------------------------------------------------------------------
# AC1: a failing completion gate blocks the turn
# ---------------------------------------------------------------------------


def test_failing_completion_blocks_turn_and_seals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    policy = HookGatePolicy(
        "T-cli-3",
        producers=policy_from_task_fields(
            "T-cli-3",
            owned_files=[],
            evidence_producers=[
                {
                    "name": "tests",
                    "kind": "test",
                    "command": [sys.executable, "-c", "import sys; sys.exit(1)"],
                    "required": True,
                }
            ],
        ).producers,
    )
    write_policy(tmp_path, "qa-abc12345", policy)

    exit_code, _ = _run(tmp_path, "qa-abc12345", "Stop", {"hook_event_name": "Stop"})
    assert exit_code == 2
    events = _events_in_chain(tmp_path)
    assert any(e.get("gate_passed") is False for e in events)


def test_passing_completion_allows_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    policy = policy_from_task_fields(
        "T-cli-4",
        owned_files=[],
        evidence_producers=[
            {"name": "tests", "kind": "test", "command": [sys.executable, "-c", "print('ok')"], "required": True}
        ],
    )
    write_policy(tmp_path, "qa-abc12345", policy)

    exit_code, _ = _run(tmp_path, "qa-abc12345", "Stop", {"hook_event_name": "Stop"})
    assert exit_code == 0
    events = _events_in_chain(tmp_path)
    assert any(e.get("gate_passed") is True for e in events)


# ---------------------------------------------------------------------------
# A record that cannot be stored does not hold up the decision
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="the audit log takes no file lock on Windows")
@pytest.mark.parametrize(
    ("event", "check_status", "expected"),
    [("PreToolUse", 0, 2), ("Stop", 1, 2), ("Stop", 0, 0)],
    ids=["refused-write", "failed-completion", "passed-completion"],
)
def test_decision_does_not_wait_for_a_held_audit_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, check_status: int, expected: int
) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    policy = policy_from_task_fields(
        "T-cli-5",
        owned_files=["src/**"],
        evidence_producers=[
            {
                "name": "tests",
                "kind": "test",
                "command": [sys.executable, "-c", f"import sys; sys.exit({check_status})"],
                "required": True,
            }
        ],
    )
    write_policy(tmp_path, "qa-abc12345", policy)
    lock = tmp_path / ".sdd" / "audit" / ".chain.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("bernstein.core.approval.config.SETTLE_LIMIT_SECONDS", 1)

    with subprocess.Popen(
        [sys.executable, "-c", _HOLD_LOCK_SCRIPT, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as holder:
        assert holder.stdin is not None and holder.stdout is not None
        try:
            assert holder.stdout.readline().strip() == b"held"
            started = time.monotonic()
            exit_code, _ = _run(
                tmp_path,
                "qa-abc12345",
                event,
                {"tool_name": "Write", "tool_input": {"file_path": "infra/prod.tf", "content": "x"}},
            )
            elapsed = time.monotonic() - started
            still_recording = _recording_threads()
        finally:
            holder.stdin.close()
            holder.wait(timeout=60)
            for thread in _recording_threads():
                thread.join(timeout=30)

    assert exit_code == expected
    assert elapsed < 20
    # The seal was waiting for the lock, so the log must not claim a receipt.
    assert len(still_recording) == 1
    assert _logged_receipts(tmp_path, "qa-abc12345") == [""]


@pytest.mark.skipif(sys.platform == "win32", reason="the audit log takes no file lock on Windows")
def test_process_exits_with_the_refusal_while_the_audit_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent runtime reads the exit status of a process, not of a function.

    The thread that records the refusal is still blocked when the interpreter
    shuts down, so only a real process shows that it exits, and with 2.
    """
    _isolate_audit_key(tmp_path, monkeypatch)
    write_policy(
        tmp_path, "qa-abc12345", policy_from_task_fields("T-cli-7", owned_files=["src/**"], evidence_producers=[])
    )
    lock = tmp_path / ".sdd" / "audit" / ".chain.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)

    with subprocess.Popen(
        [sys.executable, "-c", _HOLD_LOCK_SCRIPT, str(lock), "300"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as holder:
        assert holder.stdin is not None and holder.stdout is not None
        try:
            assert holder.stdout.readline().strip() == b"held"
            options = ["--session", "qa-abc12345", "--event", "PreToolUse", "--workdir", str(tmp_path)]
            check = subprocess.run(
                [sys.executable, "-c", _SHORT_LIMIT_CLI_SCRIPT, "hook-gate", "check", *options],
                input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": "infra/prod.tf"}}),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            still_held = holder.poll() is None
        finally:
            holder.stdin.close()
            holder.wait(timeout=60)

    assert still_held
    assert check.returncode == 2, check.stderr
    assert "out-of-scope" in check.stderr.lower()
    assert _logged_receipts(tmp_path, "qa-abc12345") == [""]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a FIFO")
def test_refusal_does_not_wait_for_the_hook_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    policy = policy_from_task_fields("T-cli-6", owned_files=["src/**"], evidence_producers=[])
    write_policy(tmp_path, "qa-abc12345", policy)
    sidecar = tmp_path / ".sdd" / "runtime" / "hooks" / "qa-abc12345.jsonl"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(sidecar)
    monkeypatch.setattr("bernstein.core.approval.config.SETTLE_LIMIT_SECONDS", 1)
    # Lets a write without a limit through after a while, so the test fails.
    readers: list[int] = []
    release = threading.Timer(30, lambda: readers.append(os.open(sidecar, os.O_RDONLY | os.O_NONBLOCK)))
    release.daemon = True
    release.start()

    started = time.monotonic()
    try:
        exit_code, _ = _run(
            tmp_path,
            "qa-abc12345",
            "PreToolUse",
            {"tool_name": "Write", "tool_input": {"file_path": "infra/prod.tf", "content": "x"}},
        )
        elapsed = time.monotonic() - started
    finally:
        release.cancel()
        readers.append(os.open(sidecar, os.O_RDONLY | os.O_NONBLOCK))
        for thread in _recording_threads():
            thread.join(timeout=30)
        for reader in readers:
            os.close(reader)

    assert exit_code == 2
    assert elapsed < 20


# ---------------------------------------------------------------------------
# AC4: absent policy degrades to allow-through with no receipt
# ---------------------------------------------------------------------------


def test_missing_policy_allows_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    exit_code, _ = _run(
        tmp_path,
        "qa-nopolicy",
        "PreToolUse",
        {"tool_name": "Write", "tool_input": {"file_path": "anywhere.py"}},
    )
    assert exit_code == 0
    assert _events_in_chain(tmp_path) == []


def test_invalid_session_id_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_audit_key(tmp_path, monkeypatch)
    # A traversal session id never reaches the filesystem.
    exit_code, _ = _run(
        tmp_path,
        "../../etc",
        "PreToolUse",
        {"tool_name": "Write", "tool_input": {"file_path": "x.py"}},
    )
    # Fail-open on the enforcement decision (allow), but never touch an unsafe path.
    assert exit_code == 0
    assert _events_in_chain(tmp_path) == []
