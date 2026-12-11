"""Idle-mode telemetry of the mock adapter: heartbeat, token usage and a readable log.

``bernstein run --idle`` agents sleep for tens of seconds. Left silent they read as
dead processes in the web UI: no heartbeat, zero tokens, a log with nothing to open.
Each test runs the embedded agent script the way ``spawn()`` does and reads what it
leaves behind through the consumers that matter (the heartbeat reader, the token
sidecar readers, the log aggregator) rather than by matching the files' text alone.

The usage is invented and no model is called; the tests also pin that, because the
run ledger prices the same sidecar and must keep reading it as no spend.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from bernstein.core.models import ModelConfig

from bernstein.adapters.base import HEARTBEAT_DIR_ENV
from bernstein.adapters.mock import MockAgentAdapter, orchestrator_runtime_dir
from bernstein.core.agents.agent_log_aggregator import AgentLogAggregator
from bernstein.core.agents.agent_signals import AgentSignalManager
from bernstein.core.agents.heartbeat import HeartbeatMonitor
from bernstein.core.cost.cost import read_tokens_sidecar_reported_cost_usd, read_tokens_sidecar_totals
from bernstein.core.cost.model_prices import price_model_usage

SESSION_ID = "backend-0a1b2c3d"
TASK_TITLE = "Add idempotency keys to POST /charges"
PROJECT_FILES = ("README.md", "src/payments/charges.py")


@dataclass(frozen=True)
class AgentFiles:
    """Where an idle agent leaves its records, as ``spawn()`` hands the paths over."""

    project: Path
    heartbeat: Path
    tokens: Path
    display_log: Path
    primary_log: Path

    @classmethod
    def under(cls, project: Path) -> AgentFiles:
        runtime = project / ".sdd" / "runtime"
        return cls(
            project=project,
            heartbeat=runtime / "heartbeats" / f"{SESSION_ID}.json",
            tokens=runtime / f"{SESSION_ID}.tokens",
            display_log=runtime / f"{SESSION_ID}.log",
            primary_log=runtime / f"agent-{SESSION_ID}.log",
        )


def _git(project: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=project,
        check=True,
        capture_output=True,
    )


def _make_project(root: Path) -> Path:
    project = root / "project"
    (project / "src" / "payments").mkdir(parents=True)
    (project / "README.md").write_text("# payments\n\nsynthetic project\n", encoding="utf-8")
    (project / "src" / "payments" / "charges.py").write_text("def create_charge():\n    return {}\n", encoding="utf-8")
    _git(project, "init", "-q")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "init")
    return project


def _agent_command(root: Path, files: AgentFiles, *, with_record_paths: bool = True) -> list[str]:
    script = root / "mock_agent.py"
    script.write_text(MockAgentAdapter.agent_script_source(), encoding="utf-8")
    task_info: dict[str, Any] = {
        "workdir": str(files.project),
        "log_path": str(files.primary_log),
        "task_id": "task-0001",
        "task_title": TASK_TITLE,
        "task_titles": [TASK_TITLE],
        "session_id": SESSION_ID,
    }
    if with_record_paths:
        task_info.update(
            heartbeat_path=str(files.heartbeat),
            tokens_path=str(files.tokens),
            display_log_path=str(files.display_log),
        )
    return [sys.executable, str(script), json.dumps(task_info)]


def _idle_env(*, seconds: int, step_s: float = 0.1, fail_rate: str = "0", commit: bool = False) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("BERNSTEIN_MOCK_")}
    env.update(
        BERNSTEIN_MOCK_IDLE="1",
        BERNSTEIN_MOCK_IDLE_MIN_S=str(seconds),
        BERNSTEIN_MOCK_IDLE_MAX_S=str(seconds),
        BERNSTEIN_MOCK_IDLE_STEP_S=str(step_s),
        BERNSTEIN_MOCK_FAIL_RATE=fail_rate,
    )
    if commit:
        env["BERNSTEIN_MOCK_IDLE_COMMIT"] = "1"
    return env


def _run_idle_agent(
    root: Path,
    *,
    seconds: int = 1,
    fail_rate: str = "0",
    commit: bool = False,
    with_record_paths: bool = True,
) -> tuple[subprocess.CompletedProcess[str], AgentFiles]:
    files = AgentFiles.under(_make_project(root))
    done = subprocess.run(
        _agent_command(root, files, with_record_paths=with_record_paths),
        cwd=files.project,
        env=_idle_env(seconds=seconds, fail_rate=fail_rate, commit=commit),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done, files


def _usage_records(files: AgentFiles) -> list[dict[str, Any]]:
    return [json.loads(line) for line in files.tokens.read_text(encoding="utf-8").splitlines() if line.strip()]


def _display_lines(files: AgentFiles) -> list[str]:
    return files.display_log.read_text(encoding="utf-8").splitlines()


@pytest.fixture(scope="module")
def finished_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[subprocess.CompletedProcess[str], AgentFiles]:
    """One complete idle run (one second of work), shared by the read-only assertions."""
    return _run_idle_agent(tmp_path_factory.mktemp("idle-run"))


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------


def test_idle_agent_heartbeats_while_it_works(tmp_path: Path) -> None:
    """The heartbeat file is refreshed throughout the run, and the monitor reads the agent as alive.

    This is what the orchestrator's liveness checks and the observability view
    read; a process that only sleeps leaves no such file at all.
    """
    files = AgentFiles.under(_make_project(tmp_path))
    signals = AgentSignalManager(files.project)
    monitor = HeartbeatMonitor(files.project)
    seen: dict[float, int] = {}
    proc = subprocess.Popen(
        _agent_command(tmp_path, files),
        cwd=files.project,
        env=_idle_env(seconds=2, step_s=0.2),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline:
            beat = signals.read_heartbeat(SESSION_ID)
            if beat is not None:
                assert beat.status == "working"
                assert monitor.check(SESSION_ID).is_alive
                seen[beat.timestamp] = beat.progress_pct
            time.sleep(0.05)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    assert len(seen) >= 3, f"expected a fresh heartbeat every step, saw {len(seen)}"
    progress = [seen[stamp] for stamp in sorted(seen)]
    assert progress == sorted(progress), "progress must not go backwards"
    assert progress[-1] > progress[0], "progress must move while the agent works"


def test_idle_agent_ends_on_a_complete_heartbeat(finished_run: tuple[Any, AgentFiles]) -> None:
    _, files = finished_run

    beat = AgentSignalManager(files.project).read_heartbeat(SESSION_ID)

    assert beat is not None
    assert beat.progress_pct == 100
    assert beat.phase == "finalizing"
    assert beat.message


# ---------------------------------------------------------------------------
# Token usage and cost
# ---------------------------------------------------------------------------


def test_idle_agent_reports_rising_token_usage(finished_run: tuple[Any, AgentFiles]) -> None:
    """Each step appends the tokens spent since the last: the running total rises and stays plausible."""
    _, files = finished_run
    records = _usage_records(files)

    assert len(records) >= 5, "usage must arrive in steps, not as one lump at the end"
    running = 0
    previous_total = -1
    for record in records:
        running += record["in"] + record["out"]
        assert running > previous_total
        previous_total = running
    stamps = [record["ts"] for record in records]
    assert stamps == sorted(stamps)

    total_in, total_out = read_tokens_sidecar_totals(files.tokens)
    assert 10_000 <= total_in <= 45_000
    assert 1_000 <= total_out <= 10_000
    # The orchestrator reads 50k tokens with no file change as a runaway agent.
    assert total_in + total_out < 50_000


def test_idle_agent_reports_a_plausible_cost_the_ledger_never_books(finished_run: tuple[Any, AgentFiles]) -> None:
    """The agent list shows a cost for a run that called no model; the run ledger still reads it as zero.

    The ledger prices the sidecar's tokens from the session's model. The mock's
    placeholder model has no price, so the same tokens come out as no spend and a
    simulated figure can never trip a budget.
    """
    _, files = finished_run
    total_in, total_out = read_tokens_sidecar_totals(files.tokens)

    reported = read_tokens_sidecar_reported_cost_usd(files.tokens)

    assert reported is not None
    blended_per_million = reported / ((total_in + total_out) / 1_000_000)
    assert 1.0 <= blended_per_million <= 20.0, "the figure should look like a mid-tier model's bill"
    assert 0.02 <= reported <= 0.50
    booked = price_model_usage(MockAgentAdapter.default_model, total_in, total_out)
    assert booked.cost_usd == 0.0
    assert not booked.priced, "pricing the mock placeholder would put simulated spend into the run ledger"


def test_idle_agent_without_a_model_makes_no_network_call() -> None:
    """No provider key is read and nothing is sent anywhere: the script imports no network module."""
    tree = ast.parse(MockAgentAdapter.agent_script_source())
    imported = {
        alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}

    assert imported.isdisjoint(
        {"urllib", "http", "socket", "ssl", "requests", "httpx", "aiohttp", "openai", "anthropic"}
    )


# ---------------------------------------------------------------------------
# The log the web UI opens
# ---------------------------------------------------------------------------


def test_idle_agent_writes_a_session_log_a_person_can_read(finished_run: tuple[Any, AgentFiles]) -> None:
    done, files = finished_run
    assert done.returncode == 0, done.stderr

    lines = _display_lines(files)

    assert lines[0] == "mock agent · simulated work, no model is called"
    assert lines[-1] == "done · mock agent finished"
    assert any(line == f"PLAN · {TASK_TITLE}" for line in lines)
    assert any(line.startswith("tool_call · read_file(") for line in lines)
    assert any(line.startswith("tool_result · ") for line in lines)
    assert any(line.startswith("PASS · pytest · ") for line in lines)
    named = {name for line in lines for name in PROJECT_FILES if name in line}
    assert named, f"the activity should name the project's own files; got {lines}"
    # Bookkeeping stays in the orchestrator's copy: no timestamps, no TaskID, no idle: lines.
    assert not [line for line in lines if line.startswith(("idle:", "TaskID:")) or re.match(r"^\d+\.\d+ ", line)]


def test_agent_reads_two_different_files_when_the_project_has_them(tmp_path: Path) -> None:
    """A session that reads the same file twice in a row looks scripted; the second pick avoids the first."""
    script = tmp_path / "mock_agent_under_test.py"
    script.write_text(MockAgentAdapter.agent_script_source(), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("mock_agent_under_test", script)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    project = _make_project(tmp_path)

    for seed in range(40):
        steps = worker.activity_script(project, TASK_TITLE, random.Random(seed))
        reads = [line for _, line in steps if line.startswith("tool_call · read_file(")]
        assert len(reads) == 2 and reads[0] != reads[1], (seed, reads)


def test_session_log_reads_as_a_healthy_run_to_the_orchestrators_aggregator(
    finished_run: tuple[Any, AgentFiles],
) -> None:
    """The orchestrator parses the same file by default; it must see work, not trouble."""
    _, files = finished_run

    summary = AgentLogAggregator(files.project).parse_log(SESSION_ID)

    assert summary.total_lines >= 8
    assert summary.error_count == 0
    assert summary.rate_limit_hits == 0
    assert summary.tool_failures == 0
    assert summary.dominant_failure_category is None
    assert summary.tests_run
    assert summary.tests_passed


def test_orchestrators_own_log_keeps_the_bookkeeping(finished_run: tuple[Any, AgentFiles]) -> None:
    _, files = finished_run

    text = files.primary_log.read_text(encoding="utf-8")

    assert "TaskID: task-0001" in text
    assert "idle: completed" in text
    assert "PLAN · " + TASK_TITLE in text


# ---------------------------------------------------------------------------
# What the demo relies on staying true
# ---------------------------------------------------------------------------


def test_zero_fail_rate_never_fails(finished_run: tuple[subprocess.CompletedProcess[str], AgentFiles]) -> None:
    """A failed agent starts the adapter's spawn cooldown and the demo board sits empty: the demo runs at 0."""
    done, _ = finished_run

    assert done.returncode == 0


