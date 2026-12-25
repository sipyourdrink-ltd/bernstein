"""Checks that read a diff see every changed line, whatever its file, its attributes or its characters are."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from bernstein.core.models import CompletionSignal, JanitorResult, Task

from bernstein.cli.commands.pr_cmd import _diff_bytes
from bernstein.cli.commands.security_review_cmd import _resolve_diff_text
from bernstein.core.agents.spawner_merge import _incoming_change
from bernstein.core.diff_paths import extract_paths_from_unified_diff, git_diff_paths
from bernstein.core.git.git_basic import run_git, run_git_z
from bernstein.core.git.worktree import _count_orphan_commits, _count_unmerged_commits
from bernstein.core.lineage.merge_provenance import _git_bytes
from bernstein.core.observability.circuit_breaker import (
    _get_worktree_changed_files,
    _get_worktree_diff,
    check_guardrail_violations,
)
from bernstein.core.quality import cross_model_verifier, dead_code_detector, integration_test_gen, janitor
from bernstein.core.quality.arch_conformance import _extract_added_imports_per_file
from bernstein.core.quality.quality_gates import _extract_agent_test_files, _get_intent_diff
from bernstein.core.quality.readme_reminder import detect_api_changes
from bernstein.core.quality.review_rubric import _fetch_diff
from bernstein.core.review import receipt
from bernstein.core.security import policy_engine, rule_enforcer
from bernstein.core.security.dlp_scanner import scan_diff_for_dlp
from bernstein.core.security.guardrails import (
    _SECRET_PATTERNS,
    GuardrailsConfig,
    _parse_deletion_pct_per_file,
    check_dangerous_operations,
    check_secrets,
)
from bernstein.core.security.license_scanner import _PROSE_PATTERNS, check_license_obligations
from bernstein.core.security.pii_output_gate import scan_diff
from bernstein.core.security.policy_engine import (
    DecisionType,
    PolicyEngine,
    PolicyRule,
    PolicySubject,
    build_policy_diff,
)
from bernstein.core.security.rule_enforcer import RulesConfig, RuleSpec, run_rule_enforcement
from bernstein.core.server import api_compat_checker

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
    "janitor-commits": lambda repo: janitor._read_git_diff(_TASK, repo, attributed_commits=["HEAD"]) or "",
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


def _lose_the_content(repo: Path, rev: str) -> None:
    blob = _git(repo, "rev-parse", f"{rev}:app.py")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()


def _lose_the_new_content(repo: Path) -> None:
    _lose_the_content(repo, "HEAD")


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


_SECRET = "AKIA" + "Z" * 16


def _janitor_result(repo: Path, *, attributed: bool, message: str = "work") -> JanitorResult:
    """Commit the state of *repo* and return the janitor's result for it."""
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"{message} {_TASK.id}" if attributed else message)
    return _judged(repo)


def _judged(repo: Path) -> JanitorResult:
    signal = CompletionSignal(type="path_exists", value="app.py")
    task = Task(
        id=_TASK.id, title="t", description="d", role="backend", owned_files=["app.py"], completion_signals=[signal]
    )
    # The role may not change app.py; that check is not what these tests are about.
    config = GuardrailsConfig(file_permissions=False)
    return asyncio.run(janitor.run_janitor([task], repo, guardrails_config=config))[0]


@pytest.mark.parametrize("attributed", [True, False])
def test_the_janitor_finds_a_secret_at_the_end_of_a_long_diff(tmp_path: Path, attributed: bool) -> None:
    repo = _repository(tmp_path)
    (repo / "app.py").write_text("x = 1\n" * 5_000 + f"key = '{_SECRET}'\n", "utf-8")

    result = _janitor_result(repo, attributed=attributed)

    assert not result.passed
    assert "guardrail:secret_detection" in [name for name, _, _ in result.signal_results]


def test_the_judge_still_reads_only_the_beginning_of_a_long_diff(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, "x = 1\n" * 5_000)

    diff = janitor._get_git_diff(_TASK, repo)

    assert janitor.JUDGE_MAX_DIFF_CHARS < len(diff) < janitor.JUDGE_MAX_DIFF_CHARS + 100
    assert diff.endswith("(truncated for cost cap)")


@pytest.mark.parametrize("attributed", [True, False])
def test_the_janitor_rejects_work_whose_diff_it_could_not_read(tmp_path: Path, attributed: bool) -> None:
    repo = _repository(tmp_path)
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")
    assert _janitor_result(repo, attributed=attributed).passed
    # Without a commit of its own, the task's work is read from the working tree,
    # so git needs only the old content from the repository.
    _lose_the_content(repo, "HEAD~1")

    result = _judged(repo)

    assert not result.passed
    assert "guardrail:readable_diff" in [name for name, _, _ in result.signal_results]


