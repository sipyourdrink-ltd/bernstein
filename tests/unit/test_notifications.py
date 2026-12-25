"""Tests for notification delivery backends."""

from __future__ import annotations

import logging
import socket
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

from bernstein.core.models import SmtpConfig

from bernstein.core.notifications import (
    NotificationManager,
    NotificationPayload,
    NotificationTarget,
    format_pagerduty,
)


def test_email_notification_sent() -> None:
    smtp_config = SmtpConfig(
        host="smtp.example.com",
        port=587,
        username="user",
        password="pass",
        from_address="bernstein@example.com",
        to_addresses=["admin@example.com"],
    )

    target = NotificationTarget(type="email", url="", events=["task.completed"])
    manager = NotificationManager(targets=[target], smtp_config=smtp_config)

    payload = NotificationPayload(
        event="task.completed",
        title="Task Done",
        body="The task is finished.",
        metadata={"cost": "$0.05"},
    )

    with patch("smtplib.SMTP") as mock_smtp:
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server

        manager.notify("task.completed", payload)

    mock_smtp.assert_called_with("smtp.example.com", 587, timeout=10.0)
    mock_server.starttls.assert_called_once()
    mock_server.login.assert_called_with("user", "pass")
    mock_server.send_message.assert_called_once()

    msg = mock_server.send_message.call_args[0][0]
    assert msg["Subject"] == "Task Done"
    assert "The task is finished." in msg.get_payload()[0].get_payload()


