"""``bernstein run --wait`` blocks for the run's outcome without silencing it.

A non-interactive ``bernstein run`` detaches once the first agent is up, so a
caller that wants the run's exit code had to pass ``--quiet`` -- which also
suppresses the progress output. The two intents were welded together, and CI
callers had to give up their log to get an exit code. ``--wait`` asks only for
the wait, and takes the ceiling with it: a fleet that allows a run more than
the default hour has to be able to say so, or the CLI returns while its own
agents are still working.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

QUIESCENT_UNHEALTHY = {"total": 1, "open": 0, "claimed": 0, "done": 0, "failed": 1}
FULL_UNHEALTHY = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 0, "failed": 1}
HEALTH = {"agent_count": 0, "components": {"spawner": {"status": "down"}}}

_DEFAULT_S = 3600.0


def _server(path: str) -> Any:
    if path == "/status":
        return QUIESCENT_UNHEALTHY
    if path == "/health":
        return HEALTH
    if path == "/tasks/counts":
        return FULL_UNHEALTHY
    return None


def _finalize(*, quiet: bool, wait: float | None, supports_textual: bool, is_tty: bool) -> dict[str, Any]:
    """Drive one branch. Returns which collaborators the branch reached."""
    import bernstein.cli.run_bootstrap as rb
    from bernstein.cli.run_preflight import _finalize_run_output

    caps = MagicMock(supports_textual=supports_textual, is_tty=is_tty)
    dashboard_app = MagicMock()
    dashboard_app.return_value = MagicMock(_restart_on_exit=False)
    seen: dict[str, Any] = {"exit_code": 0}

    with (
        patch.object(rb, "server_get", side_effect=_server),
        patch("bernstein.cli.terminal_caps.detect_capabilities", return_value=caps),
        patch("bernstein.cli.run_preflight._show_run_summary"),
        patch("bernstein.cli.run_preflight._try_fallback_display"),
        patch("bernstein.cli.run_preflight._drain_completed_backlog_files"),
        patch("bernstein.cli.run_preflight._raise_if_no_plan_after_spawn") as no_plan,
        patch("bernstein.cli.dashboard.BernsteinApp", dashboard_app),
        patch.object(rb, "_wait_for_run_completion", return_value=QUIESCENT_UNHEALTHY) as waited,
        patch.object(rb, "_await_first_spawn_outcome", return_value=("spawned", None)) as detached,
        patch.object(rb, "_poll_no_plan_after_spawn", return_value=None),
    ):
        try:
            _finalize_run_output(quiet=quiet, wait=wait)
        except SystemExit as exc:
            seen["exit_code"] = int(exc.code or 0)
        seen["waited"] = waited.called
        seen["timeout_s"] = waited.call_args.kwargs.get("timeout_s") if waited.called else None
        seen["detached"] = detached.called
        seen["dashboard"] = dashboard_app.called
        seen["narrate_wait"] = no_plan.call_args.kwargs.get("narrate_wait") if no_plan.called else None
    return seen


def test_wait_is_a_registered_run_option() -> None:
    """The flag exists on ``bernstein run``, not only in the dispatcher."""
    import inspect

    from bernstein.cli.run_bootstrap import _run_impl, run

    option = {p.name: p for p in run.params}["wait"]
    assert "--wait" in option.opts
    assert "wait" in inspect.signature(run.callback).parameters
    assert "wait" in inspect.signature(_run_impl).parameters
    # Optional-value, not a bare flag: bare ``--wait`` still has to work, so a
    # revert to ``is_flag=True`` must fail here rather than in the fleet.
    assert option._flag_needs_value is True
    assert option.default is None


@pytest.mark.parametrize(
    ("supports_textual", "is_tty"),
    [(True, True), (False, True), (False, False)],
)
def test_wait_blocks_for_the_outcome_on_every_terminal(supports_textual: bool, is_tty: bool) -> None:
    """``--wait`` means the run's outcome, so no branch may detach or open a TUI."""
    seen = _finalize(quiet=False, wait=_DEFAULT_S, supports_textual=supports_textual, is_tty=is_tty)

    assert seen["waited"] is True
    assert seen["detached"] is False
    assert seen["dashboard"] is False
    # Non-zero is the point; the exact mapping is pinned by
    # test_run_outcome_reaches_every_branch and not restated here.
    assert seen["exit_code"] != 0