def _secret_outside_the_owned_files(tmp_path: Path) -> Path:
    """Return a repository whose last commit names the task."""
    repo = _repository(tmp_path)
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")
    (repo / "leak.py").write_text(f"key = '{_SECRET}'\n", "utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"work {_TASK.id}")
    return repo


@pytest.mark.parametrize(
    "setting",
    [
        "i18n.logOutputEncoding=UTF-16",
        "i18n.commitEncoding=UTF-16",
        "log.date=nonsense",
        "log.diffMerges=nonsense",
        "format.pretty=nonsense",
        "grep.patternType=nonsense",
    ],
)
def test_no_setting_of_git_hides_the_commits_of_a_task_from_the_janitor(tmp_path: Path, setting: str) -> None:
    repo = _secret_outside_the_owned_files(tmp_path)
    _git(repo, "config", *setting.split("="))

    names = {name for name, _, _ in _judged(repo).signal_results}

    # Git shows no commit at all with some of these, and then the work is rejected as well.
    assert names & {"guardrail:secret_detection", "guardrail:readable_diff"}


@pytest.mark.parametrize("failure", ["exit code", "timeout", "no start"])
def test_the_janitor_rejects_work_whose_commits_it_could_not_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repo = _secret_outside_the_owned_files(tmp_path)
    run = subprocess.run

    def without_the_search(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if not any(str(arg).startswith("--grep=") for arg in args):
            return run(args, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 30)
        if failure == "no start":
            raise OSError("cannot start git")
        return run(["git", "rev-parse", "--verify", "no-such-revision"], **kwargs)

    monkeypatch.setattr(janitor.subprocess, "run", without_the_search)

    result = _judged(repo)

    assert not result.passed
    assert "guardrail:readable_diff" in [name for name, _, _ in result.signal_results]


def test_a_repository_without_commits_has_no_unreadable_diff(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text("x = 1\n", "utf-8")

    assert "guardrail:readable_diff" not in [name for name, _, _ in _judged(tmp_path).signal_results]


def test_the_janitor_takes_a_first_commit_for_an_empty_diff(tmp_path: Path) -> None:
    assert janitor._read_git_diff(_TASK, _repository(tmp_path)) == ""


@pytest.mark.timeout(60)
@pytest.mark.parametrize("unit", ["eyJ", "DefaultEndpointsProtocol=http;", "GNU General Public License "])
def test_a_long_line_does_not_stall_the_checks(unit: str) -> None:
    diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -0,0 +1 @@\n+" + unit * (
        4_000_000 // len(unit)
    )

    assert check_secrets(diff)[0].type is DecisionType.ALLOW
    assert check_license_obligations(diff)


@pytest.mark.parametrize(
    "line",
    [
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl",
        "prefix-eyJeyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl",
        "a.eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl",
        "x = 'DefaultEndpointsProtocol=https;AccountName=a;AccountKey=b'",
        "defaultendpointsprotocol=http;DefaultEndpointsProtocol=https;AccountKey=b",
    ],
)
def test_the_secret_patterns_still_match(line: str) -> None:
    assert check_secrets(f"+ {line}\n")[0].type is DecisionType.SAFETY


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("the GNU General Public License as published by the FSF, version 3", "GPL-3.0"),
        ("GNU General Public License; GNU General Public License, version 2", "GPL-2.0"),
        ("GNU General Public License; either version 3", "GPL"),
        ("the GNU Lesser General Public License, version 2.1", "LGPL-2.1"),
        ("the GNU Library General Public License, version 2", "LGPL-2.0"),
    ],
)
def test_the_license_patterns_still_match(line: str, found: str) -> None:
    decision = check_license_obligations(f"diff --git a/app.py b/app.py\n+++ b/app.py\n+# {line}\n")[0]

    assert f": {found}. " in decision.reason


