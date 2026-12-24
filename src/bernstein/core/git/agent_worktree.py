"""Host git commands on a worktree that a container could write to.

A container gets a task worktree mounted writable, so everything in it is
input. For such a worktree the host takes the git directory from the main
repository and not from the ``.git`` file in the worktree, runs no hook and no
filesystem monitor, and does not let git start inside a nested repository.

Which worktrees those are is noted in their git directory, which no container
gets. Every other directory is left exactly as it was.

This does not cover programs that the host's own git settings name, such as
clean filters and textconv drivers: ``.gitattributes`` in a worktree can
select one of them, but cannot define one.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

logger = logging.getLogger(__name__)

CONTAINED_MARK_FILENAME = "bernstein-contained"

_SETTINGS = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("diff.ignoreSubmodules", "dirty"),
    ("diff.submodule", "short"),
    ("status.submoduleSummary", "false"),
    ("submodule.recurse", "false"),
)
_OPTIONS_WITH_VALUE = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace"})


def _places(directory: Path) -> list[Path]:
    """Return *directory* as given and with its links resolved."""
    given = Path(os.path.abspath(directory))
    real = Path(os.path.realpath(directory))
    return [given] if given == real else [given, real]


def _git_directory_of_main(checkout: Path) -> Path | None:
    """Return the git directory that the worktrees of *checkout* are registered in, if it has one."""
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git
    try:
        git_dir = checkout / dot_git.read_text("utf-8").removeprefix("gitdir:").strip()
        return git_dir / (git_dir / "commondir").read_text("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _registered_worktrees(directory: Path) -> list[tuple[Path, Path]]:
    """Return ``(worktree, git directory)`` for each registration that covers *directory*.

    Only the repositories above *directory* are read, and only what they say
    about their worktrees. Nothing is taken from a worktree itself.
    """
    found: list[tuple[Path, Path]] = []
    places = _places(directory)
    for above in {parent for place in places for parent in place.parents}:
        if not os.path.lexists(above / ".git"):
            continue
        common = _git_directory_of_main(above)
        if common is None or not (common / "worktrees").is_dir():
            continue
        for git_dir in (common / "worktrees").iterdir():
            try:
                link = (git_dir / "gitdir").read_text("utf-8").strip()
            except (OSError, UnicodeDecodeError):
                continue
            worktree = Path(os.path.realpath((git_dir / link).parent))
            if any(place == worktree or worktree in place.parents for place in places):
                found.append((worktree, Path(os.path.realpath(git_dir))))
    return found


def contained_worktree(directory: Path | str) -> tuple[Path, Path] | None:
    """Return ``(worktree, git directory)`` when *directory* is in a worktree a container could write to."""
    marked = [
        entry for entry in _registered_worktrees(Path(directory)) if (entry[1] / CONTAINED_MARK_FILENAME).is_file()
    ]
    # The outermost one: whatever is registered further down is inside a mount.
    return min(marked, key=lambda entry: len(entry[0].parts), default=None)


def mark_contained(workspace: Path) -> Path | None:
    """Note that a container gets *workspace*. Call this before the container starts.

    Returns:
        The file written by this call, or ``None`` when there was nothing to
        write: it was there already, or *workspace* is not a linked worktree.

    Raises:
        OSError: When the note cannot be written.
    """
    root = Path(os.path.realpath(workspace))
    if not (root / ".git").is_file():
        return None
    for worktree, git_dir in _registered_worktrees(root):
        mark = git_dir / CONTAINED_MARK_FILENAME
        if worktree == root and not mark.exists():
            mark.touch()
            return mark
    return None


def _subcommand_index(args: Sequence[str]) -> int | None:
    index = 0
    while index < len(args):
        if not args[index].startswith("-"):
            return index
        index += 2 if args[index] in _OPTIONS_WITH_VALUE else 1
    return None


def _nested_entries(root: Path, env: Mapping[str, str]) -> list[str]:
    """Return the paths that the index of the worktree records as repositories of their own."""
    listing = subprocess.run(
        ["git", "ls-files", "--stage", "-z"], cwd=root, env=dict(env), capture_output=True, check=True, timeout=30
    )
    records = listing.stdout.split(b"\0")
    return sorted({os.fsdecode(record.split(b"\t", 1)[1]) for record in records if record.startswith(b"160000 ")})


def agent_git(
    args: Sequence[str],
    cwd: Path | str,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Prepare a host git command that runs in *cwd*.

    Args:
        args: Arguments after ``git``.
        cwd: Directory the command runs in, or the one it names with ``-C``.
        env: Complete environment for the child. ``None`` inherits ours.

    Returns:
        The arguments to use, and the keyword arguments to add to the
        subprocess call. Outside a contained worktree both are what was passed
        in: no ``env`` keyword appears unless *env* was given.
    """
    entry = contained_worktree(cwd)
    if entry is None:
        return list(args), {} if env is None else {"env": dict(env)}
    root, git_dir = entry

    child = dict(os.environ if env is None else env)
    for name in ("GIT_COMMON_DIR", "GIT_NAMESPACE") + (("GIT_INDEX_FILE",) if env is None else ()):
        child.pop(name, None)
    child["GIT_DIR"] = str(git_dir)
    child["GIT_WORK_TREE"] = str(root)
    first = int(child.get("GIT_CONFIG_COUNT") or 0)
    for number, (key, value) in enumerate(_SETTINGS, start=first):
        child[f"GIT_CONFIG_KEY_{number}"] = key
        child[f"GIT_CONFIG_VALUE_{number}"] = value
    child["GIT_CONFIG_COUNT"] = str(first + len(_SETTINGS))

    prepared = list(args)
    index = _subcommand_index(prepared)
    command = None if index is None else prepared[index]
    end = prepared.index("--") if "--" in prepared else len(prepared)
    if command in {"status", "diff"}:
        # Settings in the worktree's ``.gitmodules`` win over the configuration, but not over this.
        prepared.insert(end, "--ignore-submodules=dirty")
    elif command == "add":
        # ``git add`` looks for changes inside a nested repository by running git there.
        excluded = [f":(top,exclude,literal){path}" for path in _nested_entries(root, child)]
        if excluded:
            prepared += [*([] if end < len(prepared) else ["--"]), *excluded]
    return prepared, {"env": child}
