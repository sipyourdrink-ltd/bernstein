"""Tests for automated quality gates: lint, type-check, test, and intent verification gates."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bernstein.core.gate_runner import GatePipelineStep, GateRunner
from bernstein.core.models import Complexity, Scope, Task
from bernstein.core.quality_gates import (
    IntentVerdict,
    IntentVerificationConfig,
    QualityGatesConfig,
    _get_intent_diff,
    _parse_intent_response,
    _run_command,
    get_quality_gate_stats,
    run_quality_gates,
)


def _make_task(*, id: str = "T-001", role: str = "backend") -> Task:
    return Task(
        id=id,
        title="Test task",
        description="Do something.",
        role=role,
        scope=Scope.MEDIUM,
        complexity=Complexity.MEDIUM,
    )


# ---------------------------------------------------------------------------
# _run_command
# ---------------------------------------------------------------------------


#: QualityGatesConfig fields that ``_parse_quality_gates`` does not read from a
#: seed. Each is a gate an operator cannot configure from ``bernstein.yaml``.
#: #6615 wired the ``dlp_*`` ten and then the remaining seventeen, so this is
#: empty; a new field lands here only until its parser line does.
_KNOWN_UNWIRED: frozenset[str] = frozenset()


class TestRunCommand:
    def test_success_exit_zero(self, tmp_path: Path) -> None:
        ok, output, _exit_code = _run_command("exit 0", tmp_path, timeout_s=5)
        assert ok
        assert isinstance(output, str)

    def test_failure_nonzero_exit(self, tmp_path: Path) -> None:
        ok, _output, _exit_code = _run_command("exit 1", tmp_path, timeout_s=5)
        assert not ok

    def test_captures_stdout(self, tmp_path: Path) -> None:
        ok, output, _exit_code = _run_command("echo hello_world", tmp_path, timeout_s=5)
        assert ok
        assert "hello_world" in output

    def test_timeout_returns_failure(self, tmp_path: Path) -> None:
        ok, output, _exit_code = _run_command("sleep 10", tmp_path, timeout_s=1)
        assert not ok
        assert "Timed out" in output

    def test_truncates_long_output(self, tmp_path: Path) -> None:
        long_str = "x" * 3000
        ok, output, _exit_code = _run_command(f"echo '{long_str}'", tmp_path, timeout_s=5)
        assert ok
        assert len(output) <= 2050  # 2000 + "... (truncated)"

    def test_bad_command_returns_failure(self, tmp_path: Path) -> None:
        # Command that doesn't exist
        ok, _output, exit_code = _run_command("nonexistent_command_xyz_12345", tmp_path, timeout_s=5)
        assert not ok
        # 127 is the shell's "command not found"; the gate runner reads it to
        # separate a missing tool from a tool that ran and found problems.
        assert exit_code == 127


# ---------------------------------------------------------------------------
# run_quality_gates: disabled master switch
# ---------------------------------------------------------------------------


class TestRunQualityGatesDisabled:
    def test_disabled_returns_passed(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(enabled=False)
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        assert result.gate_results == []

    def test_disabled_no_commands_run(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(enabled=False, lint=True)
        task = _make_task()
        with patch("bernstein.core.quality.quality_gates._run_command") as mock_run:
            run_quality_gates(task, tmp_path, tmp_path, config)
            mock_run.assert_not_called()

    def test_bypass_rejected_when_disabled_in_config(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(enabled=True, allow_bypass=False)
        task = _make_task()
        with pytest.raises(ValueError, match="bypass is disabled"):
            run_quality_gates(task, tmp_path, tmp_path, config, skip_gates=["lint"])


# ---------------------------------------------------------------------------
# run_quality_gates: CLAUDE.md session override (GATE-REPAIR regression)
# ---------------------------------------------------------------------------


class TestRunQualityGatesClaudeMdRestore:
    def test_worktree_run_restores_tracked_claude_md(self, tmp_path: Path) -> None:
        """A gate run in an agent worktree must not grade the session CLAUDE.md.

        The orchestrator writes a session-specific CLAUDE.md (skip-worktree)
        into every agent worktree; the tracked one documents the real
        back-compat mechanism (_CoreRedirectFinder). Gates must restore the
        tracked file first - test_claude_md_shim_doc reads it.
        """
        import subprocess

        from bernstein.core.git.worktree_claude_md import write_claude_md

        worktree = tmp_path / "worktree"
        worktree.mkdir()

        def _git(*args: str) -> None:
            subprocess.run(args, cwd=worktree, check=True, capture_output=True, text=True)

        _git("git", "init", "-q", "-b", "main")
        _git("git", "config", "user.email", "test@example.com")
        _git("git", "config", "user.name", "Test")
        (worktree / "CLAUDE.md").write_text("# docs\n_CoreRedirectFinder\n", encoding="utf-8")
        _git("git", "add", "CLAUDE.md")
        _git("git", "commit", "-q", "-m", "init")

        write_claude_md(worktree, [], session_id="s-1", role="qa", workdir=tmp_path)
        assert "_CoreRedirectFinder" not in (worktree / "CLAUDE.md").read_text(encoding="utf-8")

        config = QualityGatesConfig(enabled=True, pipeline=[])
        task = _make_task()
        result = run_quality_gates(task, worktree, tmp_path, config)
        assert result.passed
        assert "_CoreRedirectFinder" in (worktree / "CLAUDE.md").read_text(encoding="utf-8")

    def test_main_checkout_run_leaves_claude_md_untouched(self, tmp_path: Path) -> None:
        """When gates run in the main checkout (run_dir == workdir) the file is
        not restored/replaced - it is already the tracked one."""
        (tmp_path / "CLAUDE.md").write_text("# tracked\n_CoreRedirectFinder\n", encoding="utf-8")
        config = QualityGatesConfig(enabled=True, pipeline=[])
        task = _make_task()
        with patch("bernstein.core.git.worktree_claude_md.restore_claude_md") as mock_restore:
            run_quality_gates(task, tmp_path, tmp_path, config)
            mock_restore.assert_not_called()


# ---------------------------------------------------------------------------
# run_quality_gates: lint gate
# ---------------------------------------------------------------------------


class TestLintGate:
    def test_lint_pass_no_violations(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 0",
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        assert len(result.gate_results) == 1
        assert result.gate_results[0].gate == "lint"
        assert result.gate_results[0].passed
        assert not result.gate_results[0].blocked

    def test_lint_fail_blocks_merge(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 1",
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert not result.passed
        assert result.gate_results[0].gate == "lint"
        assert not result.gate_results[0].passed
        assert result.gate_results[0].blocked  # hard block

    def test_lint_skipped_when_disabled(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=False,
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        with patch("bernstein.core.quality.quality_gates._run_command") as mock_run:
            result = run_quality_gates(task, tmp_path, tmp_path, config)
            mock_run.assert_not_called()
        assert result.passed
        assert result.gate_results == []


# ---------------------------------------------------------------------------
# run_quality_gates: type check gate
# ---------------------------------------------------------------------------


class TestTypeCheckGate:
    def test_type_check_pass(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=False,
            type_check=True,
            type_check_command="exit 0",
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        assert result.gate_results[0].gate == "type_check"

    def test_type_check_fail_blocks(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=False,
            type_check=True,
            type_check_command="exit 1",
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert not result.passed
        assert result.gate_results[0].blocked


# ---------------------------------------------------------------------------
# run_quality_gates: test gate
# ---------------------------------------------------------------------------


class TestTestGate:
    def test_tests_pass(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=False,
            type_check=False,
            tests=True,
            test_command="exit 0",
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        assert result.gate_results[0].gate == "tests"

    def test_tests_fail_blocks(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=False,
            type_check=False,
            tests=True,
            test_command="exit 1",
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert not result.passed
        assert result.gate_results[0].blocked


# ---------------------------------------------------------------------------
# run_quality_gates: multiple gates, all run even if first fails
# ---------------------------------------------------------------------------


class TestMultipleGates:
    def test_all_gates_run_even_if_lint_fails(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 1",
            type_check=True,
            type_check_command="exit 0",
            tests=True,
            test_command="exit 0",
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert not result.passed
        assert len(result.gate_results) == 3
        gates = {r.gate: r for r in result.gate_results}
        assert not gates["lint"].passed
        assert gates["type_check"].passed
        assert gates["tests"].passed

    def test_all_pass_returns_passed(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 0",
            type_check=True,
            type_check_command="exit 0",
            tests=True,
            test_command="exit 0",
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task()
        result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        assert all(r.passed for r in result.gate_results)


# ---------------------------------------------------------------------------
# Metrics recording
# ---------------------------------------------------------------------------


class TestMetricsRecording:
    def test_records_pass_event(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 0",
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task(id="T-metrics-1")
        run_quality_gates(task, tmp_path, tmp_path, config)

        metrics_file = tmp_path / ".sdd" / "metrics" / "quality_gates.jsonl"
        assert metrics_file.exists()
        line = json.loads(metrics_file.read_text().strip())
        assert line["task_id"] == "T-metrics-1"
        assert line["gate"] == "lint"
        assert line["result"] == "pass"

    def test_records_blocked_event(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 1",
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task(id="T-metrics-2")
        run_quality_gates(task, tmp_path, tmp_path, config)

        metrics_file = tmp_path / ".sdd" / "metrics" / "quality_gates.jsonl"
        line = json.loads(metrics_file.read_text().strip())
        assert line["result"] == "blocked"

    def test_records_rich_gate_fields(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 0",
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
            cache_enabled=False,
        )
        task = _make_task(id="T-metrics-rich")
        run_quality_gates(task, tmp_path, tmp_path, config)

        metrics_file = tmp_path / ".sdd" / "metrics" / "quality_gates.jsonl"
        line = json.loads(metrics_file.read_text().strip())
        assert line["status"] == "pass"
        assert isinstance(line["duration_ms"], int)
        assert line["cached"] is False
        assert line["required"] is True

    def test_records_bypass_metadata(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            allow_bypass=True,
            pipeline=[GatePipelineStep(name="lint", required=True, condition="always")],
            cache_enabled=False,
        )
        task = _make_task(id="T-bypass")
        run_quality_gates(
            task,
            tmp_path,
            tmp_path,
            config,
            skip_gates=["lint"],
            bypass_reason="operator override",
        )

        metrics_file = tmp_path / ".sdd" / "metrics" / "quality_gates.jsonl"
        line = json.loads(metrics_file.read_text().strip())
        assert line["status"] == "bypassed"
        assert line["result"] == "flagged"
        assert line["reason"] == "operator override"
        assert line["actor"] == "cli"

    def test_gate_execution_creates_telemetry_span(self, tmp_path: Path) -> None:
        config = QualityGatesConfig(
            enabled=True,
            lint=True,
            lint_command="exit 0",
            type_check=False,
            tests=False,
            pii_scan=False,
            dlp_scan=False,
            run_config=False,
        )
        task = _make_task(id="T-span")
        fake_span = MagicMock()
        fake_ctx = MagicMock()
        fake_ctx.__enter__.return_value = fake_span
        fake_ctx.__exit__.return_value = None

        with patch("bernstein.core.quality.gate_runner.start_span", return_value=fake_ctx) as mock_start_span:
            result = run_quality_gates(task, tmp_path, tmp_path, config)

        assert result.passed
        mock_start_span.assert_called_once()
        attrs = mock_start_span.call_args.args[1]
        assert attrs["task.id"] == "T-span"
        assert attrs["quality_gate.name"] == "lint"
        fake_span.set_attribute.assert_any_call("quality_gate.status", "pass")
        fake_span.set_attribute.assert_any_call("quality_gate.blocked", False)

    def test_get_quality_gate_stats_empty(self, tmp_path: Path) -> None:
        stats = get_quality_gate_stats(tmp_path)
        assert stats == {"total": 0, "blocked": 0, "by_gate": {}}

    def test_get_quality_gate_stats_counts(self, tmp_path: Path) -> None:
        metrics_dir = tmp_path / ".sdd" / "metrics"
        metrics_dir.mkdir(parents=True)
        events = [
            {"timestamp": "2026-01-01T00:00:00+00:00", "task_id": "T1", "gate": "lint", "result": "pass"},
            {"timestamp": "2026-01-01T00:01:00+00:00", "task_id": "T2", "gate": "lint", "result": "blocked"},
            {"timestamp": "2026-01-01T00:02:00+00:00", "task_id": "T3", "gate": "tests", "result": "pass"},
        ]
        with open(metrics_dir / "quality_gates.jsonl", "w") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")

        stats = get_quality_gate_stats(tmp_path)
        assert stats["total"] == 3
        assert stats["blocked"] == 1
        assert stats["by_gate"]["lint"]["pass"] == 1
        assert stats["by_gate"]["lint"]["blocked"] == 1
        assert stats["by_gate"]["tests"]["pass"] == 1


# ---------------------------------------------------------------------------
# Seed config parsing
# ---------------------------------------------------------------------------


class TestSeedQualityGatesParsing:
    def test_parse_quality_gates_defaults(self, tmp_path: Path) -> None:
        from bernstein.core.seed import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            "goal: test\nquality_gates:\n  enabled: true\n  lint: true\n",
            encoding="utf-8",
        )
        cfg = parse_seed(seed_file)
        assert cfg.quality_gates is not None
        assert cfg.quality_gates.enabled
        assert cfg.quality_gates.lint
        assert not cfg.quality_gates.type_check
        assert not cfg.quality_gates.tests

    def test_parse_quality_gates_custom_commands(self, tmp_path: Path) -> None:
        from bernstein.core.seed import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            "goal: test\nquality_gates:\n  lint_command: 'flake8 .'\n  tests: true\n  test_command: 'pytest'\n",
            encoding="utf-8",
        )
        cfg = parse_seed(seed_file)
        assert cfg.quality_gates is not None
        assert cfg.quality_gates.lint_command == "flake8 ."
        assert cfg.quality_gates.tests
        assert cfg.quality_gates.test_command == "pytest"

    def test_parse_quality_gates_dlp_keys_reach_the_config(self, tmp_path: Path) -> None:
        """Every ``dlp_*`` key documented beside ``pii_scan`` is read from the seed (#6615).

        Before the fix the parser built ``QualityGatesConfig`` from an explicit
        keyword list that named no ``dlp_*`` field, and ``QualityGatesSchema``
        allows extra keys, so ``dlp_scan: false`` was accepted and then dropped:
        the gate stayed on with no way to turn it off from ``bernstein.yaml``.
        """
        from bernstein.core.seed import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        lines = [
            "goal: test",
            "quality_gates:",
            "  dlp_scan: false",
            "  dlp_check_license_violations: false",
            "  dlp_check_regulated_data: false",
            "  dlp_check_proprietary_data: false",
            "  dlp_block_license_violations: false",
            "  dlp_block_regulated_data: false",
            "  dlp_block_proprietary_data: true",
            "  dlp_internal_url_patterns: ['intranet[.]corp']",
            "  dlp_ignore_paths: ['vendor/']",
            "  dlp_allowlist_prefixes: ['FAKE']",
        ]
        seed_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cfg = parse_seed(seed_file)
        assert cfg.quality_gates is not None
        qg = cfg.quality_gates
        assert qg.dlp_scan is False
        assert qg.dlp_check_license_violations is False
        assert qg.dlp_check_regulated_data is False
        assert qg.dlp_check_proprietary_data is False
        assert qg.dlp_block_license_violations is False
        assert qg.dlp_block_regulated_data is False
        assert qg.dlp_block_proprietary_data is True
        assert qg.dlp_internal_url_patterns == ["intranet[.]corp"]
        assert qg.dlp_ignore_paths == ["vendor/"]
        assert qg.dlp_allowlist_prefixes == ["FAKE"]

    def test_parse_quality_gates_remaining_keys_reach_the_config(self, tmp_path: Path) -> None:
        """The seventeen fields left after the ``dlp_*`` fix are read from the seed (#6615).

        Every value here differs from the dataclass default, so a key the
        parser still drops shows up as the default and fails its assert.
        """
        from bernstein.core.seed import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        lines = [
            "goal: test",
            "quality_gates:",
            "  mutation_testing: true",
            "  mutation_command: 'mutmut run --paths-to-mutate src'",
            "  mutation_threshold: 0.8",
            "  mutation_timeout_s: 42",
            "  dep_audit: true",
            "  dep_audit_command: 'pip-audit --strict'",
            "  dep_audit_files: ['pyproject.toml']",
            "  migration_reversibility_check: true",
            "  large_file_check: true",
            "  large_file_threshold: 7",
            "  integration_test_gen: true",
            "  review_rubric: true",
            "  test_expansion: true",
            "  agent_test_mutation: true",
            "  agent_test_mutation_threshold: 0.9",
            "  agent_test_mutation_timeout_s: 11",
            "  intent_verification:",
            "    enabled: true",
            "    model: 'openai/gpt-4o-mini'",
            "    provider: 'openai'",
            "    max_diff_chars: 123",
            "    max_tokens: 45",
            "    block_on_no: false",
            "    block_on_partial: true",
            "    fork_from_context: 'summary'",
        ]
        seed_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cfg = parse_seed(seed_file)
        assert cfg.quality_gates is not None
        qg = cfg.quality_gates
        assert qg.mutation_testing is True
        assert qg.mutation_command == "mutmut run --paths-to-mutate src"
        assert qg.mutation_threshold == 0.8
        assert qg.mutation_timeout_s == 42
        assert qg.dep_audit is True
        assert qg.dep_audit_command == "pip-audit --strict"
        assert qg.dep_audit_files == ["pyproject.toml"]
        assert qg.migration_reversibility_check is True
        assert qg.large_file_check is True
        assert qg.large_file_threshold == 7
        assert qg.integration_test_gen is True
        assert qg.review_rubric is True
        assert qg.test_expansion is True
        assert qg.agent_test_mutation is True
        assert qg.agent_test_mutation_threshold == 0.9
        assert qg.agent_test_mutation_timeout_s == 11
        iv = qg.intent_verification
        assert iv.enabled is True
        assert iv.model == "openai/gpt-4o-mini"
        assert iv.provider == "openai"
        assert iv.max_diff_chars == 123
        assert iv.max_tokens == 45
        assert iv.block_on_no is False
        assert iv.block_on_partial is True
        assert iv.fork_from_context == "summary"

    @pytest.mark.parametrize("key", ["large_file_threshold", "timeout_s", "mutation_timeout_s"])
    def test_parse_quality_gates_integer_keys_reject_bools(self, tmp_path: Path, key: str) -> None:
        """``bool`` subclasses ``int``; a bare ``true`` under an integer key is a typo, not a value."""
        from bernstein.core.seed import SeedError, parse_seed

        yaml_text = f"""goal: Test
quality_gates:
  {key}: true
"""
        seed_path = tmp_path / "bernstein.yaml"
        seed_path.write_text(yaml_text)
        with pytest.raises(SeedError, match=f"quality_gates.{key} must be an integer"):
            parse_seed(seed_path)

    def test_parse_quality_gates_intent_verification_rejects_wrong_types(self, tmp_path: Path) -> None:
        """A mistyped nested key fails loudly, like every other quality_gates key."""
        from bernstein.core.seed import SeedError, parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            "goal: test\nquality_gates:\n  intent_verification:\n    enabled: 'yes'\n",
            encoding="utf-8",
        )
        with pytest.raises(SeedError, match="intent_verification.enabled must be a bool"):
            parse_seed(seed_file)

        seed_file.write_text("goal: test\nquality_gates:\n  intent_verification: true\n", encoding="utf-8")
        with pytest.raises(SeedError, match="intent_verification must be a mapping"):
            parse_seed(seed_file)

    def test_every_quality_gates_field_is_reachable_from_the_seed_parser(self) -> None:
        """A ``QualityGatesConfig`` field the parser never sets cannot be configured.

        ``QualityGatesSchema`` is ``extra="allow"``, so an unwired key is accepted
        and silently dropped -- which is how ``dlp_scan`` sat unreachable for as
        long as it did (#6615). This pins the parser's keyword list against the
        dataclass. Fields in ``_KNOWN_UNWIRED`` are the ones still outstanding;
        wire one and remove it here, add one and this fails until it is wired.
        """
        import ast
        import dataclasses
        import inspect

        from bernstein.core.config import seed_parser
        from bernstein.core.quality.quality_gates import QualityGatesConfig

        tree = ast.parse(inspect.getsource(seed_parser))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_parse_quality_gates")
        passed = {
            kw.arg
            for node in ast.walk(fn)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "QualityGatesConfig"
            for kw in node.keywords
            if kw.arg
        }
        fields = {f.name for f in dataclasses.fields(QualityGatesConfig)}
        unwired = fields - passed
        assert unwired == _KNOWN_UNWIRED, (
            f"newly unwired: {sorted(unwired - _KNOWN_UNWIRED)}; "
            f"now wired, remove from _KNOWN_UNWIRED: {sorted(_KNOWN_UNWIRED - unwired)}"
        )

    def test_parse_quality_gates_pipeline_and_bypass(self, tmp_path: Path) -> None:
        from bernstein.core.seed import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            (
                "goal: test\n"
                "quality_gates:\n"
                "  allow_bypass: true\n"
                "  cache_enabled: false\n"
                "  base_ref: develop\n"
                "  pipeline:\n"
                "    - name: lint\n"
                "      required: true\n"
                "      condition: always\n"
                "    - name: pii_scan\n"
                "      required: false\n"
                "      condition: changed_files.any('.py')\n"
            ),
            encoding="utf-8",
        )
        cfg = parse_seed(seed_file)
        assert cfg.quality_gates is not None
        assert cfg.quality_gates.allow_bypass
        assert not cfg.quality_gates.cache_enabled
        assert cfg.quality_gates.base_ref == "develop"
        assert cfg.quality_gates.pipeline is not None
        assert cfg.quality_gates.pipeline[1].condition == "python_changed"

    def test_parse_no_quality_gates_returns_none(self, tmp_path: Path) -> None:
        from bernstein.core.seed import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text("goal: test\n", encoding="utf-8")
        cfg = parse_seed(seed_file)
        assert cfg.quality_gates is None

    def test_parse_quality_gates_invalid_type_raises(self, tmp_path: Path) -> None:
        from bernstein.core.seed import SeedError, parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text("goal: test\nquality_gates: not_a_dict\n", encoding="utf-8")
        with pytest.raises(SeedError, match="quality_gates must be a mapping"):
            parse_seed(seed_file)

    def test_parse_quality_gates_invalid_pipeline_condition_raises(self, tmp_path: Path) -> None:
        from bernstein.core.seed import SeedError, parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            (
                "goal: test\n"
                "quality_gates:\n"
                "  pipeline:\n"
                "    - name: lint\n"
                "      required: true\n"
                "      condition: impossible\n"
            ),
            encoding="utf-8",
        )
        with pytest.raises(SeedError, match="Unsupported gate condition"):
            parse_seed(seed_file)


# ---------------------------------------------------------------------------
# Intent verification: _parse_intent_response
# ---------------------------------------------------------------------------


class TestParseIntentResponse:
    def test_parses_yes_verdict(self) -> None:
        raw = '{"verdict": "yes", "reason": "Matches intent."}'
        result = _parse_intent_response(raw, "test-model")
        assert result.verdict == "yes"
        assert result.reason == "Matches intent."
        assert result.model == "test-model"

    def test_parses_no_verdict(self) -> None:
        raw = '{"verdict": "no", "reason": "Wrong file changed."}'
        result = _parse_intent_response(raw, "m")
        assert result.verdict == "no"
        assert result.reason == "Wrong file changed."

    def test_parses_partially_verdict(self) -> None:
        raw = '{"verdict": "partially", "reason": "Missing one requirement."}'
        result = _parse_intent_response(raw, "m")
        assert result.verdict == "partially"

    def test_strips_markdown_fences(self) -> None:
        raw = '```json\n{"verdict": "yes", "reason": "ok"}\n```'
        result = _parse_intent_response(raw, "m")
        assert result.verdict == "yes"

    def test_extracts_json_from_prose(self) -> None:
        raw = 'Some preamble {"verdict": "no", "reason": "Nope"} trailing text'
        result = _parse_intent_response(raw, "m")
        assert result.verdict == "no"

    def test_unparseable_is_inconclusive(self) -> None:
        result = _parse_intent_response("not json at all", "m")
        assert result.verdict == "inconclusive"
        assert "no verification took place" in result.reason

    def test_cut_off_reply_says_so(self) -> None:
        result = _parse_intent_response('{"verdict": "no", "reason": "The task asked for', "m")
        assert result.verdict == "inconclusive"
        assert "cut off" in result.reason

    def test_unknown_verdict_is_inconclusive(self) -> None:
        raw = '{"verdict": "maybe", "reason": "who knows"}'
        result = _parse_intent_response(raw, "m")
        assert result.verdict == "inconclusive"

    @pytest.mark.parametrize("raw", ["", '[{"verdict": "yes"}]', '"yes"', '{"reason": "no verdict"}'])
    def test_reply_without_a_verdict_is_inconclusive(self, raw: str) -> None:
        result = _parse_intent_response(raw, "m")
        assert result.verdict == "inconclusive"
        assert result.inconclusive_reason == "evidence-unreadable"


# ---------------------------------------------------------------------------
# Intent verification: _get_intent_diff
# ---------------------------------------------------------------------------


class TestGetIntentDiff:
    def test_returns_string_on_subprocess_failure(self, tmp_path: Path) -> None:
        # Not a git repo - subprocess will fail
        diff = _get_intent_diff(tmp_path, [])
        assert isinstance(diff, str)
        assert len(diff) > 0


# ---------------------------------------------------------------------------
# Intent verification: run_quality_gates integration
# ---------------------------------------------------------------------------


class TestIntentVerificationGate:
    def _make_task_with_summary(self, *, summary: str | None = "Added the feature.") -> Task:
        return Task(
            id="T-intent-1",
            title="Add login feature",
            description="Implement user login with email and password.",
            role="backend",
            scope=Scope.MEDIUM,
            complexity=Complexity.MEDIUM,
            result_summary=summary,
        )

    def test_disabled_by_default(self, tmp_path: Path) -> None:
        """Intent verification gate is off by default - no LLM calls made."""
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False)
        task = self._make_task_with_summary()
        with patch("bernstein.core.quality.quality_gates._run_intent_gate") as mock_gate:
            run_quality_gates(task, tmp_path, tmp_path, config)
            mock_gate.assert_not_called()

    def test_enabled_yes_verdict_passes(self, tmp_path: Path) -> None:
        """verdict=yes → gate passes, not blocked."""
        iv_cfg = IntentVerificationConfig(enabled=True)
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False, intent_verification=iv_cfg)
        task = self._make_task_with_summary()
        mock_verdict = IntentVerdict(verdict="yes", reason="Matches.", model="test-model")
        with patch("bernstein.core.quality.quality_gates._run_intent_gate", return_value=(mock_verdict, False)):
            result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        iv_result = next(r for r in result.gate_results if r.gate == "intent_verification")
        assert iv_result.passed
        assert not iv_result.blocked

    def test_enabled_no_verdict_blocks(self, tmp_path: Path) -> None:
        """verdict=no with block_on_no=True → gate blocks."""
        iv_cfg = IntentVerificationConfig(enabled=True, block_on_no=True)
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False, intent_verification=iv_cfg)
        task = self._make_task_with_summary()
        mock_verdict = IntentVerdict(verdict="no", reason="Wrong thing.", model="test-model")
        with patch("bernstein.core.quality.quality_gates._run_intent_gate", return_value=(mock_verdict, True)):
            result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert not result.passed
        iv_result = next(r for r in result.gate_results if r.gate == "intent_verification")
        assert iv_result.blocked

    def test_enabled_partial_verdict_passes_when_not_blocking(self, tmp_path: Path) -> None:
        """verdict=partially with block_on_partial=False → passes (warn only)."""
        iv_cfg = IntentVerificationConfig(enabled=True, block_on_partial=False)
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False, intent_verification=iv_cfg)
        task = self._make_task_with_summary()
        mock_verdict = IntentVerdict(verdict="partially", reason="Missing one part.", model="test-model")
        with patch("bernstein.core.quality.quality_gates._run_intent_gate", return_value=(mock_verdict, False)):
            result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert result.passed
        iv_result = next(r for r in result.gate_results if r.gate == "intent_verification")
        assert iv_result.passed
        assert not iv_result.blocked

    def test_enabled_partial_verdict_blocks_when_configured(self, tmp_path: Path) -> None:
        """verdict=partially with block_on_partial=True → blocks."""
        iv_cfg = IntentVerificationConfig(enabled=True, block_on_partial=True)
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False, intent_verification=iv_cfg)
        task = self._make_task_with_summary()
        mock_verdict = IntentVerdict(verdict="partially", reason="Missing one part.", model="test-model")
        with patch("bernstein.core.quality.quality_gates._run_intent_gate", return_value=(mock_verdict, True)):
            result = run_quality_gates(task, tmp_path, tmp_path, config)
        assert not result.passed

    def test_records_intent_metric(self, tmp_path: Path) -> None:
        """Intent verification result is written to the metrics file."""
        iv_cfg = IntentVerificationConfig(enabled=True)
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False, intent_verification=iv_cfg)
        task = self._make_task_with_summary()
        mock_verdict = IntentVerdict(verdict="yes", reason="Good.", model="test-model")
        with patch("bernstein.core.quality.quality_gates._run_intent_gate", return_value=(mock_verdict, False)):
            run_quality_gates(task, tmp_path, tmp_path, config)
        metrics_file = tmp_path / ".sdd" / "metrics" / "quality_gates.jsonl"
        assert metrics_file.exists()
        events = [json.loads(line) for line in metrics_file.read_text().splitlines() if line.strip()]
        intent_events = [e for e in events if e["gate"] == "intent_verification"]
        assert len(intent_events) == 1
        assert intent_events[0]["verdict"] == "yes"
        assert intent_events[0]["model"] == "test-model"

    def test_intent_gate_detail_contains_verdict_and_reason(self, tmp_path: Path) -> None:
        """Gate detail string includes verdict and reason for operator visibility."""
        iv_cfg = IntentVerificationConfig(enabled=True)
        config = QualityGatesConfig(enabled=True, lint=False, type_check=False, tests=False, intent_verification=iv_cfg)
        task = self._make_task_with_summary()
        mock_verdict = IntentVerdict(verdict="no", reason="Completely wrong.", model="m")
        with patch("bernstein.core.quality.quality_gates._run_intent_gate", return_value=(mock_verdict, True)):
            result = run_quality_gates(task, tmp_path, tmp_path, config)
        iv_result = next(r for r in result.gate_results if r.gate == "intent_verification")
        assert "no" in iv_result.detail
        assert "Completely wrong." in iv_result.detail


# ---------------------------------------------------------------------------
# IntentVerificationConfig defaults
# ---------------------------------------------------------------------------


class TestIntentVerificationConfig:
    def test_disabled_by_default(self) -> None:
        cfg = IntentVerificationConfig()
        assert not cfg.enabled

    def test_block_on_no_default_true(self) -> None:
        cfg = IntentVerificationConfig()
        assert cfg.block_on_no

    def test_block_on_partial_default_false(self) -> None:
        cfg = IntentVerificationConfig()
        assert not cfg.block_on_partial

    def test_default_model_is_cheap(self) -> None:
        cfg = IntentVerificationConfig()
        assert "flash" in cfg.model or "haiku" in cfg.model


# ---------------------------------------------------------------------------
# Intent verification: the check could not be made
# ---------------------------------------------------------------------------


class TestIntentVerificationOutage:
    """A verifier that did not answer gives ``inconclusive``, never a pass."""

    @staticmethod
    def _config(*, required: bool = True, **intent: bool) -> QualityGatesConfig:
        return QualityGatesConfig(
            enabled=True,
            lint=False,
            type_check=False,
            tests=False,
            cache_enabled=True,
            intent_verification=IntentVerificationConfig(enabled=True, **intent),
            pipeline=[GatePipelineStep(name="intent_verification", required=required, condition="always")],
        )

    @pytest.mark.parametrize(
        ("llm", "reason"),
        [
            ({"side_effect": RuntimeError("401 rejected key")}, "runner-died-before-output"),
            ({"side_effect": ValueError("OPENROUTER_API_KEY is not set")}, "runner-died-before-output"),
            ({"side_effect": TimeoutError()}, "runner-died-before-output"),
            ({"return_value": "not json"}, "evidence-unreadable"),
            ({"return_value": '[{"verdict": "yes"}]'}, "evidence-unreadable"),
            ({"return_value": '{"verdict": "maybe"}'}, "evidence-unreadable"),
        ],
        ids=["rejected-key", "missing-key", "timeout", "prose", "list", "unknown-verdict"],
    )
    def test_blocks_a_required_gate(self, tmp_path: Path, llm: dict[str, object], reason: str) -> None:
        with patch("bernstein.core.llm.call_llm", new=AsyncMock(**llm)):
            result = run_quality_gates(_make_task(), tmp_path, tmp_path, self._config())

        gate = next(r for r in result.gate_results if r.gate == "intent_verification")
        assert gate.status == "inconclusive"
        assert not gate.passed
        assert gate.blocked
        assert not result.passed
        report = json.loads((tmp_path / ".sdd" / "runtime" / "gates" / "T-001.json").read_text(encoding="utf-8"))
        assert [r["reason"] for r in report["results"]] == [reason]

    def test_does_not_block_an_optional_gate(self, tmp_path: Path) -> None:
        with patch("bernstein.core.llm.call_llm", new=AsyncMock(side_effect=RuntimeError("down"))):
            result = run_quality_gates(_make_task(), tmp_path, tmp_path, self._config(required=False))

        gate = result.gate_results[0]
        assert (gate.status, gate.passed, gate.blocked) == ("inconclusive", False, False)
        assert result.passed

    def test_does_not_block_a_gate_that_blocks_on_no_verdict(self, tmp_path: Path) -> None:
        with patch("bernstein.core.llm.call_llm", new=AsyncMock(side_effect=RuntimeError("down"))):
            result = run_quality_gates(_make_task(), tmp_path, tmp_path, self._config(block_on_no=False))

        assert result.gate_results[0].status == "inconclusive"
        assert result.passed

    def test_next_run_asks_the_verifier_again(self, tmp_path: Path) -> None:
        """Neither an outage nor a pass recorded for one by an older version is replayed."""
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        config = self._config()
        assert config.pipeline is not None
        step = config.pipeline[0]
        runner = GateRunner(config, tmp_path)
        old_payload = {
            "step": {
                "name": step.name,
                "required": step.required,
                "condition": step.condition,
                "command_override": step.command_override,
                "base_ref": runner._base_ref,
                "timeout_s": config.timeout_s,
            },
            "files": [{"path": "a.py", "sha256": hashlib.sha256(b"x = 1\n").hexdigest()}],
        }
        old_key = hashlib.sha256(json.dumps(old_payload, sort_keys=True).encode("utf-8")).hexdigest()
        cache = tmp_path / ".sdd" / "caching" / "gate_cache.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(
            json.dumps(
                {
                    old_key: {
                        "name": step.name,
                        "status": "pass",
                        "required": True,
                        "blocked": False,
                        "duration_ms": 1,
                        "details": "Intent verdict: yes - Verifier call failed: down - defaulting to yes",
                        "metadata": {},
                        "scope": None,
                    }
                }
            ),
            encoding="utf-8",
        )

        async def run() -> list[str]:
            return [(await runner.run_gate(step, _make_task(), tmp_path, ["a.py"])).status for _ in range(2)]

        replies = AsyncMock(side_effect=[RuntimeError("down"), '{"verdict": "yes", "reason": "ok"}'])
        with patch("bernstein.core.llm.call_llm", new=replies):
            assert asyncio.run(run()) == ["inconclusive", "pass"]
        assert replies.await_count == 2