def test_wait_keeps_the_progress_output_that_quiet_suppresses() -> None:
    """The whole point of the flag: wait without going quiet."""
    assert _finalize(quiet=False, wait=_DEFAULT_S, supports_textual=False, is_tty=False)["narrate_wait"] is True
    assert _finalize(quiet=True, wait=None, supports_textual=False, is_tty=False)["narrate_wait"] is False


def test_quiet_still_waits_exactly_as_before() -> None:
    """``--quiet`` keeps implying the wait; the flag is additive."""
    seen = _finalize(quiet=True, wait=None, supports_textual=False, is_tty=False)

    assert seen["waited"] is True
    assert seen["detached"] is False


def test_without_either_flag_a_non_interactive_run_still_detaches() -> None:
    """Default behaviour is unchanged -- this is what makes the flag necessary."""
    seen = _finalize(quiet=False, wait=None, supports_textual=False, is_tty=False)

    assert seen["waited"] is False
    assert seen["detached"] is True


def test_bare_wait_uses_the_default_ceiling() -> None:
    """``--wait`` with no value keeps the hour the wait always had."""
    from bernstein.cli.run_bootstrap import _RUN_WAIT_DEFAULT_S, run

    ctx = run.make_context("run", ["--wait"])
    assert ctx.params["wait"] == _RUN_WAIT_DEFAULT_S == _DEFAULT_S


def test_wait_ceiling_reaches_the_waiter() -> None:
    """A named ceiling is honoured, not merely accepted.

    The fleet allows a run 7200s; a ``--wait`` pinned to an hour would return
    while its agents were still working, and the caller would bundle
    half-finished work.
    """
    from bernstein.cli.run_bootstrap import run

    assert run.make_context("run", ["--wait", "7200"]).params["wait"] == 7200.0
    assert _finalize(quiet=False, wait=7200.0, supports_textual=False, is_tty=False)["timeout_s"] == 7200.0
    assert _finalize(quiet=False, wait=None, supports_textual=False, is_tty=False)["timeout_s"] is None
    assert _finalize(quiet=True, wait=None, supports_textual=False, is_tty=False)["timeout_s"] == _DEFAULT_S


def test_wait_rejects_a_value_that_is_not_a_number() -> None:
    """``--wait soon`` must fail loudly, not silently fall back to the default."""
    import click

    from bernstein.cli.run_bootstrap import run

    with pytest.raises(click.BadParameter):
        run.make_context("run", ["--wait", "soon"])


def test_wait_does_not_return_while_an_agent_is_alive(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--wait`` never declares completion while an agent is still active."""
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb

    monkeypatch.chdir(tmp_path)
    status = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    full = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    polls = {"n": 0}

    def _get(path: str) -> Any:
        if path == "/status":
            polls["n"] += 1
            return status
        if path == "/tasks/counts":
            return full
        if path == "/health":
            agent_count = 1 if polls["n"] < 3 else 0
            return {"agent_count": agent_count, "components": {"spawner": {"status": "ok"}}}
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown") as shutdown_sig,
    ):
        result = rb._wait_for_run_completion(poll_interval_s=1.0, timeout_s=10.0)

    assert result is not None
    assert polls["n"] == 3
    shutdown_sig.assert_called_once()


def test_wait_does_not_return_before_run_completed_is_journaled(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Quiescent ``/status`` must wait for ``run_completed`` in the active journal."""
    import os
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    journal = EventJournal("run-wait-journal", sdd_dir)
    journal.record("run_started", run_id="run-wait-journal")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-wait-journal",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=os.getpid(),
    )

    status = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    full = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    polls = {"n": 0}

    def _get(path: str) -> Any:
        if path == "/status":
            polls["n"] += 1
            if polls["n"] == 3:
                journal.record("run_completed", run_id="run-wait-journal", outcome="completed")
                return None  # Server may already have stopped once finalization completes.
            return status
        if path == "/tasks/counts":
            return full
        if path == "/health":
            return {"agent_count": 0, "components": {"spawner": {"status": "down"}}}
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown") as shutdown_sig,
    ):
        result = rb._wait_for_run_completion(poll_interval_s=1.0, timeout_s=10.0)

    assert result is not None
    assert polls["n"] == 3
    shutdown_sig.assert_called_once()


