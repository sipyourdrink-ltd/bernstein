"""Offline CLI outcomes at the worker boundary, without invoking a provider.

The session belongs to Bernstein. Codex exec does not accept a caller-chosen
thread ID. Its command events are independent of the app-server protocol.
"""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import ExitStack
from threading import Event
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import AbortReason, ModelConfig

from bernstein.adapters.claude import ClaudeCodeAdapter
from bernstein.adapters.claude_exit_codes import interpret_result_subtype
from bernstein.adapters.claude_stream_parser import ClaudeStreamParser
from bernstein.adapters.codex import CodexAdapter
from bernstein.adapters.opencode import OpenCodeAdapter
from bernstein.core.protocols.stream_signals import SignalKind, StreamSignal

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import TextIO

    from bernstein.adapters.base import CLIAdapter, SpawnResult

_CLIENTS = {
    "claude": (ClaudeCodeAdapter, "sonnet"),
    "codex": (CodexAdapter, "gpt-5.5"),
    "opencode": (OpenCodeAdapter, "openai/gpt-5.4-mini"),
}


def _start(adapter: CLIAdapter, work: Path, session: str, client: str) -> SpawnResult:
    return adapter.spawn(
        prompt="Inspect the local example",
        workdir=work,
        model_config=ModelConfig(model=_CLIENTS[client][1], effort="medium"),
        session_id=session,
        timeout_seconds=0,
    )


def _join(result: SpawnResult) -> None:
    if result.post_exit_thread is not None:
        result.post_exit_thread.join(timeout=5)
        assert not result.post_exit_thread.is_alive()


@pytest.mark.parametrize("client", _CLIENTS)
def test_permission_refusal_has_no_live_session(client: str, tmp_path: Path) -> None:
    """An OS refusal cannot produce a PID, a retry, or a registered wrapper."""
    adapter = _CLIENTS[client][0]()
    with (
        patch.object(ClaudeCodeAdapter, "_procs", {}),
        patch.object(ClaudeCodeAdapter, "_wrapper_pids", {}),
        patch("subprocess.Popen", side_effect=PermissionError("fixture refused")) as launch,
    ):
        with pytest.raises(RuntimeError, match=f"Permission denied executing {client}"):
            _start(adapter, tmp_path, "qa-denied", client)
        launch.assert_called_once()
        assert not ClaudeCodeAdapter._procs
        assert not ClaudeCodeAdapter._wrapper_pids


@pytest.mark.parametrize("client", _CLIENTS)
def test_cancel_targets_only_the_bound_session(client: str, tmp_path: Path) -> None:
    """Two worktrees share one adapter. Each worker and log must stay paired."""
    adapter = _CLIENTS[client][0]()
    reap_module = "claude" if client == "claude" else "base"
    with (
        patch.object(ClaudeCodeAdapter, "_procs", {}),
        patch.object(ClaudeCodeAdapter, "_wrapper_pids", {}),
        patch(f"bernstein.adapters.{reap_module}.reap_process_group") as reap,
        patch("bernstein.adapters.claude.kill_process_group_graceful") as stop_wrapper,
        ExitStack() as cleanup,
    ):
        exits = {4100: Event(), 4200: Event()}

        def stop(pid: int) -> MagicMock:
            exits[pid].set()
            return reap.return_value

        reap.side_effect = stop
        for pid, session in [(4100, "qa-first"), (4200, "qa-second")]:
            work = tmp_path / session
            work.mkdir()
            child = MagicMock(pid=pid)
            child.wait.side_effect = _worker_wait(exits[pid])
            wrapper = MagicMock(pid=pid + 1)
            with patch("subprocess.Popen", side_effect=[child, wrapper]) as launch:
                result = _start(adapter, work, session, client)
            cleanup.callback(_join, result)
            cleanup.callback(exits[pid].set)
            call = launch.call_args_list[0]
            cmd = call.args[0]
            worker = cmd[: cmd.index("--")]
            inner = cmd[len(worker) + 1 :]
            assert call.kwargs["cwd"] == work
            assert worker[worker.index("--session") + 1] == session
            assert worker[worker.index("--workdir") + 1] == str(work)
            log = work / ".sdd" / "runtime" / f"{session}.log"
            assert worker[worker.index("--log-path") + 1] == str(log)
            assert result.log_path == log
            assert result.pid == pid
            assert inner[0] == client
            if client == "codex":
                assert inner[1] == "exec"
                assert "--json" in inner
                assert session not in inner
                assert inner[inner.index("-o") + 1] == str(log.with_suffix(".last-message.txt"))

        receipt = adapter.kill(4100)
        reap.assert_called_once_with(4100)
        assert receipt is reap.return_value
        assert not exits[4200].is_set()
        if client == "claude":
            stop_wrapper.assert_called_once_with(4101)
            assert adapter._wrapper_pids == {4200: 4201}
            assert set(adapter._procs) == {4200}
        else:
            stop_wrapper.assert_not_called()


