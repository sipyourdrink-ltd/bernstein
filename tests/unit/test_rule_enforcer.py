"""Tests for organizational rule enforcement (rule_enforcer.py)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from bernstein.core.models import Complexity, Scope, Task
from bernstein.core.rule_enforcer import (
    RulesConfig,
    RuleSpec,
    _check_command,
    _check_forbidden_pattern,
    _check_required_file,
    _parse_diff_additions,
    get_rule_violation_stats,
    load_rules_config,
    run_rule_enforcement,
)

from bernstein.core.tasks.task_lifecycle import _run_rule_enforcement

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_task(*, id: str = "T-001", role: str = "backend") -> Task:
    return Task(
        id=id,
        title="Test task",
        description="Do something.",
        role=role,
        scope=Scope.MEDIUM,
        complexity=Complexity.MEDIUM,
    )


_SAMPLE_DIFF = """\
diff --git a/src/foo.py b/src/foo.py
index abc..def 100644
--- a/src/foo.py
+++ b/src/foo.py
@@ -1,3 +1,5 @@
 import logging
+print("debug output")
+logger = logging.getLogger(__name__)
 def foo():
-    pass
+    print("inside foo")
diff --git a/tests/test_foo.py b/tests/test_foo.py
index 111..222 100644
--- a/tests/test_foo.py
+++ b/tests/test_foo.py
@@ -1,2 +1,3 @@
 def test_foo():
+    print("test output")
     assert True
