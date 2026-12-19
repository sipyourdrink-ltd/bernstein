"""ROAD-170: Agent-written test mutation verification.

Tests for the quality gate that verifies agent-produced tests actually catch
bugs by running targeted mutation testing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# ---------------------------------------------------------------------------
# Diff parsing helpers
# ---------------------------------------------------------------------------


class TestExtractAgentTestFiles:
    """Test _extract_agent_test_files() diff parsing."""

    def test_detects_tests_unit_file(self) -> None:
        from bernstein.core.quality_gates import _extract_agent_test_files

        diff = (
            "diff --git a/tests/unit/test_foo.py b/tests/unit/test_foo.py\n"
            "--- a/tests/unit/test_foo.py\n"
            "+++ b/tests/unit/test_foo.py\n"
            "@@ -0,0 +1,5 @@\n"
            "+import foo\n"
        )
        files = _extract_agent_test_files(diff)
        assert "tests/unit/test_foo.py" in files

    def test_detects_nested_tests_directory(self) -> None:
        from bernstein.core.quality_gates import _extract_agent_test_files

        diff = (
            "diff --git a/bernstein/tests/test_bar.py b/bernstein/tests/test_bar.py\n"
            "--- /dev/null\n"
            "+++ b/bernstein/tests/test_bar.py\n"
            "@@ -0,0 +1,3 @@\n"
            "+def test_bar(): pass\n"
        )
        files = _extract_agent_test_files(diff)
        assert "bernstein/tests/test_bar.py" in files

    def test_ignores_non_test_files(self) -> None:
        from bernstein.core.quality_gates import _extract_agent_test_files

        diff = (
            "diff --git a/src/bernstein/core/foo.py b/src/bernstein/core/foo.py\n"
            "--- a/src/bernstein/core/foo.py\n"
            "+++ b/src/bernstein/core/foo.py\n"
            "@@ -0,0 +1,3 @@\n"
            "+def foo(): pass\n"
        )
        files = _extract_agent_test_files(diff)
        assert files == []

    def test_empty_diff_returns_empty(self) -> None:
        from bernstein.core.quality_gates import _extract_agent_test_files

        assert _extract_agent_test_files("") == []

    def test_multiple_test_files(self) -> None:
        from bernstein.core.quality_gates import _extract_agent_test_files

        diff = (
            "+++ b/tests/unit/test_alpha.py\n"
            "@@ -0,0 +1 @@\n"
            "+pass\n"
            "+++ b/tests/unit/test_beta.py\n"
            "@@ -0,0 +1 @@\n"
            "+pass\n"
        )
        files = _extract_agent_test_files(diff)
        assert "tests/unit/test_alpha.py" in files
        assert "tests/unit/test_beta.py" in files


# ---------------------------------------------------------------------------
# Source file inference
# ---------------------------------------------------------------------------


class TestInferSourceFiles:
    """Test _infer_source_files() path-to-source mapping."""

    def test_finds_existing_source_file(self, tmp_path: Path) -> None:
        from bernstein.core.quality_gates import _infer_source_files

        # Create a fake source file structure
        src = tmp_path / "src" / "bernstein" / "core"
        src.mkdir(parents=True)
        (src / "guardrails.py").write_text("# source")

        test_files = ["tests/unit/test_guardrails.py"]
        result = _infer_source_files(test_files, tmp_path)
        assert any("guardrails.py" in r for r in result)

    def test_returns_empty_when_no_match(self, tmp_path: Path) -> None:
        from bernstein.core.quality_gates import _infer_source_files

        test_files = ["tests/unit/test_nonexistent_module.py"]
        result = _infer_source_files(test_files, tmp_path)
        assert result == []

    def test_deduplicates_results(self, tmp_path: Path) -> None:
        from bernstein.core.quality_gates import _infer_source_files

        src = tmp_path / "src" / "bernstein" / "core"
        src.mkdir(parents=True)
        (src / "lifecycle.py").write_text("# source")

        # Two test files both mapping to lifecycle.py
        test_files = ["tests/unit/test_lifecycle.py", "tests/integration/test_lifecycle.py"]
        result = _infer_source_files(test_files, tmp_path)
        lifecycle_matches = [r for r in result if "lifecycle.py" in r]
        assert len(lifecycle_matches) == 1  # deduplicated

    def test_test_file_without_matching_name_pattern(self, tmp_path: Path) -> None:
        from bernstein.core.quality_gates import _infer_source_files

        # "test_" prefix is required - "integration_test.py" won't match
        test_files = ["tests/integration_suite.py"]
        result = _infer_source_files(test_files, tmp_path)
        assert result == []


# ---------------------------------------------------------------------------
# Mutation command builder
# ---------------------------------------------------------------------------


class TestBuildAgentMutationCommand:
    """Test _build_agent_mutation_command() command construction."""

    def test_includes_source_and_test_paths(self) -> None:
        from bernstein.core.quality_gates import _build_agent_mutation_command

        cmd = _build_agent_mutation_command(
            source_files=["src/bernstein/core/foo.py"],
            test_files=["tests/unit/test_foo.py"],
        )
        assert "src/bernstein/core/foo.py" in cmd
        assert "tests/unit/test_foo.py" in cmd
        assert "mutmut" in cmd

    def test_multiple_files_space_separated(self) -> None:
        from bernstein.core.quality_gates import _build_agent_mutation_command

        cmd = _build_agent_mutation_command(
            source_files=["src/a.py", "src/b.py"],
            test_files=["tests/test_a.py", "tests/test_b.py"],
        )
        assert "src/a.py src/b.py" in cmd
        assert "tests/test_a.py tests/test_b.py" in cmd


# ---------------------------------------------------------------------------
# Gate integration - no-op paths with local Git evidence
# ---------------------------------------------------------------------------


class TestRunAgentTestMutationGateSync:
    """Test run_agent_test_mutation_gate_sync() high-level integration."""

    def _make_config(self, threshold: float = 0.70, timeout: int = 5) -> object:
        from bernstein.core.quality_gates import QualityGatesConfig

        return QualityGatesConfig(
            agent_test_mutation=True,
            agent_test_mutation_threshold=threshold,
            agent_test_mutation_timeout_s=timeout,
        )

    def _make_task(self, owned_files: list[str] | None = None) -> object:
        from bernstein.core.models import Task

        return Task(id="t1", title="test", description="d", role="qa", owned_files=owned_files or [])

    def _empty_base(self, root: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--allow-empty",
                "-qm",
                "base",
            ],
            cwd=root,
            check=True,
        )

    def test_returns_pass_when_no_test_files_in_diff(self, tmp_path: Path) -> None:
        from bernstein.core.quality_gates import run_agent_test_mutation_gate_sync

        config = self._make_config()
        task = self._make_task()
        self._empty_base(tmp_path)
        (tmp_path / "foo.py").write_text("def foo(): pass\n")
        subprocess.run(["git", "add", "foo.py"], cwd=tmp_path, check=True)
        passed, detail, score, evidence_status = run_agent_test_mutation_gate_sync(config, task, tmp_path)

        assert passed is True
        assert score is None
        assert evidence_status is None
        assert "No agent-written test files" in detail

    def test_returns_pass_when_no_source_inferred(self, tmp_path: Path) -> None:
        from bernstein.core.quality_gates import run_agent_test_mutation_gate_sync

        config = self._make_config()
        task = self._make_task()
        self._empty_base(tmp_path)
        test = tmp_path / "tests" / "unit" / "test_very_obscure_module.py"
        test.parent.mkdir(parents=True)
        test.write_text("pass\n")
        subprocess.run(["git", "add", "tests"], cwd=tmp_path, check=True)
        passed, detail, score, evidence_status = run_agent_test_mutation_gate_sync(config, task, tmp_path)

        assert passed is True
        assert score is None
        assert evidence_status is None
        assert "Could not infer source files" in detail

    def test_config_fields_exist(self) -> None:
        from bernstein.core.quality_gates import QualityGatesConfig

        config = QualityGatesConfig()
        assert hasattr(config, "agent_test_mutation")
        assert hasattr(config, "agent_test_mutation_threshold")
        assert hasattr(config, "agent_test_mutation_timeout_s")
        assert config.agent_test_mutation is False
        assert 0.0 < config.agent_test_mutation_threshold <= 1.0
        assert config.agent_test_mutation_timeout_s > 0

    def test_gate_defaults_disabled(self) -> None:
        from bernstein.core.quality_gates import QualityGatesConfig

        config = QualityGatesConfig()
        assert config.agent_test_mutation is False, "Gate must be opt-in"


# ---------------------------------------------------------------------------
# Pipeline wiring
# ---------------------------------------------------------------------------


class TestAgentMutationPipelineStep:
    """Verify the agent_test_mutation step is wired into the gate pipeline."""

    def test_step_added_when_enabled(self) -> None:
        from bernstein.core.gate_runner import build_default_pipeline
        from bernstein.core.quality_gates import QualityGatesConfig

        config = QualityGatesConfig(agent_test_mutation=True, lint=False)
        pipeline = build_default_pipeline(config)
        names = [s.name for s in pipeline]
        assert "agent_test_mutation" in names

    def test_step_absent_when_disabled(self) -> None:
        from bernstein.core.gate_runner import build_default_pipeline
        from bernstein.core.quality_gates import QualityGatesConfig

        config = QualityGatesConfig(agent_test_mutation=False, lint=False)
        pipeline = build_default_pipeline(config)
        names = [s.name for s in pipeline]
        assert "agent_test_mutation" not in names

    def test_step_condition_is_tests_changed(self) -> None:
        from bernstein.core.gate_runner import build_default_pipeline
        from bernstein.core.quality_gates import QualityGatesConfig

        config = QualityGatesConfig(agent_test_mutation=True, lint=False)
        pipeline = build_default_pipeline(config)
        step = next(s for s in pipeline if s.name == "agent_test_mutation")
        assert step.condition == "tests_changed"

    def test_step_is_required(self) -> None:
        from bernstein.core.gate_runner import build_default_pipeline
        from bernstein.core.quality_gates import QualityGatesConfig

        config = QualityGatesConfig(agent_test_mutation=True, lint=False)
        pipeline = build_default_pipeline(config)
        step = next(s for s in pipeline if s.name == "agent_test_mutation")
        assert step.required is True

    def test_all_default_gate_specs_are_in_valid_gate_names(self) -> None:
        """Every gate name in _DEFAULT_GATE_SPECS must be in VALID_GATE_NAMES (#4488)."""
        from bernstein.core.quality.gate_pipeline import _DEFAULT_GATE_SPECS, VALID_GATE_NAMES

        default_names = {name for _, name, _, _ in _DEFAULT_GATE_SPECS}
        missing = default_names - VALID_GATE_NAMES
        assert not missing, f"Gate names in _DEFAULT_GATE_SPECS missing from VALID_GATE_NAMES: {missing}"

    def test_seed_parser_accepts_agent_test_mutation_step(self, tmp_path: Path) -> None:
        """A seed whose quality_gates.pipeline names agent_test_mutation parses correctly (#4488)."""
        from bernstein.core.config.seed_parser import parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            "version: '1.0'\n"
            "goal: Test mutation gate parsing\n"
            "quality_gates:\n"
            "  pipeline:\n"
            "    - name: agent_test_mutation\n"
            "      required: true\n"
            "      condition: tests_changed\n",
            encoding="utf-8",
        )
        parsed = parse_seed(seed_file)
        assert parsed.quality_gates is not None
        assert parsed.quality_gates.pipeline is not None
        step = parsed.quality_gates.pipeline[0]
        assert step.name == "agent_test_mutation"
        assert step.required is True
        assert step.condition == "tests_changed"

    def test_seed_parser_rejects_unsupported_gate_name(self, tmp_path: Path) -> None:
        """A seed naming a non-existent gate raises SeedError naming the invalid gate."""
        import pytest

        from bernstein.core.config.seed_parser import SeedError, parse_seed

        seed_file = tmp_path / "bernstein.yaml"
        seed_file.write_text(
            "version: '1.0'\n"
            "goal: Test unknown gate\n"
            "quality_gates:\n"
            "  pipeline:\n"
            "    - name: nonexistent_bogus_gate\n",
            encoding="utf-8",
        )
        with pytest.raises(SeedError) as exc_info:
            parse_seed(seed_file)
        assert "nonexistent_bogus_gate" in str(exc_info.value)