def _worker_wait(exit_event: Event) -> Callable[..., int]:
    def wait(timeout: float | None = None) -> int:
        if timeout is not None:
            raise subprocess.TimeoutExpired("fixture", timeout)
        if not exit_event.wait(10):
            raise TimeoutError("fixture worker was never released")
        return 0

    return wait


@pytest.mark.parametrize(
    ("subtype", "reason"),
    [
        ("success", None),
        ("error_permission", AbortReason.PERMISSION_DENIED),
        ("error_model", AbortReason.PROVIDER_ERROR),
    ],
)
def test_claude_result_is_independent_of_wrapper_exit(tmp_path: Path, subtype: str, reason: AbortReason | None) -> None:
    failed = reason is not None
    marker = tmp_path / "qa-result"
    script = ClaudeCodeAdapter._wrapper_script(session_id=marker.name, completion_path=str(marker))
    event = json.dumps({"type": "result", "subtype": subtype, "result": "example", "is_error": failed}) + "\n"
    proc = subprocess.run([sys.executable, "-c", script], input=event, text=True, capture_output=True, timeout=10)
    assert proc.returncode == 0
    recorded = json.loads(marker.read_text())["subtype"]
    assert recorded == subtype
    assert interpret_result_subtype(recorded).abort_reason == reason
    parser = ClaudeStreamParser()
    parser.feed_line(event)
    assert parser.state.errors == (["example"] if failed else [])


@pytest.mark.parametrize(
    ("refusals", "expected"),
    [([True, True], AbortReason.PERMISSION_DENIED), ([False, True], None), ([False, False], None)],
)
def test_codex_exec_checks_command_results_after_zero_exit(
    tmp_path: Path, refusals: list[bool], expected: AbortReason | None
) -> None:
    """Exercise the post-exit callback, including the partial-success control."""
    child = MagicMock(pid=4300)
    child.wait.return_value = 0

    def launch(*args: object, stdout: TextIO, **kwargs: object) -> MagicMock:
        for refused in refusals:
            item = {
                "type": "command_execution",
                "exit_code": int(refused),
                "aggregated_output": "bwrap: No permissions to create a new namespace" if refused else "ok",
            }
            print(json.dumps({"type": "item.completed", "item": item}), file=stdout)
        print('{"type":"turn.completed"}', file=stdout)
        return child

    with patch("subprocess.Popen", side_effect=launch):
        result = _start(CodexAdapter(), tmp_path, "qa-command", "codex")
    _join(result)
    assert result.abort_reason == expected


@pytest.mark.parametrize("kind", [SignalKind.FAILED, SignalKind.COMPLETED])
def test_opencode_explicit_worker_signal_survives_zero_exit(tmp_path: Path, kind: SignalKind) -> None:
    """The optional Bernstein overlay is separate from OpenCode's native JSON."""
    child = MagicMock(pid=4400)
    child.wait.return_value = 0

    def launch(*args: object, stdout: TextIO, **kwargs: object) -> MagicMock:
        print('{"type":"text","part":{"text":"example"}}', file=stdout)
        print(f"BERNSTEIN:{kind.value}", file=stdout)
        return child

    adapter = OpenCodeAdapter()
    with patch("subprocess.Popen", side_effect=launch):
        result = _start(adapter, tmp_path, "qa-signal", "opencode")
    signals = [adapter.stream_signal_parser(line) for line in result.log_path.read_text().splitlines()]
    assert [signal.kind for signal in signals if isinstance(signal, StreamSignal) and signal.is_terminal] == [kind]