def test_desktop_notification_uses_terminal_notifier_on_macos() -> None:
    payload = NotificationPayload(event="task.completed", title="Task Done", body="The task is finished.")
    target = NotificationTarget(type="desktop", url="", events=["task.completed"])
    manager = NotificationManager(targets=[target])

    with (
        patch("bernstein.core.communication.notifications.platform", "darwin"),
        patch("bernstein.core.communication.notifications.which", return_value="/usr/local/bin/terminal-notifier"),
        patch("bernstein.core.communication.notifications.subprocess.run") as mock_run,
    ):
        manager.notify("task.completed", payload)

    mock_run.assert_called_once_with(
        [
            "/usr/local/bin/terminal-notifier",
            "-title",
            "Task Done",
            "-message",
            "The task is finished.",
            "-group",
            "bernstein",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10.0,
    )


def test_desktop_notification_uses_notify_send_on_linux() -> None:
    payload = NotificationPayload(event="task.failed", title="Task Failed", body="The task failed.")
    target = NotificationTarget(type="desktop", url="", events=["task.failed"])
    manager = NotificationManager(targets=[target])

    with (
        patch("bernstein.core.communication.notifications.platform", "linux"),
        patch("bernstein.core.communication.notifications.which", return_value="/usr/bin/notify-send"),
        patch("bernstein.core.communication.notifications.subprocess.run") as mock_run,
    ):
        manager.notify("task.failed", payload)

    mock_run.assert_called_once_with(
        ["/usr/bin/notify-send", "Task Failed", "The task failed."],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10.0,
    )


def test_desktop_notification_noops_when_notifier_missing() -> None:
    payload = NotificationPayload(event="task.completed", title="Task Done", body="The task is finished.")
    target = NotificationTarget(type="desktop", url="", events=["task.completed"])
    manager = NotificationManager(targets=[target])

    with (
        patch("bernstein.core.communication.notifications.which", return_value=None),
        patch("bernstein.core.communication.notifications.subprocess.run") as mock_run,
    ):
        manager.notify("task.completed", payload)

    mock_run.assert_not_called()


# --- PagerDuty tests ---


def test_format_pagerduty_payload() -> None:
    payload = NotificationPayload(
        event="incident.critical",
        title="Budget cap reached",
        body="Spending cap of $10.00 reached.",
        metadata={"budget_usd": "10.00", "spent_usd": "10.05"},
    )
    body = format_pagerduty(payload, routing_key="test-key-123")

    assert body["routing_key"] == "test-key-123"
    assert body["event_action"] == "trigger"
    assert body["dedup_key"] == "bernstein:incident.critical"
    assert body["payload"]["source"] == "bernstein"
    assert body["payload"]["severity"] == "critical"
    assert body["payload"]["component"] == "orchestrator"
    assert "Budget cap reached" in body["payload"]["summary"]


def test_format_pagerduty_severity_mapping() -> None:
    """Ensure different events get different PagerDuty severity levels."""
    for event, expected_sev in [
        ("task.completed", "info"),
        ("task.failed", "warning"),
        ("budget.warning", "warning"),
        ("budget.exhausted", "critical"),
        ("incident.critical", "critical"),
    ]:
        payload = NotificationPayload(event=event, title="Test", body="Test body")
        body = format_pagerduty(payload, routing_key="key")
        assert body["payload"]["severity"] == expected_sev, event


def test_pagerduty_notification_sent() -> None:
    target = NotificationTarget(
        type="pagerduty",
        url="https://events.pagerduty.com/v2/enqueue",
        routing_key="test-routing-key",
        events=["incident.critical"],
    )
    manager = NotificationManager(targets=[target])
    payload = NotificationPayload(
        event="incident.critical",
        title="Critical failure",
        body="75% of tasks failing",
    )

    with patch("httpx.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 202
        mock_post.return_value = mock_resp
        manager.notify("incident.critical", payload)

    mock_post.assert_called_once_with(
        "https://events.pagerduty.com/v2/enqueue",
        json={
            "routing_key": "test-routing-key",
            "event_action": "trigger",
            "dedup_key": "bernstein:incident.critical",
            "payload": {
                "summary": "Critical failure: 75% of tasks failing",
                "source": "bernstein",
                "severity": "critical",
                "component": "orchestrator",
                "custom_details": {},
            },
        },
        timeout=10.0,
    )


def test_pagerduty_notification_skipped_without_routing_key() -> None:
    target = NotificationTarget(
        type="pagerduty",
        url="https://events.pagerduty.com/v2/enqueue",
        routing_key=None,
        events=["incident.critical"],
    )
    manager = NotificationManager(targets=[target])
    payload = NotificationPayload(event="incident.critical", title="Test", body="Test body")

    with patch("httpx.post") as mock_post:
        manager.notify("incident.critical", payload)

    mock_post.assert_not_called()


def test_email_notification_times_out_on_silent_smtp_server(monkeypatch, caplog) -> None:
    """A silent SMTP socket must time out promptly and name the skipped target."""
    from bernstein.core.communication import notifications as notif_mod

    monkeypatch.setattr(notif_mod, "NOTIFICATION_TIMEOUT_SECONDS", 0.2)
    stop_event = threading.Event()
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.bind(("127.0.0.1", 0))
    port = server_sock.getsockname()[1]
    server_sock.listen(1)
    server_sock.settimeout(0.5)

    def _accept_and_stay_silent() -> None:
        conn = None
        try:
            conn, _ = server_sock.accept()
            stop_event.wait(timeout=5.0)
        except TimeoutError:
            pass
        finally:
            if conn is not None:
                conn.close()
            server_sock.close()

    thread = threading.Thread(target=_accept_and_stay_silent, daemon=True)
    thread.start()
    try:
        smtp_cfg = SmtpConfig(
            host="127.0.0.1",
            port=port,
            username="",
            password="",
            from_address="noreply@example.com",
            to_addresses=["ops@example.com"],
        )
        target = NotificationTarget(type="email", url="", events=["run.completed"])
        manager = NotificationManager(targets=[target], smtp_config=smtp_cfg)
        payload = NotificationPayload(event="run.completed", title="Done", body="Finished")

        start = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="bernstein.core.communication.notifications"):
            manager.notify("run.completed", payload)
        elapsed = time.monotonic() - start
    finally:
        stop_event.set()
        thread.join(timeout=2.0)

    assert elapsed < 3.0
    assert "timed out" in caplog.text.lower()
    assert f"127.0.0.1:{port}" in caplog.text
    assert "email" in caplog.text


def test_desktop_notification_passes_timeout_and_logs_skip(monkeypatch, caplog) -> None:
    """Desktop notification subprocess calls enforce a timeout and log skipped targets."""
    from bernstein.core.communication import notifications as notif_mod

    monkeypatch.setattr(notif_mod, "NOTIFICATION_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(notif_mod, "which", lambda _name: "/usr/bin/notify-send")
    target = NotificationTarget(type="desktop", url="desktop://local", events=["run.completed"])
    manager = NotificationManager(targets=[target])
    payload = NotificationPayload(event="run.completed", title="Done", body="Finished")

    with (
        patch(
            "bernstein.core.communication.notifications.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["notify-send"], timeout=0.2),
        ) as mock_run,
        caplog.at_level(logging.WARNING, logger="bernstein.core.communication.notifications"),
    ):
        manager.notify("run.completed", payload)

    assert mock_run.call_args.kwargs["timeout"] == 0.2
    assert "timed out" in caplog.text.lower()
    assert "desktop" in caplog.text