def test_a_simulated_failure_still_reports_what_the_agent_used(tmp_path: Path) -> None:
    done, files = _run_idle_agent(tmp_path, fail_rate="1")

    assert done.returncode == 1
    assert read_tokens_sidecar_totals(files.tokens)[0] > 0
    assert "idle: simulated failure" in files.primary_log.read_text(encoding="utf-8")
    assert _display_lines(files)[-1] != "done · mock agent finished"


def test_note_commit_is_opt_in_and_the_log_tells_the_story(tmp_path: Path) -> None:
    quiet, quiet_files = _run_idle_agent(tmp_path / "quiet")
    committing, committing_files = _run_idle_agent(tmp_path / "committing", commit=True)

    assert quiet.returncode == 0
    assert committing.returncode == 0
    assert not (quiet_files.project / "notes").exists()
    assert not [line for line in _display_lines(quiet_files) if "write_file(" in line or line.startswith("Modified:")]
    lines = _display_lines(committing_files)
    assert any(line.startswith('tool_call · write_file("notes/') for line in lines)
    assert any(line.startswith("tool_call · git commit -m ") for line in lines)
    assert any(re.fullmatch(r"Modified: notes/\S+\.md", line) for line in lines)
    summary = AgentLogAggregator(committing_files.project).parse_log(SESSION_ID)
    assert any(path.startswith("notes/") for path in summary.files_modified)


