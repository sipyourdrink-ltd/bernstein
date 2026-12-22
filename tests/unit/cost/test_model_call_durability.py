"""Durable model-call admission, retryable finalization, and session cleanup."""

from __future__ import annotations

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, local
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bernstein.core.models import AgentSession, ModelConfig
from bernstein.core.spawner import AgentSpawner

from bernstein.core.agents import agent_lifecycle, spawner_core
from bernstein.core.cost import model_call_ledger
from bernstein.core.cost.model_call_ledger import ModelCallLedger

CALL = {"capability_id": "test.lookup", "adapter_id": "fixture", "model": "local"}


def test_direct_and_replay_are_durable_when_adapter_runs(tmp_path: Path) -> None:
    ledger = ModelCallLedger(tmp_path)
    observed = []

    def observe(**kwargs: object) -> str:
        observed.append([(r.id, r.status, r.replay_of) for r in ModelCallLedger(tmp_path).list_records()])
        return "fixture output"

    adapter = SimpleNamespace(name=lambda: "fixture", invoke=observe)
    original = ledger.invoke_adapter(adapter=adapter, capability_id="test.lookup", model="local", input_text="hello")
    replay = ledger.replay_adapter(original.id, adapter=adapter)
    assert replay is not None
    assert observed == [
        [(original.id, "running", "")],
        [(original.id, "succeeded", ""), (replay.id, "running", original.id)],
    ]


def test_open_failure_blocks_provider_and_never_publishes_a_record(tmp_path: Path) -> None:
    ledger = ModelCallLedger(tmp_path)
    ledger.path.mkdir(parents=True)
    provider = Mock(return_value="fixture output")
    with pytest.raises(OSError):
        ledger.invoke(**CALL, call=provider)
    provider.assert_not_called()
    with pytest.raises(OSError):
        ledger.begin_call(**CALL)
    ledger.path.rmdir()
    assert ledger.list_records() == []
    assert ModelCallLedger(tmp_path).list_records() == []


def test_failed_terminal_sync_preserves_durable_running_row_and_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = ModelCallLedger(tmp_path)
    running = ledger.begin_call(**CALL)
    before = ledger.path.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(os, "fsync", Mock(side_effect=[OSError("fixture sync failure"), None]))
        with pytest.raises(OSError, match="fixture sync failure") as failure:
            ledger.finalize_call(running.id, output_text="complete")
    assert any(running.id in note for note in failure.value.__notes__)
    assert ledger.path.read_bytes() == before
    assert ledger.get_record(running.id) == running
    assert ModelCallLedger(tmp_path).get_record(running.id) == running
    terminal = ledger.finalize_call(running.id, output_text="complete")
    assert terminal is not None and terminal.status == "succeeded"
    assert terminal.output_text == "complete"
    assert ledger.finalize_call(running.id) == terminal
    assert len(ledger.path.read_text().splitlines()) == 2


def test_append_failure_never_publishes_terminal_or_refusal_in_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = ModelCallLedger(tmp_path)
    running = ledger.begin_call(**CALL)
    with monkeypatch.context() as m:
        m.setattr(ledger, "_append_row", Mock(side_effect=OSError("append unavailable")))
        with pytest.raises(OSError, match="append unavailable"):
            ledger.finish_call(running, output_text="complete")
        assert ledger.get_record(running.id) == running
        with pytest.raises(OSError, match="append unavailable"):
            ledger.transition(running, "pending")
        assert ledger.refusals() == []
    assert ledger.finalize_call(running.id, error="unable to complete").status == "failed"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_prompt_output_file_owner_only_for_created_and_preexisting_ledger(tmp_path: Path) -> None:
    ledger = ModelCallLedger(tmp_path)
    previous = os.umask(0o022)
    try:
        running = ledger.begin_call(**CALL, input_text="fixture input")
        assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
        ledger.path.chmod(0o644)
        ledger.finish_call(running, output_text="fixture output")
        assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    finally:
        os.umask(previous)


def test_direct_interruption_is_recorded_and_reraised(tmp_path: Path) -> None:
    ledger = ModelCallLedger(tmp_path)
    with pytest.raises(KeyboardInterrupt, match="fixture interruption"):
        ledger.invoke(**CALL, call=Mock(side_effect=KeyboardInterrupt("fixture interruption")))
    records = ModelCallLedger(tmp_path).list_records()
    assert len(records) == 1
    assert records[0].status == "failed"
    assert "fixture interruption" in records[0].error