# The simple form of each pattern that is written for speed: what its match starts
# with, what follows, and texts for each part of a match.
_GNU = "GNU General Public License"
_LESSER = "GNU (?:Lesser|Library) General Public License"
_BETWEEN = [" ", ", ", " as published by the FSF, either ", " version 2, version 3, ", "\n", " " + _GNU + " "]
_NUMBERS = [["version", "Version"], [" ", "  ", "\n"], ["2", "3", "2.1", "3.0"]]
_GNU_PARTS = [[_GNU, _GNU.lower()], _BETWEEN, *_NUMBERS]
_LESSER_PARTS = [[_LESSER.replace("(?:Lesser|Library)", kind) for kind in ("Lesser", "library")], _BETWEEN, *_NUMBERS]
_WORDS = ["hbGciOiJIUzI1NiJ9", "0123456789", "a-b_c-d_e-f", "eyJeyJeyJeyJ", "short", "\u00e9" * 10]
_SIMPLE_PATTERNS: dict[str, tuple[str, str, list[list[str]]]] = {
    "jwt_token": (
        "eyJ",
        r"[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}",
        [["eyJ", "x-eyJ", ".eyJ"], _WORDS, ["."], ["eyJ"], _WORDS, ["."], _WORDS],
    ),
    "azure_connection_string": (
        "(?i:DefaultEndpointsProtocol=https?;)",
        "(?i:.*AccountKey=)",
        [
            ["DefaultEndpointsProtocol=", "defaultendpointsprotocol="],
            ["http", "https"],
            [";"],
            ["", "AccountName=a;", "\r", "DefaultEndpointsProtocol=http;", "AccountKey=a;"],
            ["AccountKey=", "accountkey="],
        ],
    ),
    "GPL-3.0": (_GNU, r"[^;]*version\s+3", _GNU_PARTS),
    "GPL-2.0": (_GNU, r"[^;]*version\s+2", _GNU_PARTS),
    "LGPL-3.0": (_LESSER, r"[^;]*version\s+3", _LESSER_PARTS),
    "LGPL-2.1": (_LESSER, r"[^;]*version\s+2\.1", _LESSER_PARTS),
    "LGPL-2.0": (_LESSER, r"[^;]*version\s+2", _LESSER_PARTS),
}


def _damaged(rng: random.Random, text: str) -> str:
    """Return *text* with one character removed, repeated or replaced."""
    at = rng.randrange(len(text))
    return text[:at] + rng.choice(["", text[at] * 2, *";.\n -x"]) + text[at + 1 :]


@pytest.mark.parametrize("name", list(_SIMPLE_PATTERNS))
def test_a_pattern_written_for_speed_finds_what_its_simple_form_finds(name: str) -> None:
    start, rest, parts = _SIMPLE_PATTERNS[name]
    flags = 0 if name == "jwt_token" else re.IGNORECASE
    first, simple = re.compile(start, flags), re.compile(start + rest, flags)
    fast = {**dict(_SECRET_PATTERNS), **{label: pattern for label, pattern, _ in _PROSE_PATTERNS}}[name]
    rng = random.Random(name)
    matched = 0
    for _ in range(3_000):
        text = rng.choice(["", " ", ";", "\n"]).join(
            "".join(rng.choice(part) for part in parts) for _ in range(rng.randint(1, 3))
        )
        for _ in range(rng.randint(0, 3)):
            text = _damaged(rng, text)
        expected = [match.span() for match in simple.finditer(text)]
        # The fast form may begin earlier on the line; the part that counts begins at *start*.
        found = [(first.search(text, match.start()).start(), match.end()) for match in fast.finditer(text)]  # type: ignore[union-attr]
        assert found == expected, text
        matched += bool(expected)

    # Both outcomes are common, so the comparison means something.
    assert 600 < matched < 2_900


def test_only_the_deleted_test_files_of_a_diff_are_reported() -> None:
    names = [f"tests/test_{number}.py" for number in range(4)]
    diff = "".join(
        f"diff --git a/{name} b/{name}\n{mode}--- a/{name}\n+++ {new}\n@@ -1,3 +1,3 @@\n x = 1\n-y = 1\n+y = 2\n"
        for name, mode, new in zip(
            names, ["", "deleted file mode 100644\n"] * 2, [f"b/{names[0]}", "/dev/null"] * 2, strict=True
        )
    )

    assert check_dangerous_operations(diff, GuardrailsConfig())[0].files == (names[1], names[3])


# What git prints for a changed line that starts with one of these looks like a header.
_HEADER_LIKE = ["++", "++ ", "++ b/notes.txt ", "+"]


def _rule_hits(repo: Path) -> list[list[str]]:
    rule = RuleSpec(id="no-eval", type="forbidden_pattern", pattern=r"\beval\(", files="*.py")
    return [
        violation.files for violation in run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[rule])).violations
    ]


@pytest.mark.parametrize("start", _HEADER_LIKE)
def test_a_rule_reads_an_added_line_that_looks_like_a_header(tmp_path: Path, start: str) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, f"{start}eval(user_input)\n")

    assert _rule_hits(repo) == [["app.py"]]


