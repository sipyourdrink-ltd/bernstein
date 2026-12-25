"""Decisions made in the dashboard's approval panel while another process is at work.

A lock taken here on a second file descriptor stands in for the other process.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Button

from bernstein.cli.display.approval_panel import ApprovalPanel, ApprovalResolved
from bernstein.core.approval import queue as queue_module
from bernstein.core.approval.models import ApprovalDecision, ApprovalPrincipal, PendingApproval
from bernstein.core.approval.queue import ApprovalQueue
from bernstein.core.security.audit import AuditLog

_BOB = ApprovalPrincipal(identifier="bob@example.test", auth_method="scoped-token")


class _PanelApp(App[None]):
    """Mounts the panel and keeps what the operator is told."""

    def __init__(self, approvals: ApprovalQueue) -> None:
        super().__init__()
        self.approvals = approvals
        self.told: list[str] = []
        self.recorded: list[ApprovalDecision] = []

    def compose(self) -> ComposeResult:
        # Rows stay in place unless a test refreshes them.
        yield ApprovalPanel(queue=self.approvals, refresh_seconds=3600)

    def notify(self, message: str, **_kwargs: Any) -> None:
        self.told.append(message)

    def on_approval_resolved(self, event: ApprovalResolved) -> None:
        self.recorded.append(event.decision)

    def press(self, action: str, pending: PendingApproval) -> None:
        self.query_one(f"#{action}-{pending.id}", Button).press()


@pytest.fixture
def approvals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ApprovalQueue:
    monkeypatch.setenv("BERNSTEIN_AUDIT_KEY_PATH", str(tmp_path / "audit.key"))
    return ApprovalQueue(tmp_path / ".sdd" / "runtime" / "approvals")


def _push(approvals: ApprovalQueue) -> PendingApproval:
    return approvals.push(PendingApproval(session_id="S-1", tool_name="Bash", tool_args={"command": "make deploy"}))


def _audited(approvals: ApprovalQueue) -> list[str]:
    events = AuditLog(audit_dir=approvals.audit_dir).query(event_type="human_approval_decision")
    return [event.details["decision"] for event in events]


@contextlib.contextmanager
def _held_lock(path: Path) -> Iterator[threading.Event]:
    """Hold the lock file at *path* for at most five seconds, and yield the event set on release."""
    fcntl = pytest.importorskip("fcntl")
    path.parent.mkdir(parents=True, exist_ok=True)
    released = threading.Event()
    once = threading.Lock()
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)

    def release() -> None:
        with once:
            if not released.is_set():
                released.set()
                os.close(fd)

    fcntl.flock(fd, fcntl.LOCK_EX)
    timer = threading.Timer(5.0, release)
    timer.daemon = True
    timer.start()
    try:
        yield released
    finally:
        timer.cancel()
        release()


async def _until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_held_audit_log_neither_freezes_the_dashboard_nor_allows_a_second_decision(
    approvals: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue_module, "SETTLE_LIMIT_SECONDS", 1.0)
    pending = _push(approvals)
    app = _PanelApp(approvals)
    async with app.run_test() as pilot:
        await pilot.pause()
        with _held_lock(approvals.audit_dir / ".chain.lock") as released:
            app.press("approve", pending)
            await asyncio.sleep(0.1)
            app.press("reject", pending)
            await _until(lambda: len(app.told) == 2)
            # A frozen dashboard gets here only after the lock is free.
            assert not released.is_set()
            assert "still being recorded" in app.told[0]
            assert "Not recorded yet" in app.told[1]

            # The wait is over, but the first decision is still on its way.
            app.press("reject", pending)
            await _until(lambda: len(app.told) == 3)
            assert "still being recorded" in app.told[2]
            assert not released.is_set()
            assert approvals.get_resolution(pending.id) is None
            assert app.recorded == []
        await _until(lambda: approvals.get_resolution(pending.id) is not None)

    resolution = approvals.get_resolution(pending.id)
    assert resolution is not None
    assert resolution.decision is ApprovalDecision.ALLOW
    assert _audited(approvals) == ["allow"]


@pytest.mark.asyncio
async def test_the_operator_is_told_that_somebody_else_decided_first(approvals: ApprovalQueue) -> None:
    pending = _push(approvals)
    app = _PanelApp(approvals)
    async with app.run_test() as pilot:
        await pilot.pause()
        ApprovalQueue(approvals.base_dir).resolve(pending.id, ApprovalDecision.REJECT, principal=_BOB)
        app.press("approve", pending)
        await _until(lambda: app.told)

    assert "Already decided by bob@example.test: reject" in app.told[0]
    assert app.recorded == []
    assert _audited(approvals) == ["reject"]


@pytest.mark.asyncio
async def test_the_operator_can_choose_again_when_nothing_was_recorded(
    approvals: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue_module, "LOCK_WAIT_SECONDS", 0.2)
    pending = _push(approvals)
    app = _PanelApp(approvals)
    async with app.run_test() as pilot:
        await pilot.pause()
        with _held_lock(approvals.base_dir / ".resolve.lock"):
            app.press("approve", pending)
            await _until(lambda: app.told)
        assert "Not recorded: another process keeps the approval queue locked" in app.told[0]
        assert _audited(approvals) == []

        app.press("reject", pending)
        await _until(lambda: app.recorded)

    assert app.told[1] == "Recorded: reject Bash."
    assert app.recorded == [ApprovalDecision.REJECT]
    assert _audited(approvals) == ["reject"]


@pytest.mark.asyncio
async def test_the_operator_is_told_the_outcome_after_the_row_is_gone(
    approvals: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel drops a row as soon as its decision is published."""
    pending = _push(approvals)
    app = _PanelApp(approvals)
    published, told = threading.Event(), threading.Event()
    resolve = approvals.resolve

    def publish_then_wait(*args: Any, **kwargs: Any) -> Any:
        resolution = resolve(*args, **kwargs)
        published.set()
        told.wait(timeout=20)
        return resolution

    monkeypatch.setattr(approvals, "resolve", publish_then_wait)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.press("approve", pending)
        await _until(published.is_set)
        app.query_one(ApprovalPanel).refresh_pending()
        await _until(lambda: not app.query(f"#approve-{pending.id}"))
        assert app.told == []
        told.set()
        await _until(lambda: app.told)

    assert app.told == ["Recorded: allow Bash."]
