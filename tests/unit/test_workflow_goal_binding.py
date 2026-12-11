"""The first workflow goal belongs to its run ID, including across resume entry points."""

from __future__ import annotations

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from bernstein.cli.commands.workflow_cmd import workflow_group
from bernstein.core import workflows
from bernstein.core.persistence import file_locks
from bernstein.core.workflows import (
    NodeExecution,
    NodeStatus,
    WorkflowRunError,
    WorkflowRunner,
    load_workflow_spec_from_text,
)
from bernstein.core.workflows.workflow_runner import (
    load_spec_snapshot,
    record_node_state,
    record_run_complete,
    record_spec_snapshot,
    spec_digest,
)

_GOAL = " original e\u0301 🪴 "
_MANIFEST = """name: sample
description: Synthetic checkpoint
version: "1.0.0"
nodes:
  - {id: first, agent: backend, prompt: first}
  - {id: next, agent: backend, prompt: 'continue {goal}', depends_on: [first]}
"""


def _files(root: Path, rid: str) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (root / "runs" / rid).iterdir() if p.is_file()}


def _runner(root: Path):
    emitted = []
    spawner = Mock()
    spawner.spawn_for_tasks.side_effect = [SimpleNamespace(id="first-session"), KeyboardInterrupt()]
    runner = WorkflowRunner(workdir=root, spawner=spawner, audit_emitter=lambda *event: emitted.append(event))
    return runner, spawner, emitted


@pytest.mark.parametrize("entry", ["resume", "run"])
@pytest.mark.parametrize("changed", ["", _GOAL.strip(), _GOAL.replace("e\u0301", "é"), "entirely different"])
def test_interrupted_run_refuses_changed_goal_before_effects(tmp_path: Path, entry: str, changed: str) -> None:
    runner, spawner, events = _runner(tmp_path)
    spec = load_workflow_spec_from_text(_MANIFEST)
    with pytest.raises(KeyboardInterrupt):
        runner.run(spec, goal=_GOAL, run_id="partial")
    before = _files(tmp_path, "partial")
    events.clear()
    spawner.reset_mock()
    spawner.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="unexpected")
    with pytest.raises(WorkflowRunError, match="goal") as error:
        getattr(runner, entry)(spec, goal=changed, run_id="partial")
    assert changed == "" or changed not in str(error.value)
    assert _GOAL not in str(error.value)
    assert not any(e[0] in {"workflow.start", "workflow.resume", "workflow.node_start"} for e in events)
    spawner.spawn_for_tasks.assert_not_called()
    assert _files(tmp_path, "partial") == before

    spawner.spawn_for_tasks.side_effect = [SimpleNamespace(id="next-session")]
    final = getattr(runner, entry)(spec, goal=_GOAL, run_id="partial")
    assert final.succeeded
    assert [n.session_id for n in final.nodes] == ["first-session", "next-session"]
    assert spawner.spawn_for_tasks.call_args.args[0][0].description == "continue " + _GOAL
    assert any(e[2].get("goal") == _GOAL for e in events)
    assert _files(tmp_path, "partial")["first.node.json"] == before["first.node.json"]
    saved_snapshot = load_spec_snapshot(tmp_path, "partial")
    assert saved_snapshot is not None
    assert saved_snapshot["goal_digest"] == hashlib.sha256(_GOAL.encode()).hexdigest()
    initial = json.loads(before["spec_snapshot.json"])
    assert set(initial) == {"version", "spec_name", "spec_version", "spec_digest", "node_ids", "source", "goal_digest"}
    assert _GOAL not in initial.values()


@pytest.mark.parametrize("bad_binding", [None, 0, "", "invalid-goal-text", "A" * 64, "0" * 63])
@pytest.mark.parametrize("entry", ["resume", "run"])
def test_invalid_present_binding_rejects_without_legacy_exemption(tmp_path: Path, bad_binding, entry: str) -> None:
    spec = load_workflow_spec_from_text(_MANIFEST.replace("continue {goal}", "independent"))
    record_spec_snapshot(tmp_path, "old", spec)
    path = tmp_path / "runs/old/spec_snapshot.json"
    payload = json.loads(path.read_bytes())
    payload["goal_digest"] = bad_binding
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = _files(tmp_path, "old")
    runner, spawner, _ = _runner(tmp_path)
    spawner.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="unexpected")
    with pytest.raises(WorkflowRunError, match="goal") as error:
        getattr(runner, entry)(spec, run_id="old")
    assert "invalid-goal-text" not in str(error.value)
    assert _files(tmp_path, "old") == before
    spawner.spawn_for_tasks.assert_not_called()


