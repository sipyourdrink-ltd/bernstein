"""Which paths need a person's approval before agent work that changes them lands."""

from __future__ import annotations

import pytest

from bernstein.core.security.protected_paths import protected_paths


@pytest.mark.parametrize(
    "path",
    [
        # What was protected before.
        ".github/workflows/ci.yml",
        ".bernstein/rules.yaml",
        "bernstein.yaml",
        ".zshrc",
        # Prompts that Bernstein loads from the project.
        "templates/roles/backend/system_prompt.md",
        "templates/roles/_includes/completion_contract.md",
        "templates/skills/backend/SKILL.md",
        "templates/prompts/plan.md",
        "templates/mode_profiles/fast.yaml",
        # Settings and hooks of the AI CLIs.
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/hooks/check.sh",
        ".codex/config.toml",
        ".codex/hooks.json",
        ".codex/rules/default.rules",
        ".gemini/settings.json",
        ".qwen/settings.json",
        ".cursor/hooks.json",
        ".kiro/hooks/lint.json",
        ".opencode/plugins/check.ts",
        ".opencode/plugin/check.ts",
        ".opencode/tool/check.ts",
        ".opencode/tools/check.ts",
        "opencode.json",
        "kilo.jsonc",
        ".kilocode/plugin/check.ts",
        ".amp/settings.json",
        ".amp/plugins/check.ts",
        ".augment/settings.json",
        ".factory/settings.json",
        ".factory/mcp.json",
        ".pi/extensions/check.ts",
        ".cursor/cli.json",
        ".gemini/.env",
        ".qwen/.env",
        ".aider.conf.yml",
        # The same files, spelled differently.
        "./.claude/settings.json",
        ".Claude/Settings.JSON",
        "Templates/Roles/backend/system_prompt.md",
        # A symbolic link in place of a directory.
        ".claude",
        ".claude/hooks",
        "templates",
        "templates/roles",
    ],
)
def test_needs_a_person(path: str) -> None:
    assert protected_paths([path]) == [path]


@pytest.mark.parametrize(
    "path",
    [
        "src/app.py",
        "CLAUDE.md",
        "docs/.claude/settings.json",
        "templates/index.html",
        "templates/roles.html",
        "templates/emails/welcome.html",
        "app/templates/roles/list.html",
        ".claude/skills/review/SKILL.md",
        ".claude/settings.json.example",
        ".cursor/rules/overview.mdc",
        ".codex-notes/config.toml",
        ".githubber",
        "",
    ],
)
def test_is_ordinary_work(path: str) -> None:
    assert protected_paths([path]) == []


def test_order_is_kept() -> None:
    assert protected_paths([".mcp.json", "src/app.py", ".claude/settings.json"]) == [
        ".mcp.json",
        ".claude/settings.json",
    ]