def test_agent_without_record_paths_still_runs(tmp_path: Path) -> None:
    """Callers that build their own ``task_info`` (the volunteer runner) pass none of the new paths."""
    done, files = _run_idle_agent(tmp_path, with_record_paths=False)

    assert done.returncode == 0, done.stderr
    assert not files.heartbeat.exists()
    assert not files.tokens.exists()
    assert not files.display_log.exists()
    assert "idle: completed" in files.primary_log.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# spawn(): where the records go
# ---------------------------------------------------------------------------


class _RecordedProcess:
    pid = 4242


def test_runtime_dir_follows_the_orchestrators_heartbeat_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTBEAT_DIR_ENV, str(tmp_path / "root" / ".sdd" / "runtime" / "heartbeats"))

    assert orchestrator_runtime_dir(tmp_path / "anywhere") == tmp_path / "root" / ".sdd" / "runtime"


def test_runtime_dir_is_found_from_a_worktree_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTBEAT_DIR_ENV, raising=False)

    assert orchestrator_runtime_dir(tmp_path / ".sdd" / "worktrees" / SESSION_ID) == tmp_path / ".sdd" / "runtime"


def test_runtime_dir_falls_back_to_the_project_directory_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(HEARTBEAT_DIR_ENV, raising=False)

    assert orchestrator_runtime_dir(tmp_path / "project") == tmp_path / "project" / ".sdd" / "runtime"