@pytest.mark.parametrize(
    ("state", "dependency", "refuse"),
    [
        ("failed", "", True),
        ("failed", ", depends_on: [first]", False),
        ("condition-skipped", ", depends_on: [first]", True),
        ("blocked", ", depends_on: [first]", False),
        ("done-goal", ", depends_on: [first]", False),
        ("pending", ", depends_on: [first]", True),
    ],
)
@pytest.mark.parametrize("entry", ["resume", "run"])
def test_legacy_goal_reachability(tmp_path: Path, state: str, dependency: str, refuse: bool, entry: str) -> None:
    node = "agent: backend, prompt: 'original {goal}'" if state == "done-goal" else "command: synthetic-first"
    later = "static" if state == "done-goal" else "needs {goal}"
    text = _MANIFEST.split("nodes:")[0] + (
        f"nodes:\n  - {{id: first, {node}}}\n"
        f"  - {{id: next, agent: backend, prompt: '{later}', when: dynamic{dependency}}}\n"
    )
    spec = load_workflow_spec_from_text(text)
    digest = record_spec_snapshot(tmp_path, "legacy", spec)
    if state != "pending":
        status = {"failed": NodeStatus.FAILED, "done-goal": NodeStatus.SUCCESS}.get(state, NodeStatus.SKIPPED)
        record_node_state(
            tmp_path, "legacy", NodeExecution("first", status, condition_skipped=state == "condition-skipped"), digest
        )
    runner, spawner, events = _runner(tmp_path)
    runner._loop_predicate_passes = Mock(return_value=True)
    spawner.spawn_for_tasks.side_effect = [SimpleNamespace(id="static")]
    before = _files(tmp_path, "legacy")
    if refuse:
        with pytest.raises(WorkflowRunError, match="new run"):
            getattr(runner, entry)(spec, run_id="legacy", goal=_GOAL)
        assert _files(tmp_path, "legacy") == before
        runner._loop_predicate_passes.assert_not_called()
        spawner.spawn_for_tasks.assert_not_called()
        assert not any(e[0] in {"workflow.start", "workflow.resume"} for e in events)
    else:
        getattr(runner, entry)(spec, run_id="legacy", goal=_GOAL)
        assert spawner.spawn_for_tasks.call_count == int(state == "done-goal")
        assert _files(tmp_path, "legacy")["spec_snapshot.json"] == before["spec_snapshot.json"]


@pytest.mark.parametrize(("initial", "resumed"), [({}, {"goal": ""}), ({"goal": ""}, {})])
def test_bound_empty_goal_and_goal_independent_manifest(tmp_path: Path, initial: dict, resumed: dict) -> None:
    spec = load_workflow_spec_from_text(_MANIFEST.replace("continue {goal}", "static"))
    runner, spawner, _ = _runner(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        runner.run(spec, run_id="empty", **initial)
    before = _files(tmp_path, "empty")
    with pytest.raises(WorkflowRunError, match="goal"):
        runner.resume(spec, run_id="empty", goal="new")
    assert _files(tmp_path, "empty") == before
    spawner.spawn_for_tasks.side_effect = [SimpleNamespace(id="resumed")]
    assert runner.resume(spec, run_id="empty", **resumed).succeeded


@pytest.mark.parametrize("entry", ["resume", "run"])
def test_original_manifest_and_finished_run_protections(tmp_path: Path, entry: str) -> None:
    spec = load_workflow_spec_from_text(_MANIFEST)
    changed = load_workflow_spec_from_text(_MANIFEST.replace("continue {goal}", "other"))
    runner, spawner, events = _runner(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        runner.run(spec, run_id="same", goal=_GOAL)
    before = _files(tmp_path, "same")
    # An older helper caller must also preserve a bound snapshot.
    record_spec_snapshot(tmp_path, "same", spec, "other-source")
    events.clear()
    with pytest.raises(WorkflowRunError, match="spec digest mismatch"):
        getattr(runner, entry)(changed, run_id="same", goal=_GOAL)
    assert not events
    assert _files(tmp_path, "same") == before
    spawner.spawn_for_tasks.side_effect = [SimpleNamespace(id="last")]
    assert runner.resume(spec, run_id="same", goal=_GOAL).succeeded
    finished = _files(tmp_path, "same")
    events.clear()
    with pytest.raises(WorkflowRunError, match="already completed"):
        getattr(runner, entry)(spec, run_id="same", goal="unrecorded")
    assert not any("goal" in event[2] for event in events)
    assert _files(tmp_path, "same") == finished


@pytest.mark.parametrize("entry", ["resume", "run"])
@pytest.mark.parametrize("goal", [_GOAL, "changed-goal"])
@pytest.mark.parametrize("orphaned_node", [False, True])
def test_missing_snapshot_with_retained_progress(tmp_path: Path, entry: str, goal: str, orphaned_node: bool) -> None:
    runner, spawner, events = _runner(tmp_path)
    runner._loop_predicate_passes = Mock(return_value=True)
    manifest = _MANIFEST.replace("depends_on: [first]", "depends_on: [first], when: synthetic")
    spec = load_workflow_spec_from_text(manifest)
    with pytest.raises(KeyboardInterrupt):
        runner.run(spec, goal=_GOAL, run_id="partial")
    (tmp_path / "runs/partial/spec_snapshot.json").unlink()
    surviving = _files(tmp_path, "partial")
    assert "first.node.json" in surviving and "next.node.json" not in surviving

    events.clear()
    spawner.reset_mock()
    runner._loop_predicate_passes.reset_mock()
    spawner.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="unexpected")
    if orphaned_node:
        manifest = manifest.replace("id: first", "id: replacement").replace("[first]", "[replacement]")
        spec = load_workflow_spec_from_text(manifest)
    with pytest.raises(WorkflowRunError, match=r"spec_snapshot\.json"):
        getattr(runner, entry)(spec, goal=goal, run_id="partial")
    assert _files(tmp_path, "partial") == surviving
    assert events == []
    spawner.spawn_for_tasks.assert_not_called()
    runner._loop_predicate_passes.assert_not_called()


@pytest.mark.parametrize("progress", ["node", "completion"])
def test_missing_snapshot_checks_run_progress_inside_initialization_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, progress: str
) -> None:
    spec = load_workflow_spec_from_text(_MANIFEST)
    runner, spawner, events = _runner(tmp_path)
    spawner.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="unexpected")
    lock = file_locks.cross_process_lock
    surviving = {}

    @contextmanager
    def publish_progress_before_lock_is_yielded(lock_path: Path, timeout: float | None = None):
        with lock(lock_path, timeout=timeout):
            if progress == "node":
                record_node_state(tmp_path, "partial", NodeExecution("retained", NodeStatus.SUCCESS), spec_digest(spec))
            else:
                record_run_complete(tmp_path, "partial", True)
            surviving.update(_files(tmp_path, "partial"))
            yield

    monkeypatch.setattr(file_locks, "cross_process_lock", publish_progress_before_lock_is_yielded)
    with pytest.raises(WorkflowRunError, match=r"spec_snapshot\.json"):
        runner.run(spec, goal=_GOAL, run_id="partial")
    assert _files(tmp_path, "partial") == surviving
    assert events == []
    spawner.spawn_for_tasks.assert_not_called()