@pytest.mark.parametrize("failure", [OSError("fixture storage unavailable"), ValueError("invalid historical row")])
def test_dead_agent_ledger_error_keeps_orphan_recovery_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    ledger = ModelCallLedger(tmp_path / ".sdd")
    call = ledger.begin_call(**CALL)
    session = AgentSession(
        id="fixture-worker",
        role="backend",
        task_ids=["a", "b"],
        model_config=ModelConfig("local", "high"),
        exit_code=7,
        model_call_id=call.id,
    )
    orch = SimpleNamespace(
        _workdir=tmp_path,
        _spawner=Mock(),
        _agent_failure_timestamps={},
        _crash_counts={},
        _signal_mgr=Mock(),
        _rate_limit_tracker=None,
    )
    for name in (
        "_capture_agent_crash",
        "_propagate_abort_to_children",
        "_release_file_ownership",
        "_release_task_to_session",
        "_preserve_runner_logs",
        "_maybe_preserve_worktree",
    ):
        monkeypatch.setattr(agent_lifecycle, name, Mock())
    checkpoint, orphan, dispose = Mock(), Mock(), Mock()
    monkeypatch.setattr(agent_lifecycle, "_write_retry_checkpoint", checkpoint)
    monkeypatch.setattr(agent_lifecycle, "_handle_orphaned_task_guarded", orphan)
    monkeypatch.setattr(agent_lifecycle, "_dispose_dead_worktree", dispose)
    with monkeypatch.context() as m:
        m.setattr(ModelCallLedger, "_append_row", Mock(side_effect=failure))
        agent_lifecycle._handle_dead_agent(orch, session, {})
    checkpoint.assert_called_once_with(orch, session, detector="crash")
    assert [c.args[1] for c in orphan.call_args_list] == session.task_ids
    dispose.assert_called_once_with(orch, session, reason="dead_agent")
    orch._signal_mgr.clear_signals.assert_called_once_with(session.id)
    assert call.id in caplog.text
    assert ModelCallLedger(tmp_path / ".sdd").get_record(call.id) == call
    assert ledger.finalize_call(call.id, error="process exited").status == "failed"


def test_spawn_admission_io_error_releases_reservation_before_adapter_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_task, mock_adapter_factory
) -> None:
    adapter = mock_adapter_factory()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    release = Mock(wraps=spawner._release_warm_pool_slot)
    monkeypatch.setattr(spawner, "_release_warm_pool_slot", release)
    monkeypatch.setattr(ModelCallLedger, "_append_row", Mock(side_effect=OSError("fixture admission failure")))
    with pytest.raises(OSError, match="fixture admission failure"):
        spawner.spawn_for_tasks([make_task(role="backend")])
    adapter.spawn.assert_not_called()
    release.assert_called_once()
    assert ModelCallLedger(tmp_path / ".sdd").list_records() == []


def test_failed_provider_remains_primary_when_terminal_write_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = ModelCallLedger(tmp_path)

    def unavailable() -> str:
        monkeypatch.setattr(ledger, "_append_row", Mock(side_effect=OSError("fixture storage unavailable")))
        raise ValueError("fixture provider error")

    with pytest.raises(ValueError, match="fixture provider error"):
        ledger.invoke(**CALL, call=unavailable)
    (record,) = ModelCallLedger(tmp_path).list_records()
    assert record.status == "running"
    assert record.id in caplog.text


def test_partial_terminal_write_restores_jsonl_before_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = ModelCallLedger(tmp_path)
    running = ledger.begin_call(**CALL)
    before = ledger.path.read_bytes()
    write = os.write

    def short_write(fd: int, data: bytes) -> int:
        return write(fd, data[:5])

    with monkeypatch.context() as m:
        m.setattr(os, "write", short_write)
        with pytest.raises(OSError):
            ledger.finish_call(running, output_text="fixture")
    assert ledger.path.read_bytes() == before
    assert ledger.get_record(running.id) == running
    assert ledger.finalize_call(running.id, output_text="fixture").status == "succeeded"