def test_wait_waits_for_finalizing_sentinel_before_returning(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """When ``.finalizing`` exists, wait waits for ``.finalized`` even after ``run_completed``."""
    import os
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    runtime_dir = sdd_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    journal = EventJournal("run-wait-finalizing", sdd_dir)
    journal.record("run_started", run_id="run-wait-finalizing")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-wait-finalizing",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=os.getpid(),
    )
    journal.record("run_completed", run_id="run-wait-finalizing", outcome="completed")
    (runtime_dir / ".finalizing").touch()

    status = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    full = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    polls = {"n": 0}

    def _get(path: str) -> Any:
        if path == "/status":
            polls["n"] += 1
            if polls["n"] == 2:
                (runtime_dir / ".finalized").write_text('{"ts": 1}', encoding="utf-8")
            return status
        if path == "/tasks/counts":
            return full
        if path == "/health":
            return {"agent_count": 0, "components": {"spawner": {"status": "down"}}}
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown"),
    ):
        result = rb._wait_for_run_completion(poll_interval_s=1.0, timeout_s=10.0)

    assert result is not None
    assert polls["n"] == 2


def test_wait_does_not_post_shutdown_before_journal_finalizes_unmocked(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2 regression: unmocked _signal_orchestrator_shutdown must not POST /shutdown until finalization completes."""
    import http.server
    import json
    import os
    import threading
    import time
    from types import SimpleNamespace

    import bernstein.cli.helpers as cli_helpers
    import bernstein.cli.run_bootstrap as rb
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    runtime_dir = sdd_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    journal = EventJournal("run-b2-unmocked", sdd_dir)
    journal.record("run_started", run_id="run-b2-unmocked")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-b2-unmocked",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=os.getpid(),
    )

    state: dict[str, Any] = {
        "status_polls": 0,
        "shutdown_posts": 0,
        "server_killed": False,
        "finalized_before_shutdown": False,
    }
    status_ok = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    counts_ok = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    health_ok = {"agent_count": 0, "components": {"spawner": {"status": "ok"}}}

    class _TaskServerHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if state["server_killed"]:
                self._send_json(503, {"detail": "shutting down"})
                return
            if self.path == "/status":
                state["status_polls"] += 1
                if state["status_polls"] == 2 and not state["server_killed"]:
                    # Orchestrator finishes its 2s settle window while server is still up:
                    (runtime_dir / ".finalizing").write_text(
                        json.dumps({"run_id": "run-b2-unmocked", "ts": 1.0}), encoding="utf-8"
                    )
                    journal.record("run_completed", run_id="run-b2-unmocked", outcome="completed")
                elif state["status_polls"] == 3 and not state["server_killed"]:
                    (runtime_dir / ".finalized").write_text(
                        json.dumps({"run_id": "run-b2-unmocked", "ts": 2.0}), encoding="utf-8"
                    )
                self._send_json(200, status_ok)
            elif self.path == "/tasks/counts":
                self._send_json(200, counts_ok)
            elif self.path == "/health":
                self._send_json(200, health_ok)
            else:
                self._send_json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length:
                self.rfile.read(length)
            if self.path == "/shutdown":
                state["shutdown_posts"] += 1
                state["finalized_before_shutdown"] = (runtime_dir / ".finalized").exists()
                state["server_killed"] = True
                self._send_json(200, {"status": "shutting_down"})
            else:
                self._send_json(404, {"detail": "not found"})

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TaskServerHandler)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    try:
        monkeypatch.setattr(rb, "SERVER_URL", base_url)
        monkeypatch.setattr(cli_helpers, "resolve_server_url", lambda: base_url)
        with patch.object(rb, "time", clock):
            result = rb._wait_for_run_completion(poll_interval_s=1.0, timeout_s=10.0)
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert result is not None
    assert state["status_polls"] == 3
    assert state["shutdown_posts"] == 1
    assert state["finalized_before_shutdown"] is True


def test_wait_failed_run_with_dead_unfinalized_orchestrator_short_circuits_and_exits_nonzero(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B1 regression: dead orchestrator with unfinalized journal must not sleep 3600s or exit 0 on failed tasks."""
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.cli.run_preflight import _finalize_run_output
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    journal = EventJournal("run-failed-crash", sdd_dir)
    journal.record("run_started", run_id="run-failed-crash")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-failed-crash",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=999_999_991,
    )

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )
    monkeypatch.setattr(rb, "_platform_process_alive", lambda _pid: False, raising=False)

    exit_code = 0
    with (
        patch.object(rb, "server_get", side_effect=_server),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown"),
        patch("bernstein.core.platform_compat.process_alive", return_value=False),
        patch("bernstein.cli.run_preflight._show_run_summary"),
        patch("bernstein.cli.run_preflight._raise_if_no_plan_after_spawn"),
    ):
        try:
            _finalize_run_output(quiet=False, wait=3600.0)
        except SystemExit as exc:
            exit_code = int(exc.code or 0)

    assert elapsed["s"] < 60.0, f"expected dead-PID short-circuit after retry confirm window, slept {elapsed['s']}s"
    assert exit_code != 0