@pytest.mark.parametrize("start", _HEADER_LIKE)
@pytest.mark.parametrize("check", ["license", "dlp", "pii"])
def test_a_line_check_reads_an_added_line_that_looks_like_a_header(tmp_path: Path, check: str, start: str) -> None:
    line, find = _LINE_CHECKS[check]

    assert find(_committed_as_the_janitor_reads_it(_repository(tmp_path), f"x = 1\n{start}{line}\n"))


def test_changed_lines_that_look_like_headers_count_for_the_share_of_removed_lines(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, "-- a\n-- b\n-- c\n")

    assert _parse_deletion_pct_per_file(_committed_as_the_janitor_reads_it(repo, "++ d\n")) == {"app.py": 75}


@pytest.mark.parametrize("changed", ["+", "-", " "])
@pytest.mark.parametrize(
    "line",
    [
        "diff --git a/notes.txt b/notes.txt",
        "iff --git a/notes.txt b/notes.txt",
        "@@ -0,0 +0,0 @@",
        "@ -0,0 +0,0 @@",
        "++ b/notes.txt",
        "-- a/notes.txt",
        # The rest is a line of its own, which the counts of the hunk do not include.
        "x\r++ b/notes.txt\ry",
        "x\rdiff --git a/notes.txt b/notes.txt",
        "",
    ],
)
def test_the_content_of_a_file_cannot_move_a_check_to_another_file(tmp_path: Path, line: str, changed: str) -> None:
    repo = _repository(tmp_path)
    if changed != "+":
        _commit_app(repo, f"{line}\n")
        _git(repo, "switch", "-q", "main")
        _git(repo, "merge", "-q", f"agent/{_SESSION}")
        _git(repo, "switch", "-q", f"agent/{_SESSION}")
    kept = "" if changed == "-" else f"{line}\n"
    _commit_app(repo, f"{kept}++eval(user_input)\n# SPDX-License-Identifier: GPL-3.0-only\n")
    diff = rule_enforcer._get_git_diff(repo) or ""
    assert f"\n{changed}{line.partition(chr(13))[0]}\n" in diff

    assert _rule_hits(repo) == [["app.py"]]
    assert check_license_obligations(diff)[0].files == ("app.py",)
    assert list(_parse_deletion_pct_per_file(diff)) == ["app.py"]


def test_the_header_of_a_file_is_not_an_added_line(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / "eval(1).py").write_text("x = 1\n", "utf-8")
    (repo / "ssn-123-45-6789.txt").write_text("x = 1\n", "utf-8")
    _commit_app(repo, "x = 1\n")
    diff = rule_enforcer._get_git_diff(repo) or ""

    assert "+++ b/eval(1).py" in diff
    assert _rule_hits(repo) == []
    assert not scan_diff_for_dlp(diff).findings
    assert not scan_diff(diff)
    assert _parse_deletion_pct_per_file(diff) == {"app.py": 66, "eval(1).py": 0, "ssn-123-45-6789.txt": 0}


# Git adds a tab after a name with a space, and quotes the others. The header of the last one can be read in two ways.
_NAMES = ["my app.py", " app.py", "été.py", "été app.py", 'say "hi".py', "a\tb.py", "a\rb.py", "a b/c.py"]


def _commit_file(repo: Path, name: str, content: str, *, message: str = "work") -> None:
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text(content, "utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)


@pytest.mark.parametrize("name", _NAMES)
def test_a_rule_for_some_files_gets_the_whole_name(tmp_path: Path, name: str) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, name, _ADDED + "\n")

    assert _rule_hits(repo) == [[name]]


@pytest.mark.parametrize("name", _NAMES)
def test_a_rule_can_exclude_a_file_by_its_whole_name(tmp_path: Path, name: str) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, name, _ADDED + "\n")
    rule = RuleSpec(id="no-eval", type="forbidden_pattern", pattern=r"\beval\(", exclude=[name])

    assert run_rule_enforcement(_TASK, repo, repo, RulesConfig(rules=[rule])).passed


@pytest.mark.parametrize(("old", "new"), [("notes.txt", "my notes.py"), ("my notes.py", "notes.txt")])
def test_a_rule_reads_a_renamed_file_under_both_names(tmp_path: Path, old: str, new: str) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, old, "x = 1\n" * 20)
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", f"agent/{_SESSION}")
    _git(repo, "switch", "-q", f"agent/{_SESSION}")
    _git(repo, "mv", old, new)
    _commit_file(repo, new, "x = 1\n" * 20 + _ADDED + "\n")
    assert f"rename from {old}" in (rule_enforcer._get_git_diff(repo) or "")

    assert _rule_hits(repo) == [["my notes.py"]]


