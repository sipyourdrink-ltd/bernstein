"""Integration tests for the WorkflowRunner.

Covers linear / fan-out / loop / fresh-context / interactive node
behaviour, plus end-to-end agent dispatch through a real
:class:`AgentSpawner` backed by the fake-CLI fixture.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import ModelConfig
from bernstein.core.spawner import AgentSpawner

from bernstein.adapters.base import DEFAULT_TIMEOUT_SECONDS, CLIAdapter, SpawnResult
from bernstein.core.persistence.workspace import grant_workspace_trust
from bernstein.core.workflows import (
    NodeStatus,
    WorkflowExecution,
    WorkflowRunner,
    WorkflowSpec,
    load_workflow_spec_from_text,
)
from bernstein.core.workflows.workflow_runner import (
    NodeExecution,
    load_node_state,
    record_node_state,
    record_spec_snapshot,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runner_workdir(tmp_path: Path) -> Path:
    """Provide a clean, trusted working directory for command nodes."""
    workdir = tmp_path / "run"
    workdir.mkdir()
    grant_workspace_trust(workdir)
    return workdir


@pytest.fixture
def captured_audit() -> tuple[list[tuple[str, str, dict[str, Any]]], Callable[..., None]]:
    """Provide an in-memory audit emitter for assertions."""
    log: list[tuple[str, str, dict[str, Any]]] = []

    def _emit(event_type: str, resource_id: str, details: dict[str, Any]) -> None:
        log.append((event_type, resource_id, details.copy()))

    return log, _emit


def _wait_for_pid(pid_file: Path, *, timeout: float = 30.0) -> int:
    """Wait until a child script has written its PID as one newline-terminated line."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            text = pid_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = None
        if text is not None and text.endswith("\n"):
            return int(text)
        if time.monotonic() >= deadline:
            state = "is missing" if text is None else f"holds an incomplete line {text!r}"
            raise AssertionError(f"child did not write its PID within {timeout}s: {pid_file.name} {state}")
        time.sleep(0.01)


def _hold_timeout_until_pid(monkeypatch: pytest.MonkeyPatch, pid_file: Path) -> list[float]:
    """Keep a command node from timing out before its child has written its PID.

    The runner's deadline is not changed. Returns a list that receives the time
    at which the PID was available.
    """
    real_wait = WorkflowRunner._wait_for_command_completion
    ready_at: list[float] = []

    def _wait(self: WorkflowRunner, proc: Any, out_t: Any, err_t: Any, **kw: Any) -> None:
        _wait_for_pid(pid_file)
        ready_at.append(time.monotonic())
        real_wait(self, proc, out_t, err_t, **kw)

    monkeypatch.setattr(WorkflowRunner, "_wait_for_command_completion", _wait)
    return ready_at


def _build_runner(
    *,
    workdir: Path,
    audit: Callable[..., None] | None = None,
    spawner: AgentSpawner | None = None,
) -> WorkflowRunner:
    """Construct a runner with the supplied workdir/audit."""
    return WorkflowRunner(spawner=spawner, workdir=workdir, audit_emitter=audit)


def _spec_from(text: str) -> WorkflowSpec:
    """Load a manifest from inline YAML text."""
    return load_workflow_spec_from_text(text)


# ---------------------------------------------------------------------------
# Linear command-only DAG
# ---------------------------------------------------------------------------