@pytest.mark.parametrize("entry", ["resume", "run"])
@pytest.mark.parametrize("legacy", [False, True])
def test_snapshot_event_follows_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, legacy: bool
) -> None:
    cwd = tmp_path / "shell"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    workdir = tmp_path / "workflow"
    state_dir = workdir / "runs/partial"
    state_dir.mkdir(parents=True)
    (state_dir / "spec_snapshot.lock").touch()
    temp_name = "spec_snapshot.json.tmp.1.1234abcd"
    (state_dir / temp_name).write_bytes(b"discarded initializer")
    spec = load_workflow_spec_from_text(_MANIFEST.replace("continue {goal}", "independent"))
    runner, spawner, events = _runner(workdir)
    goal = "" if legacy else _GOAL
    if legacy:
        record_spec_snapshot(workdir, "partial", spec)
    else:
        with pytest.raises(KeyboardInterrupt):
            runner.run(spec, run_id="partial", goal=goal)
        assert [e for e in events if e[0] == "workflow.spec_snapshot_recorded"] == [
            ("workflow.spec_snapshot_recorded", spec.name, {"run_id": "partial", "spec_digest": spec_digest(spec)})
        ]
        events.clear()
    before = _files(workdir, "partial")
    assert "spec_snapshot.json" in before
    assert not (cwd / "runs").exists() and not (workdir / ".sdd/runs").exists()
    spawner.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="last")
    assert getattr(runner, entry)(spec, run_id="partial", goal=goal).succeeded
    assert events[0] == (
        "workflow.resume" if entry == "resume" else "workflow.start",
        spec.name,
        {"run_id": "partial", "node_count": 2, "goal": goal},
    )
    assert events[-1][0] == "workflow.finish"
    assert not any(e[0] == "workflow.spec_snapshot_recorded" for e in events)
    after = _files(workdir, "partial")
    assert after["spec_snapshot.json"] == before["spec_snapshot.json"]
    assert after[temp_name] == before[temp_name]


