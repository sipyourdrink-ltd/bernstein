"""Repositories, worktrees and cleanup calls that the tests of kept human work share."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bernstein.cli.commands.stop_cmd import _cleanup_runtime_artifacts
from bernstein.core.agents.spawner_worktree import cleanup_worktree, prune_orphan_worktrees
from bernstein.core.git.git_hygiene import run_hygiene
from bernstein.core.git.worktree import WorktreeManager
from bernstein.core.git.worktree_claude_md import restore_claude_md
from bernstein.core.orchestration.drain import AgentDrainStatus, DrainCoordinator
from bernstein.core.worktrees.classifier import classify_worktrees, reap_worktree

if TYPE_CHECKING:
    from collections.abc import Iterator


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitignore").write_text(".sdd/\n", encoding="utf-8")
    (root / "CLAUDE.md").write_text("project rules\n", encoding="utf-8")
    (root / "local.cfg").write_text("committed\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")
    return root


def _worktree(repo: Path, name: str = "s-1") -> Path:
    path = repo / ".sdd" / "worktrees" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", f"agent/{name}", str(path))
    return path


def _hide_edit(checkout: Path, flag: str = "--skip-worktree") -> Path:
    path = checkout / "local.cfg"
    path.write_text("my own setting\n", encoding="utf-8")
    _git(checkout, "update-index", flag, "local.cfg")
    assert _git(checkout, "status", "--porcelain") == ""
    return path


def _drain(repo: Path) -> int:
    return asyncio.run(DrainCoordinator(repo)._remove_all_worktrees())


def _spawner_without_a_manager_for(repo: Path, entry: Path) -> None:
    cleanup_worktree(
        entry.name,
        worktree_roots={},
        worktree_paths={entry.name: entry},
        worktree_managers={},
        worktree_mgr=None,
        workdir=repo,
    )


def _spawner_without_a_manager(repo: Path) -> None:
    for entry in (repo / ".sdd" / "worktrees").iterdir():
        _spawner_without_a_manager_for(repo, entry)


def _gc(repo: Path) -> None:
    for row in classify_worktrees(repo, measure_size=False):
        if row.is_reapable:
            reap_worktree(repo, row)


# Every piece of code that removes directories under ``.sdd/worktrees``.
SWEEPS = {
    "hygiene": run_hygiene,
    "stale": lambda repo: WorktreeManager(repo, salvage_push=False).cleanup_all_stale(),
    "session": lambda repo: WorktreeManager(repo, salvage_push=False).cleanup("s-1"),
    "drain": _drain,
    "spawner": _spawner_without_a_manager,
    "gc": _gc,
}


def _prune(repo: Path) -> int:
    manager = WorktreeManager(repo, salvage_push=False)
    return prune_orphan_worktrees(set(), worktree_managers={repo: manager}, worktree_paths={}, worktree_roots={})


def _state(checkout: Path) -> tuple[str, str]:
    """The entry of CLAUDE.md in the index, with its mode and stage, and its bits."""
    return _git(checkout, "ls-files", "--stage", "CLAUDE.md"), _git(checkout, "ls-files", "-v", "CLAUDE.md")


RESTORES = {
    "full": lambda repo: run_hygiene(repo, full=True),
    "periodic": lambda repo: run_hygiene(repo, full=False),
    "gate": restore_claude_md,
}


def _hard_stop(repo: Path) -> None:
    with contextlib.chdir(repo):
        _cleanup_runtime_artifacts()


def _worktree_with_a_submodule(repo: Path) -> Path:
    library = repo.parent / "library"
    library.mkdir()
    _git(library, "init", "-b", "main")
    (library / "code.txt").write_text("committed\n", encoding="utf-8")
    _git(library, "add", "-A")
    _git(library, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "--no-gpg-sign", "-m", "seed")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(library), "vendor")
    _git(repo, "config", "-f", ".gitmodules", "submodule.vendor.ignore", "all")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "submodule")
    return _worktree(repo)


def _edit(module: Path) -> None:
    (module / "code.txt").write_text("only copy\n", encoding="utf-8")


def _commit(module: Path) -> None:
    _git(
        module,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "--no-gpg-sign",
        "-m",
        "x",
    )


def _saved(repo: Path, listing: str) -> dict[str, bytes]:
    (path,) = (repo / ".sdd" / "runtime" / "salvage").glob(f"*/{listing}")
    entries = json.loads(path.read_text(encoding="utf-8"))["files"]
    return {entry["path"]: base64.b64decode(entry["base64"]) for entry in entries}


def _commit_in_drain(repo: Path, path: Path) -> bool:
    agent = AgentDrainStatus(session_id="s-1", role="backend", pid=1, status="exited", worktree_path=str(path))
    return DrainCoordinator(repo)._try_commit_worktree(agent)


needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs enforced permissions"
)


@contextlib.contextmanager
def _locked(path: Path, mode: int = 0) -> Iterator[None]:
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(0o700)


def _cleanup_command(repo: Path) -> None:
    from click.testing import CliRunner

    from bernstein.cli.commands import maintenance_cmd

    CliRunner().invoke(maintenance_cmd.cleanup_cmd, ["--workdir", str(repo), "--yes"])


@pytest.fixture
def own_ignore_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where a person lists what git should ignore everywhere. Not that of whoever runs the tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    path = tmp_path / "config" / "git" / "ignore"
    path.parent.mkdir(parents=True)
    return path


def _all_saved(repo: Path) -> set[tuple[str, bytes]]:
    """Every file with its content in all copies that salvage has made."""
    salvaged = repo / ".sdd" / "runtime" / "salvage"
    return {
        (entry["path"], base64.b64decode(entry["base64"]))
        for listing in ("untracked.json", "modified.json")
        for path in salvaged.glob(f"*/{listing}")
        for entry in json.loads(path.read_text(encoding="utf-8"))["files"]
    }


def _identity(*args: str) -> tuple[str, ...]:
    return ("-c", "user.name=T", "-c", "user.email=t@example.com", *args)


def _clone_of_a_release(repo: Path, checkout: Path) -> Path:
    """Clone a dependency into an ignored directory, at a tag that is on no branch of its remote."""
    upstream = repo.parent / "upstream.git"
    _git(repo, "clone", "--bare", str(repo), str(upstream))
    identity = ("-c", "user.name=T", "-c", "user.email=t@example.com")
    release = _git(upstream, *identity, "commit-tree", "-p", "HEAD", "-m", "release", "HEAD^{tree}")
    _git(upstream, "tag", "v1", release)
    clone = checkout / "deps" / "tool"
    _git(repo, "clone", str(upstream), str(clone))
    _git(clone, "checkout", "v1")
    return clone


@pytest.fixture
def repo_with_deps(repo: Path) -> Path:
    (repo / ".gitignore").write_text(".sdd/\ndeps/\n", encoding="utf-8")
    _git(repo, "commit", "-am", "ignore deps")
    return repo


CLEANERS = {
    "hygiene": lambda repo: run_hygiene(repo, full=True),
    "drain": lambda repo: DrainCoordinator(repo)._clean_runtime(),
    "hard stop": _hard_stop,
}