def test_wait_unfinalized_journal_times_out_within_grace_window_and_exits_nonzero(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B1 + Nit 2: stuck .finalizing bounds wait to finalization grace window, logs once, and exits non-zero."""
    import logging
    import os
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.cli.run_preflight import _finalize_run_output
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    runtime_dir = sdd_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    journal = EventJournal("run-stuck-finalizing", sdd_dir)
    journal.record("run_started", run_id="run-stuck-finalizing")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-stuck-finalizing",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=os.getpid(),
    )
    journal.record("run_completed", run_id="run-stuck-finalizing", outcome="completed")
    (runtime_dir / ".finalizing").write_text('{"run_id": "run-stuck-finalizing"}', encoding="utf-8")

    status_done = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    counts_done = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    health_alive = {"agent_count": 0, "components": {"spawner": {"status": "ok"}}}

    def _get(path: str) -> Any:
        if path == "/status":
            return dict(status_done)
        if path == "/tasks/counts":
            return dict(counts_done)
        if path == "/health":
            return dict(health_alive)
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    exit_code = 0
    caplog.set_level(logging.INFO, logger="bernstein.cli.run_bootstrap")
    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown") as shutdown_sig,
        patch("bernstein.cli.run_preflight._show_run_summary"),
        patch("bernstein.cli.run_preflight._raise_if_no_plan_after_spawn"),
    ):
        try:
            _finalize_run_output(quiet=False, wait=3600.0)
        except SystemExit as exc:
            exit_code = int(exc.code or 0)

    assert elapsed["s"] <= 60.0, f"expected bounded finalization grace window, slept {elapsed['s']}s"
    assert exit_code != 0
    shutdown_sig.assert_called_once()
    waiting_logs = [rec for rec in caplog.records if "run_completion_waiting_for_journal" in rec.getMessage()]
    assert len(waiting_logs) == 1


def test_wait_ignores_stale_finalized_and_stale_owner_from_previous_run(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1 + S2: stale .finalized and stale spawner-run-owner.json from run-1 do not short-circuit run-2."""
    import json
    import os
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.core.orchestration.run_closure_owner import owner_path, write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    runtime_dir = sdd_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)

    # Previous run-1 completed before this CLI started and left stale artifacts behind.
    j1 = EventJournal("run-1", sdd_dir)
    j1.record("run_started", run_id="run-1")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-1",
        journal_head=j1.fingerprint(),
        journal_event_count=j1.event_count(),
        pid=999_999_992,
    )
    j1.record("run_completed", run_id="run-1", outcome="completed")
    stale_finalized = runtime_dir / ".finalized"
    stale_finalized.write_text(json.dumps({"ts": 100.0}), encoding="utf-8")
    stale_epoch = rb._CLI_RUN_EPOCH - 120.0
    os.utime(owner_path(sdd_dir), (stale_epoch, stale_epoch))
    os.utime(stale_finalized, (stale_epoch, stale_epoch))

    # Run-2's orchestrator PID is recorded in spawner.pid.
    (runtime_dir / "spawner.pid").write_text(str(os.getpid()), encoding="utf-8")
    j2 = EventJournal("run-2", sdd_dir)
    j2.record("run_started", run_id="run-2")

    status_done = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    counts_done = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    polls = {"n": 0}

    def _get(path: str) -> Any:
        if path == "/status":
            polls["n"] += 1
            if polls["n"] == 2:
                # Run-2 writes its owner record, starts finalizing, and writes run_completed,
                # while stale .finalized from run-1 is still on disk.
                write_spawner_run_owner(
                    sdd_dir=sdd_dir,
                    run_id="run-2",
                    journal_head=j2.fingerprint(),
                    journal_event_count=j2.event_count(),
                    pid=os.getpid(),
                )
                (runtime_dir / ".finalizing").write_text(
                    json.dumps({"run_id": "run-2", "ts": time.time()}), encoding="utf-8"
                )
                j2.record("run_completed", run_id="run-2", outcome="completed")
            elif polls["n"] == 3:
                stale_finalized.write_text(json.dumps({"run_id": "run-2", "ts": time.time()}), encoding="utf-8")
            return dict(status_done)
        if path == "/tasks/counts":
            return dict(counts_done)
        if path == "/health":
            return {"agent_count": 0, "components": {"spawner": {"status": "ok"}}}
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown"),
        patch("bernstein.core.platform_compat.process_alive", side_effect=lambda pid: pid == os.getpid()),
    ):
        result = rb._wait_for_run_completion(poll_interval_s=1.0, timeout_s=20.0)

    assert result is not None
    assert polls["n"] == 3