def test_cli_run_and_resume_preserve_original_goal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner, spawner, events = _runner(tmp_path)
    monkeypatch.setattr(workflows, "WorkflowRunner", lambda **_: runner)
    manifest = tmp_path / "sample.yaml"
    manifest.write_text(_MANIFEST, encoding="utf-8")
    cli = CliRunner()
    start = cli.invoke(workflow_group, ["run", str(manifest), "-g", _GOAL])
    assert start.exit_code == 1
    rid = next((tmp_path / "runs").iterdir()).name
    before = _files(tmp_path, rid)
    events.clear()
    for extra in ([], ["-g", "different-input"]):
        rejected = cli.invoke(workflow_group, ["resume", rid, "-m", str(manifest), *extra])
        assert rejected.exit_code == 1 and "goal" in rejected.output.lower()
        assert "different-input" not in rejected.output and _GOAL not in rejected.output
        assert _files(tmp_path, rid) == before
    assert not any(e[0] == "workflow.resume" for e in events)
    spawner.spawn_for_tasks.side_effect = [SimpleNamespace(id="next")]
    result = cli.invoke(workflow_group, ["resume", rid, "-m", str(manifest), "-g", _GOAL])
    assert result.exit_code == 0, result.output
    assert spawner.spawn_for_tasks.call_args.args[0][0].description == "continue " + _GOAL
    finished = cli.invoke(workflow_group, ["resume", rid, "-g", "different-input"])
    assert finished.exit_code == 0 and "already completed" in finished.output


@pytest.mark.parametrize("goal", [_GOAL, "changed-goal"])
def test_cli_reports_missing_snapshot_at_direct_workflow_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, goal: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", str(len(str(tmp_path)) + 120))
    manifest = tmp_path / "sample.yaml"
    manifest.write_text(_MANIFEST, encoding="utf-8")
    spec = load_workflow_spec_from_text(_MANIFEST)
    runner, _, _ = _runner(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        runner.run(spec, run_id="partial", goal=_GOAL)
    (tmp_path / "runs/partial/spec_snapshot.json").unlink()
    before = _files(tmp_path, "partial")
    result = CliRunner().invoke(workflow_group, ["resume", "partial", "-m", str(manifest), "-g", goal])
    assert result.exit_code == 1
    flattened = " ".join(result.output.split())
    assert "spec_snapshot.json" in flattened
    assert f"{tmp_path / 'runs'}" in flattened and ".sdd/runs" not in flattened
    assert _files(tmp_path, "partial") == before


def test_cli_help_describes_checkpoint_and_goal_requirements() -> None:
    result = CliRunner().invoke(workflow_group, ["resume", "--help"])
    assert result.exit_code == 0
    flattened = " ".join(result.output.split())
    assert "runs/<run_id>/" in flattened and "current working directory" in flattened
    assert "exact original goal" in flattened.lower()
    assert "original goal was empty" in flattened and "older goal-independent runs" in flattened


def test_different_goal_initializers_publish_one_winner(tmp_path: Path) -> None:
    spec = load_workflow_spec_from_text(_MANIFEST)
    entrants = threading.Barrier(2)
    finished = threading.Event()
    dispatches = []

    def start(goal):
        def dispatch(tasks):
            dispatches.append(goal)
            assert finished.wait(5)
            raise KeyboardInterrupt()

        spawner = Mock()
        spawner.spawn_for_tasks.side_effect = dispatch
        entrants.wait(5)
        try:
            WorkflowRunner(workdir=tmp_path, spawner=spawner).run(spec, run_id="race", goal=goal)
        except WorkflowRunError:
            finished.set()
            return "rejected", goal
        except KeyboardInterrupt:
            return "winner", goal
        raise AssertionError("expected interruption or goal rejection")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(start, ["alpha-test", "beta-test"]))
    assert set(results) == {"winner", "rejected"}
    assert dispatches == [results["winner"]]
    winner_snapshot = load_spec_snapshot(tmp_path, "race")
    assert winner_snapshot is not None
    assert winner_snapshot["goal_digest"] == hashlib.sha256(results["winner"].encode()).hexdigest()


def test_losing_goal_contender_leaves_no_loop_initialization_record_and_cannot_exceed_max_iterations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the combined #7882 + #7883 contention hazard:
    a contender losing the goal check must never leave command_loops.json in
    'initializing' state or cause a later resume to run 3 iterations on a limit of 2.
    """
    from bernstein.core.persistence.atomic_write import write_atomic_json
    from bernstein.core.workflows import workflow_runner as wr

    loop_manifest = """name: loop-goal-race
description: Command loop with max_iterations=2
version: "1.0.0"
nodes:
  - id: loop
    command: body
    loop:
      until: stop_check
      max_iterations: 2
  - id: summary
    depends_on: [loop]
    agent: backend
    prompt: "Summarize {goal}"
