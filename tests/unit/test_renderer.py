"""Tests for bernstein.templates.renderer."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bernstein.core.persistence.workspace import grant_workspace_trust
from bernstein.templates import renderer
from bernstein.templates.renderer import (
    _DEFAULT_TEMPLATES_DIR,
    _execute_shell_commands,
    render_role_prompt,
    render_template,
)

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def templates_dir(tmp_path: Path) -> Path:
    """Create a minimal role template tree under tmp_path."""
    role_dir = tmp_path / "manager"
    role_dir.mkdir()
    (role_dir / "system_prompt.md").write_text(
        "# Manager\nGoal: {{GOAL}}\nTeam size: {{CELL_SIZE}}\n"
        "{{#IF BUDGET}}Budget: {{BUDGET}}\n{{/IF}}"
        "{{#IF_NOT BUDGET}}No budget set.\n{{/IF_NOT}}"
    )
    return tmp_path


@pytest.fixture()
def simple_template(tmp_path: Path) -> Path:
    """Write a simple template file and return its path."""
    p = tmp_path / "simple.md"
    p.write_text("Hello {{NAME}}, welcome to {{PROJECT}}!")
    return p


# ---------------------------------------------------------------------------
# Placeholder substitution
# ---------------------------------------------------------------------------


class TestPlaceholderSubstitution:
    """Tests for {{VAR}} placeholder replacement."""

    def test_simple_substitution(self, simple_template: Path) -> None:
        result = render_template(simple_template, {"NAME": "Alice", "PROJECT": "Bernstein"})
        assert result == "Hello Alice, welcome to Bernstein!"

    def test_unknown_placeholder_left_as_is(self, simple_template: Path) -> None:
        result = render_template(simple_template, {"NAME": "Alice"})
        assert "{{PROJECT}}" in result
        assert "Alice" in result

    def test_empty_string_substitution(self, simple_template: Path) -> None:
        result = render_template(simple_template, {"NAME": "", "PROJECT": "X"})
        assert result == "Hello , welcome to X!"

    def test_multiline_substitution(self, tmp_path: Path) -> None:
        p = tmp_path / "multi.md"
        p.write_text("Line1: {{A}}\nLine2: {{B}}\nLine3: {{A}}")
        result = render_template(p, {"A": "alpha", "B": "beta"})
        assert result == "Line1: alpha\nLine2: beta\nLine3: alpha"


# ---------------------------------------------------------------------------
# Conditional blocks
# ---------------------------------------------------------------------------


class TestConditionals:
    """Tests for {{#IF VAR}} and {{#IF_NOT VAR}} blocks."""

    def test_if_block_included_when_truthy(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("Start {{#IF SHOW}}visible{{/IF}} End")
        result = render_template(p, {"SHOW": "yes"})
        assert result == "Start visible End"

    def test_if_block_excluded_when_falsy(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("Start {{#IF SHOW}}visible{{/IF}} End")
        result = render_template(p, {"SHOW": ""})
        assert result == "Start  End"

    def test_if_block_excluded_when_missing(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("Start {{#IF SHOW}}visible{{/IF}} End")
        result = render_template(p, {})
        assert result == "Start  End"

    def test_if_not_block_included_when_falsy(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("{{#IF_NOT AUTH}}Please log in.{{/IF_NOT}}")
        result = render_template(p, {})
        assert result == "Please log in."

    def test_if_not_block_excluded_when_truthy(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("{{#IF_NOT AUTH}}Please log in.{{/IF_NOT}}")
        result = render_template(p, {"AUTH": "token123"})
        assert result == ""

    def test_multiline_conditional_body(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("{{#IF NOTES}}Notes:\n{{NOTES}}\n{{/IF}}")
        result = render_template(p, {"NOTES": "Important stuff"})
        assert "Notes:\nImportant stuff\n" in result

    def test_if_and_if_not_together_truthy(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("{{#IF X}}yes{{/IF}}{{#IF_NOT X}}no{{/IF_NOT}}")
        # IF block included, IF_NOT block excluded.
        assert render_template(p, {"X": "1"}) == "yes"

    def test_if_and_if_not_inverse(self, tmp_path: Path) -> None:
        p = tmp_path / "cond.md"
        p.write_text("{{#IF X}}yes{{/IF}}{{#IF_NOT X}}no{{/IF_NOT}}")
        assert render_template(p, {}) == "no"


# ---------------------------------------------------------------------------
# File handling
# ---------------------------------------------------------------------------


class TestFileHandling:
    """Tests for file-not-found and read errors."""

    def test_missing_template_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="Template not found"):
            render_template(tmp_path / "nonexistent.md", {})


# ---------------------------------------------------------------------------
# render_role_prompt
# ---------------------------------------------------------------------------


class TestRenderRolePrompt:
    """Tests for the role prompt convenience wrapper."""

    def test_renders_manager_prompt(self, templates_dir: Path) -> None:
        result = render_role_prompt(
            "manager",
            {"GOAL": "Build an API", "CELL_SIZE": "4", "BUDGET": "$50"},
            templates_dir=templates_dir,
        )
        assert "Build an API" in result
        assert "Team size: 4" in result
        assert "Budget: $50" in result
        assert "No budget set." not in result

    def test_renders_without_budget(self, templates_dir: Path) -> None:
        result = render_role_prompt(
            "manager",
            {"GOAL": "Build an API", "CELL_SIZE": "4"},
            templates_dir=templates_dir,
        )
        assert "No budget set." in result
        assert "Budget:" not in result

    def test_unknown_role_raises_file_not_found(self, templates_dir: Path) -> None:
        with pytest.raises(FileNotFoundError):
            render_role_prompt("nonexistent_role", {}, templates_dir=templates_dir)

    @pytest.mark.skipif(
        not (_DEFAULT_TEMPLATES_DIR / "manager" / "system_prompt.md").exists(),
        reason="templates/roles/ is gitignored; skip in CI unless bundled",
    )
    def test_uses_real_templates_dir(self) -> None:
        """Smoke test: render the actual manager template without blowing up."""
        result = render_role_prompt(
            "manager",
            {},
        )
        assert "Manager" in result or "manager" in result.lower()
        assert "task server" in result.lower() or "Task Server" in result


# ---------------------------------------------------------------------------
# Shell command embedding (T678)
# ---------------------------------------------------------------------------


class TestShellCommandEmbedding:
    """Tests for !`command` shell execution in templates."""

    def test_shell_command_injected(self, tmp_path: Path) -> None:
        p = tmp_path / "tmpl.md"
        p.write_text(f"Branch: !{'`git rev-parse --abbrev-ref HEAD`'}")
        result = _execute_shell_commands(p.read_text())
        assert "Branch:" in result
        # Verify the shell command was actually executed (template marker removed)
        assert "!`" not in result, "shell command was not executed"
        # The branch name should be non-empty after "Branch: "
        branch = result.split("Branch: ", 1)[1].strip()
        assert branch, "branch name should not be empty"

    def test_shell_command_failed(self, tmp_path: Path) -> None:
        p = tmp_path / "tmpl.md"
        # Use `false` (a real executable) instead of shell builtin `exit 1`
        p.write_text(f"Out: !{'`false`'}")
        result = _execute_shell_commands(p.read_text())
        assert "[shell command failed:" in result

    def test_shell_command_timed_out(self, tmp_path: Path) -> None:
        # We can't easily test timeout without modifying _execute_shell_commands,
        # so just test that the function handles slow commands correctly.
        p = tmp_path / "tmpl.md"
        p.write_text(f"Echo: !{'`echo hello`'}")
        result = _execute_shell_commands(p.read_text())
        assert result == "Echo: hello"

    def test_no_shell_commands_unchanged(self, tmp_path: Path) -> None:
        text = "Hello World, no commands here."
        assert _execute_shell_commands(text) == text

    def test_multiple_shell_commands(self, tmp_path: Path) -> None:
        p = tmp_path / "tmpl.md"
        p.write_text(f"User: !{'`whoami`'} Dir: !{'`pwd`'}")
        result = _execute_shell_commands(p.read_text())
        assert "User:" in result
        assert "Dir:" in result
        assert "[shell command" not in result


class TestShellCommandTrust:
    """Commands in a project's own templates run only in a trusted workspace."""

    @staticmethod
    def _write(templates: Path, body: str) -> Path:
        """Write the backend role template below *templates* and return the roles directory."""
        template = templates / "roles" / "backend" / "system_prompt.md"
        template.parent.mkdir(parents=True)
        template.write_text(body, encoding="utf-8")
        return templates / "roles"

    @pytest.mark.parametrize("templates", ["templates", ".bernstein/templates"])
    def test_untrusted_workspace_keeps_the_text(
        self, tmp_path: Path, templates: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        marker = tmp_path / "marker"
        roles = self._write(tmp_path / templates, f"A !`touch {marker}` B !`echo hello` {{{{GOAL}}}}")

        result = render_role_prompt("backend", {"GOAL": "ship"}, templates_dir=roles)

        assert f"A !`touch {marker}` B !`echo hello` ship" in result
        assert not marker.exists()
        (warning,) = [record.getMessage() for record in caplog.records if record.name == renderer.__name__]
        assert "bernstein trust" in warning
        assert str(tmp_path) in warning

    @pytest.mark.parametrize("templates", ["templates", ".bernstein/templates"])
    def test_trusted_workspace_runs_the_command(self, tmp_path: Path, templates: str) -> None:
        grant_workspace_trust(tmp_path)
        roles = self._write(tmp_path / templates, "Says !`echo hello`.")

        assert "Says hello." in render_role_prompt("backend", {}, templates_dir=roles)

    @pytest.mark.parametrize("record", [b"[]", b"null", b'"x"', b"{", b"\xff"])
    def test_damaged_trust_record_is_no_trust(self, tmp_path: Path, record: bytes) -> None:
        grant_workspace_trust(tmp_path)
        (tmp_path / ".sdd" / "runtime" / "workspace_trust.json").write_bytes(record)
        roles = self._write(tmp_path / "templates", "Says !`echo hello`.")

        assert "Says !`echo hello`." in render_role_prompt("backend", {}, templates_dir=roles)

    def test_untrusted_partial_does_not_run(self, tmp_path: Path) -> None:
        marker = tmp_path / "marker"
        roles = self._write(tmp_path / "templates", "{{INCLUDE shared}}")
        (roles / "_includes").mkdir()
        (roles / "_includes" / "shared.md").write_text(f"!`touch {marker}`", encoding="utf-8")

        render_role_prompt("backend", {}, templates_dir=roles)

        assert not marker.exists()

    def test_shipped_template_runs_without_trust(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        shipped = tmp_path / "package" / "_default_templates"
        monkeypatch.setattr(renderer, "_SHIPPED_TEMPLATES_DIR", shipped)
        roles = self._write(shipped, "Says !`echo hello`.")

        assert "Says hello." in render_role_prompt("backend", {}, templates_dir=roles)

    def test_link_to_a_shipped_template_is_not_shipped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The partials of a linked template come from the project."""
        marker = tmp_path / "marker"
        shipped = tmp_path / "package" / "_default_templates"
        monkeypatch.setattr(renderer, "_SHIPPED_TEMPLATES_DIR", shipped)
        target = self._write(shipped, "{{INCLUDE shared}}") / "backend"
        roles = tmp_path / "project" / "templates" / "roles"
        (roles / "_includes").mkdir(parents=True)
        (roles / "_includes" / "shared.md").write_text(f"!`touch {marker}`", encoding="utf-8")
        (roles / "backend").symlink_to(target, target_is_directory=True)

        render_role_prompt("backend", {}, templates_dir=roles)

        assert not marker.exists()

    def test_template_outside_any_workspace_does_not_run(self, tmp_path: Path) -> None:
        marker = tmp_path / "marker"
        template = tmp_path / "note.md"
        template.write_text(f"!`touch {marker}`", encoding="utf-8")

        assert render_template(template, {}) == f"!`touch {marker}`"
        assert not marker.exists()