def test_fresh_reader_waits_for_rollback_before_caching_a_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = ModelCallLedger(tmp_path)
    running = ledger.begin_call(**CALL)
    sync_started, reader_started, finish_sync = Event(), Event(), Event()
    role = local()
    original_sync = os.fsync
    lock = model_call_ledger.cross_process_lock

    def transient_sync(fd: int) -> None:
        if getattr(role, "writer", False) and not sync_started.is_set():
            sync_started.set()
            if not finish_sync.wait(5):
                raise RuntimeError("timed out waiting for reader")
            raise OSError("fixture failed sync")
        original_sync(fd)

    @contextmanager
    def observed_lock(path: Path):
        if getattr(role, "reader", False):
            reader_started.set()
        with lock(path):
            yield

    def finalize():
        role.writer = True
        return ledger.finish_call(running, output_text="fixture output")

    def read():
        role.reader = True
        return ModelCallLedger(tmp_path).get_record(running.id)

    monkeypatch.setattr(os, "fsync", transient_sync)
    monkeypatch.setattr(model_call_ledger, "cross_process_lock", observed_lock)
    with ThreadPoolExecutor(max_workers=2) as workers:
        write_result = workers.submit(finalize)
        try:
            assert sync_started.wait(5)
            read_result = workers.submit(read)
            assert reader_started.wait(5)
        finally:
            finish_sync.set()
        with pytest.raises(OSError, match="fixture failed sync"):
            write_result.result(timeout=5)
        assert read_result.result(timeout=5) == running


def test_existing_ledger_snapshot_can_be_inspected_without_creating_a_lock(tmp_path: Path) -> None:
    live = ModelCallLedger(tmp_path / "live")
    running = live.begin_call(**CALL)
    frozen = ModelCallLedger(tmp_path / "snapshot")
    frozen.path.parent.mkdir(parents=True)
    frozen.path.write_bytes(live.path.read_bytes())
    assert frozen.get_record(running.id) == running
    assert list(frozen.path.parent.iterdir()) == [frozen.path]


@pytest.mark.parametrize(
    ("workspace", "reject_parameters"),
    [("warm", False), ("cold", False), ("shared_fallback", False), ("warm", True)],
)
def test_admission_failure_returns_the_allocated_worktree_to_its_owner(
    tmp_path: Path,
    make_task,
    mock_adapter_factory,
    monkeypatch: pytest.MonkeyPatch,
    workspace: str,
    reject_parameters: bool,
) -> None:
    from bernstein.core.worktree import WorktreeError

    adapter = mock_adapter_factory()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    spawner._use_worktrees = True
    manager = Mock()
    checkout = tmp_path / "prepared"
    checkout.mkdir()
    manager.create.return_value = checkout
    spawner._worktree_managers[tmp_path.resolve()] = manager
    monkeypatch.setattr(spawner, "_worktree_manager_for_repo", Mock(return_value=manager))
    monkeypatch.setattr(spawner_core, "needs_git_worktree", lambda _: True)
    if workspace == "warm":
        pool = Mock()
        pool.claim_slot.return_value = SimpleNamespace(slot_id="warm-1", worktree_path=str(checkout))
        spawner._warm_pool = pool
    elif workspace == "shared_fallback":
        manager.create.side_effect = WorktreeError("fixture checkout unavailable")
    if reject_parameters:
        monkeypatch.setattr(adapter, "validate_parameters", Mock(side_effect=ValueError("fixture admission failure")))
    else:
        monkeypatch.setattr(ModelCallLedger, "_append_row", Mock(side_effect=OSError("fixture admission failure")))
    with pytest.raises(ValueError if reject_parameters else OSError, match="fixture admission failure"):
        spawner.spawn_for_tasks([make_task(role="backend")])
    adapter.spawn.assert_not_called()
    if workspace == "warm":
        pool.release_slot.assert_called_once_with("warm-1")
        manager.create.assert_not_called()
    if workspace == "cold":
        manager.cleanup.assert_called_once()
    else:
        manager.cleanup.assert_not_called()
    assert spawner._warm_pool_entries == {}
    assert spawner._worktree_paths == {}
    assert spawner._worktree_roots == {}