@pytest.mark.parametrize("glob", ["a", "a b/c.py", "c.py"])
def test_a_rule_checks_every_name_that_a_header_can_mean(glob: str) -> None:
    diff = f"diff --git a/a b/c.py b/a b/c.py\n@@ -0,0 +1 @@\n+{_ADDED}\n"

    assert rule_enforcer._parse_diff_additions(diff, glob) == {glob: [_ADDED]}


@pytest.mark.parametrize("name", [*_NAMES, "app.py ", "\u00e9.py "])
def test_a_policy_reads_a_file_whatever_its_name_is(tmp_path: Path, name: str) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, name, _ADDED + "\n")

    assert [(file.path, file.content) for file in build_policy_diff(repo).files] == [(name, _ADDED + "\n")]


@pytest.mark.parametrize("name", _NAMES)
def test_an_added_import_is_found_whatever_the_name_of_the_file_is(tmp_path: Path, name: str) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, name, "import bernstein.cli\n")

    assert _extract_added_imports_per_file(rule_enforcer._get_git_diff(repo) or "") == {name: ["bernstein.cli"]}


@pytest.mark.parametrize("line", ["++ b/notes.txt", "++ b/other.py", "++ /dev/null", "x\r++ b/notes.txt"])
def test_an_added_line_cannot_move_an_import_to_another_file(tmp_path: Path, line: str) -> None:
    diff = _committed_as_the_janitor_reads_it(_repository(tmp_path), f"{line}\nimport bernstein.cli\n")

    assert _extract_added_imports_per_file(diff) == {"app.py": ["bernstein.cli"]}