def test_spawn_hands_the_agent_the_orchestrator_side_record_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records land in the root checkout's runtime dir, where the orchestrator and the server read them."""
    root = tmp_path / "root"
    worktree = root / ".sdd" / "worktrees" / SESSION_ID
    worktree.mkdir(parents=True)
    runtime = root / ".sdd" / "runtime"
    monkeypatch.setenv(HEARTBEAT_DIR_ENV, str(runtime / "heartbeats"))
    monkeypatch.setenv("BERNSTEIN_MOCK_IDLE", "1")
    monkeypatch.setenv("BERNSTEIN_MOCK_FAIL_RATE", "0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    seen: dict[str, Any] = {}

    def record_popen(cmd: list[str], **kwargs: Any) -> _RecordedProcess:
        seen["cmd"] = cmd
        seen["env"] = kwargs["env"]
        return _RecordedProcess()

    monkeypatch.setattr("bernstein.adapters.mock.subprocess.Popen", record_popen)

    result = MockAgentAdapter().spawn(
        prompt="unused",
        workdir=worktree,
        model_config=ModelConfig(model="mock", effort="high"),
        session_id=SESSION_ID,
        timeout_seconds=0,
        task_id="task-0001",
        task_title=TASK_TITLE,
    )

    task_info = json.loads(seen["cmd"][2])
    assert task_info["heartbeat_path"] == str(runtime / "heartbeats" / f"{SESSION_ID}.json")
    assert task_info["tokens_path"] == str(runtime / f"{SESSION_ID}.tokens")
    assert task_info["display_log_path"] == str(runtime / f"{SESSION_ID}.log")
    assert task_info["log_path"] == str(worktree / ".sdd" / "runtime" / f"agent-{SESSION_ID}.log")
    assert result.log_path == worktree / ".sdd" / "runtime" / f"agent-{SESSION_ID}.log"
    assert seen["env"]["BERNSTEIN_MOCK_IDLE"] == "1"
    assert seen["env"]["BERNSTEIN_MOCK_FAIL_RATE"] == "0"
    assert not [name for name in seen["env"] if name in {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}]