def test_wait_handles_journal_load_oserror_without_crashing(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """S3 regression: OSError / IsADirectoryError reading journal.jsonl returns False rather than crashing wait."""
    import os
    import shutil
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    journal = EventJournal("run-io-err", sdd_dir)
    journal.record("run_started", run_id="run-io-err")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-io-err",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=os.getpid(),
    )
    # Replace journal.jsonl with a directory so load_events raises IsADirectoryError on poll 1.
    journal.path.unlink()
    journal.path.mkdir()

    status_done = {"total": 1, "open": 0, "claimed": 0, "done": 1, "failed": 0}
    counts_done = {"total": 1, "open": 0, "claimed": 0, "in_progress": 0, "orphaned": 0, "done": 1, "failed": 0}
    polls = {"n": 0}

    def _get(path: str) -> Any:
        if path == "/status":
            polls["n"] += 1
            if polls["n"] == 2:
                shutil.rmtree(journal.path)
                repaired = EventJournal("run-io-err", sdd_dir)
                repaired.record("run_started", run_id="run-io-err")
                repaired.record("run_completed", run_id="run-io-err", outcome="completed")
            return dict(status_done)
        if path == "/tasks/counts":
            return dict(counts_done)
        if path == "/health":
            return {"agent_count": 0, "components": {"spawner": {"status": "ok"}}}
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown"),
    ):
        result = rb._wait_for_run_completion(poll_interval_s=1.0, timeout_s=10.0)

    assert result is not None
    assert polls["n"] == 2