"""


def _write_rules_yaml(tmp_path: Path, content: str) -> None:
    rules_dir = tmp_path / ".bernstein"
    rules_dir.mkdir()
    (rules_dir / "rules.yaml").write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# _parse_diff_additions
# ---------------------------------------------------------------------------


class TestParseDiffAdditions:
    def test_extracts_added_lines(self) -> None:
        additions = _parse_diff_additions(_SAMPLE_DIFF, None)
        assert "src/foo.py" in additions
        added = additions["src/foo.py"]
        assert any("print" in ln for ln in added)

    def test_excludes_file_header_lines(self) -> None:
        additions = _parse_diff_additions(_SAMPLE_DIFF, None)
        for lines in additions.values():
            assert not any(ln.startswith("+") for ln in lines)

    def test_glob_filter_restricts_files(self) -> None:
        additions = _parse_diff_additions(_SAMPLE_DIFF, "src/*.py")
        assert "src/foo.py" in additions
        assert "tests/test_foo.py" not in additions

    def test_empty_diff_returns_empty(self) -> None:
        assert _parse_diff_additions("", None) == {}


# ---------------------------------------------------------------------------
# _check_forbidden_pattern
# ---------------------------------------------------------------------------


class TestCheckForbiddenPattern:
    def test_detects_violation_in_additions(self) -> None:
        rule = RuleSpec(id="no-print", type="forbidden_pattern", pattern=r"\bprint\s*\(")
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is not None
        assert violation.rule_id == "no-print"
        assert violation.blocked  # default severity=error

    def test_no_violation_when_pattern_absent(self) -> None:
        rule = RuleSpec(id="no-todo", type="forbidden_pattern", pattern=r"\bTODO\b")
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is None

    def test_excludes_matching_files(self) -> None:
        rule = RuleSpec(
            id="no-print-prod",
            type="forbidden_pattern",
            pattern=r"\bprint\s*\(",
            exclude=["src/**", "tests/**"],
        )
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is None

    def test_file_glob_restricts_check(self) -> None:
        # Pattern matches only in src/foo.py; restrict to tests/**
        rule = RuleSpec(
            id="no-print-tests",
            type="forbidden_pattern",
            pattern=r"\bprint\s*\(",
            files="tests/*.py",
        )
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is not None
        assert violation.files == ["tests/test_foo.py"]

    def test_warning_severity_not_blocked(self) -> None:
        rule = RuleSpec(
            id="warn-print",
            type="forbidden_pattern",
            pattern=r"\bprint\s*\(",
            severity="warning",
        )
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is not None
        assert not violation.blocked

    def test_custom_message_in_fix_hint(self) -> None:
        rule = RuleSpec(
            id="no-print",
            type="forbidden_pattern",
            pattern=r"\bprint\s*\(",
            message="Use logger.info() instead",
        )
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is not None
        assert "Use logger.info()" in violation.fix_hint

    def test_invalid_regex_returns_none(self) -> None:
        rule = RuleSpec(id="bad-regex", type="forbidden_pattern", pattern="[invalid")
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is None

    def test_missing_pattern_returns_none(self) -> None:
        rule = RuleSpec(id="no-pattern", type="forbidden_pattern")
        violation = _check_forbidden_pattern(rule, _SAMPLE_DIFF)
        assert violation is None

    def test_empty_diff_no_violation(self) -> None:
        rule = RuleSpec(id="no-print", type="forbidden_pattern", pattern=r"\bprint\s*\(")
        violation = _check_forbidden_pattern(rule, "")
        assert violation is None


# ---------------------------------------------------------------------------
# _check_required_file
# ---------------------------------------------------------------------------


class TestCheckRequiredFile:
    def test_file_exists_passes(self, tmp_path: Path) -> None:
        (tmp_path / "CHANGELOG.md").write_text("# Changelog")
        rule = RuleSpec(id="changelog", type="required_file", path="CHANGELOG.md")
        assert _check_required_file(rule, tmp_path) is None

    def test_file_absent_returns_violation(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="changelog", type="required_file", path="CHANGELOG.md")
        violation = _check_required_file(rule, tmp_path)
        assert violation is not None
        assert violation.rule_id == "changelog"
        assert violation.blocked  # default severity=error

    def test_warning_severity_not_blocked(self, tmp_path: Path) -> None:
        rule = RuleSpec(
            id="changelog-warn",
            type="required_file",
            path="CHANGELOG.md",
            severity="warning",
        )
        violation = _check_required_file(rule, tmp_path)
        assert violation is not None
        assert not violation.blocked

    def test_missing_path_returns_none(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="no-path", type="required_file")
        assert _check_required_file(rule, tmp_path) is None


# ---------------------------------------------------------------------------
# _check_command
# ---------------------------------------------------------------------------


class TestCheckCommand:
    def test_exit_zero_passes(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="ok-cmd", type="command", command="exit 0")
        assert _check_command(rule, tmp_path) is None

    def test_nonzero_exit_returns_violation(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="fail-cmd", type="command", command="exit 1")
        violation = _check_command(rule, tmp_path)
        assert violation is not None
        assert violation.rule_id == "fail-cmd"
        assert violation.blocked

    def test_warning_severity_not_blocked(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="warn-cmd", type="command", command="exit 1", severity="warning")
        violation = _check_command(rule, tmp_path)
        assert violation is not None
        assert not violation.blocked

    def test_timeout_returns_violation(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="slow-cmd", type="command", command="sleep 60")
        violation = _check_command(rule, tmp_path, timeout_s=1)
        assert violation is not None
        assert "timed out" in violation.detail.lower()

    def test_missing_command_returns_none(self, tmp_path: Path) -> None:
        rule = RuleSpec(id="no-cmd", type="command")
        assert _check_command(rule, tmp_path) is None


# ---------------------------------------------------------------------------
# load_rules_config
# ---------------------------------------------------------------------------


class TestLoadRulesConfig:
    def test_absent_file_returns_none(self, tmp_path: Path) -> None:
        assert load_rules_config(tmp_path) is None

    def test_parses_valid_config(self, tmp_path: Path) -> None:
        _write_rules_yaml(
            tmp_path,
            """\
version: 1
enabled: true
rules:
  - id: no-print
    type: forbidden_pattern
    pattern: 'print\\('
    severity: error
""",
        )
        config = load_rules_config(tmp_path)
        assert config is not None
        assert config.enabled
        assert len(config.rules) == 1
        assert config.rules[0].id == "no-print"

    def test_disabled_master_switch(self, tmp_path: Path) -> None:
        _write_rules_yaml(tmp_path, "version: 1\nenabled: false\nrules: []\n")
        config = load_rules_config(tmp_path)
        assert config is not None
        assert not config.enabled

    def test_parses_exclude_list(self, tmp_path: Path) -> None:
        _write_rules_yaml(
            tmp_path,
            """\
