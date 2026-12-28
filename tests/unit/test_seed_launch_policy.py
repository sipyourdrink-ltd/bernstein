"""Keep full run policy across goal, plan and recovery boundaries (#6642, #6604)."""

from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from bernstein.cli import run_bootstrap
from bernstein.core.config.seed import SeedError, parse_seed, resolve_seed_path
from bernstein.core.orchestration import bootstrap
from bernstein.core.orchestration.bootstrap import _start_watchdog
from bernstein.core.server import server_launch, server_supervisor
from bernstein.core.tasks.task_body import build_task_body
from tests.unit.test_issue_3255_plan_only_honors_plan_file import _run_impl_environment
from tests.unit.test_server_seed_selection import _Harness, _restart
from tests.unit.test_server_seed_selection import launch_harness as launch_harness

_POLICY = """\
cli: codex
model: opus
cells: 3
max_agents: 2
budget: "$9"
constraints: ["No external services"]
context_files: [design.md]
evolution_enabled: false
gate_repair_enabled: false
internal_llm_provider: local
quality_gates:
  enabled: true
  tests: true
  test_command: make check
formal_verification:
  timeout_s: 12
role_model_policy:
  backend:
    model: sonnet
    effort: high
admission:
  mode: enforce
  rules:
    - id: approved
      effect: allow
      adapters: [codex]
"""
_PLAN = """\
name: Selected plan
context_files: [plan.md]
stages:
  - name: build
    steps:
      - title: Build
        role: backend
        model: sonnet
        effort: high
        cli: claude
  - name: review
    depends_on: [build]
    steps:
      - title: Verify
        role: qa
"""


