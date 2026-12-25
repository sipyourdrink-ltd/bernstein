"""Checks that read a diff see every changed line, whatever ``.gitattributes`` says about the file."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from bernstein.core.models import Task

from bernstein.cli.commands.security_review_cmd import _resolve_diff_text
from bernstein.core.agents.spawner_merge import _incoming_change
from bernstein.core.observability.circuit_breaker import _get_worktree_diff
from bernstein.core.quality import cross_model_verifier, dead_code_detector, integration_test_gen, janitor
from bernstein.core.quality.quality_gates import _extract_agent_test_files, _get_intent_diff
from bernstein.core.quality.review_rubric import _fetch_diff
from bernstein.core.security import policy_engine, rule_enforcer
from bernstein.core.security.policy_engine import build_policy_diff
from bernstein.core.security.rule_enforcer import RulesConfig, RuleSpec, run_rule_enforcement

if TYPE_CHECKING:
    from collections.abc import Callable

_SESSION = "session-1"
_ADDED = "result = eval(user_input)"
_REMOVED = "def load_settings():"
_NO_EVAL = RuleSpec(id="no-eval", type="forbidden_pattern", pattern=r"\beval\(")
_TASK = Task(id="T-hidden-1", title="Change the app", description="Change the app.", role="backend")


@pytest.fixture(autouse=True)
def _own_git_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repository(tmp_path: Path) -> Path:
    """Return a repository on a branch without changes of its own."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    # Programs that .gitattributes can select. Neither prints the change.
    _git(repo, "config", "diff.converted.textconv", "true")
    _git(repo, "config", "diff.external.command", "true")
    (repo / "app.py").write_text(f"{_REMOVED}\n    return 1\n", "utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", f"agent/{_SESSION}")
    return repo


def _commit_change(repo: Path, attributes: str) -> None:
    (repo / ".gitattributes").write_text(attributes + "\n", "utf-8")
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "work")


def _task_diff(repo: Path) -> str:
    agents = json.dumps({"agents": [{"id": _SESSION, "task_ids": [_TASK.id]}]})
    runtime = repo / ".sdd" / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "agents.json").write_text(agents, "utf-8")
    return _resolve_diff_text(_TASK.id, None, repo, "main")


_COMMITTED_READERS: dict[str, Callable[[Path], str]] = {
    "rules": lambda repo: rule_enforcer._get_git_diff(repo) or "",
    "policy": lambda repo: build_policy_diff(repo).diff_text,
    "blast-radius": lambda repo: _incoming_change(repo, "HEAD")[1],
    "cross-model": lambda repo: cross_model_verifier._get_diff(repo, []),
    "intent": lambda repo: _get_intent_diff(repo, []),
    "rubric": lambda repo: asyncio.run(_fetch_diff(repo))[0],
    "integration-tests": integration_test_gen._get_diff,
    "dead-code": lambda repo: dead_code_detector._get_diff(repo, ["app.py"]),
    "janitor": lambda repo: janitor._get_git_diff(_TASK, repo),
    "janitor-commits": lambda repo: janitor._get_git_diff(_TASK, repo, attributed_commits=["HEAD"]),
    "security-review": lambda repo: _resolve_diff_text(None, None, repo, "main"),
    "security-review-task": _task_diff,
}
_ATTRIBUTES = ["* -diff", "* binary", "* diff=converted", "* diff=external"]


@pytest.mark.parametrize("attributes", _ATTRIBUTES)
@pytest.mark.parametrize("reader", [name for name in _COMMITTED_READERS if name != "blast-radius"])
def test_a_committed_change_is_read_whatever_the_attributes_say(tmp_path: Path, reader: str, attributes: str) -> None:
    repo = _repository(tmp_path)
    _commit_change(repo, attributes)

    diff = _COMMITTED_READERS[reader](repo)

    assert f"+{_ADDED}" in diff
    assert f"-{_REMOVED}" in diff