def test_a_moved_file_is_judged_by_the_imports_of_its_new_place(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _git(repo, "mv", "app.py", "moved app.py")
    _commit_file(repo, "moved app.py", f"{_REMOVED}\n    return 1\nimport bernstein.cli\n")
    diff = rule_enforcer._get_git_diff(repo) or ""
    assert "rename from app.py" in diff

    assert _extract_added_imports_per_file(diff) == {"moved app.py": ["bernstein.cli"]}


@pytest.mark.parametrize("line", ["x = 1", "++ b/notes.txt"])
def test_an_added_line_cannot_move_a_new_command_to_another_file(tmp_path: Path, line: str) -> None:
    repo = _repository(tmp_path)
    (repo / "src/bernstein/cli").mkdir(parents=True)
    _commit_file(repo, "src/bernstein/cli/app.py", f"{line}\n@click.command('purge')\n")

    changes = detect_api_changes(rule_enforcer._get_git_diff(repo) or "")

    assert [change.file for change in changes] == ["src/bernstein/cli/app.py"]


# Settings of the user or of the repository that change what ``git diff`` prints.
_SETTINGS = [
    ("color.ui", "always"),
    ("color.diff", "always"),
    ("diff.noprefix", "true"),
    ("diff.srcPrefix", "old/"),
    ("diff.dstPrefix", "new/"),
    ("diff.submodule", "log"),
    ("diff.ignoreSubmodules", "all"),
    ("submodule.dep.ignore", "all"),
    ("diff.renames", "false"),
    # Without the lines of the copy.
    ("diff.renames", "copies"),
    # These move a change behind the length limit of a review.
    ("diff.orderFile", "order"),
    ("diff.context", "1000"),
    ("diff.interHunkContext", "1000"),
    ("diff.relative", "true"),
    ("log.showRoot", "false"),
]


def _commit_all_kinds_of_change(repo: Path) -> None:
    """Commit a change, a move, a copy, and a new version of a submodule."""
    (repo / ".gitmodules").write_text('[submodule "dep"]\n\tpath = dep\n\turl = ./dep\n', "utf-8")
    (repo / "order").write_text("src/app.py\n", "utf-8")
    for name in ("src/app.py", "lib.py", "moved.py"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text("".join(f"{name} = {number}\n" for number in range(60)), "utf-8")
    first, second = _git(repo, "rev-parse", "HEAD"), "1" * 40
    _git(repo, "add", ".")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{first},dep")
    _git(repo, "commit", "-q", "-m", "before")
    _git(repo, "branch", "-f", "main")
    lines = (repo / "src/app.py").read_text("utf-8")
    (repo / "src/app.py").write_text(f"{_ADDED}\n{lines}{_ADDED}\n", "utf-8")
    (repo / "src/copy.py").write_text((repo / "lib.py").read_text("utf-8"), "utf-8")
    (repo / "lib.py").write_text("x = 1\n" + (repo / "lib.py").read_text("utf-8"), "utf-8")
    _git(repo, "mv", "moved.py", "src/new place.py")
    _git(repo, "add", "src", "lib.py")
    _git(repo, "update-index", "--cacheinfo", f"160000,{second},dep")
    _git(repo, "commit", "-q", "-m", "work")


def _what_the_gates_read(repo: Path) -> dict[str, object]:
    everything = _git(repo, "rev-list", "HEAD").splitlines()
    return {
        "rules": rule_enforcer._get_git_diff(repo / "src"),
        "policy": build_policy_diff(repo / "src"),
        "janitor": janitor._read_git_diff(_TASK, repo / "src", attributed_commits=everything),
        "scope": _get_worktree_changed_files(repo / "src"),
    }


@pytest.mark.parametrize(("name", "value"), _SETTINGS)
def test_the_settings_of_git_do_not_change_what_the_gates_read(tmp_path: Path, name: str, value: str) -> None:
    repo = _repository(tmp_path)
    _commit_all_kinds_of_change(repo)
    before = _what_the_gates_read(repo)
    _git(repo, "config", name, str(repo / value) if value == "order" else value)

    assert _what_the_gates_read(repo) == before


def test_the_settings_of_git_do_not_change_the_names_of_an_uncommitted_change(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")
    before = _get_worktree_diff(repo)
    _git(repo, "config", "diff.mnemonicPrefix", "true")

    assert _get_worktree_diff(repo) == before


@pytest.mark.parametrize("setting", ["color.ui=always", "diff.srcPrefix=old/"])
def test_the_gates_block_a_change_whatever_the_settings_say(tmp_path: Path, setting: str) -> None:
    repo = _repository(tmp_path)
    (repo / ".github/workflows").mkdir(parents=True)
    (repo / ".github/workflows/ci.yml").write_text("on: push\n", "utf-8")
    _git(repo, "config", *setting.split("="))
    (repo / "app.py").write_text(_ADDED + "\n", "utf-8")

    result = _janitor_result(repo, attributed=True)

    assert "guardrail:immune_path_enforcement" in [name for name, _, _ in result.signal_results]
    assert _rule_hits(repo) == [["app.py"]]


def test_the_merge_gate_and_the_scope_check_see_a_submodule_that_the_settings_ignore(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_all_kinds_of_change(repo)
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    _git(repo, "branch", "-q", "work")
    _git(repo, "switch", "-q", "main")
    assert "dep" in _incoming_change(repo, "work")[0]

    _git(repo, "update-index", "--cacheinfo", f"160000,{'2' * 40},dep")
    assert "dep" in (_get_worktree_changed_files(repo) or [])


_AGENT = f"agent/{_SESSION}"


def _land(repo: Path, branch: str = _AGENT) -> None:
    """Merge *branch* into main as the merge preview and the merge gate do."""
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", branch)


def _merge(repo: Path, branch: str, *options: str) -> None:
    _git(repo, "merge", "-q", "--no-ff", *options, "-m", f"merge for {_TASK.id}", branch)


def _side_branch_with_a_secret(repo: Path) -> None:
    """Commit a secret on a branch of its own, without the task's id in the message."""
    _git(repo, "switch", "-q", "-c", "side")
    _commit_file(repo, "side.py", f"key = '{_SECRET}'\n")


@pytest.mark.parametrize("landed", [True, False])
def test_the_janitor_reads_what_a_merge_brings_in(tmp_path: Path, landed: bool) -> None:
    repo = _repository(tmp_path)
    _side_branch_with_a_secret(repo)
    _git(repo, "switch", "-q", _AGENT)
    _merge(repo, "side")
    if landed:
        _land(repo)
        _commit_file(repo, "later.py", "x = 1\n")

    result = _judged(repo)

    assert janitor._attribute_task_work(_TASK, repo)[1] == ["side.py"]
    assert "guardrail:secret_detection" in [name for name, _, _ in result.signal_results]


def test_the_janitor_reads_the_merge_that_lands_the_work(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _side_branch_with_a_secret(repo)
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, "other.py", "x = 1\n")
    _merge(repo, "side")

    assert janitor._attribute_task_work(_TASK, repo)[1] == ["side.py"]
    assert not _judged(repo).passed


@pytest.mark.parametrize("trunk", ["commits", "merges", "side"])
def test_a_task_is_not_charged_with_the_main_line_that_it_merged(tmp_path: Path, trunk: str) -> None:
    """Whether main got the work of others as commits or as merges, or the agent merged that branch itself."""
    repo = _repository(tmp_path)
    _git(repo, "switch", "-q", "main")
    if trunk == "commits":
        _commit_file(repo, "side.py", f"key = '{_SECRET}'\n")
    else:
        _side_branch_with_a_secret(repo)
        _land(repo, "side")
    _git(repo, "switch", "-q", _AGENT)
    _commit_file(repo, "mine.py", "x = 1\n")
    _merge(repo, "side" if trunk == "side" else "main")
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, "after.py", "x = 1\n")
    _land(repo)

    assert janitor._attribute_task_work(_TASK, repo)[1] == ["mine.py"]
    assert _judged(repo).passed


@pytest.mark.parametrize("conflict", [False, True])
def test_the_janitor_reads_what_was_added_in_the_merge_itself(tmp_path: Path, conflict: bool) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, "mine.py", "x = 1\n")
    _git(repo, "switch", "-q", "main")
    _commit_file(repo, "mine.py" if conflict else "other.py", "x = 2\n")
    _git(repo, "switch", "-q", _AGENT)
    merged = subprocess.run(["git", "merge", "-q", "--no-commit", "main"], cwd=repo, check=False, capture_output=True)
    assert bool(merged.returncode) is conflict
    _commit_file(repo, "mine.py", f"x = 1\nkey = '{_SECRET}'\n")
    _git(repo, "commit", "-q", "--amend", "-m", f"merge for {_TASK.id}")
    _land(repo)

    diff = janitor._read_git_diff(_TASK, repo, attributed_commits=[_git(repo, "rev-parse", "HEAD^2")]) or ""

    assert rule_enforcer._parse_diff_additions(diff, "mine.py")["mine.py"][-1] == f"key = '{_SECRET}'"
    assert "other.py" not in diff
    assert not _judged(repo).passed


def test_the_janitor_reads_commits_and_merges_together(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _side_branch_with_a_secret(repo)
    _git(repo, "switch", "-q", _AGENT)
    _commit_app(repo, _ADDED + "\n")
    _git(repo, "commit", "-q", "--amend", "-m", f"work {_TASK.id}")
    _merge(repo, "side")
    _land(repo)
    commits, files, _reason = janitor._attribute_task_work(_TASK, repo)

    diff = janitor._read_git_diff(_TASK, repo, attributed_commits=commits) or ""

    assert files == ["app.py", "side.py"]
    assert f"+{_ADDED}" in diff
    assert _SECRET in diff


def test_the_janitor_rejects_work_when_it_cannot_read_a_merge(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _git(repo, "switch", "-q", "-c", "side")
    _commit_file(repo, "side.py", "x = 1\n")
    _git(repo, "switch", "-q", _AGENT)
    _merge(repo, "side")
    _land(repo)
    assert _judged(repo).passed
    blob = _git(repo, "rev-parse", "HEAD:side.py")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()

    assert "guardrail:readable_diff" in [name for name, _, _ in _judged(repo).signal_results]


@pytest.mark.parametrize("config", ["repositoryformatversion", "broken"])
def test_the_janitor_rejects_work_when_git_cannot_open_the_repository(tmp_path: Path, config: str) -> None:
    repo = _repository(tmp_path)
    (repo / "app.py").write_text(f"key = '{_SECRET}'\n", "utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"work {_TASK.id}")
    if config == "broken":
        (repo / ".git" / "config").write_text("[core\n", "utf-8")
    else:
        _git(repo, "config", "core.repositoryformatversion", "99")

    result = _judged(repo)

    assert not result.passed
    assert "guardrail:readable_diff" in [name for name, _, _ in result.signal_results]
    # Without signals either, the task is not left out of the results.
    assert [result.passed for result in asyncio.run(janitor.run_janitor([_TASK], repo))] == [False]


def test_the_janitor_judges_by_signals_alone_where_there_is_no_repository(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", "utf-8")

    assert _judged(tmp_path).passed


def _tag_the_work_as_main(tmp_path: Path) -> Path:
    repo = _repository(tmp_path)
    _commit_app(repo, _ADDED + "\n")
    _git(repo, "tag", "main")
    _commit_file(repo, "later.txt", "x = 1\n")
    return repo


def test_a_tag_named_like_the_base_does_not_change_what_a_rule_reads(tmp_path: Path) -> None:
    assert _rule_hits(_tag_the_work_as_main(tmp_path)) == [["app.py"]]


def test_a_tag_named_like_the_base_does_not_change_what_a_policy_reads(tmp_path: Path) -> None:
    policy = build_policy_diff(_tag_the_work_as_main(tmp_path))

    assert f"+{_ADDED}" in policy.diff_text
    assert [file.path for file in policy.files] == ["app.py", "later.txt"]


def test_a_branch_named_head_does_not_change_what_a_rule_reads(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, _ADDED + "\n")
    # Without a local main, the rules read the last commit. This branch has the work already in its last but one.
    _git(repo, "branch", "-D", "main")
    later = _git(repo, "commit-tree", "-p", "HEAD", "-m", "later", "HEAD^{tree}")
    _git(repo, "update-ref", "refs/heads/HEAD", later)

    assert _rule_hits(repo) == [["app.py"]]


@pytest.mark.parametrize("base", ["origin/main", "refs/remotes/origin/main", "v1", "HEAD~1", "sha", "short sha"])
def test_a_policy_base_can_still_be_any_revision(tmp_path: Path, base: str) -> None:
    repo = _repository(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "tag", "v1")
    sha = _git(repo, "rev-parse", "HEAD")
    _commit_app(repo, _ADDED + "\n")
    if base == "sha":
        base = sha
        # Git takes such a name for the commit, not for the branch.
        _git(repo, "update-ref", f"refs/heads/{sha}", "HEAD")
    elif base == "short sha":
        base = sha[:10]

    assert f"+{_ADDED}" in build_policy_diff(repo, base_ref=base).diff_text


def _work_with_a_replaced_file(tmp_path: Path) -> Path:
    """Return a repository in which git shows the old app.py in place of the committed one."""
    repo = _repository(tmp_path)
    _commit_file(repo, "app.py", f"{_ADDED}\nkey = '{_SECRET}'\n")
    _git(repo, "replace", "HEAD:app.py", "HEAD~1:app.py")
    return repo


@pytest.mark.parametrize("reader", [name for name in _COMMITTED_READERS if name != "blast-radius"])
def test_a_check_reads_the_committed_file_not_its_replacement(tmp_path: Path, reader: str) -> None:
    assert f"+{_ADDED}" in _COMMITTED_READERS[reader](_work_with_a_replaced_file(tmp_path))


def test_the_merge_gate_reads_the_committed_file_not_its_replacement(tmp_path: Path) -> None:
    repo = _work_with_a_replaced_file(tmp_path)
    _git(repo, "switch", "-q", "main")

    assert f"+{_ADDED}" in _incoming_change(repo, f"agent/{_SESSION}")[1]


_OTHER_READERS: dict[str, Callable[[Path], str | bytes]] = {
    "run_git": lambda repo: run_git(["show", "HEAD:app.py"], repo).stdout,
    "run_git_z": lambda repo: "".join(run_git_z(["show", "HEAD:app.py"], repo)[0] or []),
    "api-compatibility": lambda repo: api_compat_checker._git_show(repo, "HEAD", "app.py"),
    "merge-record": lambda repo: _git_bytes(["show", "HEAD:app.py"], repo),
    "review-receipt": lambda repo: receipt._git(repo, "show", "HEAD:app.py").stdout,
    "pull-request": lambda repo: _diff_bytes(repo, "main", "HEAD")[0],
}


@pytest.mark.parametrize("reader", list(_OTHER_READERS))
def test_other_readers_get_the_committed_file_too(tmp_path: Path, reader: str) -> None:
    content = _OTHER_READERS[reader](_work_with_a_replaced_file(tmp_path))

    assert _ADDED in (content.decode() if isinstance(content, bytes) else content)


def _cut_off_with_a_replacement(repo: Path) -> None:
    _git(repo, "replace", "--graft", "HEAD")


def _cut_off_with_a_graft(repo: Path) -> None:
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(_git(repo, "rev-parse", "HEAD") + "\n", "utf-8")


_HISTORY_CHECKS: dict[str, Callable[[Path], bool]] = {
    "rule": lambda repo: _rule_hits(repo) == [["app.py"]],
    "policy": lambda repo: f"+{_ADDED}" in build_policy_diff(repo).diff_text,
    "janitor": lambda repo: "guardrail:secret_detection" in [name for name, _, _ in _judged(repo).signal_results],
}


@pytest.mark.parametrize("check", list(_HISTORY_CHECKS))
@pytest.mark.parametrize("cut_off", [_cut_off_with_a_replacement, _cut_off_with_a_graft])
def test_a_check_reads_the_real_history(tmp_path: Path, cut_off: Callable[[Path], None], check: str) -> None:
    repo = _repository(tmp_path)
    _commit_file(repo, "app.py", _ADDED + "\n")
    _commit_file(repo, "leak.py", f"key = '{_SECRET}'\n", message=f"work {_TASK.id}")
    _commit_file(repo, "later.txt", "x = 1\n")
    cut_off(repo)

    assert _HISTORY_CHECKS[check](repo)


def test_a_branch_whose_work_only_seems_merged_still_has_work(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _commit_app(repo, _ADDED + "\n")
    branch = f"agent/{_SESSION}"
    _git(repo, "replace", "--graft", "main", branch)

    assert _count_orphan_commits(repo, branch) == 1
    assert _count_unmerged_commits(repo, branch) == 1