version: 1
rules:
  - id: no-print
    type: forbidden_pattern
    pattern: 'print'
    exclude:
      - "tests/**"
      - "scripts/**"
""",
        )
        config = load_rules_config(tmp_path)
        assert config is not None
        assert config.rules[0].exclude == ["tests/**", "scripts/**"]


# ---------------------------------------------------------------------------
# A rules file with a mistake in it
# ---------------------------------------------------------------------------

_NO_PRINT = """\
version: 1
rules:
  - id: no-print
    type: forbidden_pattern
    pattern: 'print'
    severity: error
"""


_ONLY_PERMISSIONS = "permission_rules:\n  - id: ask\n    action: ask\n"


class TestMistakeInRulesFile:
    """A mistake in the file must never turn a rule off."""

    @pytest.mark.parametrize(
        ("text", "problem"),
        [
            pytest.param(
                _NO_PRINT.replace("forbidden_pattern", "forbid_pattern"),
                "rule 'no-print': unknown type 'forbid_pattern'",
                id="type-typo",
            ),
            pytest.param(
                _NO_PRINT.replace("severity: error", "severity: fatal"),
                "rule 'no-print': unknown severity 'fatal'",
                id="unknown-severity",
            ),
            pytest.param(
                _NO_PRINT.replace("severity: error", "severity:"),
                "rule 'no-print': unknown severity None",
                id="severity-left-empty",
            ),
            pytest.param(
                _NO_PRINT.replace("pattern: 'print'", "regex: 'print'"),
                "rule 'no-print': type 'forbidden_pattern' needs 'pattern'",
                id="wrong-field-name",
            ),
            pytest.param(
                _NO_PRINT.replace("forbidden_pattern", "required_file"),
                "rule 'no-print': type 'required_file' needs 'path'",
                id="field-of-another-type",
            ),
            pytest.param(
                _NO_PRINT.replace("'print'", "'print('"),
                "rule 'no-print': 'pattern' is not a valid regex",
                id="regex-does-not-compile",
            ),
            pytest.param(
                _NO_PRINT.replace("'print'", "'a{99999999999}'"),
                "rule 'no-print': 'pattern' is not a valid regex",
                id="regex-repeat-too-large",
            ),
            pytest.param(
                _NO_PRINT.replace("'print'", "123"),
                "rule 'no-print': 'pattern' must be text, got 123",
                id="pattern-is-a-number",
            ),
            pytest.param(
                _NO_PRINT + "    files: ['*.py', '*.ts']\n",
                "rule 'no-print': 'files' must be text",
                id="files-is-a-list",
            ),
            pytest.param(
                _NO_PRINT + "    exclude: 'tests/**'\n",
                "rule 'no-print': 'exclude' must be a list of globs",
                id="exclude-is-not-a-list",
            ),
            pytest.param(_NO_PRINT.replace("id: no-print", "id:"), "rule 1 has no id", id="no-id"),
            pytest.param("rules:\n  - no-print\n", "rule 1 is not a mapping", id="entry-is-text"),
            pytest.param("rules:\n  no-print:\n    pattern: x\n", "'rules' must be a list", id="rules-is-a-mapping"),
            pytest.param(_NO_PRINT.replace("rules:", "rule:"), "no 'rules' list, found 'rule'", id="section-typo"),
            pytest.param(
                _ONLY_PERMISSIONS + _NO_PRINT.replace("rules:", "rule:"),
                "no 'rules' list, found 'rule'",
                id="section-typo-next-to-permission-rules",
            ),
            pytest.param("rules:\n  - id: [unclosed\n", "cannot be read", id="not-yaml"),
            pytest.param("just a string\n", "must be a mapping", id="not-a-mapping"),
            pytest.param("- id: no-print\n  pattern: 'print'\n", "must be a mapping", id="rules-without-a-section"),
            pytest.param("enabled: 'no'\nrules: []\n", "'enabled' must be true or false", id="enabled-is-text"),
            pytest.param("version: one\nrules: []\n", "'version' must be a number", id="version-is-text"),
            pytest.param("version: .inf\nrules: []\n", "'version' must be a number", id="version-is-infinite"),
        ],
    )
    def test_blocks_the_merge_and_names_the_mistake(self, text: str, problem: str, tmp_path: Path) -> None:
        _write_rules_yaml(tmp_path, text)
        config = load_rules_config(tmp_path)
        assert config is not None

        result = run_rule_enforcement(_make_task(), tmp_path, tmp_path, config)

        assert not result.passed
        assert [v.blocked for v in result.violations] == [True]
        assert problem in result.violations[0].fix_hint

    def test_every_mistake_is_listed_and_the_other_rules_still_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("bernstein.core.security.rule_enforcer._get_git_diff", lambda _run_dir: _SAMPLE_DIFF)
        _write_rules_yaml(
            tmp_path,
            _NO_PRINT + "  - id: no-todo\n    type: forbid_pattern\n    pattern: TODO\n"
            "  - id: need-changelog\n    type: required_file\n",
        )
        config = load_rules_config(tmp_path)
        assert config is not None

        result = run_rule_enforcement(_make_task(), tmp_path, tmp_path, config)

        assert [v.rule_id for v in result.violations] == ["rules.yaml", "rules.yaml", "no-print"]
        assert "no-todo" in result.violations[0].detail
        assert "need-changelog" in result.violations[1].detail
        assert get_rule_violation_stats(tmp_path)["by_rule"]["rules.yaml"]["blocked"] == 2

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("", id="empty"),
            pytest.param("# rules go here\n", id="only-comments"),
            pytest.param("version: 1\nrules:\n  # - id: later\n", id="every-rule-commented-out"),
            pytest.param(_ONLY_PERMISSIONS, id="only-permission-rules"),
            pytest.param("description: team permissions\n" + _ONLY_PERMISSIONS, id="described-permission-rules"),
            pytest.param(
                "_low: &low\n  severity: low\n" + _ONLY_PERMISSIONS + "    <<: *low\n", id="shared-permissions"
            ),
            pytest.param("always_allow:\n  - id: grep\n    tool: grep\n", id="only-always-allow-rules"),
            pytest.param("- tool: grep\n  input_pattern: 'src/*'\n", id="always-allow-rules-without-a-section"),
            pytest.param("_py: &py\n  files: '*.py'\n" + _NO_PRINT + "    <<: *py\n", id="shared-yaml-block"),
            pytest.param(_NO_PRINT + "    owner: platform-team\n", id="note-on-a-rule"),
            pytest.param("enabled: false\n" + _NO_PRINT.replace("error", "fatal"), id="switched-off"),
        ],
    )
    def test_a_file_without_mistakes_does_not_block(self, text: str, tmp_path: Path) -> None:
        _write_rules_yaml(tmp_path, text)
        config = load_rules_config(tmp_path)

        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        assert config is None or run_rule_enforcement(_make_task(), tmp_path, tmp_path, config).passed

    def test_an_exclude_list_left_empty_excludes_nothing(self, tmp_path: Path) -> None:
        _write_rules_yaml(tmp_path, _NO_PRINT + "    exclude:\n      # - 'tests/**'\n")
        config = load_rules_config(tmp_path)
        assert config is not None
        assert config.problems == []
        assert [(rule.id, rule.exclude) for rule in config.rules] == [("no-print", [])]

    def test_this_repository_ships_an_enforceable_file(self) -> None:
        config = load_rules_config(Path(__file__).resolve().parents[2])
        assert config is not None
        assert config.problems == []

    def test_the_merge_step_fails_verification(self, tmp_path: Path) -> None:
        """The task that finished while the file was broken is not merged, and the reason is on record."""
        _write_rules_yaml(tmp_path, _NO_PRINT.replace("forbidden_pattern", "forbid_pattern"))
        task = _make_task()
        orch = SimpleNamespace(_workdir=tmp_path, _spawner=SimpleNamespace(get_worktree_path=lambda _sid: None))
        tick = SimpleNamespace(verified=[task.id], verification_failures=[])

        passed = _run_rule_enforcement(orch, task, SimpleNamespace(id="A-1"), tick)  # type: ignore[arg-type]

        assert not passed
        assert tick.verified == []
        [(task_id, reasons)] = tick.verification_failures
        assert task_id == task.id
        assert "forbid_pattern" in reasons[0]


# ---------------------------------------------------------------------------
# run_rule_enforcement
# ---------------------------------------------------------------------------


class TestRunRuleEnforcement:
    def test_disabled_config_passes(self, tmp_path: Path) -> None:
        config = RulesConfig(enabled=False, rules=[])
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert result.passed
        assert result.violations == []

    def test_empty_rules_passes(self, tmp_path: Path) -> None:
        config = RulesConfig(rules=[])
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert result.passed

    def test_no_violations_passes(self, tmp_path: Path) -> None:
        config = RulesConfig(rules=[RuleSpec(id="no-todo", type="forbidden_pattern", pattern=r"\bTODO\b")])
        task = _make_task()
        # No diff to inspect (empty repo)
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert result.passed

    def test_required_file_violation_blocks(self, tmp_path: Path) -> None:
        config = RulesConfig(rules=[RuleSpec(id="need-changelog", type="required_file", path="CHANGELOG.md")])
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert not result.passed
        assert len(result.violations) == 1
        assert result.violations[0].rule_id == "need-changelog"

    def test_warning_only_does_not_fail_overall(self, tmp_path: Path) -> None:
        config = RulesConfig(
            rules=[
                RuleSpec(
                    id="warn-changelog",
                    type="required_file",
                    path="CHANGELOG.md",
                    severity="warning",
                )
            ]
        )
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert result.passed  # warning doesn't block
        assert len(result.violations) == 1
        assert not result.violations[0].blocked

    def test_unknown_rule_type_skipped(self, tmp_path: Path) -> None:
        config = RulesConfig(rules=[RuleSpec(id="weird", type="unknown_type")])
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert result.passed
        assert result.violations == []

    def test_command_rule_blocks_on_failure(self, tmp_path: Path) -> None:
        config = RulesConfig(rules=[RuleSpec(id="fail-cmd", type="command", command="exit 1")])
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert not result.passed

    def test_multiple_rules_all_evaluated(self, tmp_path: Path) -> None:
        # Both rules fail - both violations should be collected
        config = RulesConfig(
            rules=[
                RuleSpec(id="need-a", type="required_file", path="a.txt"),
                RuleSpec(id="need-b", type="required_file", path="b.txt"),
            ]
        )
        task = _make_task()
        result = run_rule_enforcement(task, tmp_path, tmp_path, config)
        assert not result.passed
        assert len(result.violations) == 2


# ---------------------------------------------------------------------------
# Metrics recording
# ---------------------------------------------------------------------------


class TestGetRuleViolationStats:
    def test_absent_metrics_file_returns_zeros(self, tmp_path: Path) -> None:
        stats = get_rule_violation_stats(tmp_path)
        assert stats["total"] == 0
        assert stats["blocked"] == 0

    def test_counts_events_correctly(self, tmp_path: Path) -> None:
        metrics_dir = tmp_path / ".sdd" / "metrics"
        metrics_dir.mkdir(parents=True)
        events = [
            {"task_id": "T1", "rule_id": "r1", "result": "blocked"},
            {"task_id": "T1", "rule_id": "r2", "result": "flagged"},
            {"task_id": "T2", "rule_id": "r1", "result": "blocked"},
        ]
        with open(metrics_dir / "rule_violations.jsonl", "w") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")

        stats = get_rule_violation_stats(tmp_path)
        assert stats["total"] == 3
        assert stats["blocked"] == 2
        assert stats["flagged"] == 1
        assert stats["by_rule"]["r1"]["blocked"] == 2
        assert stats["by_rule"]["r2"]["flagged"] == 1

    def test_skips_malformed_lines(self, tmp_path: Path) -> None:
        metrics_dir = tmp_path / ".sdd" / "metrics"
        metrics_dir.mkdir(parents=True)
        with open(metrics_dir / "rule_violations.jsonl", "w") as f:
            f.write("not-json\n")
            f.write(json.dumps({"rule_id": "r1", "result": "blocked"}) + "\n")
        stats = get_rule_violation_stats(tmp_path)
        assert stats["total"] == 1