"""
    spec = load_workflow_spec_from_text(loop_manifest)
    digest = spec_digest(spec)
    body_runs = 0

    def fake_execute_once(_self: WorkflowRunner, node: Any, *, goal: str, run_id: str, iteration: int) -> NodeExecution:
        nonlocal body_runs
        body_runs += 1
        return NodeExecution(node_id=node.id, status=NodeStatus.SUCCESS, exit_code=0, stdout=f"iter-{body_runs}")

    monkeypatch.setattr(WorkflowRunner, "_execute_once", fake_execute_once)
    monkeypatch.setattr(WorkflowRunner, "_loop_predicate_passes", lambda _self, _pred: False)

    # 1. Cross-version contention: a pre-loop-marker (#7883-only) winner publishes
    # spec_snapshot.json for "winner-goal" and executes iteration 1 while the
    # combined runner attempts to initialize the same run_id with "loser-goal".
    real_init_snapshot = wr._initialize_snapshot

    def winner_publishes_during_snapshot_race(
        workdir: Path,
        run_id: str,
        s: Any,
        source: str | None,
        d: str,
        g_digest: str | None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        nonlocal body_runs
        snap_path = workdir / "runs" / run_id / "spec_snapshot.json"
        if not snap_path.exists():
            write_atomic_json(
                snap_path,
                {
                    "version": 1,
                    "spec_name": s.name,
                    "spec_version": s.version,
                    "spec_digest": d,
                    "node_ids": [n.id for n in s.nodes],
                    "source": source,
                    "goal_digest": hashlib.sha256(b"winner-goal").hexdigest(),
                },
            )
            # Winner already ran iteration 1 before being interrupted without .loop.json.
            body_runs += 1
        return real_init_snapshot(workdir, run_id, s, source, d, g_digest, **kwargs)

    with monkeypatch.context() as race_ctx:
        race_ctx.setattr(wr, "_initialize_snapshot", winner_publishes_during_snapshot_race)
        with pytest.raises(WorkflowRunError, match="goal mismatch"):
            WorkflowRunner(workdir=tmp_path).run(spec, run_id="race-2", goal="loser-goal")

    assert body_runs == 1
    # Contender must have rolled back any tentative command_loops.json initialization marker.
    assert set(_files(tmp_path, "race-2")) == {"spec_snapshot.json"}

    # Later resume with "winner-goal" must refuse uncertain legacy loop rather than
    # running iterations 2 and 3 (which would total 3 iterations on max_iterations=2).
    for entry in ("resume", "run"):
        with pytest.raises(WorkflowRunError, match="uncertain legacy command loop loop"):
            getattr(WorkflowRunner(workdir=tmp_path), entry)(spec, run_id="race-2", goal="winner-goal")
    assert body_runs == 1

    # 2. Combined-runner checkpointed loop interrupted after iteration 1:
    # goal-mismatched contenders fail closed without touching checkpoints, and
    # resuming with the original goal runs only iteration 2 (2 total, never 3).
    body_runs = 0

    def stop_after_iter_1(event: str, *_args: Any) -> None:
        if event == "workflow.loop_continue":
            raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        WorkflowRunner(workdir=tmp_path, audit_emitter=stop_after_iter_1).run(
            spec, run_id="checkpointed-2", goal="winner-goal"
        )
    assert body_runs == 1
    saved_after_iter_1 = _files(tmp_path, "checkpointed-2")
    assert {"spec_snapshot.json", "command_loops.json", "loop.loop.json"} <= set(saved_after_iter_1)

    for entry in ("resume", "run"):
        with pytest.raises(WorkflowRunError, match="goal mismatch"):
            getattr(WorkflowRunner(workdir=tmp_path), entry)(spec, run_id="checkpointed-2", goal="loser-goal")
        assert _files(tmp_path, "checkpointed-2") == saved_after_iter_1
    assert body_runs == 1

    spawner = Mock()
    spawner.spawn_for_tasks.return_value = SimpleNamespace(id="summary-session")
    resumed_exec = WorkflowRunner(workdir=tmp_path, spawner=spawner).resume(
        spec, run_id="checkpointed-2", goal="winner-goal"
    )
    assert not resumed_exec.succeeded
    assert resumed_exec.nodes[0].iterations == 2
    assert body_runs == 2

    # 3. Defense-in-depth: even if an unpatched contender previously left a stale
    # command_loops.json {"phase": "initializing"} without matching goal_digest,
    # resume refuses rather than trusting the foreign initialization marker.
    body_runs = 1
    stale_dir = tmp_path / "runs" / "stale-init"
    write_atomic_json(
        stale_dir / "spec_snapshot.json",
        {
            "version": 1,
            "spec_name": spec.name,
            "spec_version": spec.version,
            "spec_digest": digest,
            "node_ids": [n.id for n in spec.nodes],
            "source": spec.name,
            "goal_digest": hashlib.sha256(b"winner-goal").hexdigest(),
        },
    )
    for bad_marker in (
        {"version": 2, "spec_digest": digest, "phase": "initializing"},
        {
            "version": 2,
            "spec_digest": digest,
            "phase": "initializing",
            "goal_digest": hashlib.sha256(b"loser-goal").hexdigest(),
        },
    ):
        write_atomic_json(stale_dir / "command_loops.json", bad_marker)
        for entry in ("resume", "run"):
            with pytest.raises(WorkflowRunError, match="command-loop initialization conflicts"):
                getattr(WorkflowRunner(workdir=tmp_path), entry)(spec, run_id="stale-init", goal="winner-goal")
        assert body_runs == 1


def test_legacy_always_run_agent_prompt_with_goal_is_refused(tmp_path: Path) -> None:
    """An always_run agent node referencing {goal} remains reachable after an upstream failure."""
    manifest = """name: legacy-cleanup-goal
