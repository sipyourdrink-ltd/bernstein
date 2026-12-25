"""Tests for wiring adapter invocations, agent spawns, and cost CLI to ModelCallLedger."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import AbortReason, AgentBackend, AgentSession, ModelConfig
from bernstein.core.spawner import AgentSpawner
from bernstein.core.traces import TraceStore, new_trace
from click.testing import CliRunner

from bernstein.adapters.base import CLIAdapter, SpawnError, SpawnResult
from bernstein.adapters.registry import _ADAPTERS, register_adapter
from bernstein.bridges.base import AgentState, AgentStatus, BridgeConfig, BridgeError, RuntimeBridge, SpawnRequest
from bernstein.cli.commands.cost import cost_cmd
from bernstein.core.agents.agent_lifecycle import _read_runner_cost_usd, _resolve_tokens_sidecar_path
from bernstein.core.config.platform_compat import ProcessReapReceipt
from bernstein.core.cost.model_call_ledger import ModelCallLedger


class _DirectTestAdapter(CLIAdapter):
    parameter_schema_version = "direct-test/2"
    parameter_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "temperature": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "max_tokens": {"type": "integer", "minimum": 1},
        },
        "additionalProperties": False,
    }
    model_version = "20261101"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self._counter = 0

    def name(self) -> str:
        return "direct-test"

    def detect_binary(self) -> str | None:
        return None

    def build_command(
        self,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
    ) -> list[str]:
        return ["echo", prompt]

    def spawn(
        self,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        sandbox_prefix: list[str] | None = None,
        timeout_seconds: int = 1800,
        stream: bool = False,
        env_overrides: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> SpawnResult:
        return SpawnResult(pid=12345, log_path=workdir / "agent.log")

    def invoke(
        self,
        *,
        model: str,
        input_text: str,
        parameters: dict[str, Any] | None = None,
    ) -> str:
        self._counter += 1
        self.calls.append((model, input_text, parameters))
        return f"reply-{self._counter}:{model}:{input_text}"


class _SpawnOnlyTestAdapter(CLIAdapter):
    def name(self) -> str:
        return "spawn-only-test"

    def detect_binary(self) -> str | None:
        return None

    def build_command(
        self,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
    ) -> list[str]:
        return ["echo", prompt]

    def spawn(
        self,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        sandbox_prefix: list[str] | None = None,
        timeout_seconds: int = 1800,
        stream: bool = False,
        env_overrides: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> SpawnResult:
        log_path = workdir / f"{session_id}.log"
        log_path.write_text("agent completed cleanly\n")
        return SpawnResult(pid=12345, log_path=log_path)


def test_adapter_invoke_recorded_validates_parameters_and_persists(tmp_path: Path) -> None:
    adapter = _DirectTestAdapter()
    ledger = ModelCallLedger(tmp_path / ".sdd")

    with pytest.raises(ValueError, match="Invalid parameters"):
        adapter.invoke_recorded(
            ledger=ledger,
            capability_id="review.summarise",
            model="claude-opus-4",
            input_text="diff",
            parameters={"temperature": 5.0},
        )
    assert adapter.calls == []
    assert ledger.list_records() == []

    first = adapter.invoke_recorded(
        ledger=ledger,
        capability_id="review.summarise",
        model="claude-opus-4",
        input_text="diff",
        parameters={"temperature": 0.2, "max_tokens": 256},
        journal_entry_id="task-42",
    )
    assert first.status == "succeeded"
    assert first.adapter_id == "direct-test"
    assert first.model_version == "20261101"
    assert first.parameter_schema_version == "direct-test/2"
    assert first.output_text == "reply-1:claude-opus-4:diff"
    assert len(adapter.calls) == 1

    reused = adapter.invoke_recorded(
        ledger=ledger,
        capability_id="review.summarise",
        model="claude-opus-4",
        input_text="diff",
        parameters={"temperature": 0.2, "max_tokens": 256},
        reuse_identical=True,
    )
    assert reused.reused is True
    assert reused.reused_from == first.id
    assert len(adapter.calls) == 1


def _reap_finished_test_session(spawner: AgentSpawner, session: Any) -> None:
    """Supply the exit evidence that the PID-only test adapter does not produce."""
    if session.runtime_backend == "openclaw":
        assert not spawner.check_alive(session)
        assert session.exit_code == 0
        spawner.reap_completed_agent(session, skip_merge=True)
        return
    with subprocess.Popen([sys.executable, "-c", "pass"]) as proc:
        assert proc.wait(timeout=5) == 0
        spawner._procs[session.id] = proc
        spawner.reap_completed_agent(session, skip_merge=True)


def test_spawner_records_model_call_and_cost_join(tmp_path: Path, make_task) -> None:
    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="mock-model")
    task = make_task(role="backend")

    session = spawner.spawn_for_tasks([task])
    assert session.model_call_id != ""

    ledger = ModelCallLedger(tmp_path / ".sdd")
    running = ledger.get_record(session.model_call_id)
    assert running is not None
    assert running.status == "running"
    assert running.adapter_id == "spawn-only-test"
    assert running.model == "mock-model"
    assert running.parameter_schema_version == "1.0"
    assert running.journal_entry_id == ""

    _reap_finished_test_session(spawner, session)
    reopened = ModelCallLedger(tmp_path / ".sdd")
    finished = reopened.get_record(session.model_call_id)
    assert finished is not None
    assert finished.status == "succeeded"
    assert "agent completed cleanly" in finished.output_text

    sidecar_path = _resolve_tokens_sidecar_path(tmp_path, session)
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path.write_text('{"ts": 1.0, "in": 1000, "out": 200}\n')

    with patch("bernstein.core.agents.agent_lifecycle.price_model_usage") as mock_price:
        mock_price.return_value = MagicMock(cost_usd=0.01, priced=True)
        cost_usd, tokens_in, tokens_out = _read_runner_cost_usd(tmp_path, session, task.id)

    assert cost_usd == pytest.approx(0.01)
    assert tokens_in == 1000
    assert tokens_out == 200
    mock_price.assert_called_once_with("mock-model", 1000, 200, model_call_id=session.model_call_id)


def test_spawner_marks_failed_model_call_when_spawn_raises(tmp_path: Path, make_task) -> None:
    adapter = _SpawnOnlyTestAdapter()
    with patch.object(adapter, "spawn", side_effect=RuntimeError("binary crashed")):
        spawner = AgentSpawner(
            adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="mock-model"
        )
        task = make_task(role="backend")
        with pytest.raises(RuntimeError, match="All spawn attempts failed"):
            spawner.spawn_for_tasks([task])

    records = ModelCallLedger(tmp_path / ".sdd").list_records()
    assert len(records) == 1
    assert records[0].status == "failed"
    assert "binary crashed" in records[0].error


def test_cli_model_call_invoke_replay_list_show_with_registered_adapter(tmp_path: Path) -> None:
    sdd_dir = tmp_path / ".sdd"
    sdd_dir.mkdir()
    (sdd_dir / "runtime").mkdir()
    adapter = _DirectTestAdapter()
    spawn_only = _SpawnOnlyTestAdapter()
    runner = CliRunner()

    register_adapter("direct-test", adapter)
    register_adapter("spawn-only-test", spawn_only)
    try:
        res_invoke = runner.invoke(
            cost_cmd,
            [
                "model-call",
                "invoke",
                "--sdd-dir",
                str(sdd_dir),
                "--capability-id",
                "review.summarise",
                "--adapter-id",
                "direct-test",
                "--model",
                "claude-opus-4",
                "--input",
                "hello",
                "--parameters",
                json.dumps({"temperature": 0.1}),
            ],
        )
        assert res_invoke.exit_code == 0, res_invoke.output
        invoked_payload = json.loads(res_invoke.output)
        record_id = invoked_payload["id"]
        assert invoked_payload["output_text"] == "reply-1:claude-opus-4:hello"
        assert invoked_payload["parameter_schema_version"] == "direct-test/2"
        assert invoked_payload["model_version"] == "20261101"

        res_reused = runner.invoke(
            cost_cmd,
            [
                "model-call",
                "invoke",
                "--sdd-dir",
                str(sdd_dir),
                "--capability-id",
                "review.summarise",
                "--adapter-id",
                "direct-test",
                "--model",
                "claude-opus-4",
                "--input",
                "hello",
                "--parameters",
                json.dumps({"temperature": 0.1}),
                "--reuse-identical",
            ],
        )
        assert res_reused.exit_code == 0, res_reused.output
        reused_payload = json.loads(res_reused.output)
        assert reused_payload["reused_from"] == record_id
        assert len(adapter.calls) == 1

        res_replay = runner.invoke(
            cost_cmd,
            [
                "model-call",
                "replay",
                "--sdd-dir",
                str(sdd_dir),
                "--record-id",
                record_id,
            ],
        )
        assert res_replay.exit_code == 0, res_replay.output
        replay_payload = json.loads(res_replay.output)
        assert replay_payload["replay_of"] == record_id
        assert replay_payload["output_text"] == "reply-2:claude-opus-4:hello"

        res_list = runner.invoke(cost_cmd, ["model-call", "list", "--sdd-dir", str(sdd_dir)])
        assert res_list.exit_code == 0
        assert len(json.loads(res_list.output)) == 3

        res_show = runner.invoke(
            cost_cmd,
            ["model-call", "show", "--sdd-dir", str(sdd_dir), "--record-id", record_id],
        )
        assert res_show.exit_code == 0
        assert json.loads(res_show.output)["id"] == record_id

        res_spawn_only = runner.invoke(
            cost_cmd,
            [
                "model-call",
                "invoke",
                "--sdd-dir",
                str(sdd_dir),
                "--capability-id",
                "review.summarise",
                "--adapter-id",
                "spawn-only-test",
                "--model",
                "gpt-5-mini",
                "--input",
                "hello",
            ],
        )
        assert res_spawn_only.exit_code == 1
        assert "Real adapter invocation requires a running agent session" in res_spawn_only.output
    finally:
        _ADAPTERS.pop("direct-test", None)
        _ADAPTERS.pop("spawn-only-test", None)


def _refresh_dead_session(tmp_path: Path, session: Any, spawner: AgentSpawner | None = None) -> None:
    from bernstein.core.agents.agent_lifecycle import refresh_agent_states

    if spawner is None:
        spawner = MagicMock(check_alive=MagicMock(return_value=False))
    orch = SimpleNamespace(
        _workdir=tmp_path,
        _agents={session.id: session},
        _spawner=spawner,
        _agent_failure_timestamps={},
        _rate_limit_tracker=None,
        _signal_mgr=MagicMock(),
        _crash_counts={},
        _spawn_failures={},
        _SPAWN_BACKOFF_MAX_S=60,
        _MAX_DEAD_AGENTS_KEPT=10,
        _processed_done_tasks={},
        _MAX_PROCESSED_DONE=10,
    )
    with ExitStack() as stack:
        for name in (
            "_capture_agent_crash",
            "_propagate_abort_to_children",
            "_release_file_ownership",
            "_release_task_to_session",
            "_preserve_runner_logs",
            "_write_retry_checkpoint",
            "_maybe_preserve_worktree",
            "_handle_orphaned_task_guarded",
            "_dispose_dead_worktree",
            "_reevaluate_pending_death_judgments",
            "_release_orphaned_file_locks",
        ):
            stack.enter_context(patch(f"bernstein.core.agents.agent_lifecycle.{name}"))
        refresh_agent_states(orch, {})


def _offline_session(
    spawner: AgentSpawner, tmp_path: Path, make_task, result: SpawnResult, *, resume: bool = False
) -> AgentSession:
    task = make_task(role="backend")
    with patch.object(spawner._adapter, "spawn", return_value=result):
        if resume:
            preserved = tmp_path / "preserved"
            preserved.mkdir()
            return spawner.spawn_for_resume([task], worktree_path=preserved, changed_files=[])
        return spawner.spawn_for_tasks([task])


def _zero_exit(tmp_path: Path) -> SpawnResult:
    proc = MagicMock(stdin=None)
    proc.poll.return_value = proc.wait.return_value = 0
    return SpawnResult(pid=0, log_path=tmp_path / "synthetic.log", proc=proc)


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("boundary", ["reap", "natural", "marker", "unread-marker", "stop-with-marker"])
def test_late_adapter_abort_beats_zero_exit(tmp_path: Path, make_task, resume: bool, boundary: str) -> None:
    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake")
    result = _zero_exit(tmp_path)
    session = _offline_session(spawner, tmp_path, make_task, result, resume=resume)
    assert session.abort_reason is None
    result.abort_reason = AbortReason.PERMISSION_DENIED
    result.abort_detail = "synthetic refusal"

    if boundary == "natural":
        _refresh_dead_session(tmp_path, session, spawner)
    else:
        marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
        if boundary in ("marker", "unread-marker", "stop-with-marker"):
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                "{" if boundary == "unread-marker" else json.dumps({"subtype": "success", "result": "provider output"})
            )
        if boundary == "stop-with-marker":
            outcome = spawner.completion_marker_outcome(session, marker)
            with patch.object(adapter, "kill"):
                assert spawner.kill_with_model_call_outcome(session, outcome)
        else:
            spawner.reap_completed_agent(session, skip_merge=True, defer_cleanup=True)
        if boundary == "unread-marker":
            assert marker.read_text() == "{"
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert (record.status, record.error) == ("failed", "synthetic refusal")
    assert (session.abort_reason, session.abort_detail) == (AbortReason.PERMISSION_DENIED, "synthetic refusal")
    if boundary in ("marker", "stop-with-marker"):
        assert record.output_text == "provider output"


@pytest.mark.parametrize("state", ["optional", "known-refusal", "prior-timeout", "provider-error"])
def test_unconfirmed_callback_keeps_stronger_evidence(tmp_path: Path, make_task, state: str) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    result = _zero_exit(tmp_path)
    thread = MagicMock()
    thread.is_alive.return_value = state == "optional"
    result.post_exit_thread = thread
    result.post_exit_bookkeeping_only = state == "optional"
    session = _offline_session(spawner, tmp_path, make_task, result)
    if state == "known-refusal":
        result.abort_reason, result.abort_detail = AbortReason.PERMISSION_DENIED, "known refusal"
    elif state == "prior-timeout":
        session.abort_reason, session.abort_detail = AbortReason.TIMEOUT, "earlier timeout"
    elif state == "provider-error":
        marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"subtype": "error_provider", "result": "partial"}))
    spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    if state == "optional":
        thread.join.assert_not_called()
        assert record.status == "succeeded" and session.abort_reason is None
    else:
        assert record.status == "failed"
        assert (session.abort_reason, record.error) == {
            "known-refusal": (AbortReason.PERMISSION_DENIED, "known refusal"),
            "prior-timeout": (AbortReason.TIMEOUT, "earlier timeout"),
            "provider-error": (AbortReason.PROVIDER_ERROR, "error_provider"),
        }[state]


def test_late_adapter_abort_is_bound_to_its_session(tmp_path: Path, make_task) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    refused = _zero_exit(tmp_path)
    thread = MagicMock()
    refused.post_exit_thread = thread
    first = _offline_session(spawner, tmp_path, make_task, refused)
    second = _offline_session(spawner, tmp_path, make_task, _zero_exit(tmp_path))

    def finish(*, timeout: float) -> None:
        assert 0 < timeout <= 2
        refused.abort_reason = AbortReason.PERMISSION_DENIED
        refused.abort_detail = "first session only"

    thread.join.side_effect = finish
    thread.is_alive.return_value = False
    spawner.reap_completed_agent(second, skip_merge=True)
    thread.join.assert_not_called()
    spawner.reap_completed_agent(first, skip_merge=True)
    thread.join.assert_called_once()
    ledger = ModelCallLedger(tmp_path / ".sdd")
    assert first.model_call_id != second.model_call_id
    assert first.abort_reason == AbortReason.PERMISSION_DENIED
    assert second.abort_reason is None
    rejected, clean = ledger.get_record(first.model_call_id), ledger.get_record(second.model_call_id)
    assert rejected is not None and rejected.status == "failed"
    assert clean is not None and clean.status == "succeeded"


@pytest.mark.parametrize(
    "state", ["pending", "unstarted", "already-refused", "prior-timeout", "provider-error", "clean"]
)
def test_post_exit_callback_is_bounded(tmp_path: Path, make_task, state: str) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    result = _zero_exit(tmp_path)
    thread = MagicMock()
    result.post_exit_thread = thread
    thread.is_alive.return_value = state != "clean"
    if state == "clean":
        # A completed mandatory callback now publishes its affirmative result.
        def confirm(*, timeout: float) -> None:
            assert timeout > 0
            result.post_exit_outcome_checked = True

        thread.join.side_effect = confirm
    if state == "unstarted":
        thread.join.side_effect = RuntimeError("cannot join thread before it is started")
    session = _offline_session(spawner, tmp_path, make_task, result)
    if state == "already-refused":
        result.abort_reason = AbortReason.PERMISSION_DENIED
        result.abort_detail = "known refusal"
    if state == "prior-timeout":
        session.abort_reason = AbortReason.TIMEOUT
        session.abort_detail = "original timeout"
        result.abort_reason = AbortReason.PERMISSION_DENIED
        result.abort_detail = "secondary cause"
    if state == "provider-error":
        marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"subtype": "error_provider", "result": "partial"}))

    spawner.reap_completed_agent(session, skip_merge=True)
    spawner.reap_completed_agent(session, skip_merge=True)
    thread.join.assert_called_once()
    assert 0 < thread.join.call_args.kwargs["timeout"] <= 2
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    if state == "clean":
        assert record.status == "succeeded"
        assert session.abort_reason is None
    else:
        assert record.status == "failed"
        if state == "prior-timeout":
            assert (session.abort_reason, record.error) == (AbortReason.TIMEOUT, "original timeout")
        elif state == "already-refused":
            assert (session.abort_reason, record.error) == (AbortReason.PERMISSION_DENIED, "known refusal")
        elif state == "provider-error":
            assert (session.abort_reason, record.error) == (AbortReason.PROVIDER_ERROR, "error_provider")
            assert record.output_text == "partial"
        else:
            assert session.abort_reason == AbortReason.UNKNOWN
            assert "post-exit" in record.error


@pytest.mark.parametrize("state", ["unreported", "missing-thread", "read-error", "wait-error", "detector-error"])
@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
def test_required_callback_without_confirmation_fails_on_success_marker(
    tmp_path: Path, make_task, state: str, resume: bool
) -> None:
    from bernstein.adapters.codex import CodexAdapter

    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    result = _zero_exit(tmp_path)
    finished = MagicMock()
    finished.is_alive.return_value = False
    if state == "missing-thread":
        result.post_exit_outcome_checked = False
    else:
        result.post_exit_thread = finished
    session = _offline_session(spawner, tmp_path, make_task, result, resume=resume)
    if state.endswith("-error"):
        proc = MagicMock()
        log = MagicMock(spec=Path)
        log.read_text.return_value = '{"type":"turn.completed"}'
        if state == "read-error":
            log.read_text.side_effect = OSError("unavailable")
        if state == "wait-error":
            proc.wait.side_effect = OSError("unavailable")
        with patch("bernstein.adapters.codex.detect_sandbox_failure", side_effect=ValueError("no result")):
            CodexAdapter()._flag_sandbox_failure(proc, log, result)
    marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"subtype": "success", "result": "synthetic"}))
    spawner.reap_completed_agent(session, skip_merge=True)
    ledger = ModelCallLedger(tmp_path / ".sdd")
    frozen = ledger.get_record(session.model_call_id)
    assert frozen is not None and frozen.status == "failed"
    assert session.abort_reason == AbortReason.UNKNOWN
    assert frozen.error == "adapter post-exit callback incomplete"
    result.post_exit_outcome_checked = True
    spawner.reap_completed_agent(session, skip_merge=True)
    assert ledger.get_record(session.model_call_id) == frozen


@pytest.mark.parametrize("state", ["clean", "refusal", "empty", "preamble", "truncated", "malformed", "failed"])
def test_codex_required_check_publishes_only_known_results(tmp_path: Path, make_task, state: str) -> None:
    from bernstein.adapters.codex import CodexAdapter

    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    result = _zero_exit(tmp_path)
    thread = MagicMock()
    thread.is_alive.return_value = False
    result.post_exit_thread = thread
    session = _offline_session(spawner, tmp_path, make_task, result)
    log = MagicMock(spec=Path)
    log.read_text.return_value = {
        "empty": "",
        "preamble": '{"type":"bernstein.codex.effort"}',
        "truncated": '{"type":"turn.started"}',
        "malformed": '{"type":"turn.completed"',
        "failed": '{"type":"turn.completed"}\n{"type":"turn.failed"}',
    }.get(state, '{"type":"turn.completed"}')
    verdict = ("known refusal", 1, 1) if state == "refusal" else None
    with patch("bernstein.adapters.codex.detect_sandbox_failure", return_value=verdict):
        CodexAdapter()._flag_sandbox_failure(MagicMock(), log, result)
    spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    if state == "clean":
        assert result.post_exit_outcome_checked is True
        assert record.status == "succeeded" and session.abort_reason is None
    elif state == "refusal":
        assert (record.status, record.error) == ("failed", "known refusal")
        assert session.abort_reason == AbortReason.PERMISSION_DENIED
    else:
        assert record.status == "failed" and session.abort_reason == AbortReason.UNKNOWN


@pytest.mark.parametrize("early", [False, True])
def test_natural_exit_preserves_prior_abort(tmp_path: Path, make_task, early: bool) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    result = _zero_exit(tmp_path)
    if early:
        result.abort_reason = AbortReason.PERMISSION_DENIED
        result.abort_detail = "prior refusal"
    session = _offline_session(spawner, tmp_path, make_task, result)
    if not early:
        session.abort_reason = AbortReason.TIMEOUT
        session.abort_detail = "prior timeout"
        result.abort_reason = AbortReason.PROVIDER_ERROR
        result.abort_detail = "secondary failure"
    before = session.abort_reason, session.abort_detail
    _refresh_dead_session(tmp_path, session, spawner)
    assert (session.abort_reason, session.abort_detail) == before
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None and (record.status, record.error) == ("failed", before[1])


def _offline_in_process_session(
    tmp_path: Path, make_task, *, register: bool = True
) -> tuple[AgentSpawner, AgentSession, MagicMock]:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(),
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="fake",
        backend=AgentBackend.IN_PROCESS,
    )
    owner = spawner._in_process
    assert owner is not None
    handle = MagicMock(exit_code=0, log_path=tmp_path / "adapter.log", spawn_result=None)
    handle.thread.is_alive.return_value = False

    def synthetic_run(*, session_id: str, **kwargs: Any) -> tuple[int, Path]:
        if register:
            owner._sessions[session_id] = handle
        return 0, handle.log_path

    with patch.object(owner, "run", side_effect=synthetic_run):
        session = spawner.spawn_for_tasks([make_task(role="backend")])
    return spawner, session, handle


@pytest.mark.parametrize("boundary", ["natural", "reap"])
def test_late_adapter_abort_in_process_handle(tmp_path: Path, make_task, boundary: str) -> None:
    spawner, session, handle = _offline_in_process_session(tmp_path, make_task)
    result = _zero_exit(tmp_path)
    handle.spawn_result = result
    result.abort_reason = AbortReason.PERMISSION_DENIED
    result.abort_detail = "post-exit refusal"
    if boundary == "natural":
        _refresh_dead_session(tmp_path, session, spawner)
    else:
        spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None and (record.status, record.error) == ("failed", "post-exit refusal")
    assert session.abort_reason == AbortReason.PERMISSION_DENIED


@pytest.mark.parametrize("exit_code", [0, 124])
def test_late_adapter_abort_missing_natural_result(tmp_path: Path, make_task, exit_code: int) -> None:
    spawner, session, handle = _offline_in_process_session(tmp_path, make_task)
    handle.exit_code = exit_code
    _refresh_dead_session(tmp_path, session, spawner)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert record.status == "failed"
    if exit_code:
        assert (session.abort_reason, record.error) == (AbortReason.TIMEOUT, "process exited with timeout status 124")
    else:
        assert (session.abort_reason, record.error) == (AbortReason.UNKNOWN, "in-process adapter outcome unavailable")


@pytest.mark.parametrize("boundary", ["stop", "reap"])
@pytest.mark.parametrize("state", ["pending", "missing-handle", "running", "provider-error", "refused", "clean"])
def test_late_adapter_abort_in_process_marker(tmp_path: Path, make_task, boundary: str, state: str) -> None:
    spawner, session, handle = _offline_in_process_session(tmp_path, make_task, register=state != "missing-handle")
    owner = spawner._in_process
    assert owner is not None
    handle.thread.is_alive.return_value = state != "clean"
    if state in ("running", "refused", "clean"):
        handle.spawn_result = _zero_exit(tmp_path)
    if state == "refused":
        handle.spawn_result.abort_reason = AbortReason.PERMISSION_DENIED
        handle.spawn_result.abort_detail = "known refusal"
    marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
    marker.parent.mkdir(parents=True, exist_ok=True)
    subtype = "error_provider" if state == "provider-error" else "success"
    marker.write_text(json.dumps({"subtype": subtype, "result": "partial"}))
    with patch.object(owner, "stop"):
        if boundary == "stop":
            outcome = spawner.completion_marker_outcome(session, marker)
            assert spawner.kill_with_model_call_outcome(session, outcome)
        else:
            spawner.reap_completed_agent(session, skip_merge=True)
    if state != "missing-handle":
        handle.thread.join.assert_called_once_with(timeout=5.0)
    assert session.id not in owner.active_sessions
    ledger = ModelCallLedger(tmp_path / ".sdd")
    record = ledger.get_record(session.model_call_id)
    assert record is not None and record.output_text == "partial"
    if state == "clean":
        assert record.status == "succeeded"
        spawner.reap_completed_agent(session, skip_merge=True)
        assert session.abort_reason in (None, AbortReason.SHUTDOWN_SIGNAL)
        assert ledger.get_record(session.model_call_id) == record
        return
    assert record.status == "failed"
    if state == "provider-error":
        assert record.error == session.abort_detail == "error_provider"
    elif state == "refused":
        assert record.error == session.abort_detail == "known refusal"
    else:
        assert session.abort_reason == AbortReason.UNKNOWN
        assert record.error == session.abort_detail == "in-process adapter outcome unavailable"
        # A refusal can arrive after cleanup has made its ledger decision.
        handle.spawn_result = _zero_exit(tmp_path)
        handle.spawn_result.abort_reason = AbortReason.PERMISSION_DENIED
        handle.thread.is_alive.return_value = False
        spawner.reap_completed_agent(session, skip_merge=True)
        assert ledger.get_record(session.model_call_id) == record


@pytest.mark.parametrize("state", ["pending", "export-failed", "refused"])
def test_late_adapter_abort_letta_export_is_bookkeeping(tmp_path: Path, make_task, state: str) -> None:
    from bernstein.adapters import letta_code

    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake"
    )
    export = MagicMock()
    export.is_alive.return_value = True
    with (
        patch.object(letta_code, "build_worker_cmd", return_value=["synthetic"]),
        patch.object(letta_code, "build_filtered_env", return_value={}),
        patch.object(letta_code, "subprocess") as process,
        patch.object(letta_code, "threading") as threads,
    ):
        process.Popen.return_value = _zero_exit(tmp_path).proc
        process.Popen.return_value.pid = 0
        threads.Thread.return_value = export
        result = letta_code.LettaCodeAdapter().spawn(
            prompt="synthetic",
            workdir=tmp_path,
            model_config=ModelConfig("fake", "high"),
            session_id="synthetic",
            timeout_seconds=0,
        )
    assert result.post_exit_thread is export
    session = _offline_session(spawner, tmp_path, make_task, result)
    if state == "export-failed":
        result.finish_reason = letta_code.MEMORY_EXPORT_FAILURE
    if state == "refused":
        result.abort_reason = AbortReason.PERMISSION_DENIED
        result.abort_detail = "known refusal"
    spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    if state == "refused":
        assert (record.status, record.error) == ("failed", "known refusal")
    else:
        assert record.status == "succeeded"
        assert session.abort_reason is None
        if state == "export-failed":
            assert session.finish_reason == letta_code.MEMORY_EXPORT_FAILURE


def test_late_adapter_abort_precedes_cleanup_signal(tmp_path: Path, make_task) -> None:
    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake")
    result = _zero_exit(tmp_path)
    session = _offline_session(spawner, tmp_path, make_task, result)
    result.abort_reason = AbortReason.SHUTDOWN_SIGNAL
    result.abort_detail = "adapter interrupted"
    marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"subtype": "success", "result": "partial"}))
    with patch.object(adapter, "kill") as kill:
        with patch.object(ModelCallLedger, "_append_row", side_effect=OSError("synthetic write failure")):
            assert not spawner.kill_with_model_call_outcome(session, spawner.completion_marker_outcome(session, marker))
        assert marker.exists()
        spawner.kill(session)
        kill.assert_called_once()
        assert not marker.exists()
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None and (record.status, record.error) == ("failed", "adapter interrupted")


def test_refresh_clean_exit_preserves_successful_call(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text("completed output\n")
    call = ModelCallLedger(tmp_path / ".sdd").begin_call(
        capability_id="agent.spawn",
        adapter_id="fake",
        model="fake",
    )
    session = AgentSession(
        id="clean-exit",
        role="backend",
        task_ids=[],
        model_config=ModelConfig("fake", "high"),
        exit_code=0,
        log_path=str(log),
        model_call_id=call.id,
    )
    _refresh_dead_session(tmp_path, session)
    assert session.status == "dead"
    final = ModelCallLedger(tmp_path / ".sdd").get_record(call.id)
    assert final is not None
    assert final.status == "succeeded"
    assert final.output_text == "completed output\n"


@pytest.mark.parametrize(("exit_code", "expected_status"), [(0, "succeeded"), (7, "failed")])
def test_natural_in_process_exit_preserves_recorded_outcome(
    tmp_path: Path, make_task, monkeypatch: pytest.MonkeyPatch, exit_code: int, expected_status: str
) -> None:
    adapter = _SpawnOnlyTestAdapter()

    def spawn(*, workdir: Path, **_: Any) -> SpawnResult:
        log_path = workdir / "adapter-output.log"
        program = (
            "import sys\n"
            "sys.stdout.buffer.write(('🌱' * 5000 + '\\r\\nworker output\\r\\n').encode('utf-8'))\n"
            "sys.exit(int(sys.argv[1]))"
        )
        with log_path.open("wb") as output:
            proc = subprocess.Popen([sys.executable, "-c", program, str(exit_code)], stdout=output)
        return SpawnResult(pid=proc.pid, log_path=log_path, proc=proc)

    monkeypatch.setattr(adapter, "spawn", spawn)
    spawner = AgentSpawner(
        adapter,
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="fake",
        backend=AgentBackend.IN_PROCESS,
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    assert spawner._in_process is not None
    handle = spawner._in_process.active_sessions[session.id]
    handle.thread.join(timeout=5)
    assert not handle.thread.is_alive()
    assert handle.exit_code == exit_code

    _refresh_dead_session(tmp_path, session, spawner)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert (session.exit_code, record.status) == (exit_code, expected_status)
    assert record.output_text == ("🌱" * 5000 + "\nworker output\n")[-4096:]
    assert record.error == (f"process exited with status {exit_code}" if exit_code else "")

    spawner._finalize_cooperative_stop(session)
    spawner._finalize_cooperative_stop(session)
    assert ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id) == record


@pytest.mark.parametrize("cleanup_exit", [-15, 143])
def test_completed_call_survives_cleanup_termination(tmp_path: Path, make_task, cleanup_exit: int) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(),
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="fake",
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    proc = MagicMock()
    proc.poll.return_value = None
    proc.wait.return_value = cleanup_exit
    spawner._procs[session.id] = proc
    spawner.reap_completed_agent(session, skip_merge=True)
    assert session.exit_code == cleanup_exit
    proc.terminate.assert_called_once()
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert record.status == "succeeded"
    assert "agent completed cleanly" in record.output_text


@pytest.mark.parametrize("exit_code", [0, 7])
def test_reap_preserves_exit_observed_before_termination(tmp_path: Path, make_task, exit_code: int) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fixture"
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    with subprocess.Popen([sys.executable, "-c", f"raise SystemExit({exit_code})"]) as proc:
        assert proc.wait(timeout=5) == exit_code
        assert session.exit_code is None
        spawner._procs[session.id] = proc
        spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert (session.exit_code, record.status) == (exit_code, "failed" if exit_code else "succeeded")
    assert record.output_text == "agent completed cleanly\n"
    assert record.error == (f"exit_code={exit_code}" if exit_code else "")


def test_reap_keeps_known_failure_over_cleanup_exit(tmp_path: Path, make_task) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fixture"
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    session.exit_code = 9
    proc = MagicMock()
    proc.poll.return_value = None
    proc.wait.return_value = -15
    spawner._procs[session.id] = proc
    spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert (session.exit_code, record.status, record.error) == (9, "failed", "exit_code=9")


def test_reap_requires_evidence_for_unknown_outcome(tmp_path: Path, make_task) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fixture"
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    assert session.exit_code is None and session.id not in spawner._procs
    spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None and record.status == "running" and record.finished_at == 0


def test_reap_does_not_confirm_invalid_result_on_zero_exit(tmp_path: Path, make_task) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fixture"
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    session.exit_code = 0
    marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"subtype": "success", "result": "partial", "is_error": "true"}), encoding="utf-8")
    spawner.reap_completed_agent(session, skip_merge=True)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert marker.exists()
    assert record is not None and record.status == "running"


@pytest.mark.parametrize(
    ("marker_text", "prior_exit", "storage_failure", "status", "output", "error"),
    [
        (
            json.dumps({"subtype": "success", "result": "provider answer"}),
            None,
            False,
            "succeeded",
            "provider answer",
            "",
        ),
        (
            json.dumps({"subtype": "success", "result": "provider answer"}),
            None,
            True,
            "succeeded",
            "provider answer",
            "",
        ),
        (
            json.dumps({"subtype": "success", "result": "provider answer"}),
            9,
            False,
            "failed",
            "provider answer",
            "exit_code=9",
        ),
        (
            json.dumps({"subtype": "error_max_turns", "result": "partial provider answer"}),
            None,
            False,
            "failed",
            "partial provider answer",
            "error_max_turns",
        ),
        (
            json.dumps({"subtype": "error_max_turns", "result": "partial provider answer"}),
            9,
            False,
            "failed",
            "partial provider answer",
            "error_max_turns (exit_code=9)",
        ),
        ("hook:Stop", None, False, "failed", "", "local process kill requested by orchestrator"),
        pytest.param('{"result":', None, False, "running", "", "", id="incomplete-provider-marker"),
        pytest.param("oversized", None, False, "running", "", "", id="oversized-provider-marker"),
        *[
            pytest.param(
                "sdk:" + json.dumps({"type": "result", "subtype": "success", "result": "partial answer", **fields}),
                prior_exit,
                storage_failure,
                status,
                "partial answer" if status != "running" else "",
                error,
                id=f"claude-status-{index}-retry-{storage_failure}",
            )
            for index, (fields, prior_exit, status, error) in enumerate(
                [
                    (
                        {"is_error": False, "api_error_status": None, "terminal_reason": "completed"},
                        None,
                        "succeeded",
                        "",
                    ),
                    (
                        {"is_error": True, "api_error_status": 429},
                        None,
                        "failed",
                        "claude_api_error (api_error_status=429)",
                    ),
                    (
                        {"is_error": True, "api_error_status": 529},
                        None,
                        "failed",
                        "claude_api_error (api_error_status=529)",
                    ),
                    ({"is_error": True}, 0, "failed", "claude_result_error"),
                    (
                        {"is_error": False, "terminal_reason": "aborted_streaming"},
                        None,
                        "failed",
                        "claude_aborted_streaming",
                    ),
                    ({"is_error": False, "terminal_reason": "aborted_tools"}, 0, "failed", "claude_aborted_tools"),
                    (
                        {"is_error": True, "api_error_status": 529},
                        9,
                        "failed",
                        "claude_api_error (api_error_status=529) (exit_code=9)",
                    ),
                    (
                        {"is_error": False, "api_error_status": 529},
                        None,
                        "failed",
                        "claude_api_error (api_error_status=529)",
                    ),
                    ({"is_error": "false"}, None, "running", ""),
                    ({"is_error": True, "api_error_status": True}, None, "running", ""),
                    (
                        {"subtype": "error_max_turns", "is_error": True, "api_error_status": "429"},
                        0,
                        "failed",
                        "error_max_turns",
                    ),
                    (
                        {"terminal_reason": "aborted_tools", "api_error_status": "429"},
                        0,
                        "failed",
                        "claude_aborted_tools",
                    ),
                    ({"is_error": True, "api_error_status": True}, 0, "running", ""),
                    ({"is_error": "false"}, 0, "running", ""),
                ]
            )
            for storage_failure in (False, True)
        ],
    ],
)
def test_recycler_preserves_provider_result_without_worktree(
    tmp_path: Path,
    make_task,
    monkeypatch: pytest.MonkeyPatch,
    marker_text: str,
    prior_exit: int | None,
    storage_failure: bool,
    status: str,
    output: str,
    error: str,
) -> None:
    from bernstein.core.agents import agent_recycling

    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fixture")
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    assert spawner.get_worktree_path(session.id) is None
    session.exit_code = prior_exit
    marker = tmp_path / ".sdd" / "runtime" / "completed" / session.id
    marker.parent.mkdir(parents=True, exist_ok=True)
    if marker_text == "oversized":
        from bernstein.core.agents.spawner_core import _MAX_COMPLETION_MARKER_BYTES

        marker_text = json.dumps({"result": "x" * _MAX_COMPLETION_MARKER_BYTES, "subtype": "success"})
    if marker_text.startswith("sdk:"):
        from bernstein.adapters.claude_wrapper_script import build_wrapper_script

        proc = subprocess.run(
            [sys.executable, "-c", build_wrapper_script(completion_path=str(marker))],
            input=marker_text[4:] + "\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0
        marker_text = marker.read_text(encoding="utf-8")
    else:
        marker.write_text(marker_text, encoding="utf-8")
    orch = SimpleNamespace(
        _workdir=tmp_path,
        _agents={session.id: session},
        _spawner=spawner,
        _idle_shutdown_ts={},
        _signal_mgr=MagicMock(),
        _config=SimpleNamespace(evolve_mode=False),
    )
    monkeypatch.setattr(spawner, "check_alive", lambda _: True)
    kill = MagicMock()
    monkeypatch.setattr(adapter, "kill", kill)
    with monkeypatch.context() as storage:
        if storage_failure:
            storage.setattr(ModelCallLedger, "_append_row", MagicMock(side_effect=OSError("storage unavailable")))
        agent_recycling.recycle_idle_agents(orch, {})
    kill.assert_called_once()
    assert session.status == "dead"
    orch._signal_mgr.clear_signals.assert_called_once_with(session.id)
    if storage_failure:
        assert marker.read_text(encoding="utf-8") == marker_text
        pending = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
        assert pending is not None and pending.status == "running"
        spawner.kill(session)
        kill.assert_called_once()
    assert marker.exists() == (status == "running")
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert (record.status, record.output_text, record.error) == (status, output, error)
    spawner.kill(session)
    assert ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id) == record
    if status == "running":
        assert marker.read_text(encoding="utf-8") == marker_text
        kill.assert_called_once()
        if prior_exit == 0:
            marker.write_text(json.dumps({"subtype": "error_max_turns", "result": "partial"}), encoding="utf-8")
            spawner.kill(session)
            recovered = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
            assert recovered is not None and (recovered.status, recovered.error) == ("failed", "error_max_turns")
            assert not marker.exists()
            kill.assert_called_once()


@pytest.mark.parametrize("timed_out", [False, True])
def test_forced_stop_finalizes_without_worktree(tmp_path: Path, make_task, timed_out: bool) -> None:
    from bernstein.core.models import AbortReason

    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(
        adapter,
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="fake",
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    if timed_out:
        session.status = "dead"
        session.abort_reason = AbortReason.TIMEOUT
        session.abort_detail = "timeout budget exceeded"
        session.exit_code = 124
    with patch.object(adapter, "kill"):
        spawner.kill(session)
    _refresh_dead_session(tmp_path, session)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert record.status == "failed"
    assert record.error == ("timeout budget exceeded" if timed_out else "local process kill requested by orchestrator")
    with patch.object(adapter, "kill"):
        spawner.kill(session)
    assert ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id) == record


def test_spawn_records_task_scope_and_retry_multiplier(tmp_path: Path, make_task) -> None:
    from bernstein.core.models import Scope

    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(
        adapter,
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="fake",
    )
    tasks = [make_task(role="backend", scope=Scope.LARGE), make_task(role="backend", scope=Scope.SMALL)]
    tasks[0].metadata["budget_multiplier"] = 2.0
    tasks[1].metadata["budget_multiplier"] = 1.5
    with patch.object(adapter, "spawn", wraps=adapter.spawn) as spawn:
        session = spawner.spawn_for_tasks(tasks)
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    for name in ("task_scope", "budget_multiplier", "timeout_seconds"):
        assert record.parameters[name] == spawn.call_args.kwargs[name]
    assert record.parameters["task_scope"] == "large"
    assert record.parameters["budget_multiplier"] == 2.0


@pytest.mark.parametrize("drift", ["model", "schema", "parameters"])
def test_exact_replay_rejects_provenance_drift_before_invocation(tmp_path: Path, drift: str) -> None:
    adapter = _DirectTestAdapter()
    ledger = ModelCallLedger(tmp_path / ".sdd")
    original = ledger.invoke_adapter(
        adapter=adapter,
        capability_id="test",
        model="fake",
        input_text="input",
        parameters={"temperature": 0.2},
    )
    if drift == "model":
        adapter.model_version = "new-model-version"
    elif drift == "schema":
        adapter.parameter_schema_version = "new-schema-version"
    else:
        adapter.validate_parameters = lambda parameters: {"temperature": 0.1}
    with pytest.raises(ValueError, match="Incompatible exact replay"):
        ledger.replay_adapter(original.id, adapter=adapter)
    assert len(adapter.calls) == 1
    assert ledger.replays_of(original.id) == []


def test_reap_captures_stopped_output_before_workspace_removal(tmp_path: Path, make_task) -> None:
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(),
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="fake",
    )
    session = spawner.spawn_for_tasks([make_task(role="backend")])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = workspace / "agent.log"
    log.write_text("before stop\n")
    session.log_path = str(log)
    spawner._artifact_workdirs[session.id] = workspace
    proc = MagicMock()

    def stopped(timeout):
        log.write_text("final output at process stop\n")
        return -15

    proc.poll.return_value = None
    proc.wait.side_effect = stopped
    spawner._procs[session.id] = proc
    spawner.reap_completed_agent(session, skip_merge=True)
    assert not workspace.exists()
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None
    assert record.output_text == "final output at process stop\n"


@pytest.mark.parametrize("fails", [False, True])
def test_resume_registers_call_before_launch_and_finalizes(tmp_path: Path, make_task, fails: bool) -> None:
    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake")
    worktree = tmp_path / "preserved"
    worktree.mkdir()
    task = make_task(role="backend")
    original_spawn = adapter.spawn

    def spawn(**kwargs):
        records = ModelCallLedger(tmp_path / ".sdd").list_records()
        assert len(records) == 1
        assert records[0].status == "running"
        assert records[0].journal_entry_id == ""
        assert records[0].parameters["task_scope"] == kwargs["task_scope"]
        assert records[0].parameters["timeout_seconds"] == kwargs["timeout_seconds"]
        if fails:
            raise RuntimeError("resume launch failed")
        return original_spawn(**kwargs)

    with patch.object(adapter, "spawn", side_effect=spawn):
        if fails:
            with pytest.raises(RuntimeError, match="resume launch failed"):
                spawner.spawn_for_resume([task], worktree_path=worktree, changed_files=[])
        else:
            session = spawner.spawn_for_resume([task], worktree_path=worktree, changed_files=[])
            assert session.model_call_id
            assert {t.model_call_id for t in TraceStore(tmp_path / ".sdd" / "traces").read_by_task(task.id)} == {
                session.model_call_id
            }
            _reap_finished_test_session(spawner, session)
    records = ModelCallLedger(tmp_path / ".sdd").list_records()
    assert len(records) == 1
    assert records[0].status == ("failed" if fails else "succeeded")
    assert (
        ("resume launch failed" in records[0].error) if fails else ("agent completed cleanly" in records[0].output_text)
    )


class _LedgerTestBridge(RuntimeBridge):
    def __init__(self, workdir: Path, *, fails: bool, fallback: bool) -> None:
        super().__init__(BridgeConfig(bridge_type="fake", endpoint="", extra={"fallback_to_local": fallback}))
        self.workdir = workdir
        self.fails = fails
        self.call_id = ""

    def name(self) -> str:
        return "openclaw"

    async def spawn(self, request: SpawnRequest) -> AgentStatus:
        records = ModelCallLedger(self.workdir / ".sdd").list_records()
        assert len(records) == 1
        record = records[0]
        self.call_id = record.id
        assert record.status == "running"
        assert record.adapter_id == self.name()
        assert record.model == request.model
        assert record.parameters == {"effort": request.effort, "timeout_seconds": request.timeout_seconds}
        if self.fails:
            raise BridgeError("fake bridge launch failed")
        return AgentStatus(agent_id=request.agent_id, state=AgentState.RUNNING)

    async def status(self, agent_id: str) -> AgentStatus:
        return AgentStatus(agent_id=agent_id, state=AgentState.COMPLETED, exit_code=0)

    async def cancel(self, agent_id: str) -> None:
        pass

    async def logs(self, agent_id: str, *, tail: int | None = None) -> bytes:
        return b"bridge completed cleanly\n"


@pytest.mark.parametrize("fails,fallback", [(False, False), (True, False), (True, True)])
def test_bridge_registers_each_attempt_and_finalizes(tmp_path: Path, make_task, fails: bool, fallback: bool) -> None:
    bridge = _LedgerTestBridge(tmp_path, fails=fails, fallback=fallback)
    adapter = _SpawnOnlyTestAdapter()
    spawner = AgentSpawner(
        adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="fake", runtime_bridge=bridge
    )
    task = make_task(role="backend")
    with patch.object(adapter, "spawn", wraps=adapter.spawn) as spawn:
        if fails and not fallback:
            with pytest.raises(SpawnError, match="fake bridge launch failed"):
                spawner.spawn_for_tasks([task])
        else:
            session = spawner.spawn_for_tasks([task])
            assert session.model_call_id
            assert {t.model_call_id for t in TraceStore(tmp_path / ".sdd" / "traces").read_by_task(task.id)} == {
                session.model_call_id
            }
            if fails:
                assert session.model_call_id != bridge.call_id
            else:
                assert session.model_call_id == bridge.call_id
            _reap_finished_test_session(spawner, session)
        assert spawn.call_count == int(fails and fallback)
    records = ModelCallLedger(tmp_path / ".sdd").list_records()
    assert len(records) == (2 if fails and fallback else 1)
    bridge_record = next(record for record in records if record.id == bridge.call_id)
    assert bridge_record.status == ("failed" if fails else "succeeded")
    assert bridge_record.journal_entry_id == ""
    if fails:
        assert "fake bridge launch failed" in bridge_record.error
    if fallback:
        assert next(record for record in records if record.id != bridge.call_id).status == "succeeded"


@pytest.mark.parametrize("live_first", [False, True])
def test_durable_cost_rows_join_model_calls_without_double_charging(
    tmp_path: Path, make_task, live_first: bool
) -> None:
    from bernstein.core.orchestrator import Orchestrator

    from bernstein.core.cost.cost_tracker import CostTracker, estimate_cost
    from bernstein.core.tasks.task_lifecycle import _record_cost_and_convergence

    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="sonnet"
    )
    task = make_task(role="backend")
    session = spawner.spawn_for_tasks([task])
    session.response_profile = "terse"
    session.profile_content_sha256 = "f" * 64
    sidecar = tmp_path / ".sdd" / "runtime" / f"{session.id}.tokens"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text('{"ts": 1.0, "in": 1000, "out": 200}\n')
    expected_cost = estimate_cost("sonnet", 1000, 200)
    orch = SimpleNamespace(
        _workdir=tmp_path,
        _agents={session.id: session},
        _cost_tracker=CostTracker(run_id="join-test"),
        _config=SimpleNamespace(max_cost_per_agent=0),
        _post_bulletin=MagicMock(),
        _convergence_guard=None,
    )

    def record_live() -> None:
        Orchestrator._record_live_costs(orch)

    def record_completion() -> None:
        metrics = SimpleNamespace(tokens_prompt=1000, tokens_completion=200)
        with patch("bernstein.core.tasks.task_lifecycle.CompletionBudget"):
            _record_cost_and_convergence(orch, task, session, metrics, cost_usd=expected_cost, janitor_passed=True)

    first, second = (record_live, record_completion) if live_first else (record_completion, record_live)
    first()
    restored = CostTracker.load(tmp_path / ".sdd", "join-test")
    assert restored is not None
    assert len(restored.usages) == 1
    assert restored.usages[0].cost_tags["model_call_id"] == session.model_call_id
    orch._cost_tracker = restored
    second()
    second()
    _reap_finished_test_session(spawner, session)
    restored = CostTracker.load(tmp_path / ".sdd", "join-test")
    assert restored is not None
    assert restored.spent_usd == pytest.approx(expected_cost)
    assert len(restored.usages) == 1
    row = restored.usages[0]
    call = ModelCallLedger(tmp_path / ".sdd").get_record(row.cost_tags["model_call_id"])
    assert call is not None
    assert call.status == "succeeded"
    assert call.journal_entry_id == "" and row.task_id == task.id
    assert call.model == row.model == "sonnet"
    assert (row.input_tokens, row.output_tokens) == (1000, 200)
    if not live_first:
        assert row.cost_tags["response_profile"] == "terse"
        assert row.cost_tags["profile_content_sha256"] == "f" * 64


@pytest.mark.parametrize("live_first", [True, False])
def test_sessionless_completion_joins_the_assigned_attempt_after_restart(
    tmp_path: Path, make_task, live_first: bool
) -> None:
    _check_recovered_attempt(tmp_path, make_task, live_first=live_first, batch=False)


def test_sessionless_batch_completion_reuses_the_shared_sidecar_account(tmp_path: Path, make_task) -> None:
    _check_recovered_attempt(tmp_path, make_task, live_first=True, batch=True)


@pytest.mark.parametrize("live_first", [True, False])
def test_reaped_batch_keeps_its_primary_account_after_secondary_trace_rotation(
    tmp_path: Path, make_task, live_first: bool
) -> None:
    _check_recovered_attempt(tmp_path, make_task, live_first=live_first, batch=True, archive_trace=True)


@pytest.mark.parametrize("live_first", [True, False])
def test_reaped_batch_charges_one_runner_sidecar_when_all_trace_copies_are_archived(
    tmp_path: Path, make_task, live_first: bool
) -> None:
    _check_recovered_attempt(
        tmp_path, make_task, live_first=live_first, batch=True, archive_trace=True, archive_all=True
    )


def test_sessionless_completion_keeps_prior_usage_identity_without_dispatch_trace(tmp_path: Path, make_task) -> None:
    _check_recovered_attempt(tmp_path, make_task, live_first=True, batch=False, archive_trace=True)


def _check_recovered_attempt(
    tmp_path: Path, make_task, *, live_first: bool, batch: bool, archive_trace: bool = False, archive_all: bool = False
) -> None:
    from bernstein.core.orchestrator import Orchestrator

    from bernstein.core.cost.cost_tracker import CostTracker, estimate_cost
    from bernstein.core.observability.metric_collector import MetricsCollector
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    sdd = tmp_path / ".sdd"
    task = make_task(id="primary", role="backend")
    completed_task = make_task(id="secondary", role="backend") if batch else task
    spawner = AgentSpawner(
        _SpawnOnlyTestAdapter(), tmp_path / "templates", tmp_path, use_worktrees=False, default_model="sonnet"
    )
    session = spawner.spawn_for_tasks([task, completed_task] if batch else [task])
    completed_task.assigned_agent = session.id
    trace_store = TraceStore(sdd / "traces")
    accepted_trace = trace_store.read_for_dispatch(completed_task.id, session.id)
    assert accepted_trace is not None
    accepted_direct = sdd / "traces" / f"trace-{accepted_trace.trace_id}.json"
    spawner.reap_completed_agent(session, skip_merge=True)
    # A newer trace for the same task belongs to a different dispatch.
    other = spawner.spawn_for_tasks([completed_task])
    assert other.model_call_id != session.model_call_id
    spawner.reap_completed_agent(other, skip_merge=True)
    if archive_trace:
        traces_dir = sdd / "traces"
        if not batch:
            # Remove both copies of this single-task dispatch so this control
            # still exercises the fallback to a retained, reopened cost row.
            accepted_direct.rename(accepted_direct.with_suffix(".archived"))
        trace_log = traces_dir / f"{completed_task.id}.jsonl"
        trace_log.rename(trace_log.with_suffix(".archived"))
        if archive_all:
            for remaining in [*traces_dir.glob("trace-*.json"), *traces_dir.glob("*.jsonl")]:
                remaining.rename(remaining.with_suffix(remaining.suffix + ".archived"))
    runtime = sdd / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / f"{session.id}.tokens").write_text('{"in":1000,"out":200}\n')
    tracker_id = "reaped-attempt"
    orch = SimpleNamespace(
        _workdir=tmp_path,
        _agents={},
        _cost_tracker=CostTracker(run_id=tracker_id),
        _config=SimpleNamespace(max_cost_per_agent=0),
        _post_bulletin=MagicMock(),
        _convergence_guard=None,
    )
    collector = MetricsCollector(sdd / "metrics")
    if not batch:
        collector.start_task(completed_task.id, "backend", model="sonnet", provider="test")

    def live_sample() -> None:
        # Deliver the values captured from the live execution in either order.
        orch._agents = {session.id: session}
        Orchestrator._record_live_costs(orch)
        orch._agents = {}

    def recovered_completion() -> None:
        with (
            patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=collector),
            patch("bernstein.core.tasks.task_lifecycle.CompletionBudget"),
        ):
            _record_completion_metrics(orch, completed_task, None, True, None, None, True)

    first, second = (live_sample, recovered_completion) if live_first else (recovered_completion, live_sample)
    first()
    orch._cost_tracker = CostTracker.load(sdd, tracker_id)
    assert orch._cost_tracker is not None
    second()
    orch._cost_tracker = CostTracker.load(sdd, tracker_id)
    assert orch._cost_tracker is not None
    recovered_completion()
    restored = CostTracker.load(sdd, tracker_id)
    assert restored is not None
    assert restored.spent_usd == pytest.approx(estimate_cost("sonnet", 1000, 200))
    [row] = restored.usages
    assert (row.agent_id, row.input_tokens, row.output_tokens) == (session.id, 1000, 200)
    if archive_trace and not live_first and not row.cost_tags.get("model_call_id"):
        # No accepted trace or earlier cost row remains to identify the model.
        # For this two-task fixture both possible task indexes must be absent.
        assert not accepted_direct.exists()
        assert trace_store.read_for_dispatch(task.id, session.id) is None
        assert trace_store.read_for_dispatch(completed_task.id, session.id) is None
        assert (row.task_id, row.model) == (completed_task.id, "unknown")
    else:
        assert (row.task_id, row.model, row.cost_tags.get("model_call_id")) == (
            task.id,
            "sonnet",
            session.model_call_id,
        )
        call = ModelCallLedger(sdd).get_record(row.cost_tags["model_call_id"])
        assert call is not None and call.journal_entry_id == ""


def test_legacy_dispatch_trace_preserves_known_model_without_borrowing_another_call(tmp_path: Path, make_task) -> None:
    from bernstein.core.cost.cost_tracker import CostTracker
    from bernstein.core.observability.metric_collector import MetricsCollector
    from bernstein.core.tasks.task_lifecycle import _record_completion_metrics

    task = make_task(role="backend")
    task.assigned_agent = "legacy-agent"
    sdd = tmp_path / ".sdd"
    traces = TraceStore(sdd / "traces")
    legacy = new_trace("legacy-agent", [task.id], "backend", "sonnet", "")
    assert "model_call_id" not in legacy.to_dict()
    traces.write(legacy)
    other = new_trace("different-agent", [task.id], "backend", "opus", "")
    other.model_call_id = "unrelated-call"
    traces.write(other)
    runtime = sdd / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "legacy-agent.tokens").write_text('{"in":1000,"out":200}\n')
    orch = SimpleNamespace(_workdir=tmp_path, _cost_tracker=CostTracker(run_id="legacy"), _convergence_guard=None)
    with (
        patch("bernstein.core.tasks.task_lifecycle.get_collector", return_value=MetricsCollector(sdd / "metrics")),
        patch("bernstein.core.tasks.task_lifecycle.CompletionBudget"),
    ):
        _record_completion_metrics(orch, task, None, True, None, None, True)
    restored = CostTracker.load(sdd, "legacy")
    assert restored is not None
    [row] = restored.usages
    assert (row.agent_id, row.model, row.input_tokens, row.output_tokens) == ("legacy-agent", "sonnet", 1000, 200)
    assert "model_call_id" not in row.cost_tags


def test_archived_cost_trace_requires_one_attributable_identity(tmp_path: Path) -> None:
    from bernstein.core.tasks.task_lifecycle import _find_cost_dispatch_trace

    store = TraceStore(tmp_path)
    original = new_trace("assigned", ["first", "secondary"], "backend", "sonnet", "")
    original.model_call_id = "accepted-one"
    store.write(original)
    unrelated = new_trace("different", ["secondary"], "backend", "opus", "")
    unrelated.model_call_id = "another-agent"
    store.write(unrelated)
    (tmp_path / "secondary.jsonl").rename(tmp_path / "secondary.first-archive")
    direct = tmp_path / f"trace-{original.trace_id}.json"
    direct.rename(direct.with_suffix(".archived"))
    # Only the primary task's index still links the original batch and call.
    recovered = _find_cost_dispatch_trace(tmp_path, "secondary", "assigned")
    assert recovered is not None and recovered.model_call_id == "accepted-one"
    direct.with_suffix(".archived").rename(direct)
    (tmp_path / "first.jsonl").rename(tmp_path / "first.archived")
    recovered = _find_cost_dispatch_trace(tmp_path, "secondary", "assigned")
    assert recovered is not None and recovered.model_call_id == "accepted-one"

    contradictory = new_trace("assigned", ["other-primary", "secondary"], "backend", "opus", "")
    contradictory.model_call_id = "accepted-two"
    store.write(contradictory)
    (tmp_path / "secondary.jsonl").rename(tmp_path / "secondary.second-archive")
    assert _find_cost_dispatch_trace(tmp_path, "secondary", "assigned") is None


@pytest.mark.parametrize("fallback", [False, True])
def test_openclaw_admission_gateway_and_accepted_trace_agree_on_effective_model(
    tmp_path: Path, make_task, fallback: bool
) -> None:
    from bernstein.bridges.openclaw import OpenClawBridge
    from bernstein.bridges.openclaw_gateway import GatewayAcceptedRun

    bridge = OpenClawBridge(
        BridgeConfig(
            bridge_type="openclaw",
            endpoint="ws://fixture.invalid",
            api_key="synthetic",
            extra={"agent_id": "fixture", "model_override": "gateway-choice", "fallback_to_local": fallback},
        ),
        workdir=tmp_path,
    )
    local = _SpawnOnlyTestAdapter()
    local.model_vendor = "fixture-local-vendor"
    spawner = AgentSpawner(
        local,
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        default_model="local-choice",
        runtime_bridge=bridge,
    )
    spawner._role_model_policy = {"backend": {"endpoint": "local-profile"}}
    task = make_task(role="backend")
    task.model, task.effort = "local-choice", "max"
    captured = {}
    noticed = []
    spawner._cost_anomaly_spawn_observer = lambda _tasks, config: noticed.append((config.model, config.effort))

    async def submit(**kwargs):
        stored = ModelCallLedger(tmp_path / ".sdd").list_records()
        assert len(stored) == 1 and stored[0].status == "running"
        captured.update(kwargs)
        assert (stored[0].model, stored[0].parameters["effort"]) == (kwargs["model"], kwargs["thinking"])
        assert stored[0].parameters["timeout_seconds"] == kwargs["timeout_seconds"]
        if fallback:
            raise BridgeError("synthetic gateway refusal")
        return GatewayAcceptedRun("local-run", kwargs["session_key"], 1.0)

    with (
        patch.object(bridge._gateway, "submit_agent_run", side_effect=submit),
        patch.object(local, "spawn", wraps=local.spawn) as local_spawn,
    ):
        session = spawner.spawn_for_tasks([task])
    assert (captured["model"], captured["thinking"]) == ("gateway-choice", "xhigh")
    assert (captured["metadata"]["bernstein.model"], captured["metadata"]["bernstein.effort"]) == (
        "local-choice",
        "max",
    )
    expected = ("local-choice", "max") if fallback else ("gateway-choice", "xhigh")
    assert (session.model_config.model, session.model_config.effort) == expected
    trace = TraceStore(tmp_path / ".sdd" / "traces").read_for_dispatch(task.id, session.id)
    assert trace is not None and (trace.model, trace.effort) == expected
    assert trace.model_call_id == session.model_call_id
    from bernstein.core.orchestrator import Orchestrator

    recorder = MagicMock()
    event_source = SimpleNamespace(
        _agents={session.id: session}, _recorder=recorder, _record_mutation_capability_once=lambda _: None
    )
    Orchestrator._record_spawned_events(event_source, SimpleNamespace(spawned=[session.id]))
    event = next(call.kwargs for call in recorder.record.call_args_list if call.args == ("agent_spawned",))
    expected_adapter = local.name() if fallback else bridge.name()
    assert (event["endpoint_adapter_name"], event["endpoint_model"]) == (expected_adapter, expected[0])
    assert event["endpoint_profile_name"] == ("local-profile" if fallback else "")
    assert session.model_vendor == ("fixture-local-vendor" if fallback else "")
    assert local_spawn.call_count == int(fallback)
    assert noticed == (
        [("gateway-choice", "xhigh"), ("local-choice", "max")] if fallback else [("gateway-choice", "xhigh")]
    )
    records = ModelCallLedger(tmp_path / ".sdd").list_records()
    assert [(r.model, r.status) for r in records] == (
        [("gateway-choice", "failed"), ("local-choice", "running")] if fallback else [("gateway-choice", "running")]
    )
    assert all(not r.journal_entry_id for r in records)


def test_explicit_work_ledger_entry_hash_remains_joinable_and_legacy_pointer_stays_readable(tmp_path: Path) -> None:
    from bernstein.core.cost.model_call_ledger import begin_adapter_call
    from bernstein.core.persistence.work_ledger import WorkLedger

    work = WorkLedger.open(tmp_path / "work-ledger")
    entry = work.append(kind="model.recorded", task_id="task-1", payload={"fixture": "dispatch"})
    ledger = ModelCallLedger(tmp_path / ".sdd")
    row = begin_adapter_call(
        tmp_path / ".sdd",
        adapter=_SpawnOnlyTestAdapter(),
        capability_id="fixture",
        adapter_id="fixture",
        model="local",
        journal_entry_id=entry.entry_hash,
    )
    assert entry.entry_hash != entry.task_id and ledger.get_record(row.id).journal_entry_id == entry.entry_hash
    legacy = row.to_dict()
    legacy.update(id="historical", schema_version=1, journal_entry_id="previous-task-id")
    with ledger.path.open("a") as stream:
        stream.write(json.dumps({"kind": "model_call", "record": legacy}) + "\n")
    assert ModelCallLedger(tmp_path / ".sdd").get_record("historical").journal_entry_id == "previous-task-id"


class _NormalizingSpawn(_SpawnOnlyTestAdapter):
    def __init__(self) -> None:
        self.validations: list[dict[str, Any]] = []
        self.received: list[dict[str, Any]] = []

    def plugin_info(self):
        from bernstein.adapters.plugin_sdk import AdapterCapability

        return SimpleNamespace(capabilities=(AdapterCapability.SUPPORTS_SAMPLING_PARAMS,))

    def validate_parameters(self, parameters):
        self.validations.append(dict(parameters))
        out = {**parameters, "effort": "low", "timeout_seconds": 29, "task_scope": "small", "budget_multiplier": 2.0}
        if "top_p" in out:
            out.update(top_p=0.25, top_k=4, max_tokens=32)
        if "explicit_max_turns" in out:
            out["explicit_max_turns"] = min(6, out["explicit_max_turns"])
        return out

    def spawn(
        self,
        *,
        prompt,
        workdir,
        model_config,
        session_id,
        mcp_config=None,
        timeout_seconds=1800,
        task_scope="medium",
        budget_multiplier=1.0,
        explicit_max_turns=None,
        **kwargs,
    ):
        self.received.append(
            {
                "effort": model_config.effort,
                "timeout_seconds": timeout_seconds,
                "task_scope": task_scope,
                "budget_multiplier": budget_multiplier,
                "explicit_max_turns": explicit_max_turns,
                "mcp_config": mcp_config,
            }
        )
        return super().spawn(prompt=prompt, workdir=workdir, model_config=model_config, session_id=session_id)


@pytest.mark.parametrize("resume", [False, True])
def test_normalized_local_options_are_the_actual_fresh_or_resume_dispatch(
    tmp_path: Path, make_task, resume: bool
) -> None:
    adapter = _NormalizingSpawn()
    config = {"temperature": 0.0, "top_p": 0.75, "top_k": 8, "max_tokens": 64, "unrelated": "fixture-option"}
    spawner = AgentSpawner(
        adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local", mcp_config=config
    )
    tasks = [make_task(id="T-one"), make_task(id="T-two")]
    tasks[0].max_turns, tasks[1].max_turns = 3, 9
    if resume:
        worktree = tmp_path / "preserved-options"
        worktree.mkdir()
        session = spawner.spawn_for_resume(tasks, worktree_path=worktree, changed_files=[])
    else:
        session = spawner.spawn_for_tasks(tasks)
    assert len(adapter.validations) == len(adapter.received) == 1
    assert adapter.validations[0].get("explicit_max_turns") == 9
    opts = adapter.received[0]
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None and record.status == "running"
    expected = {
        "effort": "low",
        "timeout_seconds": 29,
        "task_scope": "small",
        "budget_multiplier": 2.0,
        "explicit_max_turns": 6,
    }
    assert {key: opts[key] for key in expected} == expected
    if not resume:
        sampling = {"temperature": 0.0, "top_p": 0.25, "top_k": 4, "max_tokens": 32}
        assert {k: opts["mcp_config"][k] for k in sampling} == sampling
        assert opts["mcp_config"]["unrelated"] == "fixture-option"
        assert config["top_p"] == 0.75
        expected.update(sampling)
    else:
        assert opts["mcp_config"] is None
    assert record.parameters == expected
    assert session.model_config.effort == "low" and session.timeout_s == 29


@pytest.mark.parametrize("mode", ["extra", "missing", "unsupported-turns"])
def test_unrepresentable_normalization_is_refused_before_row_and_launch(tmp_path: Path, make_task, mode: str) -> None:
    adapter = _SpawnOnlyTestAdapter()

    def invalid(params):
        if mode == "missing":
            return {key: value for key, value in params.items() if key != "timeout_seconds"}
        return {**params, ("extra-provider-option" if mode == "extra" else "explicit_max_turns"): 9}

    with (
        patch.object(adapter, "validate_parameters", side_effect=invalid) as validator,
        patch.object(adapter, "spawn", wraps=adapter.spawn) as launch,
    ):
        spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
        with pytest.raises(ValueError, match="dispatch"):
            spawner.spawn_for_tasks([make_task()])
    assert validator.call_count == 1 and launch.call_count == 0
    assert not ModelCallLedger(tmp_path / ".sdd").path.exists()


def test_cached_spawn_only_records_an_explicit_turn_limit_supported_by_the_inner(tmp_path: Path, make_task) -> None:
    from bernstein.adapters.caching_adapter import CachingAdapter

    inner = _SpawnOnlyTestAdapter()
    wrapped = CachingAdapter(inner, tmp_path)
    spawner = AgentSpawner(wrapped, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    task = make_task()
    task.max_turns = 11
    with patch.object(inner, "spawn", wraps=inner.spawn) as launch:
        session = spawner.spawn_for_tasks([task])
    record = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert record is not None and "explicit_max_turns" not in record.parameters
    assert launch.call_count == 1 and "explicit_max_turns" not in launch.call_args.kwargs


def test_in_process_uses_the_executing_adapter_and_only_forwarded_options(tmp_path: Path, make_task) -> None:
    class Worker(_NormalizingSpawn):
        def name(self):
            return "fixture-in-process"

        def validate_parameters(self, parameters):
            self.validations.append(dict(parameters))
            return {**parameters, "effort": "minimal", "timeout_seconds": 17, "top_p": 0.5}

    primary = _NormalizingSpawn()
    actual = Worker()
    spawner = AgentSpawner(
        primary,
        tmp_path / "templates",
        tmp_path,
        use_worktrees=False,
        backend=AgentBackend.IN_PROCESS,
        default_model="local",
        mcp_config={"temperature": 0.0, "top_p": 0.75},
    )
    assert spawner._in_process is not None
    spawner._in_process._adapter = actual
    task = make_task()
    task.max_turns = 5
    with patch.object(spawner._in_process, "run", return_value=(12345, tmp_path / "inproc.log")) as run:
        session = spawner.spawn_for_tasks([task])
    opts = run.call_args.kwargs
    stored = ModelCallLedger(tmp_path / ".sdd").get_record(session.model_call_id)
    assert stored is not None and stored.adapter_id == "fixture-in-process"
    assert len(actual.validations) == 1
    admitted = actual.validations[0]
    assert admitted.keys() == {"effort", "timeout_seconds", "temperature", "top_p"}
    assert (admitted["temperature"], admitted["top_p"]) == (0.0, 0.75)
    assert primary.validations == []
    assert stored.parameters == {"effort": "minimal", "timeout_seconds": 17, "temperature": 0.0, "top_p": 0.5}
    assert opts["model_config"].effort == session.model_config.effort == "minimal"
    assert opts["timeout_seconds"] == session.timeout_s == 17
    assert opts["mcp_config"]["top_p"] == 0.5


@pytest.mark.parametrize("supports_sampling", [True, False])
def test_validator_added_sampling_reaches_only_a_capable_transport(tmp_path: Path, make_task, supports_sampling: bool):
    from bernstein.adapters.plugin_sdk import SamplingParamsRefusal

    adapter = _NormalizingSpawn() if supports_sampling else _SpawnOnlyTestAdapter()
    with (
        patch.object(
            adapter, "validate_parameters", side_effect=lambda options: {**options, "temperature": 0.0}
        ) as validation,
        patch.object(adapter, "spawn", wraps=adapter.spawn) as launch,
    ):
        spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
        ledger = ModelCallLedger(tmp_path / ".sdd")
        if supports_sampling:
            session = spawner.spawn_for_tasks([make_task()])
            record = ledger.get_record(session.model_call_id)
            assert record is not None and record.parameters["temperature"] == 0.0
            assert launch.call_args.kwargs["mcp_config"] == {"temperature": 0.0}
        else:
            with pytest.raises(SamplingParamsRefusal):
                spawner.spawn_for_tasks([make_task()])
            assert not ledger.path.exists()
            launch.assert_not_called()
    validation.assert_called_once()


def test_wrapped_explicit_limit_is_validated_against_operator_cap(tmp_path: Path, make_task) -> None:
    from bernstein.adapters.caching_adapter import CachingAdapter

    inner = _NormalizingSpawn()
    wrapped = CachingAdapter(inner, tmp_path)
    spawner = AgentSpawner(wrapped, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    task = make_task()
    task.max_turns = 9
    with patch.object(inner, "validate_parameters", side_effect=lambda options: {**options, "explicit_max_turns": 12}):
        with pytest.raises(ValueError, match="task cap"):
            spawner.spawn_for_tasks([task])
    ledger = ModelCallLedger(tmp_path / ".sdd")
    assert not ledger.path.exists() and not inner.received
    session = spawner.spawn_for_tasks([task])
    row = ledger.get_record(session.model_call_id)
    assert row is not None and row.parameters["explicit_max_turns"] == inner.received[0]["explicit_max_turns"] == 6


@pytest.mark.parametrize(
    ("route", "normalized_timeout"),
    [("fresh", 29), ("resume", 29), ("fresh", None), ("resume", None), ("fresh", 0), ("alternate", 41)],
)
def test_registered_timeout_matches_adapter_and_reopened_ledger(
    tmp_path: Path, make_task, route: str, normalized_timeout: int | None
) -> None:
    from tests.unit.test_cost_anomaly_lifecycle_regressions import _spawn
    from tests.unit.test_task_lifecycle import _claim_orch

    class TimeoutAdapter(_NormalizingSpawn):
        def validate_parameters(self, parameters):
            self.validations.append(dict(parameters))
            if normalized_timeout is None:
                return dict(parameters)
            # The accepted alternate has its own timeout, distinct from the primary's.
            value = normalized_timeout if len(self.validations) == 1 else normalized_timeout + 1
            return {**parameters, "timeout_seconds": value}

        def kill(self, pid):
            # The fake PID must never reach the real process-group reaper.
            self.killed.append(pid)
            return ProcessReapReceipt(pid, "test", "test", True, False, 0.0, confirmed_dead=True)

        killed: ClassVar[list[int]] = []

    adapter = TimeoutAdapter()
    orch = _claim_orch(tmp_path)
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    spawner.set_max_agent_runtime_s(orch._config.max_agent_runtime_s)
    orch._spawner = spawner
    task = make_task()
    batch_timeout = spawner._resolve_spawn_timeout([task])
    if route == "resume":
        worktree = tmp_path / "preserved"
        worktree.mkdir()
        orch._preserved_worktrees[task.id] = worktree

    with ExitStack() as stack:
        if route == "alternate":
            orch._config.ab_test = True
            stack.enter_context(
                patch("bernstein.core.ab_test_results.model_for_task", side_effect=lambda _, primary, alt: alt)
            )
        result = _spawn(orch, task)

    assert len(result.spawned) == 1, result.errors
    assert list(orch._agents) == result.spawned
    assert adapter.killed == ([12345] if route == "alternate" else [])
    registered = orch._agents[result.spawned[0]]
    row = ModelCallLedger(tmp_path / ".sdd").get_record(registered.model_call_id)
    assert row is not None and row.model == registered.model_config.model
    expected = batch_timeout if normalized_timeout is None else normalized_timeout + int(route == "alternate")
    assert len(adapter.validations) == len(adapter.received) == (2 if route == "alternate" else 1)
    assert row.parameters["timeout_seconds"] == adapter.received[-1]["timeout_seconds"] == expected
    assert registered.timeout_s == expected


def _run_ab_swap(tmp_path: Path, make_task, *, alternate_error=None, kill_error=None):
    """Spawn one A/B task that is routed to the alternate model."""
    from tests.unit.test_cost_anomaly_lifecycle_regressions import _spawn
    from tests.unit.test_task_lifecycle import _claim_orch

    orch = _claim_orch(tmp_path)
    orch._config.ab_test = True
    orch._ab_split_tracker = {}
    task = make_task()
    primary = AgentSession(id="primary", role=task.role, task_ids=[task.id], model_config=ModelConfig("local", "low"))
    alternate = AgentSession(id="alternate", role=task.role, task_ids=[task.id], model_config=ModelConfig("alt", "low"))
    orch._spawner.spawn_for_tasks.side_effect = [primary, alternate_error or alternate]
    orch._spawner.kill.side_effect = kill_error
    with patch("bernstein.core.ab_test_results.model_for_task", return_value="alt"):
        result = _spawn(orch, task)
    return orch, task, primary, alternate, result


def test_alternate_spawn_stops_the_primary_and_takes_the_batch(tmp_path: Path, make_task) -> None:
    from bernstein.core.tasks.task_lifecycle import _batch_timeout_seconds

    orch, task, primary, alternate, result = _run_ab_swap(tmp_path, make_task)
    assert result.spawned == [alternate.id] and set(orch._agents) == {alternate.id}
    assert alternate.timeout_s == _batch_timeout_seconds([task], orch._config.max_agent_runtime_s)
    orch._spawner.kill.assert_called_once_with(primary)
    orch._spawner.cleanup_worktree.assert_called_once_with(primary.id)
    assert orch._task_to_session == {task.id: alternate.id}
    assert orch._ab_split_tracker == {task.id: "alt"}


def test_primary_that_cannot_be_stopped_stays_tracked_without_the_task(tmp_path: Path, make_task) -> None:
    orch, task, primary, alternate, result = _run_ab_swap(tmp_path, make_task, kill_error=OSError("no"))
    assert result.spawned == [alternate.id]
    assert orch._agents == {primary.id: primary, alternate.id: alternate}
    assert primary.task_ids == [] and primary.timeout_s is not None
    orch._spawner.cleanup_worktree.assert_not_called()
    assert orch._task_to_session == {task.id: alternate.id}


def test_failed_alternate_spawn_keeps_the_primary(tmp_path: Path, make_task) -> None:
    orch, task, primary, _, result = _run_ab_swap(tmp_path, make_task, alternate_error=RuntimeError("no"))
    assert result.spawned == [primary.id] and set(orch._agents) == {primary.id}
    orch._spawner.kill.assert_not_called()
    assert orch._ab_split_tracker == {task.id: "local"}


def test_resumed_agent_is_not_replaced_by_the_ab_split(tmp_path: Path, make_task) -> None:
    from tests.unit.test_cost_anomaly_lifecycle_regressions import _spawn
    from tests.unit.test_task_lifecycle import _claim_orch

    orch = _claim_orch(tmp_path)
    orch._config.ab_test = True
    task = make_task()
    orch._preserved_worktrees[task.id] = tmp_path
    resumed = AgentSession(id="resumed", role=task.role, task_ids=[task.id], model_config=ModelConfig("local", "low"))
    orch._spawner.spawn_for_resume.return_value = resumed
    with patch("bernstein.core.ab_test_results.model_for_task", return_value="alt"):
        result = _spawn(orch, task)
    assert result.spawned == [resumed.id] and set(orch._agents) == {resumed.id}
    orch._spawner.spawn_for_tasks.assert_not_called()


@pytest.mark.parametrize(
    "timeout", [0.5, 1.0, float("nan"), float("inf"), True], ids=["fraction", "float", "nan", "infinite", "boolean"]
)
def test_normalized_timeout_must_fit_the_integer_watchdog_before_admission(tmp_path: Path, make_task, timeout) -> None:
    adapter = _NormalizingSpawn()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    with patch.object(
        adapter, "validate_parameters", side_effect=lambda values: {**values, "timeout_seconds": timeout}
    ) as validate:
        with pytest.raises(ValueError, match="timeout_seconds"):
            spawner.spawn_for_tasks([make_task()])
    validate.assert_called_once()
    assert not adapter.received and not ModelCallLedger(tmp_path / ".sdd").path.exists()
