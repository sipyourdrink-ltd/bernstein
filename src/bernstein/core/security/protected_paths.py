"""Files that agent work may change only with a person's approval.

They decide how later work is checked (the project rules, the run
configuration, the CI workflows), steer the agents that start later (their
prompts, the settings and hooks of the AI CLIs) or belong to the run itself.
A change to one of them is held in every approval mode.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bernstein.core.config.run_overlay import RUN_CONFIG_PATHS

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["protected_paths"]

#: The parts of a project's ``templates/`` that Bernstein puts into prompts.
#: The rest of that directory often holds the project's own web templates.
_PROMPT_DIRS: frozenset[str] = frozenset(
    {"templates/roles", "templates/skills", "templates/prompts", "templates/mode_profiles"}
)

#: Project files from which these AI CLIs take settings, hooks and plugins, and
#: so commands to run. Not listed: instructions such as ``CLAUDE.md``, the
#: skills, commands and agents of Claude Code, ``.cursor/mcp.json`` (the Cursor
#: adapter writes it in worktrees), and the files of other CLIs.
_CLI_SETTINGS: frozenset[str] = frozenset(
    {
        # Claude Code
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/hooks",
        # Codex
        ".codex/config.toml",
        ".codex/hooks.json",
        ".codex/rules",
        # Gemini CLI
        ".gemini/settings.json",
        ".gemini/.env",
        ".gemini/hooks",
        # Qwen Code
        ".qwen/settings.json",
        ".qwen/.env",
        ".qwen/hooks",
        # Cursor
        ".cursor/cli.json",
        ".cursor/hooks.json",
        ".cursor/hooks",
        # OpenCode
        "opencode.json",
        "opencode.jsonc",
        ".opencode/opencode.json",
        ".opencode/opencode.jsonc",
        ".opencode/plugin",
        ".opencode/plugins",
        ".opencode/tool",
        ".opencode/tools",
        # Kilo
        "kilo.json",
        "kilo.jsonc",
        ".kilo",
        ".kilocode",
        # Kiro
        ".kiro/agents",
        ".kiro/hooks",
        ".kiro/settings",
        # Amp
        ".amp/settings.json",
        ".amp/settings.jsonc",
        ".amp/plugins",
        # Auggie
        ".augment/settings.json",
        ".augment/settings.local.json",
        # Droid
        ".factory/settings.json",
        ".factory/settings.local.json",
        ".factory/hooks.json",
        ".factory/hooks",
        ".factory/mcp.json",
        # Pi
        ".pi/settings.json",
        ".pi/extensions",
        # Aider
        ".aider.conf.yml",
    }
)

#: Protected files and directories, relative to the repository root and in
#: lower case. A directory stands for everything in it.
_PROTECTED: frozenset[str] = (
    RUN_CONFIG_PATHS
    | _PROMPT_DIRS
    | _CLI_SETTINGS
    | {".sdd", ".git", ".github", ".bernstein", ".bashrc", ".bash_profile", ".zshrc", ".profile"}
)


def protected_paths(paths: Iterable[str]) -> list[str]:
    """Return the protected ones among *paths*, in the order given.

    Case is ignored: on the default macOS and Windows file systems
    ``.GitHub/x`` and ``.github/x`` are the same file. The name of a protected
    directory, or of one above a protected path, counts as well, because a
    commit can put a symbolic link there.

    Args:
        paths: Paths relative to the repository root.

    Returns:
        The paths that need a person's approval.
    """
    return [path for path in paths if _is_protected(path)]


def _is_protected(path: str) -> bool:
    name = path.removeprefix("./").lstrip("/").casefold()
    return any(name == entry or name.startswith(f"{entry}/") or entry.startswith(f"{name}/") for entry in _PROTECTED)