description: Cleanup prompt uses goal
version: "1.0.0"
nodes:
  - id: build
    command: "exit 1"
  - id: notify
    depends_on: [build]
    always_run: true
    agent: backend
    prompt: "Report failure for {goal}"
"""
    spec = load_workflow_spec_from_text(manifest)
    digest = record_spec_snapshot(tmp_path, "legacy-ar", spec)
    record_node_state(tmp_path, "legacy-ar", NodeExecution("build", NodeStatus.FAILED, exit_code=1), digest)
    spawner = Mock()
    runner = WorkflowRunner(workdir=tmp_path, spawner=spawner)
    for entry in ("resume", "run"):
        with pytest.raises(WorkflowRunError, match="no original goal binding"):
            getattr(runner, entry)(spec, run_id="legacy-ar", goal="guessed-goal")
    spawner.spawn_for_tasks.assert_not_called()


@pytest.mark.parametrize("entry", ["resume", "run"])
def test_legacy_terminal_loop_checkpoint_governs_goal_reachability_without_premature_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    """Combined #7882 + #7883 boundary:
    (a) durable failed .loop.json unblocks legacy recovery past a later-layer goal descendant;
    (b) an eligible same-layer goal-bearing sibling still refuses before .loop.json promotion;
    (c) durable .loop.json alone without spec_snapshot.json refuses recovery;
    (d) pre-publication initializing marker alone allows a fresh run() start while refusing resume().
    """
    from bernstein.core.persistence.atomic_write import write_atomic_json
    from bernstein.core.workflows import workflow_runner as wr

    manifest = """name: legacy-loop-boundary
description: Durable loop terminal state vs goal prompts
version: "1.0.0"
nodes:
  - id: loop
    command: body
    loop:
      until: stop_check
      max_iterations: 2
  - id: sibling
    agent: backend
    prompt: "Parallel {goal}"
  - id: summary
    depends_on: [loop]
    agent: backend
    prompt: "Summarize {goal}"
