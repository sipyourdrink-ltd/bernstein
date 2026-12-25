"""Checks that read a diff see every changed line, whatever its file, its attributes or its characters are."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from bernstein.core.models import Task

from bernstein.cli.commands.security_review_cmd import _resolve_diff_text
from bernstein.core.agents.spawner_merge import _incoming_change
from bernstein.core.diff_paths import extract_paths_from_unified_diff, git_diff_paths
from bernstein.core.observability.circuit_breaker import _get_worktree_diff, check_guardrail_violations
from bernstein.core.quality import cross_model_verifier, dead_code_detector, integration_test_gen, janitor
from bernstein.core.quality.arch_conformance import _extract_added_imports_per_file
from bernstein.core.quality.quality_gates import _extract_agent_test_files, _get_intent_diff
from bernstein.core.quality.readme_reminder import detect_api_changes
from bernstein.core.quality.review_rubric import _fetch_diff
from bernstein.core.security import policy_engine, rule_enforcer
from bernstein.core.security.dlp_scanner import scan_diff_for_dlp
from bernstein.core.security.guardrails import _parse_deletion_pct_per_file
from bernstein.core.security.license_scanner import check_license_obligations
from bernstein.core.security.pii_output_gate import scan_diff
from bernstein.core.security.policy_engine import (
    DecisionType,
    PolicyEngine,
    PolicyRule,
    PolicySubject,
    build_policy_diff,
)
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


def _slow_diff(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    raise subprocess.TimeoutExpired(args, 30)


def _stopped_diff(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(
        args, 128, b"diff --git a/big.bin b/big.bin\n", b"fatal: unable to generate diff"
    )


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


# Characters other than a newline at which ``str.splitlines()`` ends a line.
_SEPARATORS = ["\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def _commit_app(repo: Path, content: str) -> None:
    (repo / "app.py").write_bytes(content.encode())
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "work")


@pytest.mark.parametrize("pattern", [r"\beval\(", r"^\s*eval\(", r"eval\(user_input\)$"])
@pytest.mark.parametrize("before", ["\r", "x = 1\r", "\x0c"])
def test_a_rule_reads_past_a_character_that_is_no_newline(tmp_path: Path, before: str, pattern: str) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, f"{before}eval(user_input)\n")
    rule = RuleSpec(id="no-eval", type="forbidden_pattern", pattern=pattern)

    assert not run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[rule])).passed


@pytest.mark.parametrize("separator", _SEPARATORS)
def test_a_changed_line_cannot_pose_as_the_header_of_another_file(tmp_path: Path, separator: str) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, f"x = 1{separator}diff --git a/notes.txt b/notes.txt\n{_ADDED}\n")
    rule = RuleSpec(id="no-eval", type="forbidden_pattern", pattern=r"\beval\(", files="*.py")

    result = run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[rule]))

    assert [violation.files for violation in result.violations] == [["app.py"]]


def test_a_rule_still_finds_the_end_of_a_line_in_a_file_with_windows_line_ends(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, f"x = 1\r\n{_ADDED}\r\n")

    additions = rule_enforcer._parse_diff_additions(rule_enforcer._get_git_diff(repo) or "", None)

    assert additions == {"app.py": ["x = 1", _ADDED]}


def test_a_policy_sees_that_a_line_after_a_carriage_return_was_added(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, "x = 1\reval(user_input)\n")
    rule = PolicyRule(name="no-eval", rule=r"diff_text !~ /^\+\s*eval\(/", severity="block")
    subject = PolicySubject(id="T-1", title="", description="", role="backend")

    violations = PolicyEngine(yaml_rules=[rule], rego_policies=[]).check(subject, build_policy_diff(repo))

    assert [violation.policy_name for violation in violations] == ["no-eval"]


def _committed_as_the_janitor_reads_it(repo: Path, content: str) -> str:
    _commit_app(repo, content)
    return janitor._get_git_diff(_TASK, repo)


_LINE_CHECKS: dict[str, tuple[str, Callable[[str], object]]] = {
    "license": (
        "# SPDX-License-Identifier: GPL-3.0-only",
        lambda diff: check_license_obligations(diff)[0].type is DecisionType.DENY,
    ),
    "readme": (
        "@click.command('purge')",
        lambda diff: detect_api_changes(diff.replace("b/app.py", "b/src/bernstein/cli/app.py")),
    ),
    "dlp": ('ssn_alice = "123-45-6789"', lambda diff: scan_diff_for_dlp(diff).findings),
    "pii": ("card = '4111 1111 1111 1111'", scan_diff),
}


@pytest.mark.parametrize("separator", ["\n", *_SEPARATORS])
@pytest.mark.parametrize("check", list(_LINE_CHECKS))
def test_a_line_check_reads_past_a_character_that_is_no_newline(tmp_path: Path, check: str, separator: str) -> None:
    line, find = _LINE_CHECKS[check]

    assert find(_committed_as_the_janitor_reads_it(_repository(tmp_path), f"x = 1{separator}{line}\n"))


def test_an_import_after_a_carriage_return_is_an_added_import(tmp_path: Path) -> None:
    diff = _committed_as_the_janitor_reads_it(_repository(tmp_path), "x = 1\rimport bernstein.cli\n")

    assert _extract_added_imports_per_file(diff) == {"app.py": ["bernstein.cli"]}


@pytest.mark.parametrize("before", ["x = 1\r", "\x0c"])
def test_a_definition_after_such_a_character_is_a_removed_name(tmp_path: Path, before: str) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, f"{before}def old_name(): ...\n")
    _commit_app(repo, "x = 1\n")

    assert dead_code_detector._extract_removed_names(dead_code_detector._get_diff(repo, ["app.py"])) == {"old_name"}


def test_the_share_of_removed_lines_does_not_change_with_such_a_character() -> None:
    diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1 @@\n-x\x0c-y\n+z\n"

    assert _parse_deletion_pct_per_file(diff) == {"app.py": 50}


@pytest.mark.parametrize("separator", ["\x85", "\u2028", "\u2029"])
def test_a_file_name_is_not_cut_short(separator: str) -> None:
    name = f"docs{separator}private/notes.md"
    diff = f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-a\n+b\n"

    assert git_diff_paths(diff) == [name]
    assert extract_paths_from_unified_diff(diff) == (name,)


def _lose_the_new_content(repo: Path) -> None:
    blob = _git(repo, "rev-parse", "HEAD:app.py")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()


def _set_an_unknown_algorithm(repo: Path) -> None:
    _git(repo, "config", "diff.algorithm", "unknown")


def _damage_the_repository(repo: Path) -> None:
    (repo / ".git" / "HEAD").unlink()


# Each time git ends with an error before it prints anything.
_FAILURES = [_lose_the_new_content, _set_an_unknown_algorithm, _damage_the_repository]


@pytest.mark.parametrize("trunk", ["main", "trunk"])
@pytest.mark.parametrize("fail", _FAILURES)
def test_a_rule_is_violated_when_git_fails_before_it_prints_anything(
    tmp_path: Path, fail: Callable[[Path], None], trunk: str
) -> None:
    repo = _repository(tmp_path)
    _git(repo, "branch", "-q", "-m", "main", trunk)
    _commit_app(repo, _ADDED + "\n")
    fail(repo)

    result = run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[_NO_EVAL]))

    assert [violation.blocked for violation in result.violations] == [True]
    assert "could not produce the whole diff" in result.violations[0].detail


def test_a_rule_reads_the_last_commit_when_there_is_no_main(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _git(repo, "branch", "-q", "-m", "main", "trunk")
    _commit_app(repo, _ADDED + "\n")

    result = run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[_NO_EVAL]))

    assert [violation.files for violation in result.violations] == [["app.py"]]


def test_a_first_commit_without_main_is_no_failed_diff(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _git(repo, "branch", "-q", "-m", "main", "trunk")

    assert run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[_NO_EVAL])).passed


@pytest.mark.parametrize("fail", _FAILURES)
def test_the_policy_check_stops_when_git_fails_before_it_prints_anything(
    tmp_path: Path, fail: Callable[[Path], None]
) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, _ADDED + "\n")
    fail(repo)

    with pytest.raises(OSError, match=r"unable to read|unknown|(?i:not a git repository)"):
        build_policy_diff(repo)


def test_the_policy_check_says_that_the_base_does_not_exist(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    repo = _repository(tmp_path)
    _git(repo, "branch", "-q", "-m", "main", "trunk")

    assert build_policy_diff(repo).diff_text == ""
    assert "'main' does not exist" in caplog.text


def test_a_secret_scan_that_could_not_run_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    repo = _repository(tmp_path)
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")
    _set_an_unknown_algorithm(repo)
    orchestrator = SimpleNamespace(
        _agents={_SESSION: SimpleNamespace(id=_SESSION, status="running")},
        _spawner=SimpleNamespace(get_worktree_path=lambda _session: repo),
    )

    with caplog.at_level(logging.WARNING):
        check_guardrail_violations(orchestrator, SimpleNamespace(reaped=[]))

    assert f"agent {_SESSION} was not scanned for secrets" in caplog.text