def test_resume_restores_preserved_worktree_if_terminal_storage_fails(
    tmp_path: Path, make_task, mock_adapter_factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = mock_adapter_factory()
    spawner = AgentSpawner(adapter, tmp_path / "templates", tmp_path, use_worktrees=False, default_model="local")
    preserved, adopted = tmp_path / "preserved", tmp_path / "adopted"
    preserved.mkdir()
    adopted.mkdir()
    owner = Mock()
    owner.owns.return_value = True
    owner.adopt.side_effect = [adopted, preserved]
    spawner._worktree_managers[tmp_path.resolve()] = owner

    def fail_launch(**kwargs):
        monkeypatch.setattr(ModelCallLedger, "_append_row", Mock(side_effect=OSError("fixture terminal failure")))
        raise RuntimeError("fixture adapter unavailable")

    adapter.spawn.side_effect = fail_launch
    with pytest.raises(RuntimeError, match="fixture adapter unavailable"):
        spawner.spawn_for_resume([make_task(role="backend")], worktree_path=preserved, changed_files=[])
    assert len(owner.adopt.call_args_list) == 2
    assert owner.adopt.call_args_list[1].args == (adopted, preserved.name)
    (running,) = ModelCallLedger(tmp_path / ".sdd").list_records()
    assert running.id in caplog.text and running.status == "running"


def test_forced_stop_keeps_team_cleanup_when_ledger_write_fails(
    tmp_path: Path, mock_adapter_factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = ModelCallLedger(tmp_path / ".sdd")
    running = ledger.begin_call(**CALL)
    spawner = AgentSpawner(mock_adapter_factory(), tmp_path / "templates", tmp_path, use_worktrees=False)
    session = AgentSession(
        id="fixture-worker",
        role="backend",
        model_config=ModelConfig("local", "high"),
        task_ids=[],
        model_call_id=running.id,
    )
    team, fail = Mock(), Mock(side_effect=OSError("fixture storage unavailable"))
    monkeypatch.setattr(spawner_core, "TeamStateStore", Mock(return_value=team))
    monkeypatch.setattr(ModelCallLedger, "_append_row", fail)
    spawner._transition_to_dead(session, "fixture stop", "fixture stop")
    team.on_kill.assert_called_once_with(session.id)
    assert session.status == "dead" and running.id in caplog.text
    assert ModelCallLedger(tmp_path / ".sdd").get_record(running.id) == running


@pytest.mark.parametrize("suffix", [b"", b'\n{"incomplete"'])
def test_new_admission_round_trips_after_unterminated_history(tmp_path: Path, suffix: bytes) -> None:
    ledger = ModelCallLedger(tmp_path)
    first = ledger.invoke(**CALL, call=lambda: "first")
    ledger.path.write_bytes(ledger.path.read_bytes().rstrip(b"\n") + suffix)
    states = []

    def second_call() -> str:
        states.extend((r.id, r.status) for r in ModelCallLedger(tmp_path).list_records())
        return "second"

    second = ledger.invoke(**CALL, call=second_call)
    assert states == [(first.id, "succeeded"), (second.id, "running")]
    assert ModelCallLedger(tmp_path).list_records() == [first, second]


@pytest.mark.parametrize("failed_sync", ["file", "directory"])
def test_first_sync_failure_blocks_the_provider_and_admission_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_sync: str
) -> None:
    if failed_sync == "directory" and os.name != "posix":
        pytest.skip("directory fsync is a POSIX durability boundary")
    ledger = ModelCallLedger(tmp_path / ".sdd")
    provider = Mock(return_value="fixture output")
    sync = os.fsync
    failed = False

    def transient_failure(fd: int) -> None:
        nonlocal failed
        target_is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if not failed and target_is_directory == (failed_sync == "directory"):
            failed = True
            raise OSError("fixture admission sync failure")
        sync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", transient_failure)
        with pytest.raises(OSError, match="fixture admission sync failure"):
            ledger.invoke(**CALL, call=provider)
    provider.assert_not_called()
    assert ledger.list_records() == ModelCallLedger(tmp_path / ".sdd").list_records() == []
    assert ledger.path.read_bytes() == b""
    assert ledger.invoke(**CALL, call=provider).status == "succeeded"
    provider.assert_called_once_with()
