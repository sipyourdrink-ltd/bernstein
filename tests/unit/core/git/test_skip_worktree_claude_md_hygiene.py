"""Unit tests for skip-worktree CLAUDE.md hygiene on startup/crash (#4394).

When an agent run is killed mid-flight, the skip-worktree bit and task-specific
CLAUDE.md survive reset --hard and clean -fd. Pre-startup hygiene recognises the
file by the hash in it, clears the bit and restores HEAD. Other files with the bit
are the user's: see tests/unit/test_hygiene_keeps_human_work.py.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.worktree_claude_md import restore_claude_md, write_claude_md


def _init_git_repo(path: Path) -> None:
    """Initialize a git repository with initial commit containing CLAUDE.md."""
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)

    claude_md = path / "CLAUDE.md"
    claude_md.write_text("# Project Documentation\nReal developer guidelines.", encoding="utf-8")

    subprocess.run(["git", "add", "CLAUDE.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=path, check=True, capture_output=True)


def test_hygiene_clears_skip_worktree_claude_md(tmp_path: Path) -> None:
    """Hygiene clears skip-worktree bit and restores CLAUDE.md to HEAD."""
    _init_git_repo(tmp_path)

    claude_md = tmp_path / "CLAUDE.md"
    # Simulate a crashed agent run that overwrote CLAUDE.md and set skip-worktree
    write_claude_md(tmp_path, [], session_id="sess-abc123", role="backend", workdir=tmp_path)
    subprocess.run(
        ["git", "update-index", "--skip-worktree", "CLAUDE.md"], cwd=tmp_path, check=True, capture_output=True
    )

    # Verify skip-worktree is active ('S CLAUDE.md')
    res = subprocess.run(
        ["git", "ls-files", "-v", "CLAUDE.md"], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert res.stdout.strip().startswith("S")

    # Run git hygiene (as done on orchestrator startup)
    run_hygiene(tmp_path, full=True)

    # Verify bit is cleared and file is restored to HEAD
    res_after = subprocess.run(
        ["git", "ls-files", "-v", "CLAUDE.md"], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert res_after.stdout.strip().startswith("H")

    content = claude_md.read_text(encoding="utf-8")
    assert content == "# Project Documentation\nReal developer guidelines."
    assert "Bernstein Agent" not in content


def test_restore_claude_md_helper(tmp_path: Path) -> None:
    """restore_claude_md clears skip-worktree bit and restores from HEAD."""
    _init_git_repo(tmp_path)

    claude_md = tmp_path / "CLAUDE.md"
    write_claude_md(tmp_path, [], session_id="sess-xyz789", role="qa", workdir=tmp_path)
    subprocess.run(
        ["git", "update-index", "--skip-worktree", "CLAUDE.md"], cwd=tmp_path, check=True, capture_output=True
    )

    success = restore_claude_md(tmp_path)
    assert success is True

    res = subprocess.run(
        ["git", "ls-files", "-v", "CLAUDE.md"], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert res.stdout.strip().startswith("H")

    content = claude_md.read_text(encoding="utf-8")
    assert content == "# Project Documentation\nReal developer guidelines."


def test_hygiene_keeps_generic_skip_worktree_file(tmp_path: Path) -> None:
    """A tracked file with the bit that Bernstein did not write keeps its edit, index entry and bit."""
    _init_git_repo(tmp_path)

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True).stdout

    extra_file = tmp_path / "config.txt"
    extra_file.write_text("production_value", encoding="utf-8")
    git("add", "config.txt")
    git("commit", "-m", "Add config")

    extra_file.write_text("local_value", encoding="utf-8")
    git("update-index", "--skip-worktree", "config.txt")
    index_before = git("ls-files", "--stage", "config.txt")

    run_hygiene(tmp_path)

    assert extra_file.read_text(encoding="utf-8") == "local_value"
    assert git("ls-files", "--stage", "config.txt") == index_before
    assert git("ls-files", "-v", "config.txt").strip() == "S config.txt"
