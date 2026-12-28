"""The live demo's supervisor must outlive the task server's own limits.

``docker/demo-ui/demo_supervisor.py`` keeps a board fed for hours. The task
server refuses ``POST /tasks`` with 429 once a tenant holds ``quota.max_tasks``
tasks in any state (100 by default). The public demo reached that after about
35 minutes: the queue drained, ``bernstein run`` ended, and the container was
down until the 90 s health timeout restarted it.
"""

from __future__ import annotations

import importlib.util
import urllib.error
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from bernstein.core.security.tenant_isolation import TenantIsolationManager
from bernstein.core.security.tenanting import DEFAULT_TENANT_ID

_SUPERVISOR = Path(__file__).resolve().parents[2] / "docker" / "demo-ui" / "demo_supervisor.py"


class _FakeRun:
    """Stands in for the ``bernstein run`` child process."""

    def __init__(self, *poll_results: int | None) -> None:
        self._poll_results = list(poll_results)
        self.returncode: int | None = None

    def poll(self) -> int | None:
        result = self._poll_results.pop(0) if len(self._poll_results) > 1 else self._poll_results[0]
        self.returncode = result
        return result

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        return None


def _load(monkeypatch: pytest.MonkeyPatch, workdir: Path) -> ModuleType:
    monkeypatch.setenv("DEMO_WORKDIR", str(workdir))
    spec = importlib.util.spec_from_file_location("demo_supervisor_limits_under_test", _SUPERVISOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _isolate_main(monkeypatch: pytest.MonkeyPatch, module: ModuleType, run: _FakeRun) -> None:
    """Let ``main()`` run its loop without a project, a server or signal handlers."""
    for name in ("build_project", "seed_task_quota", "seed_approvals", "seed_costs", "seed_mission", "stop_run"):
        monkeypatch.setattr(module, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "start_run", lambda: run)
    monkeypatch.setattr(module, "healthy", lambda: True)
    monkeypatch.setattr(module, "TICK_S", 0.0)
    monkeypatch.setattr(module.signal, "signal", lambda *_args, **_kwargs: None)


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://127.0.0.1/tasks", code, "refused", Message(), None)


def test_task_quota_sits_above_the_reset_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load(monkeypatch, tmp_path / "demo")
    module.seed_task_quota()

    # Read it back through the server's own loader: the tenant id, the file
    # location and the schema all have to match for the quota to apply.
    manager = TenantIsolationManager(tmp_path / "demo" / ".sdd")
    manager.load_state()
    cap = module.MAX_TASKS + module.QUOTA_HEADROOM
    assert module.DEFAULT_TENANT == DEFAULT_TENANT_ID
    assert manager.check_quota(DEFAULT_TENANT_ID, module.MAX_TASKS + 1)[0]
    assert manager.check_quota(DEFAULT_TENANT_ID, cap - 1)[0]
    assert not manager.check_quota(DEFAULT_TENANT_ID, cap)[0]


@pytest.mark.parametrize("reset_after_s", [21_600, 43_200])
def test_run_wait_covers_the_configured_reset_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reset_after_s: int
) -> None:
    monkeypatch.setenv("DEMO_RESET_AFTER_S", str(reset_after_s))
    module = _load(monkeypatch, tmp_path / "demo")
    child = _FakeRun(None)
    commands: list[list[str]] = []

    def popen(cmd: list[str], **_kwargs: object) -> _FakeRun:
        commands.append(cmd)
        return child

    monkeypatch.setattr(module, "fleet_config", lambda: tmp_path / "fleet.yaml")
    monkeypatch.setattr(module, "healthy", lambda: True)
    monkeypatch.setattr(module.subprocess, "Popen", popen)

    assert module.start_run() is child
    (cmd,) = commands
    assert "--quiet" in cmd
    assert "--wait" in cmd, "quiet mode otherwise stops waiting after one hour"
    assert int(cmd[cmd.index("--wait") + 1]) > reset_after_s + 120


def test_supervisor_restarts_the_container_when_the_run_process_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load(monkeypatch, tmp_path / "demo")
    _isolate_main(monkeypatch, module, _FakeRun(0))

    def feed_must_not_run(_index: int) -> Any:
        raise AssertionError("the board is gone; feeding it makes no sense")

    monkeypatch.setattr(module, "feed", feed_must_not_run)

    # Non-zero, so the restart is not mistaken for a planned reset.
    assert module.main() == 1


def test_supervisor_resets_the_board_when_the_server_keeps_refusing_tasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load(monkeypatch, tmp_path / "demo")
    _isolate_main(monkeypatch, module, _FakeRun(None))
    calls: list[int] = []

    def refuse(index: int) -> Any:
        calls.append(index)
        if len(calls) > module.QUOTA_RESET_AFTER + 2:  # fail fast instead of looping forever
            raise AssertionError("kept feeding a board whose quota is exhausted")
        raise _http_error(429)

    monkeypatch.setattr(module, "feed", refuse)

    assert module.main() == 0  # a planned reset: the restart policy brings up a fresh board
    assert len(calls) == module.QUOTA_RESET_AFTER


@pytest.mark.parametrize("interruption", [_http_error(500), OSError("connection lost"), None])
def test_only_consecutive_quota_refusals_reset_the_board(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interruption: OSError | None
) -> None:
    module = _load(monkeypatch, tmp_path / "demo")
    _isolate_main(monkeypatch, module, _FakeRun(None, None, None, None, None, 1))
    responses = iter([_http_error(429), interruption, _http_error(429), interruption, _http_error(429)])

    def feed(index: int) -> tuple[int, int]:
        error = next(responses)
        if error is not None:
            raise error
        return index, 0

    monkeypatch.setattr(module, "feed", feed)

    # The child exits on the sixth tick. Three scattered 429s must not reset it first.
    assert module.main() == 1


def test_other_feed_errors_do_not_reset_the_board(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = _load(monkeypatch, tmp_path / "demo")
    # Alive for four ticks, then gone: a reset would end the loop with 0 first.
    _isolate_main(monkeypatch, module, _FakeRun(None, None, None, None, 1))
    attempts: list[int] = []

    def flaky(index: int) -> Any:
        attempts.append(index)
        raise _http_error(500)

    monkeypatch.setattr(module, "feed", flaky)

    assert module.main() == 1
    assert len(attempts) == 4