def test_linear_command_dag_runs_each_node_once(runner_workdir: Path) -> None:
    """A simple linear DAG of command nodes runs in order, all green."""
    spec = _spec_from(
        """
name: linear-cmds
description: "Three echo steps"
version: "1.0.0"
nodes:
  - id: first
    command: "echo first > stage1.txt"
  - id: second
    depends_on: [first]
    command: "echo second > stage2.txt"
  - id: third
    depends_on: [second]
    command: "echo third > stage3.txt"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    assert execution.succeeded is True
    assert [n.node_id for n in execution.nodes] == ["first", "second", "third"]
    assert all(n.iterations == 1 for n in execution.nodes)
    assert (runner_workdir / "stage1.txt").read_text().strip() == "first"
    assert (runner_workdir / "stage3.txt").read_text().strip() == "third"


def test_failing_command_fails_run_and_skips_downstream(runner_workdir: Path) -> None:
    """A failing node aborts the DAG; downstream nodes are SKIPPED."""
    spec = _spec_from(
        """
name: fail-fast
description: "Middle step exits non-zero"
version: "1.0.0"
nodes:
  - id: ok
    command: "true"
  - id: bad
    depends_on: [ok]
    command: "exit 7"
  - id: never
    depends_on: [bad]
    command: "echo nope > shouldnt-exist.txt"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    by_id = {n.node_id: n for n in execution.nodes}
    assert execution.succeeded is False
    assert by_id["ok"].status == NodeStatus.SUCCESS
    assert by_id["bad"].status == NodeStatus.FAILED
    assert by_id["bad"].exit_code == 7
    assert by_id["never"].status == NodeStatus.SKIPPED
    assert not (runner_workdir / "shouldnt-exist.txt").exists()


def test_run_dispatches_nothing_in_layers_after_an_abort(runner_workdir: Path) -> None:
    """After a failure, later layers are skipped once and never dispatched, even off a green branch.

    ``after-cmd`` and ``after-agent`` depend only on the passing ``ok`` node, so only the run-wide
    abort can stop them; ``deeper`` checks that the abort holds for every remaining layer.
    """
    spawned: list[str] = []

    class CountingSpawner:
        """Records every dispatch; none may happen after the abort."""

        def spawn_for_tasks(self, tasks: list[Any]) -> Any:
            spawned.append(tasks[0].id)
            session = MagicMock()
            session.id = f"sess-{len(spawned)}"
            return session

    spec = _spec_from(
        """
name: abort-later-layers
description: "A failure in layer 1 must stop every later layer"
version: "1.0.0"
nodes:
  - id: bad
    command: "exit 1"
  - id: ok
    command: "true"
  - id: after-cmd
    depends_on: [ok]
    command: "echo ran > after-cmd.txt"
  - id: after-agent
    depends_on: [ok]
    agent: backend
    prompt: "must never be dispatched"
  - id: deeper
    depends_on: [after-cmd]
    command: "echo ran > deeper.txt"
"""
    )
    runner = WorkflowRunner(spawner=CountingSpawner(), workdir=runner_workdir)  # type: ignore[arg-type]
    execution = runner.run(spec, run_id="abort-later-layers")

    reported = [n.node_id for n in execution.nodes]
    assert sorted(reported) == ["after-agent", "after-cmd", "bad", "deeper", "ok"], reported
    by_id = {n.node_id: n for n in execution.nodes}
    assert execution.succeeded is False
    assert by_id["bad"].status == NodeStatus.FAILED
    assert by_id["ok"].status == NodeStatus.SUCCESS
    for node_id in ("after-cmd", "after-agent", "deeper"):
        assert by_id[node_id].status == NodeStatus.SKIPPED, node_id
        assert by_id[node_id].condition_skipped is False, node_id
        persisted = load_node_state(runner_workdir, "abort-later-layers", node_id)
        assert persisted is None or persisted["status"] != NodeStatus.SUCCESS.value, node_id
    assert not (runner_workdir / "after-cmd.txt").exists()
    assert not (runner_workdir / "deeper.txt").exists()
    assert spawned == []


# ---------------------------------------------------------------------------
# Conditional `when` gating (#4464)
# ---------------------------------------------------------------------------


def test_when_false_skips_node_without_failing_the_run(runner_workdir: Path) -> None:
    """A false `when` predicate skips its node but doesn't abort the DAG."""
    spec = _spec_from(
        """
name: conditional-skip
description: "A gated node whose predicate never passes"
version: "1.0.0"
nodes:
  - id: setup
    command: "true"
  - id: gated
    depends_on: [setup]
    command: "echo should-not-run > gated.txt"
    when: "false"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    by_id = {n.node_id: n for n in execution.nodes}
    assert by_id["setup"].status == NodeStatus.SUCCESS
    assert by_id["gated"].status == NodeStatus.SKIPPED
    assert by_id["gated"].condition_skipped is True
    assert execution.succeeded is True
    assert not (runner_workdir / "gated.txt").exists()


@pytest.mark.parametrize(("resume", "windows"), [(False, False), (True, False), (False, True)])
def test_when_timeout_fails_node_and_skips_dependants(runner_workdir: Path, resume: bool, windows: bool) -> None:
    spec = _spec_from(
        """
name: when-deadline
description: "Check a timed-out condition"
version: "1.0.0"
nodes:
  - id: conditional
    command: "true"
    when: "test -f ready"
  - id: downstream
    command: "true"
    depends_on: [conditional]
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    run_id = "when-deadline-test"
    process = MagicMock(pid=12345)
    process.communicate.side_effect = subprocess.TimeoutExpired("test -f ready", 30)
    with (
        patch("bernstein.core.workflows.workflow_runner.IS_WINDOWS", windows),
        patch("bernstein.core.workflows.workflow_runner.subprocess.Popen") as popen,
        patch("bernstein.core.workflows.workflow_runner.kill_process_group", return_value=not windows) as kill_group,
    ):
        popen.return_value.__enter__.return_value = process
        if resume:
            record_spec_snapshot(runner_workdir, run_id, spec)
            execution = runner.resume(spec, run_id=run_id)
        else:
            execution = runner.run(spec, run_id=run_id)

    popen.assert_called_once()
    assert popen.call_args.args == ("test -f ready",)
    assert popen.call_args.kwargs["stdout"] == (subprocess.DEVNULL if windows else subprocess.PIPE)
    assert popen.call_args.kwargs["start_new_session"] is not windows
    process.communicate.assert_called_once_with(timeout=30)
    kill_group.assert_called_once_with(process.pid, sig=9)
    assert process.kill.called is windows
    assert not execution.succeeded
    assert [node.status for node in execution.nodes] == [NodeStatus.FAILED, NodeStatus.SKIPPED]
    failure = execution.nodes[0]
    assert failure.error == "when predicate timed out after 30s"
    assert not failure.condition_skipped
    persisted = load_node_state(runner_workdir, run_id, "conditional")
    assert persisted is not None and persisted["status"] == NodeStatus.FAILED


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX shell background syntax")
def test_when_waits_for_background_output_before_dispatch(runner_workdir: Path) -> None:
    spec = _spec_from(
        """
name: when-background
description: "Wait for a condition's output producer"
version: "1.0.0"
nodes:
  - id: conditional
    command: "test -f ready"
    when: "(sleep 0.1; touch ready) &"
"""
    )

    execution = _build_runner(workdir=runner_workdir).run(spec)

    assert execution.succeeded
    assert (runner_workdir / "ready").is_file()


def test_when_true_runs_the_node_normally(runner_workdir: Path) -> None:
    """A passing `when` predicate behaves like an ungated node."""
    spec = _spec_from(
        """
name: conditional-run
description: "A gated node whose predicate always passes"
version: "1.0.0"
nodes:
  - id: gated
    command: "echo ran > gated.txt"
    when: "true"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    gated = execution.nodes[0]
    assert gated.status == NodeStatus.SUCCESS
    assert gated.condition_skipped is False
    assert (runner_workdir / "gated.txt").read_text().strip() == "ran"


def test_downstream_of_a_condition_skipped_node_still_runs(runner_workdir: Path) -> None:
    """A node depending on a condition-skipped node is not itself blocked.

    This is what distinguishes `when: false` from a failed dependency: the
    node was intentionally not needed, not aborted, so anything downstream
    that only needed the DAG to *reach* this point still proceeds.
    """
    spec = _spec_from(
        """
name: skip-does-not-cascade
description: "review -> gated revise -> verify, revise's `when` is false"
version: "1.0.0"
nodes:
  - id: review
    command: "true"
  - id: revise
    depends_on: [review]
    command: "echo revised > revise.txt"
    when: "false"
  - id: verify
    depends_on: [review, revise]
    command: "echo verified > verify.txt"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    by_id = {n.node_id: n for n in execution.nodes}
    assert by_id["review"].status == NodeStatus.SUCCESS
    assert by_id["revise"].status == NodeStatus.SKIPPED
    assert by_id["revise"].condition_skipped is True
    assert by_id["verify"].status == NodeStatus.SUCCESS
    assert execution.succeeded is True
    assert (runner_workdir / "verify.txt").read_text().strip() == "verified"


def test_failure_skip_still_blocks_downstream_unlike_condition_skip(runner_workdir: Path) -> None:
    """A cascade skip (from a *failed* dependency) still blocks children.

    Only a `when`-gated skip is "intentionally not needed"; a node skipped
    because its own dependency failed must keep blocking the DAG exactly
    as it did before `when` existed.
    """
    spec = _spec_from(
        """
name: failure-still-cascades
description: "bad fails; never depends on bad and must stay skipped"
version: "1.0.0"
nodes:
  - id: bad
    command: "exit 9"
  - id: never
    depends_on: [bad]
    command: "echo nope > never.txt"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    by_id = {n.node_id: n for n in execution.nodes}
    assert by_id["never"].status == NodeStatus.SKIPPED
    assert by_id["never"].condition_skipped is False
    assert execution.succeeded is False


# ---------------------------------------------------------------------------
# Fan-out parallel
# ---------------------------------------------------------------------------


def test_fan_out_runs_leaves_in_parallel(runner_workdir: Path) -> None:
    """Parallel leaves both run and produce their outputs."""
    spec = _spec_from(
        """
name: fan-out
description: "Two leaves off one root"
version: "1.0.0"
nodes:
  - id: root
    command: "echo root > root.txt"
  - id: leaf-a
    depends_on: [root]
    command: "echo a > a.txt"
  - id: leaf-b
    depends_on: [root]
    command: "echo b > b.txt"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)
    assert execution.succeeded is True
    assert (runner_workdir / "a.txt").read_text().strip() == "a"
    assert (runner_workdir / "b.txt").read_text().strip() == "b"


# ---------------------------------------------------------------------------
# Loop until predicate passes
# ---------------------------------------------------------------------------


def test_loop_until_predicate_passes(runner_workdir: Path) -> None:
    """A loop fires repeatedly until the predicate exits 0."""
    counter = runner_workdir / "counter.txt"
    counter.write_text("0\n", encoding="utf-8")

    spec = _spec_from(
        f"""
name: loop-pass
description: "Increment until counter >= 3"
version: "1.0.0"
nodes:
  - id: tick
    command: "n=$(cat {counter}); echo $((n+1)) > {counter}"
    loop:
      until: "test $(cat {counter}) -ge 3"
      max_iterations: 10
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)

    tick = execution.nodes[0]
    assert tick.status == NodeStatus.SUCCESS
    assert tick.iterations >= 3
    assert int(counter.read_text().strip()) >= 3


def test_loop_timeout_fails_on_the_first_iteration(runner_workdir: Path) -> None:
    spec = _spec_from(
        """
name: loop-deadline
description: "Check a timed-out loop predicate"
version: "1.0.0"
nodes:
  - id: iterate
    command: "true"
    loop:
      until: "test -f ready"
      max_iterations: 3
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    with patch.object(runner, "_loop_predicate_passes", side_effect=subprocess.TimeoutExpired("test -f ready", 30)):
        execution = runner.run(spec)

    assert not execution.succeeded
    node = execution.nodes[0]
    assert node.status == NodeStatus.FAILED
    assert node.iterations == 1
    assert node.exit_code is None
    assert node.error == "loop predicate timed out after 30s"


def test_loop_max_iterations_exhausted_fails(runner_workdir: Path) -> None:
    """A loop whose predicate never passes fails after max_iterations."""
    spec = _spec_from(
        """
name: loop-exhaust
description: "Predicate never passes"
version: "1.0.0"
nodes:
  - id: spin
    command: "true"
    loop:
      until: "false"
      max_iterations: 3
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)
    spin = execution.nodes[0]
    assert spin.status == NodeStatus.FAILED
    assert spin.iterations == 3
    assert "exhausted" in spin.error


# ---------------------------------------------------------------------------
# Fresh context iteration
# ---------------------------------------------------------------------------


def test_fresh_context_uses_distinct_task_ids_per_iteration(
    runner_workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fresh_context: true` mints a fresh task id per loop iteration."""
    captured: list[str] = []

    class StubSpawner:
        """Stub that captures task ids and pretends every spawn is fine."""

        def spawn_for_tasks(self, tasks: list[Any]) -> Any:
            captured.append(tasks[0].id)
            session = MagicMock()
            session.id = f"sess-{len(captured)}"
            return session

    flag = runner_workdir / "loop-done.txt"
    spec = _spec_from(
        f"""
name: fresh-loop
description: "Fresh context every iteration"
version: "1.0.0"
nodes:
  - id: think
    agent: backend
    prompt: "Think about goal: {{goal}}"
    fresh_context: true
    loop:
      until: "test -f {flag}"
      max_iterations: 4
  - id: stop
    depends_on: [think]
    command: "echo done"
"""
    )

    # Make the predicate flip to passing on the second iteration.
    iterations = {"count": 0}
    real_runner = WorkflowRunner(spawner=None, workdir=runner_workdir)

    original_predicate = real_runner._loop_predicate_passes

    def _flip(predicate: str) -> bool:
        iterations["count"] += 1
        if iterations["count"] >= 2:
            flag.write_text("ok", encoding="utf-8")
        return original_predicate(predicate)

    monkeypatch.setattr(real_runner, "_loop_predicate_passes", _flip)
    real_runner._spawner = StubSpawner()  # type: ignore[assignment]
    execution = real_runner.run(spec, goal="JWT auth")

    assert execution.succeeded is True
    think = execution.nodes[0]
    assert think.iterations == 2
    # Each iteration receives a fresh task id ("@iter1", "@iter2", ...).
    assert any("@iter1" in tid for tid in captured)
    assert any("@iter2" in tid for tid in captured)


def test_agent_node_forwards_routing_hints_to_task(runner_workdir: Path) -> None:
    """Workflow routing hints reach the Task handed to the spawner."""
    captured: list[Any] = []

    class StubSpawner:
        def spawn_for_tasks(self, tasks: list[Any]) -> Any:
            captured.append(tasks[0])
            session = MagicMock()
            session.id = "sess-routed"
            return session

    spec = _spec_from(
        """
name: routed-agent
description: "Route one workflow node"
version: "1.0.0"
nodes:
  - id: review
    agent: reviewer
    prompt: "Review {goal}"
    cli: pi
    model: provider/model-name
    effort: high
"""
    )
    execution = WorkflowRunner(spawner=StubSpawner(), workdir=runner_workdir).run(spec, goal="the patch")

    assert execution.succeeded is True
    assert len(captured) == 1
    assert captured[0].cli == "pi"
    assert captured[0].model == "provider/model-name"
    assert captured[0].effort == "high"


# ---------------------------------------------------------------------------
# Interactive stub for #1110
# ---------------------------------------------------------------------------


def test_interactive_node_rejected_at_load_time(runner_workdir: Path) -> None:
    """`interactive: true` fails fast at load time with #1110 reference."""
    from bernstein.core.workflows.workflow_spec import WorkflowSpecError

    with pytest.raises(WorkflowSpecError, match="#1110"):
        _spec_from(
            """
name: needs-approval
description: "Has a human gate"
version: "1.0.0"
nodes:
  - id: gate
    command: "true"
    interactive: true
"""
        )


def test_interactive_node_defence_in_depth_in_runner(runner_workdir: Path) -> None:
    """The runner keeps a defence-in-depth `NotImplementedError` for out-of-band loaders.

    A caller that bypasses :func:`load_workflow_spec_from_text` (e.g. via
    ``model_construct``) must still trip the runner's stub instead of running
    an unsupported node.
    """
    from bernstein.core.workflows.workflow_spec import WorkflowNode

    # ``model_construct`` skips validators, simulating an out-of-band loader.
    gate_node = WorkflowNode.model_construct(
        id="gate",
        depends_on=[],
        command="true",
        agent=None,
        prompt=None,
        loop=None,
        fresh_context=False,
        interactive=True,
        timeout_seconds=1800,
    )
    spec = WorkflowSpec.model_construct(
        name="needs-approval",
        description="Has a human gate",
        version="1.0.0",
        nodes=[gate_node],
    )
    runner = _build_runner(workdir=runner_workdir)
    with pytest.raises(NotImplementedError, match="#1110"):
        runner.run(spec)


# ---------------------------------------------------------------------------
# Real AgentSpawner dispatch via fake-CLI fixture
# ---------------------------------------------------------------------------


class _RecordingMockAdapter(CLIAdapter):
    """Minimal adapter that records every spawn call.

    Returns a fake :class:`SpawnResult` and exits immediately.  Lets the
    integration test confirm that an agent-typed workflow node travels
    through ``AgentSpawner.spawn_for_tasks`` end-to-end without bringing
    up the full subprocess pipeline.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def spawn(
        self,
        *,
        prompt: str,
        workdir: Path,
        model_config: ModelConfig,
        session_id: str,
        mcp_config: dict[str, Any] | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        task_scope: str = "medium",
        budget_multiplier: float = 1.0,
        system_addendum: str = "",
    ) -> SpawnResult:
        log_path = workdir / "agent.log"
        log_path.write_text("ok", encoding="utf-8")
        self.calls.append({"prompt": prompt, "session_id": session_id})
        return SpawnResult(pid=0, log_path=log_path)

    def name(self) -> str:
        return "recording-mock"

    def is_alive(self, pid: int) -> bool:
        return False

    def is_rate_limited(self) -> bool:
        return False

    def kill(self, pid: int) -> None:
        return None


def test_agent_node_dispatches_through_real_spawner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent-typed node reaches `AgentSpawner.spawn_for_tasks`."""
    # The integration check exercises dispatch, not the host's available disk space.
    monkeypatch.setattr(
        "bernstein.core.agents.spawner_core.shutil.disk_usage",
        lambda _path: MagicMock(free=2 * 1024**3),
    )
    workdir = tmp_path / "proj"
    workdir.mkdir()
    templates_dir = workdir / "templates" / "roles" / "backend"
    templates_dir.mkdir(parents=True)
    (templates_dir / "system_prompt.md").write_text("You are a backend specialist.")

    adapter = _RecordingMockAdapter()
    spawner = AgentSpawner(
        adapter=adapter,
        templates_dir=workdir / "templates" / "roles",
        workdir=workdir,
        use_worktrees=False,
        default_model="mock-model",
    )

    spec = _spec_from(
        """
name: agent-real
description: "One agent node, dispatched via real spawner"
version: "1.0.0"
nodes:
  - id: code-it
    agent: backend
    prompt: "Implement {goal}"
"""
    )
    runner = WorkflowRunner(spawner=spawner, workdir=workdir)
    execution = runner.run(spec, goal="JWT auth")

    assert execution.succeeded is True
    code_it = execution.nodes[0]
    assert code_it.status == NodeStatus.SUCCESS
    assert code_it.session_id  # populated by spawn_for_tasks
    assert adapter.calls, "expected the adapter to be invoked"
    rendered = adapter.calls[0]["prompt"]
    assert "JWT auth" in rendered, "goal substitution must happen before the spawn"


def test_agent_node_without_spawner_fails_node(runner_workdir: Path) -> None:
    """An agent-typed node with no spawner produces a FAILED node."""
    spec = _spec_from(
        """
name: orphan-agent
description: "Agent without a spawner"
version: "1.0.0"
nodes:
  - id: lonely
    agent: backend
    prompt: "Do work for {goal}"
"""
    )
    runner = _build_runner(workdir=runner_workdir, spawner=None)
    execution = runner.run(spec, goal="testing")
    assert execution.succeeded is False
    assert execution.nodes[0].status == NodeStatus.FAILED
    assert "AgentSpawner" in execution.nodes[0].error


# ---------------------------------------------------------------------------
# Audit emit
# ---------------------------------------------------------------------------


def test_audit_emits_start_finish_and_per_node_events(
    runner_workdir: Path,
    captured_audit: tuple[list[tuple[str, str, dict[str, Any]]], Callable[..., None]],
) -> None:
    """The runner emits a start, per-node, and finish event sequence."""
    log, emitter = captured_audit
    spec = _spec_from(
        """
name: audited
description: "One simple node"
version: "1.0.0"
nodes:
  - id: only
    command: "true"
"""
    )
    runner = _build_runner(workdir=runner_workdir, audit=emitter)
    runner.run(spec)

    types = [event for event, _, _ in log]
    assert "workflow.start" in types
    assert "workflow.node_start" in types
    assert "workflow.node_finish" in types
    assert "workflow.finish" in types


# ---------------------------------------------------------------------------
# Malformed YAML / missing template / loop predicate exhaustion
# ---------------------------------------------------------------------------


def test_malformed_yaml_raises_at_load_time(tmp_path: Path) -> None:
    """Malformed YAML raises before the runner ever sees it."""
    from bernstein.core.workflows import WorkflowSpecError, load_workflow_spec

    bad = tmp_path / "broken.yaml"
    bad.write_text("name: [\n", encoding="utf-8")
    with pytest.raises(WorkflowSpecError):
        load_workflow_spec(bad)


def test_resolve_missing_template_raises_clearly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking for an unknown workflow name raises with a useful message."""
    from bernstein.core.workflows import WorkflowSpecError
    from bernstein.core.workflows.workflow_spec import resolve_workflow

    monkeypatch.setenv("HOME", str(tmp_path / "no-home"))
    with pytest.raises(WorkflowSpecError, match="not found"):
        resolve_workflow("does-not-exist-anywhere", workdir=tmp_path / "no-proj")


def test_command_timeout_marks_node_failed(runner_workdir: Path) -> None:
    """A command that exceeds its timeout is FAILED with exit_code=None."""
    spec = _spec_from(
        """
name: slow-cmd
description: "Sleep longer than allowed"
version: "1.0.0"
nodes:
  - id: snooze
    command: "sleep 5"
    timeout_seconds: 1
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)
    snooze = execution.nodes[0]
    assert snooze.status == NodeStatus.FAILED
    assert snooze.exit_code is None
    assert "timed out" in snooze.error


def test_succeeded_flag_consistent_with_node_statuses(runner_workdir: Path) -> None:
    """`execution.succeeded` is True iff every node SUCCEEDED."""
    spec = _spec_from(
        """
name: split-outcome
description: "One pass, one fail"
version: "1.0.0"
nodes:
  - id: pass
    command: "true"
  - id: fail
    depends_on: [pass]
    command: "exit 1"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution: WorkflowExecution = runner.run(spec)
    assert execution.succeeded is False
    assert any(n.status == NodeStatus.FAILED for n in execution.nodes)


# ---------------------------------------------------------------------------
# State persistence and resume functionality
# ---------------------------------------------------------------------------


def test_state_persistence_functions_work_correctly(tmp_path: Path) -> None:
    """Test that all state persistence functions work as expected."""
    from bernstein.core.workflows.workflow_runner import (
        SPEC_SNAPSHOT_FILE,
        _run_state_dir,
        _validated_run_id,
        load_node_state,
        load_spec_snapshot,
        record_node_state,
        record_run_complete,
        record_spec_snapshot,
        run_complete_marker_exists,
        spec_digest,
    )

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    grant_workspace_trust(workdir)
    sdd_dir = workdir / ".sdd"
    sdd_dir.mkdir(exist_ok=True)

    # Create a simple workflow spec
    spec = _spec_from(
        """
name: test-workflow
description: "Test workflow for state persistence"
version: "1.0.0"
nodes:
  - id: node1
    command: "echo hello > output1.txt"
  - id: node2
    depends_on: [node1]
    command: "echo world > output2.txt"
"""
    )

    run_id = "test-run-123"

    # Test _validated_run_id accepts valid IDs
    assert _validated_run_id("test-run-123") == "test-run-123"
    assert _validated_run_id("run.ID-with_underscores") == "run.ID-with_underscores"

    # Test _validated_run_id rejects invalid IDs
    for invalid_id in [".", "..", "test/run", "test\\run", "", "a" * 129]:
        try:
            _validated_run_id(invalid_id)
            raise AssertionError(f"Expected WorkflowRunError for invalid run_id: {invalid_id}")
        except Exception:
            pass  # Expected

    # Test _run_state_dir returns correct path
    state_dir = _run_state_dir(sdd_dir, run_id)
    expected_dir = sdd_dir / "runs" / run_id
    assert state_dir == expected_dir

    # Test spec_digest produces consistent results
    digest1 = spec_digest(spec)
    digest2 = spec_digest(spec)
    assert digest1 == digest2
    assert len(digest1) == 64  # SHA-256 hex length

    # Test record_spec_snapshot and load_spec_snapshot
    recorded_digest = record_spec_snapshot(sdd_dir, run_id, spec, manifest_source="test.yaml")
    assert recorded_digest == digest1  # Should return the digest

    snapshot = load_spec_snapshot(sdd_dir, run_id)
    assert snapshot is not None
    assert snapshot["spec_name"] == spec.name
    assert snapshot["spec_version"] == spec.version
    assert snapshot["spec_digest"] == digest1
    assert snapshot["node_ids"] == ["node1", "node2"]
    assert snapshot["source"] == "test.yaml"
    assert snapshot["version"] == 1  # STATE_VERSION

    # Test record_node_state and load_node_state
    node1_exec = type(
        "NodeExecution",
        (),
        {
            "node_id": "node1",
            "status": NodeStatus.SUCCESS,
            "iterations": 1,
            "exit_code": 0,
            "stdout": "hello\n",
            "stderr": "",
            "session_id": "session-123",
            "error": "",
            "wall_time_seconds": 0.5,
            "condition_skipped": False,
        },
    )()

    record_node_state(sdd_dir, run_id, node1_exec, digest1)

    loaded_node1 = load_node_state(sdd_dir, run_id, "node1")
    assert loaded_node1 is not None
    assert loaded_node1["node_id"] == "node1"
    assert loaded_node1["status"] == "success"
    assert loaded_node1["iterations"] == 1
    assert loaded_node1["exit_code"] == 0
    assert loaded_node1["stdout"] == "hello\n"
    assert loaded_node1["stderr"] == ""
    assert loaded_node1["session_id"] == "session-123"
    assert loaded_node1["error"] == ""
    assert loaded_node1["wall_time_seconds"] == 0.5
    assert loaded_node1["condition_skipped"] is False
    assert loaded_node1["version"] == 1
    assert loaded_node1["spec_digest"] == digest1

    # Test loading non-existent node returns None
    assert load_node_state(sdd_dir, run_id, "nonexistent") is None

    # Test record_run_complete and run_complete_marker_exists
    record_run_complete(sdd_dir, run_id, succeeded=True)
    completion = run_complete_marker_exists(sdd_dir, run_id)
    assert completion is not None
    assert completion["succeeded"] is True
    assert "completed_at_epoch" in completion
    assert isinstance(completion["completed_at_epoch"], float)

    # Test loading non-existent completion returns None
    assert run_complete_marker_exists(sdd_dir, "nonexistent-run") is None

    # Test that corrupted JSON is handled gracefully
    corrupted_file = _run_state_dir(sdd_dir, run_id) / "node1.node.json"
    corrupted_file.write_text("{ invalid json", encoding="utf-8")
    assert load_node_state(sdd_dir, run_id, "node1") is None

    corrupted_file = _run_state_dir(sdd_dir, run_id) / SPEC_SNAPSHOT_FILE
    corrupted_file.write_text("{ invalid json", encoding="utf-8")
    assert load_spec_snapshot(sdd_dir, run_id) is None

    corrupted_file = _run_state_dir(sdd_dir, run_id) / "run_complete.json"
    corrupted_file.write_text("{ invalid json", encoding="utf-8")
    assert run_complete_marker_exists(sdd_dir, run_id) is None


def test_workflow_resume_works_correctly(tmp_path: Path) -> None:
    """Test that workflow resume correctly resumes from completed nodes."""

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    grant_workspace_trust(workdir)
    sdd_dir = workdir / ".sdd"
    sdd_dir.mkdir(exist_ok=True)

    # Create a workflow spec that will fail on node 2
    spec = _spec_from(
        """
name: resumable-workflow
description: "Workflow that can be resumed"
version: "1.0.0"
nodes:
  - id: setup
    command: "mkdir -p output && echo setup > output/setup.txt"
  - id: fail-node
    depends_on: [setup]
    command: "exit 1"
  - id: verify
    depends_on: [fail-node]
    command: "echo verified > output/verify.txt"
"""
    )

    runner = WorkflowRunner(workdir=workdir)

    # Run the workflow initially - it will fail at fail-node
    run_id = "resume-test-123"
    execution1 = runner.run(spec, run_id=run_id)

    assert execution1.succeeded is False
    nodes_by_id = {n.node_id: n for n in execution1.nodes}
    assert nodes_by_id["setup"].status == NodeStatus.SUCCESS
    assert nodes_by_id["fail-node"].status == NodeStatus.FAILED
    assert nodes_by_id["verify"].status == NodeStatus.SKIPPED

    # Verify setup output was created
    assert (workdir / "output" / "setup.txt").read_text().strip() == "setup"
    # verify.txt should not exist since verify was skipped
    assert not (workdir / "output" / "verify.txt").exists()

    # Simulate a kill by removing the run-complete marker; a real runner
    # process would have been SIGKILL'd before writing it.
    # Note: the runner stores state under workdir/runs/, not workdir/.sdd/runs/
    run_complete_file = workdir / "runs" / run_id / "run_complete.json"
    run_complete_file.unlink(missing_ok=True)

    # Resume with the SAME spec - fail-node runs again and fails again
    execution2 = runner.resume(spec, goal="", run_id=run_id)
    assert execution2.succeeded is False

    # Completed nodes (setup) are loaded from state, not re-executed;
    # fail-node ran again and failed; verify was skipped again
    nodes_by_id = {n.node_id: n for n in execution2.nodes}
    assert nodes_by_id["setup"].status == NodeStatus.SUCCESS
    assert nodes_by_id["fail-node"].status == NodeStatus.FAILED
    assert nodes_by_id["verify"].status == NodeStatus.SKIPPED

    # Test resuming an already completed run fails
    try:
        runner.resume(spec, goal="", run_id=run_id)
        raise AssertionError("Expected WorkflowRunError for already completed run")
    except Exception as e:
        assert "already completed" in str(e).lower()

    # Test resume with modified spec fails with digest mismatch
    modified_spec = _spec_from(
        """
name: resumable-workflow
description: "Workflow that can be resumed - MODIFIED"
version: "1.0.0"
nodes:
  - id: setup
    command: "mkdir -p output && echo setup-modified > output/setup.txt"
  - id: fail-node
    depends_on: [setup]
    command: "echo fixed > output/fixed.txt"
  - id: verify
    depends_on: [fail-node]
    command: "echo verified > output/verify.txt"
"""
    )

    # Use a new run_id for this test to avoid the "already completed" error
    run_id2 = "resume-test-456"
    # First run with original spec
    runner.run(spec, run_id=run_id2)
    # Then try to resume with modified spec - should fail
    try:
        runner.resume(modified_spec, goal="", run_id=run_id2)
        raise AssertionError("Expected WorkflowRunError due to spec digest mismatch")
    except Exception as e:
        assert "spec digest mismatch" in str(e).lower()

    # Test resume with non-existent run_id fails
    try:
        runner.resume(spec, goal="", run_id="nonexistent-run")
        raise AssertionError("Expected WorkflowRunError for nonexistent run")
    except Exception as e:
        assert "no workflow run state" in str(e).lower()


# ---------------------------------------------------------------------------
# always_run cleanup/teardown nodes
# ---------------------------------------------------------------------------


def test_always_run_executes_cleanup_after_upstream_failure_without_passing_run(runner_workdir: Path) -> None:
    """An ``always_run: true`` node still runs after an abort, while receipt stays skipped and run fails."""
    spec = _spec_from(
        """
name: always-run-cleanup
description: "Teardown still executes when restore fails"
version: "1.0.0"
nodes:
  - id: restore
    command: "exit 2"
  - id: verify
    depends_on: [restore]
    command: "echo verified > verify.txt"
  - id: cleanup
    depends_on: [restore, verify]
    always_run: true
    command: "echo cleaned > cleanup.txt"
  - id: receipt
    depends_on: [verify, cleanup]
    command: "echo receipt > receipt.txt"
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec, run_id="always-run-fail")
    by_id = {n.node_id: n for n in execution.nodes}

    assert execution.succeeded is False
    assert by_id["restore"].status == NodeStatus.FAILED
    assert by_id["verify"].status == NodeStatus.SKIPPED
    assert by_id["cleanup"].status == NodeStatus.SUCCESS
    assert by_id["receipt"].status == NodeStatus.SKIPPED
    assert (runner_workdir / "cleanup.txt").read_text().strip() == "cleaned"
    assert not (runner_workdir / "verify.txt").exists()
    assert not (runner_workdir / "receipt.txt").exists()


def test_always_run_executes_on_resume_after_aborted_layer(runner_workdir: Path) -> None:
    """Resuming a run killed after a failure still dispatches unexecuted ``always_run`` cleanup."""
    from bernstein.core.workflows.workflow_runner import NodeExecution, record_node_state

    spec = _spec_from(
        """
name: always-run-resume
description: "Resume runs always_run cleanup after persisted failure"
version: "1.0.0"
nodes:
  - id: restore
    command: "exit 1"
  - id: cleanup
    depends_on: [restore]
    always_run: true
    command: "echo resumed-cleanup > cleanup.txt"
  - id: receipt
    depends_on: [cleanup]
    command: "echo receipt > receipt.txt"
"""
    )
    run_id = "always-run-resume-1"
    digest = record_spec_snapshot(runner_workdir, run_id, spec, manifest_source=spec.name)
    record_node_state(
        runner_workdir,
        run_id,
        NodeExecution(node_id="restore", status=NodeStatus.FAILED, iterations=1, exit_code=1, error="exit 1"),
        digest,
    )

    runner = _build_runner(workdir=runner_workdir)
    execution = runner.resume(spec, run_id=run_id)
    by_id = {n.node_id: n for n in execution.nodes}

    assert execution.succeeded is False
    assert by_id["restore"].status == NodeStatus.FAILED
    assert by_id["cleanup"].status == NodeStatus.SUCCESS
    assert by_id["receipt"].status == NodeStatus.SKIPPED
    assert (runner_workdir / "cleanup.txt").read_text().strip() == "resumed-cleanup"
    assert not (runner_workdir / "receipt.txt").exists()


# ---------------------------------------------------------------------------
# Command-node timeout process-tree cleanup (#8256)
# ---------------------------------------------------------------------------


def test_command_timeout_reaps_descendant_before_late_workspace_write(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out command node reaps child processes so they cannot mutate the workspace later."""
    import time

    from bernstein.core.config.platform_compat import process_alive
    from bernstein.core.workflows.workflow_runner import shell_join

    pid_file = runner_workdir / "child.pid"
    late_file = runner_workdir / "late.txt"
    script = runner_workdir / "slow_writer.py"
    script.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(2.0)\n"
        "pathlib.Path(sys.argv[2]).write_text('escaped', encoding='utf-8')\n",
        encoding="utf-8",
    )
    cmd = f"{shell_join([sys.executable, str(script), str(pid_file), str(late_file)])}; true"
    spec = _spec_from(
        f"""
name: timeout-reap-child
description: "Descendant must not write after timeout"
version: "1.0.0"
nodes:
  - id: step
    command: {cmd!r}
    timeout_seconds: 1
"""
    )
    _hold_timeout_until_pid(monkeypatch, pid_file)
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)
    step = execution.nodes[0]

    assert execution.succeeded is False
    assert step.status == NodeStatus.FAILED
    assert step.exit_code is None
    assert "timed out" in step.error

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Sleep past the child's 2.0s write deadline to prove no post-timeout write occurs.
    time.sleep(1.3)
    assert not late_file.exists()
    assert process_alive(child_pid) is False

    assert step.cleanup_confirmed is True
    assert step.reap_receipt is not None
    assert step.reap_receipt["confirmed_dead"] is True


def test_command_timeout_does_not_hang_on_grandchild_holding_inherited_pipes(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grandchild inheriting stdout/stderr after shell exit cannot stall timeout cleanup."""
    import time

    from bernstein.core.config.platform_compat import process_alive
    from bernstein.core.workflows.workflow_runner import shell_join

    pid_file = runner_workdir / "grandchild.pid"
    grandchild_script = runner_workdir / "grandchild.py"
    grandchild_script.write_text(
        "import os, pathlib, sys, time\n"
        "sys.stdout.write('before-timeout\\n')\n"
        "sys.stdout.flush()\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(12.0)\n",
        encoding="utf-8",
    )
    launcher_script = runner_workdir / "launcher.py"
    launcher_script.write_text(
        "import subprocess, sys, time\nsubprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\ntime.sleep(0.1)\n",
        encoding="utf-8",
    )
    cmd = shell_join([sys.executable, str(launcher_script), str(grandchild_script), str(pid_file)])
    spec = _spec_from(
        f"""
name: timeout-inherited-pipes
description: "Backgrounded grandchild keeps pipes open"
version: "1.0.0"
nodes:
  - id: step
    command: {cmd!r}
    timeout_seconds: 1
"""
    )
    ready_at = _hold_timeout_until_pid(monkeypatch, pid_file)
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)
    elapsed = time.monotonic() - ready_at[0]
    step = execution.nodes[0]

    assert elapsed < 4.5, f"runner stalled for {elapsed:.2f}s waiting on inherited pipe"
    assert step.status == NodeStatus.FAILED
    assert step.exit_code is None
    assert "before-timeout" in step.stdout
    assert step.cleanup_confirmed is True
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert process_alive(grandchild_pid) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM/SIGKILL escalation")
def test_command_timeout_escalates_to_sigkill_when_descendant_ignores_sigterm(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A descendant ignoring SIGTERM is escalated to SIGKILL before writing post-timeout state."""
    import time

    from bernstein.core.config.platform_compat import process_alive
    from bernstein.core.workflows.workflow_runner import shell_join

    pid_file = runner_workdir / "stubborn.pid"
    sentinel = runner_workdir / "stubborn_wrote.txt"
    script = runner_workdir / "stubborn.py"
    script.write_text(
        "import os, pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(2.5)\n"
        "pathlib.Path(sys.argv[2]).write_text('survived', encoding='utf-8')\n",
        encoding="utf-8",
    )
    cmd = shell_join([sys.executable, str(script), str(pid_file), str(sentinel)])
    spec = _spec_from(
        f"""
name: timeout-sigkill-escalation
description: "SIGTERM-ignoring child must be SIGKILLed"
version: "1.0.0"
nodes:
  - id: stubborn
    command: {cmd!r}
    timeout_seconds: 1
"""
    )
    _hold_timeout_until_pid(monkeypatch, pid_file)
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec)
    node = execution.nodes[0]

    assert node.status == NodeStatus.FAILED
    assert node.cleanup_confirmed is True
    assert node.reap_receipt is not None
    assert node.reap_receipt["escalated"] is True
    assert node.reap_receipt["confirmed_dead"] is True
    stubborn_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert process_alive(stubborn_pid) is False
    time.sleep(1.5)
    assert not sentinel.exists()


def test_command_timeout_unconfirmed_cleanup_blocks_always_run_and_resume(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unconfirmed timeout cleanup surfaces clearly, skips always_run, and refuses unsafe resume."""
    from bernstein.core.config.platform_compat import ProcessReapReceipt, reap_owned_process_tree
    from bernstein.core.workflows import WorkflowRunError
    from bernstein.core.workflows.workflow_runner import RUN_COMPLETE_FILE, _run_state_dir, shell_join

    def _fake_unconfirmed_reap(self: WorkflowRunner, proc: Any, *, job: Any = None) -> ProcessReapReceipt:
        # Actually reap the real test sleep process so we leave no orphan in test runners,
        # then return an unconfirmed receipt to verify the runner's fail-closed contract.
        reap_owned_process_tree(proc, job=job, grace_seconds=0.2, confirm_seconds=0.2)
        return ProcessReapReceipt(
            pgid=proc.pid,
            os_name="posix",
            method="posix_process_group",
            delivered=True,
            escalated=True,
            grace_seconds=0.5,
            already_gone=False,
            confirmed_dead=False,
        )

    monkeypatch.setattr(WorkflowRunner, "_reap_command_tree", _fake_unconfirmed_reap)

    cleanup_marker = runner_workdir / "always_ran.txt"
    timed_cmd = shell_join([sys.executable, "-c", "import time; time.sleep(5)"])
    spec = _spec_from(
        f"""
name: unconfirmed-cleanup
description: "Unconfirmed survivor blocks always_run and resume"
version: "1.0.0"
nodes:
  - id: timed
    command: {timed_cmd!r}
    timeout_seconds: 1
  - id: cleanup
    depends_on: [timed]
    always_run: true
    command: "echo ran > always_ran.txt"
"""
    )
    run_id = "unconfirmed-run-1"
    runner = _build_runner(workdir=runner_workdir)
    execution = runner.run(spec, run_id=run_id)
    by_id = {n.node_id: n for n in execution.nodes}

    assert execution.succeeded is False
    assert by_id["timed"].status == NodeStatus.FAILED
    assert by_id["timed"].cleanup_confirmed is False
    assert "cleanup unconfirmed" in by_id["timed"].error
    assert by_id["cleanup"].status == NodeStatus.SKIPPED
    assert not cleanup_marker.exists()

    # Simulate an interrupted run where timed.node.json was written before run_complete.json.
    (_run_state_dir(runner_workdir, run_id) / RUN_COMPLETE_FILE).unlink()
    with pytest.raises(WorkflowRunError, match="unconfirmed process cleanup"):
        runner.resume(spec, run_id=run_id)
    with pytest.raises(WorkflowRunError, match="unconfirmed process cleanup"):
        runner.run(spec, run_id=run_id)


def test_command_timeout_never_signals_unrelated_sibling_process(
    runner_workdir: Path,
    tmp_path: Path,
) -> None:
    """Timeout cleanup only targets the command node's owned group/job, leaving unrelated processes intact."""
    from bernstein.core.config.platform_compat import (
        process_alive,
        process_group_popen_kwargs,
        reap_owned_process_tree,
    )

    sibling_dir = tmp_path / "unrelated"
    sibling_dir.mkdir()
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=str(sibling_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **process_group_popen_kwargs(),  # type: ignore[arg-type]
    )
    try:
        spec = _spec_from(
            f"""
name: isolated-timeout
description: "Must not touch sibling process"
version: "1.0.0"
nodes:
  - id: slow
    command: "{sys.executable} -c 'import time; time.sleep(5)'"
    timeout_seconds: 1
"""
        )
        runner = _build_runner(workdir=runner_workdir)
        execution = runner.run(spec)
        assert execution.nodes[0].status == NodeStatus.FAILED
        assert execution.nodes[0].cleanup_confirmed is True
        assert process_alive(sibling.pid) is True
        assert sibling.poll() is None
    finally:
        reap_owned_process_tree(sibling, grace_seconds=0.2, confirm_seconds=0.2)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX zombie session-leader pgid pinning")
def test_command_timeout_keeps_leader_unreaped_until_pipe_deadline_expires(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1: when a detached grandchild holds stdout open after shell exit, leader stays unreaped until reap."""
    import os
    import signal

    from bernstein.core.workflows.workflow_runner import shell_join

    observed_returncodes: list[int | None] = []
    real_reap = WorkflowRunner._reap_command_tree

    def _spy_reap(self: WorkflowRunner, proc: Any, *, job: Any = None) -> Any:
        observed_returncodes.append(proc.returncode)
        return real_reap(self, proc, job=job)

    monkeypatch.setattr(WorkflowRunner, "_reap_command_tree", _spy_reap)

    gc_pid_file = runner_workdir / "detached_b1.pid"
    launcher = runner_workdir / "spawn_detached_b1.py"
    launcher.write_text(
        "import pathlib, subprocess, sys\n"
        "p = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(15)'],\n"
        "    start_new_session=True,\n"
        ")\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{p.pid}\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    pid_ready = _hold_timeout_until_pid(monkeypatch, gc_pid_file)
    cmd = shell_join([sys.executable, str(launcher), str(gc_pid_file)])
    spec = _spec_from(
        f"""
name: b1-leader-pin
description: "Leader stays zombie across pipe wait"
version: "1.0.0"
nodes:
  - id: step
    command: {cmd!r}
    timeout_seconds: 1
"""
    )
    try:
        execution = _build_runner(workdir=runner_workdir).run(spec)
        assert execution.nodes[0].status == NodeStatus.FAILED
        assert observed_returncodes == [None], (
            f"leader was prematurely reaped before _reap_command_tree: {observed_returncodes}"
        )
    finally:
        if pid_ready:
            import contextlib

            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            with contextlib.suppress(OSError):
                os.killpg(gc_pid, signal.SIGKILL)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setsid detached pipe holder")
def test_command_timeout_detached_pipe_holder_marks_cleanup_unconfirmed_and_leaks_no_threads(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2: detached setsid grandchild holding pipes open marks cleanup_confirmed=False and leaks no reader threads."""
    import os
    import signal
    import threading

    from bernstein.core.workflows.workflow_runner import shell_join

    gc_pid_file = runner_workdir / "detached_b2.pid"
    cleanup_marker = runner_workdir / "detached_cleanup.txt"
    gc_script = runner_workdir / "detached_writer_b2.py"
    gc_script.write_text(
        "import os, pathlib, sys, time\n"
        "sys.stdout.write('detached\\n')\n"
        "sys.stdout.flush()\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(15)\n",
        encoding="utf-8",
    )
    launcher = runner_workdir / "spawn_detached_b2.py"
    launcher.write_text(
        "import subprocess, sys\nsubprocess.Popen([sys.executable, *sys.argv[1:]], start_new_session=True)\n",
        encoding="utf-8",
    )
    pid_ready = _hold_timeout_until_pid(monkeypatch, gc_pid_file)
    cmd = shell_join([sys.executable, str(launcher), str(gc_script), str(gc_pid_file)])
    spec = _spec_from(
        f"""
name: b2-detached-pipes
description: "Detached pipe holder must fail closed without leaking threads"
version: "1.0.0"
nodes:
  - id: step
    command: {cmd!r}
    timeout_seconds: 1
  - id: cleanup
    depends_on: [step]
    always_run: true
    command: "echo should-not-run > detached_cleanup.txt"
"""
    )
    try:
        execution = _build_runner(workdir=runner_workdir).run(spec)
        by_id = {n.node_id: n for n in execution.nodes}
        assert by_id["step"].status == NodeStatus.FAILED
        assert by_id["step"].cleanup_confirmed is False
        assert "cleanup unconfirmed" in by_id["step"].error
        assert "detached" in by_id["step"].stdout
        assert by_id["step"].reap_receipt is not None
        assert by_id["step"].reap_receipt.get("pipes_closed") is False
        assert by_id["cleanup"].status == NodeStatus.SKIPPED
        assert not cleanup_marker.exists()

        leaked = [t.name for t in threading.enumerate() if t.name.startswith(("wf-stdout-", "wf-stderr-"))]
        assert leaked == [], f"leaked workflow pipe reader threads: {leaked}"
    finally:
        if pid_ready:
            import contextlib

            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            with contextlib.suppress(OSError):
                os.killpg(gc_pid, signal.SIGKILL)


def test_command_output_is_bounded_by_max_output_bytes(runner_workdir: Path) -> None:
    """B2: noisy command output is capped in memory while draining the pipe cleanly without SIGPIPE."""
    import json

    from bernstein.core.workflows.workflow_runner import shell_join

    noisy_cmd = shell_join([sys.executable, "-c", "import sys; sys.stdout.write('A' * 262144); sys.stdout.flush()"])
    spec = _spec_from(
        f"""
name: b2-output-cap
description: "Cap captured output"
version: "1.0.0"
nodes:
  - id: flood
    command: {json.dumps(noisy_cmd)}
    timeout_seconds: 10
"""
    )
    runner = WorkflowRunner(workdir=runner_workdir, max_output_bytes=32768)
    execution = runner.run(spec)
    flood = execution.nodes[0]
    assert flood.status == NodeStatus.SUCCESS
    assert flood.exit_code == 0
    assert "[truncated" in flood.stdout
    assert len(flood.stdout.encode("utf-8")) < 36000


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "str_false",
        "int_zero",
        "null_value",
        "contradictory_receipt",
        "mismatched_digest",
        "loop_str_false",
    ],
)
def test_tampered_cleanup_checkpoints_fail_closed_on_resume_and_run(
    runner_workdir: Path,
    tamper_kind: str,
) -> None:
    """B3: malformed, non-bool, contradictory, or mismatched-digest cleanup checkpoints fail closed."""
    import json

    from bernstein.core.workflows import WorkflowRunError
    from bernstein.core.workflows.workflow_runner import _goal_digest, _run_state_dir, record_spec_snapshot

    is_loop = tamper_kind == "loop_str_false"
    spec_yaml = (
        """
name: b3-tamper-loop
description: "Tampered loop checkpoint"
version: "1.0.0"
nodes:
  - id: timed
    command: "exit 1"
    loop:
      until: "true"
      max_iterations: 2
  - id: cleanup
    depends_on: [timed]
    always_run: true
    command: "echo bad > b3_ran.txt"
"""
        if is_loop
        else """
name: b3-tamper-node
description: "Tampered node checkpoint"
version: "1.0.0"
nodes:
  - id: timed
    command: "exit 1"
  - id: cleanup
    depends_on: [timed]
    always_run: true
    command: "echo bad > b3_ran.txt"
"""
    )
    spec = _spec_from(spec_yaml)
    run_id = f"b3-{tamper_kind}"
    digest = record_spec_snapshot(
        runner_workdir,
        run_id,
        spec,
        manifest_source=spec.name,
        goal_digest=_goal_digest(""),
    )
    state_dir = _run_state_dir(runner_workdir, run_id)

    if is_loop:
        (state_dir / "command_loops.json").write_text(
            json.dumps({"version": 2, "spec_digest": digest, "phase": "active"}),
            encoding="utf-8",
        )
        (state_dir / "timed.loop.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "node_id": "timed",
                    "spec_digest": digest,
                    "phase": "terminal",
                    "iteration": 1,
                    "result": {
                        "node_id": "timed",
                        "status": "failed",
                        "iterations": 1,
                        "exit_code": None,
                        "stdout": "",
                        "stderr": "",
                        "session_id": "",
                        "error": "command timed out after 1s (process cleanup unconfirmed)",
                        "wall_time_seconds": 1.0,
                        "condition_skipped": False,
                        "cleanup_confirmed": "false",
                    },
                }
            ),
            encoding="utf-8",
        )
    else:
        payload: dict[str, Any] = {
            "version": 1,
            "spec_digest": "0" * 64 if tamper_kind == "mismatched_digest" else digest,
            "node_id": "timed",
            "status": "failed",
            "iterations": 1,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "session_id": "",
            "error": "command timed out after 1s",
            "wall_time_seconds": 1.0,
            "condition_skipped": False,
        }
        if tamper_kind == "str_false":
            payload["cleanup_confirmed"] = "false"
        elif tamper_kind == "int_zero":
            payload["cleanup_confirmed"] = 0
        elif tamper_kind == "null_value":
            payload["cleanup_confirmed"] = None
        elif tamper_kind == "contradictory_receipt":
            payload["cleanup_confirmed"] = True
            payload["reap_receipt"] = {"confirmed_dead": False}
        elif tamper_kind == "mismatched_digest":
            payload["cleanup_confirmed"] = False
        (state_dir / "timed.node.json").write_text(json.dumps(payload), encoding="utf-8")

    runner = _build_runner(workdir=runner_workdir)
    with pytest.raises(WorkflowRunError):
        runner.resume(spec, run_id=run_id)
    with pytest.raises(WorkflowRunError):
        runner.run(spec, run_id=run_id)
    assert not (runner_workdir / "b3_ran.txt").exists()
    assert not (state_dir / "run_complete.json").exists()


def test_popen_post_spawn_failure_reaps_child_and_closes_pipes(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S1: an exception right after Popen (e.g. Thread.start failure) still reaps the spawned child tree."""
    import json
    import threading

    from bernstein.core.config.platform_compat import process_alive
    from bernstein.core.workflows.workflow_runner import shell_join

    pid_file = runner_workdir / "s1_child.pid"
    script = runner_workdir / "s1_sleeper.py"
    script.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    cmd = shell_join([sys.executable, str(script), str(pid_file)])
    spec = _spec_from(
        f"""
name: s1-post-popen-boom
description: "Thread.start failure must reap child"
version: "1.0.0"
nodes:
  - id: step
    command: {json.dumps(cmd)}
    timeout_seconds: 10
"""
    )
    real_start = threading.Thread.start

    def _boom_start(self: threading.Thread) -> None:
        if self.name.startswith("wf-stderr-"):
            # Blow up on the second reader start only once the child has written its PID.
            _wait_for_pid(pid_file)
            raise RuntimeError("simulated thread exhaustion")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _boom_start)
    with pytest.raises(RuntimeError, match="simulated thread exhaustion"):
        _build_runner(workdir=runner_workdir).run(spec)

    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert process_alive(child_pid) is False


def test_keyboard_interrupt_unconfirmed_reap_emits_audit_and_blocks_resume(
    runner_workdir: Path,
    captured_audit: tuple[list[tuple[str, str, dict[str, Any]]], Callable[..., None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2: KeyboardInterrupt emits interrupt-reap audit; unconfirmed reap writes checkpoint blocking resume."""
    from bernstein.core.config.platform_compat import ProcessReapReceipt, reap_owned_process_tree
    from bernstein.core.workflows import WorkflowRunError
    from bernstein.core.workflows.workflow_runner import shell_join

    log, emitter = captured_audit
    cmd = shell_join([sys.executable, "-c", "import time; time.sleep(10)"])
    spec = _spec_from(
        f"""
name: s2-kbint
description: "KeyboardInterrupt reap audit and resume guard"
version: "1.0.0"
nodes:
  - id: step
    command: {cmd!r}
    timeout_seconds: 10
"""
    )

    def _unconfirmed_reap(self: WorkflowRunner, proc: Any, *, job: Any = None) -> ProcessReapReceipt:
        reap_owned_process_tree(proc, job=job, grace_seconds=0.2, confirm_seconds=0.2)
        return ProcessReapReceipt(
            pgid=proc.pid,
            os_name="posix",
            method="posix_process_group",
            delivered=True,
            escalated=True,
            grace_seconds=0.5,
            already_gone=False,
            confirmed_dead=False,
        )

    def _raise_kbint(self: WorkflowRunner, *args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    runner = _build_runner(workdir=runner_workdir, audit=emitter)
    with monkeypatch.context() as m:
        m.setattr(WorkflowRunner, "_reap_command_tree", _unconfirmed_reap)
        m.setattr(WorkflowRunner, "_wait_for_command_completion", _raise_kbint)
        with pytest.raises(KeyboardInterrupt):
            runner.run(spec, run_id="kbint-unconfirmed")

    interrupt_events = [details for ev, _, details in log if ev == "workflow.command_interrupt_reap"]
    assert len(interrupt_events) == 1
    assert interrupt_events[0]["cleanup_confirmed"] is False

    with pytest.raises(WorkflowRunError, match="unconfirmed process cleanup"):
        runner.resume(spec, run_id="kbint-unconfirmed")

    # Conversely, when interrupt reaping confirms exit + pipe closure, resume succeeds cleanly.
    log.clear()
    with monkeypatch.context() as m2:
        m2.setattr(WorkflowRunner, "_wait_for_command_completion", _raise_kbint)
        with pytest.raises(KeyboardInterrupt):
            runner.run(spec, run_id="kbint-confirmed")

    confirmed_events = [details for ev, _, details in log if ev == "workflow.command_interrupt_reap"]
    assert len(confirmed_events) == 1
    assert confirmed_events[0]["cleanup_confirmed"] is True


def test_keyboard_interrupt_confirmed_reap_remains_resumable_and_parallel_layer_cancels(
    runner_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 + S4: confirmed KeyboardInterrupt stays resumable, and parallel layers cancel sibling commands."""
    import json
    import time

    from bernstein.core.config.platform_compat import process_alive
    from bernstein.core.workflows.workflow_runner import shell_join

    # 1) Confirmed interrupt stays resumable on a quick command manifest.
    quick_spec = _spec_from(
        """
name: s2-resumable-kbint
description: "Confirmed interrupt allows resume"
version: "1.0.0"
nodes:
  - id: quick
    command: "echo resumed-ok"
    timeout_seconds: 5
"""
    )
    runner = _build_runner(workdir=runner_workdir)
    with monkeypatch.context() as m:
        m.setattr(
            WorkflowRunner, "_wait_for_command_completion", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt())
        )
        with pytest.raises(KeyboardInterrupt):
            runner.run(quick_spec, run_id="kbint-clean-resume")

    resumed = runner.resume(quick_spec, run_id="kbint-clean-resume")
    assert resumed.succeeded is True
    assert "resumed-ok" in resumed.nodes[0].stdout

    # 2) Parallel layer: main-thread KeyboardInterrupt sets _cancel_event so sibling command reaps promptly.
    pid_b = runner_workdir / "parallel_b.pid"
    slow_b_script = runner_workdir / "parallel_b.py"
    slow_b_script.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(20)\n",
        encoding="utf-8",
    )
    cmd_b = shell_join([sys.executable, str(slow_b_script), str(pid_b)])
    parallel_spec = _spec_from(
        f"""
name: s4-parallel-kbint
description: "Parallel layer interrupt cancels sibling"
version: "1.0.0"
nodes:
  - id: trigger
    command: "true"
    timeout_seconds: 10
  - id: sibling
    command: {json.dumps(cmd_b)}
    timeout_seconds: 20
"""
    )
    real_wait = WorkflowRunner._wait_for_command_completion
    ready_at: list[float] = []

    def _interrupt_on_trigger(self: WorkflowRunner, proc: Any, out_t: Any, err_t: Any, **kw: Any) -> None:
        if kw.get("command") == "true":
            # Wait until sibling spawned and wrote its PID, then raise KeyboardInterrupt.
            _wait_for_pid(pid_b)
            ready_at.append(time.monotonic())
            raise KeyboardInterrupt
        real_wait(self, proc, out_t, err_t, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(WorkflowRunner, "_wait_for_command_completion", _interrupt_on_trigger)
        with pytest.raises(KeyboardInterrupt):
            runner.run(parallel_spec, run_id="parallel-kbint")
    elapsed = time.monotonic() - ready_at[0]

    assert elapsed < 4.5, f"parallel layer KeyboardInterrupt stalled for {elapsed:.2f}s"
    assert pid_b.exists()
    assert process_alive(int(pid_b.read_text(encoding="utf-8").strip())) is False

    # 3) B1 (R2): reusing the same WorkflowRunner on a 1-node run() or 1-ready-node resume() must succeed.
    after_single = runner.run(quick_spec, run_id="single-after-parallel-kbint")
    assert after_single.succeeded is True
    assert "resumed-ok" in after_single.nodes[0].stdout

    par_one_left_spec = _spec_from(
        """
name: b1-r2-par-resume
description: "Parallel spec with one checkpointed node leaving 1 ready node"
version: "1.0.0"
nodes:
  - id: done_sib
    command: "echo done-ok"
    timeout_seconds: 5
  - id: pending_sib
    command: "echo pending-ok"
    timeout_seconds: 5
"""
    )
    digest = record_spec_snapshot(runner_workdir, "par-resume-one-ready", par_one_left_spec)
    record_node_state(
        runner_workdir,
        "par-resume-one-ready",
        NodeExecution(node_id="done_sib", status=NodeStatus.SUCCESS, exit_code=0, stdout="done-ok\n"),
        digest,
    )
    resumed_one = runner.resume(par_one_left_spec, run_id="par-resume-one-ready")
    assert resumed_one.succeeded is True
    assert any("pending-ok" in n.stdout for n in resumed_one.nodes)


def test_command_exiting_at_deadline_boundary_drains_buffered_stdout_without_spurious_timeout(
    runner_workdir: Path,
) -> None:
    """S3: a fast command finishing right near timeout_seconds still drains buffered stdout cleanly."""
    import json

    from bernstein.core.workflows.workflow_runner import shell_join

    cmd = shell_join(
        [
            sys.executable,
            "-c",
            "import sys, time; time.sleep(0.88); sys.stdout.write('boundary-ok\\n'); sys.stdout.flush()",
        ]
    )
    spec = _spec_from(
        f"""
name: s3-boundary
description: "Near-deadline output drain"
version: "1.0.0"
nodes:
  - id: near
    command: {json.dumps(cmd)}
    timeout_seconds: 1
"""
    )
    execution = _build_runner(workdir=runner_workdir).run(spec)
    node = execution.nodes[0]
    assert node.status == NodeStatus.SUCCESS
    assert "boundary-ok" in node.stdout


def test_parallel_layer_unrecoverable_error_cancels_sibling_and_pre_cancelled_skips_popen(
    runner_workdir: Path,
    captured_audit: tuple[list[tuple[str, str, dict[str, Any]]], Callable[..., None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N4 (R2) + S1 (R2): unrecoverable sibling exceptions cancel parallel commands, and pre-set cancel skips Popen."""
    import json
    import subprocess
    import threading
    import time
    from unittest.mock import MagicMock

    from bernstein.core.config.platform_compat import process_alive
    from bernstein.core.workflows.workflow_runner import shell_join

    pid_file = runner_workdir / "err_sibling.pid"
    slow_script = runner_workdir / "err_sibling.py"
    slow_script.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "time.sleep(20)\n",
        encoding="utf-8",
    )
    cmd_slow = shell_join([sys.executable, str(slow_script), str(pid_file)])
    par_err_spec = _spec_from(
        f"""
name: n4-r2-parallel-error
description: "Unrecoverable sibling failure cancels parallel command"
version: "1.0.0"
nodes:
  - id: boom_node
    command: "true"
    timeout_seconds: 10
  - id: slow_sib
    command: {json.dumps(cmd_slow)}
    timeout_seconds: 20
"""
    )
    real_wait = WorkflowRunner._wait_for_command_completion
    ready_at: list[float] = []

    def _boom_on_trigger(self: WorkflowRunner, proc: Any, out_t: Any, err_t: Any, **kw: Any) -> None:
        if kw.get("command") == "true":
            _wait_for_pid(pid_file)
            ready_at.append(time.monotonic())
            raise RuntimeError("unrecoverable sibling boom")
        real_wait(self, proc, out_t, err_t, **kw)

    log, emitter = captured_audit
    runner = _build_runner(workdir=runner_workdir, audit=emitter)
    with monkeypatch.context() as mp:
        mp.setattr(WorkflowRunner, "_wait_for_command_completion", _boom_on_trigger)
        with pytest.raises(RuntimeError, match="unrecoverable sibling boom"):
            runner.run(par_err_spec, run_id="parallel-runtime-boom")
    elapsed = time.monotonic() - ready_at[0]

    assert elapsed < 4.5, f"parallel unrecoverable error hung for {elapsed:.2f}s"
    assert pid_file.exists()
    assert process_alive(int(pid_file.read_text(encoding="utf-8").strip())) is False

    # Reusing the same runner on a 1-node spec right after must succeed cleanly.
    quick_spec = _spec_from(
        """
name: quick-after-boom
description: "Single node after parallel RuntimeError"
version: "1.0.0"
nodes:
  - id: ok
    command: "echo ok-after-boom"
    timeout_seconds: 5
"""
    )
    after = runner.run(quick_spec, run_id="ok-after-boom")
    assert after.succeeded is True
    assert "ok-after-boom" in after.nodes[0].stdout

    # S1 (R2): pre-cancelled event must abort before subprocess.Popen or workflow.node_start.
    log.clear()
    cancelled = threading.Event()
    cancelled.set()
    mock_popen = MagicMock(side_effect=AssertionError("subprocess.Popen must not be called when cancelled"))
    with monkeypatch.context() as mp2:
        mp2.setattr(subprocess, "Popen", mock_popen)
        with pytest.raises(KeyboardInterrupt):
            runner._execute_command(quick_spec.nodes[0], run_id="pre-cancel-cmd", cancel_event=cancelled)
        mock_popen.assert_not_called()
        with pytest.raises(KeyboardInterrupt):
            runner._execute_node(quick_spec.nodes[0], goal="", run_id="pre-cancel-node", cancel_event=cancelled)
        mock_popen.assert_not_called()
    assert [ev for ev, _, _ in log if ev == "workflow.node_start"] == []


def test_windows_drain_pipe_uses_pointer_handle_and_fails_closed_on_non_eof_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 (R2): Windows pipe drain uses c_void_p handle, resets avail, and fails closed on non-EOF errors."""
    import ctypes
    import os
    import threading
    from unittest.mock import MagicMock

    import bernstein.core.workflows.workflow_runner as wr

    handle_64 = 0x1_8000_0042  # > 0x7fffffff: overflows 32-bit c_int if passed raw
    seen_handles: list[Any] = []
    seen_initial_avails: list[int] = []

    # 1) Read buffered bytes, verify avail resets to 0 on next poll, then EOF on ERROR_BROKEN_PIPE (109).
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"win-chunk")
    os.close(w_fd)
    stream = os.fdopen(r_fd, "rb", buffering=0)
    state = wr._PipeDrainState()
    stop_readers = threading.Event()
    calls = 0

    def _peek_broken_pipe(
        h_pipe: Any,
        _buf: Any,
        _buf_size: Any,
        _bytes_read: Any,
        avail_ptr: Any,
        _bytes_left: Any,
    ) -> int:
        nonlocal calls
        calls += 1
        seen_handles.append(h_pipe)
        seen_initial_avails.append(int(avail_ptr._obj.value))
        if calls == 1:
            avail_ptr._obj.value = 9
            return 1
        if calls == 2:
            # Leave avail_ptr._obj.value untouched; _drain_pipe_windows must have reset it to 0.
            return 1
        return 0

    fake_k32 = MagicMock()
    fake_k32.PeekNamedPipe.side_effect = _peek_broken_pipe
    monkeypatch.setattr(wr, "_win_osfhandle", lambda _fd: handle_64)
    monkeypatch.setattr(wr, "_win_pipe_kernel32", lambda: fake_k32)
    monkeypatch.setattr(wr, "_win_last_error", lambda: 109)  # ERROR_BROKEN_PIPE

    wr._drain_pipe_windows(stream, state, stop_readers, lambda st, data: st.chunks.append(data))
    assert stream.closed is True
    assert state.eof is True
    assert b"".join(state.chunks) == b"win-chunk"
    assert isinstance(seen_handles[0], ctypes.c_void_p)
    assert seen_handles[0].value == handle_64
    assert seen_initial_avails == [0, 0, 0]

    # 2) ERROR_PIPE_NOT_CONNECTED (233) also marks clean EOF.
    r2_fd, w2_fd = os.pipe()
    os.close(w2_fd)
    stream2 = os.fdopen(r2_fd, "rb", buffering=0)
    state2 = wr._PipeDrainState()
    fake_k32.PeekNamedPipe.side_effect = None
    fake_k32.PeekNamedPipe.return_value = 0
    monkeypatch.setattr(wr, "_win_last_error", lambda: 233)
    wr._drain_pipe_windows(stream2, state2, threading.Event(), lambda st, data: st.chunks.append(data))
    assert stream2.closed is True
    assert state2.eof is True

    # 3) Non-EOF errors like ERROR_INVALID_HANDLE (6) or ERROR_ACCESS_DENIED (5) fail closed (eof=False).
    for non_eof_err in (6, 5):
        r3_fd, w3_fd = os.pipe()
        os.close(w3_fd)
        stream3 = os.fdopen(r3_fd, "rb", buffering=0)
        state3 = wr._PipeDrainState()
        monkeypatch.setattr(wr, "_win_last_error", lambda err=non_eof_err: err)
        wr._drain_pipe_windows(stream3, state3, threading.Event(), lambda st, data: st.chunks.append(data))
        assert stream3.closed is True
        assert state3.eof is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGKILL of the runner process")
def test_mid_layer_kill_keeps_finished_sibling_checkpoint(tmp_path: Path) -> None:
    """A SIGKILL after one node in a layer finished must not lose that node's checkpoint (#8201)."""
    import os
    import signal
    import time

    workdir = tmp_path / "run"
    workdir.mkdir()
    grant_workspace_trust(workdir)
    manifest = tmp_path / "mid-layer.yaml"
    manifest.write_text(
        """
name: mid-layer-kill
description: "One fast node and one slow node share a ready layer"
version: "1.0.0"
nodes:
  - id: fast
    command: "echo fast >> effects.txt"
  - id: slow
    command: "while [ ! -e release.txt ]; do sleep 0.05; done"
""",
        encoding="utf-8",
    )
    launcher = (
        "import sys\n"
        "from pathlib import Path\n"
        "from bernstein.core.workflows import load_workflow_spec_from_text\n"
        "from bernstein.core.workflows.workflow_runner import WorkflowRunner\n"
        "spec = load_workflow_spec_from_text(Path(sys.argv[1]).read_text())\n"
        "WorkflowRunner(workdir=Path.cwd()).run(spec, run_id=sys.argv[2])\n"
    )

    def wait_for(condition: Callable[[], bool], timeout_seconds: float) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return condition()

    effects = workdir / "effects.txt"
    release = workdir / "release.txt"
    checkpoint = workdir / "runs" / "mid-layer" / "fast.node.json"
    child = subprocess.Popen(
        [sys.executable, "-c", launcher, str(manifest), "mid-layer"],
        cwd=workdir,
        start_new_session=True,
    )
    try:
        assert wait_for(lambda: effects.exists() and "fast" in effects.read_text(encoding="utf-8"), 30)
        # The finished node has a whole running sibling left, so a checkpoint written only
        # after the layer joins never appears and this poll expires.
        wait_for(checkpoint.exists, 2.0)
    finally:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
        # The killed layer's slow command runs in its own session, so release it explicitly.
        release.touch()

    assert not (workdir / "runs" / "mid-layer" / "run_complete.json").exists()
    assert effects.read_text(encoding="utf-8").split() == ["fast"]

    spec = load_workflow_spec_from_text(manifest.read_text(encoding="utf-8"))
    resumed = WorkflowRunner(workdir=workdir).resume(spec, run_id="mid-layer")

    assert resumed.succeeded is True
    assert effects.read_text(encoding="utf-8").split() == ["fast"]
    by_id = {node.node_id: node for node in resumed.nodes}
    assert by_id["fast"].status == NodeStatus.SUCCESS
    assert by_id["slow"].status == NodeStatus.SUCCESS