@pytest.mark.parametrize("attributes", _ATTRIBUTES)
def test_the_merge_gate_reads_a_change_whatever_the_attributes_say(tmp_path: Path, attributes: str) -> None:
    repo = _repository(tmp_path)
    _commit_change(repo, attributes)
    _git(repo, "switch", "-q", "main")
    # The merge gate runs in the main checkout, so an earlier merge brought the attributes.
    (repo / ".gitattributes").write_text(attributes + "\n", "utf-8")

    files, diff = _incoming_change(repo, f"agent/{_SESSION}")

    assert "app.py" in files
    assert f"+{_ADDED}" in diff


@pytest.mark.parametrize("attributes", _ATTRIBUTES)
def test_an_uncommitted_change_is_read_whatever_the_attributes_say(tmp_path: Path, attributes: str) -> None:
    repo = _repository(tmp_path)
    (repo / ".gitattributes").write_text(attributes + "\n", "utf-8")
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")

    assert f"+{_ADDED}" in (_get_worktree_diff(repo) or "")


@pytest.mark.parametrize("attributes", _ATTRIBUTES)
def test_a_forbidden_pattern_blocks_whatever_the_attributes_say(tmp_path: Path, attributes: str) -> None:
    repo = _repository(tmp_path)
    _commit_change(repo, attributes)

    result = run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[_NO_EVAL]))

    assert not result.passed
    assert result.violations[0].files == ["app.py"]


def test_the_mutation_gate_finds_a_test_file_whatever_the_attributes_say(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_app(): ...\n", "utf-8")
    _commit_change(repo, "* -diff")

    assert _extract_agent_test_files(_get_intent_diff(repo, [])) == ["tests/test_app.py"]


@pytest.mark.parametrize("reader", list(_COMMITTED_READERS))
def test_a_real_binary_file_hides_no_other_change(tmp_path: Path, reader: str) -> None:
    repo = _repository(tmp_path)
    # Sorted before app.py and longer than what the reviewers read of a diff.
    (repo / "aaa.py").write_bytes(bytes(range(256)) * 1000)
    _commit_change(repo, "")
    if reader == "blast-radius":
        _git(repo, "branch", "-q", "work")
        _git(repo, "switch", "-q", "main")
        diff = _incoming_change(repo, "work")[1]
    else:
        diff = _COMMITTED_READERS[reader](repo)

    assert f"+{_ADDED}" in diff


@pytest.mark.parametrize(
    "reader", ["cross-model", "intent", "rubric", "integration-tests", "janitor", "janitor-commits"]
)
def test_a_reviewer_reads_text_before_binary_files(tmp_path: Path, reader: str) -> None:
    repo = _repository(tmp_path)
    (repo / "aaa.py").write_bytes(b"\0binary\n" * 10_000)
    _commit_change(repo, "")

    diff = _COMMITTED_READERS[reader](repo)

    assert 0 <= diff.find(f"+{_ADDED}") < 1000
    # Some reviewers get their prompt as a command argument, which cannot hold a NUL.
    assert "\0" not in diff
    assert "aaa.py" in diff


def _slow_diff(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
    raise subprocess.TimeoutExpired(args, 30)


def _stopped_diff(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, 128, "diff --git a/big.bin b/big.bin\n", "fatal: unable to generate diff")


@pytest.mark.parametrize("run", [_stopped_diff, _slow_diff])
@pytest.mark.parametrize(("severity", "passed"), [("error", False), ("warning", True)])
def test_a_rule_that_could_not_read_the_whole_diff_is_violated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, severity: str, passed: bool, run: Callable[..., object]
) -> None:
    monkeypatch.setattr(rule_enforcer.subprocess, "run", run)
    rule = RuleSpec(id="no-eval", type="forbidden_pattern", pattern=r"\beval\(", severity=severity)

    result = run_rule_enforcement(_TASK, tmp_path, tmp_path, RulesConfig(rules=[rule]))

    assert result.passed is passed
    assert [violation.rule_id for violation in result.violations] == ["no-eval"]


def test_the_policy_check_stops_when_it_could_not_read_the_whole_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(policy_engine.subprocess, "run", _stopped_diff)

    with pytest.raises(OSError, match="unable to generate diff"):
        build_policy_diff(tmp_path)
