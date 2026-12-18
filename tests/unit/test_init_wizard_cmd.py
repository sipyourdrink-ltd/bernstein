"""Tests for CLI-012: ``bernstein init`` interactive wizard."""

from __future__ import annotations

import tempfile
from pathlib import Path

from bernstein.cli.init_wizard_cmd import (
    detect_project_type,
    generate_yaml,
    init_wizard_cmd,
)
from click.testing import CliRunner

from bernstein.cli.main import cli


class TestInitWizardCmd:
    """Tests for the init-wizard command."""

    def test_init_wizard_command_exists(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["init-wizard", "--help"])
        assert result.exit_code == 0
        assert "wizard" in result.output.lower() or "setup" in result.output.lower()

    def test_init_wizard_non_interactive(self) -> None:
        """Non-interactive mode should not prompt."""
        with tempfile.TemporaryDirectory() as td:
            runner = CliRunner()
            result = runner.invoke(init_wizard_cmd, ["--dir", td, "--non-interactive"])
            assert result.exit_code == 0
            assert "Done" in result.output or "done" in result.output.lower()
            # Check files were created
            assert (Path(td) / ".sdd").exists()
            assert (Path(td) / "bernstein.yaml").exists()
            assert "cli: auto" in (Path(td) / "bernstein.yaml").read_text()

    def test_init_wizard_creates_sdd_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runner = CliRunner()
            result = runner.invoke(init_wizard_cmd, ["--dir", td, "--non-interactive"])
            assert result.exit_code == 0
            assert (Path(td) / ".sdd" / "backlog").exists()
            assert (Path(td) / ".sdd" / "runtime").exists()

    def test_init_wizard_preserves_an_explicit_alternative(self, tmp_path, monkeypatch) -> None:
        from bernstein.cli import first_run_readiness

        monkeypatch.setattr(first_run_readiness, "worker_handoff", lambda worker, **kwargs: "")
        result = CliRunner().invoke(
            init_wizard_cmd,
            ["--dir", str(tmp_path)],
            input="Test another worker\n\n\ncodex\n\n",
        )
        assert result.exit_code == 0, result.output
        config = (tmp_path / "bernstein.yaml").read_text()
        assert "cli: codex" in config
        assert "default_adapter: codex" in config

    def test_init_wizard_yaml_content(self, caplog) -> None:
        import logging

        import yaml as pyyaml

        from bernstein.core.config.config_schema import BernsteinConfig
        from bernstein.core.config.seed_parser import parse_seed

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = CliRunner()
            with caplog.at_level(logging.WARNING):
                result = runner.invoke(init_wizard_cmd, ["--dir", td, "--non-interactive"])
            assert result.exit_code == 0
            content = (root / "bernstein.yaml").read_text()
            assert "goal:" in content
            assert "orchestration:" in content
            assert "orchestrator:" not in content
            assert ".sdd/runtime/" in (root / ".gitignore").read_text()
            assert (root / "templates" / "roles" / "backend").is_dir()

            seed = parse_seed(root / "bernstein.yaml")
            assert seed.internal_llm_provider == "none"
            assert not [r for r in caplog.records if "unknown top-level key" in r.getMessage()]
            assert not [r for r in caplog.records if "openrouter_free" in r.getMessage()]

            validated = BernsteinConfig(**pyyaml.safe_load(content))
            assert validated.internal_llm_provider == "none"

    def testdetect_project_type_python(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pyproject.toml").write_text("[project]\nname = 'test'\n")
            assert detect_project_type(Path(td)) == "python"

    def testdetect_project_type_node(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "package.json").write_text("{}\n")
            assert detect_project_type(Path(td)) == "node"

    def testdetect_project_type_generic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            assert detect_project_type(Path(td)) == "generic"

    def testgenerate_yaml_basic(self) -> None:
        yaml = generate_yaml(
            goal="Test goal",
            project_type="python",
            max_agents=3,
            budget=5.0,
            adapter="auto",
            approval="auto",
        )
        assert "Test goal" in yaml
        assert "max_agents: 3" in yaml
        assert "budget: 5.00" in yaml
        assert "orchestration:" in yaml
        assert "orchestrator:" not in yaml

    def test_generate_yaml_review_approval_sets_pr_non_automerge(self) -> None:
        yaml = generate_yaml(
            goal="Test review goal",
            project_type="python",
            max_agents=2,
            budget=10.0,
            adapter="auto",
            approval="review",
        )
        assert "merge_strategy: pr" in yaml
        assert "auto_merge: false" in yaml
        assert "approvals:" not in yaml

    def test_init_wizard_review_persists_post_completion_run_config(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = CliRunner()
            # Interactive prompts: goal, max_agents, budget, adapter, approval
            result = runner.invoke(
                init_wizard_cmd,
                ["--dir", td],
                input="Ship review gate\n2\n5\n\nreview\n",
            )
            assert result.exit_code == 0, result.output
            assert "claude, codex, gemini, auto" in result.output
            assert "We recommend Claude Code." in result.output
            assert "cli: auto" in (root / "bernstein.yaml").read_text()
            run_cfg = json.loads((root / ".sdd" / "runtime" / "run_config.json").read_text(encoding="utf-8"))
            assert run_cfg["approval"] == "review"
            assert run_cfg["merge_strategy"] == "pr"
            assert run_cfg["auto_merge"] is False

    def testgenerate_yaml_with_adapter(self) -> None:
        yaml = generate_yaml(
            goal="Test",
            project_type="python",
            max_agents=3,
            budget=5.0,
            adapter="claude",
            approval="auto",
        )
        assert "default_adapter: claude" in yaml

    def test_init_wizard_existing_yaml_non_interactive(self) -> None:
        """An unattended setup preserves existing configuration."""
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "bernstein.yaml").write_text("old: content\n")
            runner = CliRunner()
            result = runner.invoke(init_wizard_cmd, ["--dir", td, "--non-interactive"])
            assert result.exit_code == 0
            content = (Path(td) / "bernstein.yaml").read_text()
            assert content == "old: content\n"