def test_wait_cancelled_run_with_dead_unfinalized_orchestrator_exits_nonzero(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nit 1: cancelled tasks with an unfinalized dead orchestrator short-circuit and exit non-zero."""
    import time
    from types import SimpleNamespace

    import bernstein.cli.run_bootstrap as rb
    from bernstein.cli.run_preflight import _finalize_run_output
    from bernstein.core.orchestration.run_closure_owner import write_spawner_run_owner
    from bernstein.core.replay.journal import EventJournal

    monkeypatch.chdir(tmp_path)
    sdd_dir = tmp_path / ".sdd"
    journal = EventJournal("run-cancelled-kill", sdd_dir)
    journal.record("run_started", run_id="run-cancelled-kill")
    write_spawner_run_owner(
        sdd_dir=sdd_dir,
        run_id="run-cancelled-kill",
        journal_head=journal.fingerprint(),
        journal_event_count=journal.event_count(),
        pid=999_999_993,
    )

    status_cancelled = {"total": 1, "open": 0, "claimed": 0, "done": 0, "failed": 0, "cancelled": 1}
    counts_cancelled = {
        "total": 1,
        "open": 0,
        "claimed": 0,
        "in_progress": 0,
        "orphaned": 0,
        "done": 0,
        "failed": 0,
        "cancelled": 1,
    }

    def _get(path: str) -> Any:
        if path == "/status":
            return dict(status_cancelled)
        if path == "/tasks/counts":
            return dict(counts_cancelled)
        if path == "/health":
            return dict(HEALTH)
        return None

    elapsed = {"s": 0.0}
    base_wall, base_mono = time.time(), time.monotonic()
    clock = SimpleNamespace(
        time=lambda: base_wall + elapsed["s"],
        monotonic=lambda: base_mono + elapsed["s"],
        sleep=lambda s: elapsed.__setitem__("s", elapsed["s"] + s),
    )

    exit_code = 0
    with (
        patch.object(rb, "server_get", side_effect=_get),
        patch.object(rb, "time", clock),
        patch.object(rb, "_signal_orchestrator_shutdown"),
        patch("bernstein.core.platform_compat.process_alive", return_value=False),
        patch("bernstein.cli.run_preflight._show_run_summary"),
        patch("bernstein.cli.run_preflight._raise_if_no_plan_after_spawn"),
    ):
        try:
            _finalize_run_output(quiet=False, wait=3600.0)
        except SystemExit as exc:
            exit_code = int(exc.code or 0)

    assert elapsed["s"] == 0.0
    assert exit_code != 0


def test_orchestrator_marks_finalizing_before_recording_run_completed() -> None:
    """S1 regression: orchestrator writes .finalizing BEFORE appending run_completed to journal."""
    import ast
    from pathlib import Path

    import bernstein.core.orchestration.orchestrator as orch_mod

    source = Path(orch_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    run_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "run"
        and any(isinstance(child, ast.Constant) and child.value == "run_completed" for child in ast.walk(node))
    )
    mark_started_line = next(
        node.lineno
        for node in ast.walk(run_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_mark_finalization_started"
    )
    run_completed_line = next(
        node.lineno
        for node in ast.walk(run_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "record"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "run_completed"
    )
    assert mark_started_line < run_completed_line, (
        f"_mark_finalization_started (line {mark_started_line}) must precede "
        f"record('run_completed') (line {run_completed_line})"
    )