@pytest.fixture
def launches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_harness: _Harness) -> _Harness:
    """Exercise real bootstrap, selection and child env construction without processes."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BERNSTEIN_SEED_PATH", raising=False)
    monkeypatch.delenv("BERNSTEIN_ADAPTER", raising=False)

    def prepare(workdir: Path, **kw: Any) -> None:
        (workdir / ".sdd/runtime").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(bootstrap, "ensure_sdd", prepare)
    monkeypatch.setattr(bootstrap, "_goal_sync_and_plan", MagicMock(return_value=(0, "manager", None)))
    monkeypatch.setattr(bootstrap, "Status", MagicMock())
    monkeypatch.setattr(bootstrap.concurrent.futures, "ThreadPoolExecutor", MagicMock())
    monkeypatch.setattr(bootstrap, "auto_write_bernstein_yaml", MagicMock())
    monkeypatch.setattr(run_bootstrap, "_abort_if_default_branch_merge_target", MagicMock())
    monkeypatch.setattr(run_bootstrap, "_finalize_run_output", MagicMock())
    monkeypatch.setattr(run_bootstrap, "persist_server_port", MagicMock())
    monkeypatch.setattr(run_bootstrap, "_estimate_run_preview", MagicMock())
    monkeypatch.setattr(run_bootstrap, "_emit_preflight_runtime_warnings", MagicMock())
    monkeypatch.setattr("bernstein.evolution.invariants.verify_invariants", lambda _: (True, []))
    monkeypatch.setattr("bernstein.evolution.invariants.write_lockfile", MagicMock())
    return launch_harness


def _invoke(*args: str) -> Any:
    with _run_impl_environment():
        return CliRunner().invoke(run_bootstrap.run, ["--auto-approve", *args], catch_exceptions=False)


@pytest.mark.parametrize("mode", ["seed", "goal", "plan", "saved"])
@pytest.mark.parametrize("explicit", [True, False])
def test_full_policy_reaches_planning_and_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launches: _Harness, mode: str, explicit: bool
) -> None:
    selected = tmp_path / "selected policy.yaml"
    selected.write_text("goal: Original\n" + _POLICY)
    expected = parse_seed(selected)
    (tmp_path / "bernstein.yaml").write_text("goal: Wrong\n")
    monkeypatch.setenv("BERNSTEIN_SEED_PATH", str(tmp_path / "missing.yaml"))
    args = ["--seed", selected.name]
    if mode in {"plan", "saved"}:
        selected.write_text(_POLICY)
        with pytest.raises(SeedError, match="goal"):
            parse_seed(selected)
        plan = tmp_path / ("plan.yaml" if mode == "plan" else "plan.md")
        plan.write_text(_PLAN if mode == "plan" else "**Goal:** Selected plan\n")
        args.extend(["--from-plan", plan.name])
        expected = replace(expected, goal="Selected plan")
    elif mode == "goal":
        args.extend(["--goal", "Inline"])
        expected = replace(expected, goal="Inline")
    if explicit:
        args.extend(["--cli", "claude", "--model", "sonnet", "--cells", "1"])
        expected = replace(expected, cli="claude", model="sonnet", cells=1)
    before = selected.read_bytes()
    result = _invoke(*args)
    assert result.exit_code == 0, (result.output, result.exception)
    if mode == "seed":
        assert bootstrap._sync_and_plan_tasks.call_args.args[0] == expected
    else:
        planned = bootstrap._goal_sync_and_plan.call_args.kwargs
        assert planned["seed"] == expected
        if mode == "plan":
            first, second = planned["tasks"]
            assert (first.model, first.effort, first.cli) == ("sonnet", "high", "claude")
            assert first.metadata["context_files"] == ["plan.md"]
            assert second.depends_on == [first.id]
            payload = build_task_body(first)
            assert (payload["model"], payload["effort"], payload["cli"]) == ("sonnet", "high", "claude")
            assert payload["metadata"]["context_files"] == ["plan.md"]
    assert launches.spawner.call_args.kwargs["cells"] == expected.cells
    for launch in (launches.spawner, launches.watchdog):
        kw = launch.call_args.kwargs
        assert (kw["seed_path"], kw["adapter"], kw["model"]) == (selected, expected.cli, expected.model)
    _restart(launches.states[0], monkeypatch)
    for child in launches.launches:
        with patch.dict(os.environ, child.env, clear=True):
            assert resolve_seed_path(tmp_path) == selected
            assert parse_seed(selected) == expected
            assert parse_seed(tmp_path / "bernstein.yaml").goal == "Wrong"
    assert os.environ["BERNSTEIN_SEED_PATH"].endswith("missing.yaml")
    assert selected.read_bytes() == before
    if mode in {"plan", "saved"}:
        with pytest.raises(SeedError, match="goal"):
            parse_seed(selected)


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("goal: [private-marker", "YAML, goal"),
        ("goal: 42\n", "goal"),
        ("goal: ''\n", "goal"),
        ("goal: '  '\n", "goal"),
        ("goal: valid\nevolution_enabled: private-marker\n", "evolution_enabled"),
        ("goal: valid\ncells: true\n", "cells"),
        ("goal: valid\nmax_agents: true\n", "max_agents"),
        ("goal: valid\ninternal_llm_provider: [private-marker]\n", "internal_llm_provider"),
        ("goal: valid\nmax_agents: private-marker\n", "max_agents"),
        ("goal: valid\ngate_repair_enabled: private-marker\n", "gate_repair_enabled"),
        ("goal: valid\nquality_gates: private-marker\n", "quality_gates"),
        (None, "read"),
    ],
)
def test_invalid_selected_seed_aborts_before_startup(
    tmp_path: Path, launches: _Harness, body: str | None, key: str, caplog: pytest.LogCaptureFixture
) -> None:
    selected = tmp_path / "selected.yaml"
    if body is not None:
        selected.write_text(body)
    (tmp_path / "plan.yaml").write_text(_PLAN)
    result = _invoke("--seed", selected.name, "--from-plan", "plan.yaml")
    assert result.exit_code != 0
    assert str(selected) in caplog.text and key in caplog.text
    assert "private-marker" not in result.output + caplog.text
    assert not launches.launches
    bootstrap._acquire_pid_lock.assert_not_called()
    bootstrap._run_git_hygiene.assert_not_called()
    bootstrap._clean_stale_runtime.assert_not_called()
    bootstrap._goal_sync_and_plan.assert_not_called()
    assert not (tmp_path / ".sdd").exists()


@pytest.mark.parametrize("args", [[], ["--goal", "Inline"], ["plan.yaml"]])
def test_only_from_plan_allows_a_missing_goal(tmp_path: Path, launches: _Harness, args: list[str]) -> None:
    selected = tmp_path / ".bernstein/bernstein.yml"
    selected.parent.mkdir()
    selected.write_text(_POLICY)
    (tmp_path / "plan.yaml").write_text(_PLAN)
    result = _invoke(*args)
    assert result.exit_code != 0
    assert "goal" in result.output
    bootstrap._acquire_pid_lock.assert_not_called()
    assert not launches.launches


@pytest.mark.parametrize("inline", [True, False])
def test_direct_bootstrap_rejects_bad_seed_before_lock(tmp_path: Path, launches: _Harness, inline: bool) -> None:
    path = tmp_path / "bernstein.yaml"
    path.write_text("goal: ok\nmax_agents: private-marker\n")
    with pytest.raises(SeedError, match="max_agents") as error:
        if inline:
            bootstrap.bootstrap_from_goal("Inline", tmp_path)
        else:
            bootstrap.bootstrap_from_seed(path, tmp_path)
    assert str(path) in str(error.value)
    assert "private-marker" not in str(error.value)
    bootstrap._acquire_pid_lock.assert_not_called()
    assert not launches.launches


def test_goal_without_a_selected_or_discovered_seed_uses_defaults(tmp_path: Path, launches: _Harness) -> None:
    result = bootstrap.bootstrap_from_goal("Inline", tmp_path, cli="codex")
    assert result.seed.goal == "Inline"
    assert result.seed.cells == 1
    assert launches.spawner.call_args.kwargs["adapter"] == "codex"


def test_child_parsers_and_watchdog_recovery_revalidate_the_plan_policy(
    tmp_path: Path, launches: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = tmp_path / "outside policy.yaml"
    selected.write_text(_POLICY)
    monkeypatch.setenv("BERNSTEIN_SEED_PATH", str(selected))
    (tmp_path / "plan.yaml").write_text(_PLAN)
    result = _invoke("--from-plan", "plan.yaml", "--model", "haiku")
    assert result.exit_code == 0, result.output
    expected = bootstrap._goal_sync_and_plan.call_args.kwargs["seed"]

    def record(*args: Any, **kwargs: Any) -> MagicMock:
        proc = launches.popen(*args, **kwargs)
        child = MagicMock(pid=proc.pid)
        child.wait.side_effect = subprocess.TimeoutExpired("watchdog", 1)
        return child

    monkeypatch.setattr(subprocess, "Popen", record)
    server_launch._start_spawner(tmp_path, 8052, **launches.spawner.call_args.kwargs)
    _start_watchdog(tmp_path, 8052, **launches.watchdog.call_args.kwargs)
    _, spawner, watchdog = launches.launches
    for child in (spawner, watchdog):
        assert child.argv[child.argv.index("--seed-path") + 1] == str(selected)
        assert "Selected plan" not in str(child.argv)
        with patch.dict(os.environ, child.env, clear=True):
            assert parse_seed(selected) == expected

    with patch.dict(os.environ, watchdog.env, clear=True):
        selected.write_text(_POLICY.replace("max_agents: 2", "max_agents: 4"))
        for restart in (server_launch._start_server, server_launch._start_spawner):
            restart(tmp_path, 8052, seed_path=selected)
            recovered = launches.launches[-1]
            with patch.dict(os.environ, recovered.env, clear=True):
                assert parse_seed(selected) == replace(expected, max_agents=4)
        assert recovered.argv[recovered.argv.index("--cells") + 1] == "3"
        selected.write_text(_POLICY + "goal: 123\n")
        for restart in (server_launch._start_server, server_launch._start_spawner):
            with pytest.raises(SeedError, match="goal"):
                restart(tmp_path, 8052, seed_path=selected)
        with pytest.raises(SeedError, match="goal"):
            server_supervisor._launch_server(launches.states[0])
        assert len(launches.launches) == 5


def test_unreadable_discovered_seed_refuses_before_cleanup(
    tmp_path: Path, launches: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = tmp_path / "bernstein.yaml"
    selected.write_text("goal: Original\n")
    original = Path.read_text

    def unreadable(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == selected:
            raise PermissionError("private-marker")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(SeedError, match="read") as error:
        bootstrap.bootstrap_from_goal("Inline", tmp_path)
    assert str(selected) in str(error.value)
    assert "private-marker" not in str(error.value)
    assert not launches.launches
    bootstrap._acquire_pid_lock.assert_not_called()


def test_omitted_adapter_inherits_seed_but_explicit_auto_still_wins(tmp_path: Path, launches: _Harness) -> None:
    (tmp_path / "bernstein.yaml").write_text("goal: Original\n" + _POLICY)
    result = bootstrap.bootstrap_from_goal("Inline", tmp_path)
    assert result.seed.cli == "codex"
    assert launches.spawner.call_args.kwargs["adapter"] == "codex"
    cli_result = _invoke("--goal", "Inline", "--cli", "auto")
    assert cli_result.exit_code == 0, cli_result.output
    assert bootstrap._goal_sync_and_plan.call_args.kwargs["seed"].cli == "auto"
    assert launches.spawner.call_args.kwargs["adapter"] is None


def test_selected_policy_keeps_existing_overlay_and_cluster_recovery(
    tmp_path: Path, launches: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = tmp_path / "bernstein.yml"
    selected.write_text("goal: Original\n" + _POLICY)
    monkeypatch.setenv("BERNSTEIN_CONFIG_OVERRIDE", '{"max_agents": 4}')
    monkeypatch.setenv("BERNSTEIN_CLUSTER_ENABLED", "1")
    result = _invoke("--goal", "Inline")
    assert result.exit_code == 0, result.output
    assert launches.watchdog.call_args.kwargs["cluster_enabled"] is True
    assert launches.states[0].cluster_enabled is True
    with patch.dict(os.environ, launches.launches[0].env, clear=True):
        assert parse_seed(selected) == replace(bootstrap._goal_sync_and_plan.call_args.kwargs["seed"], max_agents=4)
    assert parse_seed(selected).goal == "Original"