"""
    spec = load_workflow_spec_from_text(manifest)
    digest = spec_digest(spec)
    monkeypatch.setattr(
        WorkflowRunner,
        "_execute_once",
        lambda _self, node, **_kw: NodeExecution(node_id=node.id, status=NodeStatus.SUCCESS, exit_code=0),
    )
    monkeypatch.setattr(WorkflowRunner, "_loop_predicate_passes", lambda _self, _pred: True)

    # (d) Pre-publication initializing marker alone: refuses resume(), allows fresh run().
    init_dir = tmp_path / "runs" / "init-only"
    write_atomic_json(
        init_dir / "command_loops.json",
        {
            "version": 2,
            "spec_digest": digest,
            "phase": "initializing",
            "goal_digest": hashlib.sha256(_GOAL.encode("utf-8")).hexdigest(),
        },
    )
    init_before = _files(tmp_path, "init-only")
    spawner_init = Mock()
    spawner_init.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="sess")
    if entry == "resume":
        with pytest.raises(WorkflowRunError, match="no workflow run state"):
            WorkflowRunner(workdir=tmp_path, spawner=spawner_init).resume(spec, run_id="init-only", goal=_GOAL)
        assert _files(tmp_path, "init-only") == init_before
    else:
        finished = WorkflowRunner(workdir=tmp_path, spawner=spawner_init).run(spec, run_id="init-only", goal=_GOAL)
        assert finished.succeeded
        assert json.loads((init_dir / "command_loops.json").read_text(encoding="utf-8"))["phase"] == "active"

    # (c) Durable .loop.json as sole surviving progress without spec_snapshot.json refuses recovery.
    orphan_dir = tmp_path / "runs" / "orphan-loop"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    wr._CommandLoopState(orphan_dir / "loop.loop.json", "loop", digest).write(
        "terminal",
        2,
        NodeExecution("loop", NodeStatus.FAILED, iterations=2, exit_code=1, error="exhausted"),
    )
    orphan_before = _files(tmp_path, "orphan-loop")
    with pytest.raises(WorkflowRunError, match=r"spec_snapshot\.json"):
        getattr(WorkflowRunner(workdir=tmp_path, spawner=Mock()), entry)(spec, run_id="orphan-loop", goal=_GOAL)
    assert _files(tmp_path, "orphan-loop") == orphan_before

    # (b) Legacy snapshot + durable failed loop.loop.json + unexecuted same-layer goal-bearing sibling:
    # must refuse BEFORE promoting loop.loop.json to loop.node.json (files byte-identical).
    record_spec_snapshot(tmp_path, "leg-boundary", spec)
    leg_dir = tmp_path / "runs" / "leg-boundary"
    write_atomic_json(leg_dir / "command_loops.json", {"version": 2, "spec_digest": digest, "phase": "active"})
    wr._CommandLoopState(leg_dir / "loop.loop.json", "loop", digest).write(
        "terminal",
        2,
        NodeExecution("loop", NodeStatus.FAILED, iterations=2, exit_code=1, error="exhausted"),
    )
    sibling_pending_before = _files(tmp_path, "leg-boundary")
    spawner = Mock()
    events: list[Any] = []
    runner = WorkflowRunner(workdir=tmp_path, spawner=spawner, audit_emitter=lambda *e: events.append(e))
    with pytest.raises(WorkflowRunError, match="no original goal binding"):
        getattr(runner, entry)(spec, run_id="leg-boundary", goal=_GOAL)
    assert _files(tmp_path, "leg-boundary") == sibling_pending_before
    assert "loop.node.json" not in _files(tmp_path, "leg-boundary")
    assert events == []
    spawner.spawn_for_tasks.assert_not_called()

    # (a) Once same-layer sibling is already completed, durable failed loop.loop.json blocks
    # later-layer goal-bearing summary, so legacy recovery succeeds without needing {goal}.
    record_node_state(
        tmp_path,
        "leg-boundary",
        NodeExecution("sibling", NodeStatus.SUCCESS, session_id="done-sibling"),
        digest,
    )
    recovered = getattr(runner, entry)(spec, run_id="leg-boundary")
    assert not recovered.succeeded
    by_id = {n.node_id: n for n in recovered.nodes}
    assert by_id["loop"].status == NodeStatus.FAILED
    assert by_id["sibling"].status == NodeStatus.SUCCESS
    assert by_id["summary"].status == NodeStatus.SKIPPED
    assert "loop.node.json" in _files(tmp_path, "leg-boundary")
    spawner.spawn_for_tasks.assert_not_called()


def test_contender_snapshot_validation_error_rolls_back_tentative_loop_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 1 + Nit 2: if record_spec_snapshot raises WorkflowRunError (e.g. spec digest
    mismatch against a concurrent winner), tentative command_loops.json is unlinked so the
    winner's resume is unpoisoned; and lost-race preflight reports non-legacy when origin exists.
    """
    from bernstein.core.persistence.atomic_write import write_atomic_json
    from bernstein.core.workflows import workflow_runner as wr

    base_manifest = """name: race-spec
description: Spec mismatch during contention
version: "1.0.0"
nodes:
  - id: loop
    command: body
    loop:
      until: stop_check
      max_iterations: {cap}
"""
    spec_winner = load_workflow_spec_from_text(base_manifest.format(cap=2))
    spec_loser = load_workflow_spec_from_text(base_manifest.format(cap=3))
    winner_digest = spec_digest(spec_winner)

    monkeypatch.setattr(
        WorkflowRunner,
        "_execute_once",
        lambda _self, node, **_kw: NodeExecution(node_id=node.id, status=NodeStatus.SUCCESS, exit_code=0),
    )
    monkeypatch.setattr(WorkflowRunner, "_loop_predicate_passes", lambda _self, _pred: True)

    real_init = wr._initialize_snapshot

    def winner_publishes_different_spec(
        workdir: Path,
        run_id: str,
        s: Any,
        source: str | None,
        d: str,
        g_digest: str | None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        snap_path = workdir / "runs" / run_id / "spec_snapshot.json"
        if not snap_path.exists():
            write_atomic_json(
                snap_path,
                {
                    "version": 1,
                    "spec_name": spec_winner.name,
                    "spec_version": spec_winner.version,
                    "spec_digest": winner_digest,
                    "node_ids": [n.id for n in spec_winner.nodes],
                    "source": spec_winner.name,
                    "goal_digest": hashlib.sha256(b"winner").hexdigest(),
                },
            )
            write_atomic_json(
                snap_path.parent / "command_loops.json",
                {"version": 2, "spec_digest": winner_digest, "phase": "active"},
            )
            wr._CommandLoopState(snap_path.parent / "loop.loop.json", "loop", winner_digest).write("ready", 1)
        return real_init(workdir, run_id, s, source, d, g_digest, **kwargs)

    with monkeypatch.context() as race_ctx:
        race_ctx.setattr(wr, "_initialize_snapshot", winner_publishes_different_spec)
        # Seed empty run dir without command_loops.json so loser enters fresh=True and sets wrote_origin=True,
        # then test both when loser wrote tentative origin (no prior origin) and when winner wrote active origin.
        with pytest.raises(WorkflowRunError, match="spec digest mismatch"):
            WorkflowRunner(workdir=tmp_path).run(spec_loser, run_id="race-spec-clean", goal="loser")

    # Also test pure tentative-origin rollback when winner only wrote spec_snapshot.json (no winner command_loops.json).
    def winner_publishes_spec_only(
        workdir: Path,
        run_id: str,
        s: Any,
        source: str | None,
        d: str,
        g_digest: str | None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        snap_path = workdir / "runs" / run_id / "spec_snapshot.json"
        if not snap_path.exists():
            write_atomic_json(
                snap_path,
                {
                    "version": 1,
                    "spec_name": spec_winner.name,
                    "spec_version": spec_winner.version,
                    "spec_digest": winner_digest,
                    "node_ids": [n.id for n in spec_winner.nodes],
                    "source": spec_winner.name,
                    "goal_digest": hashlib.sha256(b"winner").hexdigest(),
                },
            )
        return real_init(workdir, run_id, s, source, d, g_digest, **kwargs)

    with monkeypatch.context() as race_ctx2:
        race_ctx2.setattr(wr, "_initialize_snapshot", winner_publishes_spec_only)
        with pytest.raises(WorkflowRunError, match="spec digest mismatch"):
            WorkflowRunner(workdir=tmp_path).run(spec_loser, run_id="race-spec-only", goal="loser")
    assert set(_files(tmp_path, "race-spec-only")) == {"spec_snapshot.json"}

    # Winner on race-spec-clean was not poisoned by loser's spec_digest and completes cleanly!
    resumed = WorkflowRunner(workdir=tmp_path).resume(spec_winner, run_id="race-spec-clean", goal="winner")
    assert resumed.succeeded

    # Nit 2: modern winner wrote spec_snapshot.json + active command_loops.json (missing loop.loop.json)
    # during lost race with same spec & goal -> error says "uncertain command loop", not "uncertain legacy".
    def modern_winner_without_loop_file(
        workdir: Path,
        run_id: str,
        s: Any,
        source: str | None,
        d: str,
        g_digest: str | None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        snap_path = workdir / "runs" / run_id / "spec_snapshot.json"
        if not snap_path.exists():
            write_atomic_json(
                snap_path,
                {
                    "version": 1,
                    "spec_name": s.name,
                    "spec_version": s.version,
                    "spec_digest": d,
                    "node_ids": [n.id for n in s.nodes],
                    "source": source,
                    "goal_digest": g_digest,
                },
            )
            write_atomic_json(
                snap_path.parent / "command_loops.json",
                {"version": 2, "spec_digest": d, "phase": "active"},
            )
        return real_init(workdir, run_id, s, source, d, g_digest, **kwargs)

    with monkeypatch.context() as race_ctx3:
        race_ctx3.setattr(wr, "_initialize_snapshot", modern_winner_without_loop_file)
        with pytest.raises(WorkflowRunError, match="uncertain command loop loop") as modern_exc:
            WorkflowRunner(workdir=tmp_path).run(spec_winner, run_id="race-modern", goal="winner")
    assert "legacy" not in str(modern_exc.value)


@pytest.mark.parametrize("entry", ["resume", "run"])
@pytest.mark.parametrize(
    "bad_bytes",
    [
        pytest.param(b"\xff\xfe", id="invalid-utf8"),
        pytest.param(b"{corrupt-json", id="invalid-json"),
        pytest.param(b"{}", id="missing-fields"),
        pytest.param(b'{"node_id": "first", "status": "bogus"}', id="invalid-status"),
    ],
)
def test_legacy_goal_check_fails_closed_on_corrupt_or_invalid_node_checkpoint(
    tmp_path: Path,
    entry: str,
    bad_bytes: bytes,
) -> None:
    """Should-fix 2: corrupt/non-UTF-8/invalid <node_id>.node.json in a legacy run must raise WorkflowRunError."""
    spec = load_workflow_spec_from_text(_MANIFEST.replace("continue {goal}", "static"))
    digest = record_spec_snapshot(tmp_path, "corrupt-node", spec)
    node_file = tmp_path / "runs" / "corrupt-node" / "first.node.json"
    if bad_bytes == b'{"node_id": "first", "status": "bogus"}':
        payload = json.dumps({"spec_digest": digest, "node_id": "first", "status": "bogus"}).encode("utf-8")
    else:
        payload = bad_bytes
    node_file.write_bytes(payload)
    before = _files(tmp_path, "corrupt-node")

    spawner = Mock()
    spawner.spawn_for_tasks.side_effect = lambda _tasks: SimpleNamespace(id="unexpected")
    runner = WorkflowRunner(workdir=tmp_path, spawner=spawner)
    with pytest.raises(WorkflowRunError, match=r"(unreadable|invalid) saved node"):
        getattr(runner, entry)(spec, run_id="corrupt-node", goal=_GOAL)
    assert _files(tmp_path, "corrupt-node") == before
    spawner.spawn_for_tasks.assert_not_called()
